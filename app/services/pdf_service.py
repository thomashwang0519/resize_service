from __future__ import annotations

import base64
import io
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from typing import Any

import pypdf
from PIL import Image, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject

from app.security import FileValidationError

# PDF 스트림 압축 해제 폭탄 방지 (단일 스트림 32MB, 누적 스트림 디코딩 64MB 상한)
_MAX_STREAM_BYTES = 32 * 1024 * 1024
if hasattr(pypdf, "Configuration") and hasattr(pypdf, "overwrite_configuration"):
    pypdf.overwrite_configuration(
        pypdf.Configuration(
            maximum_declared_stream_length=_MAX_STREAM_BYTES,
            array_based_stream_maximum_output_length=_MAX_STREAM_BYTES,
            zlib_maximum_output_length=_MAX_STREAM_BYTES,
            lzw_maximum_output_length=_MAX_STREAM_BYTES,
            brotli_maximum_output_length=_MAX_STREAM_BYTES,
            jbig2_maximum_output_length=_MAX_STREAM_BYTES,
            run_length_maximum_output_length=_MAX_STREAM_BYTES,
            image_maximum_buffer_size=_MAX_STREAM_BYTES,
            stream_decoding_work_maximum_length=_MAX_STREAM_BYTES * 2,
        )
    )

_DANGEROUS_ACTIONS = frozenset(
    {
        "/JavaScript",
        "/JS",
        "/Launch",
        "/SubmitForm",
        "/ImportData",
        "/GoToR",
        "/GoToE",
        "/RichMediaExecute",
    }
)

GS_PRESETS: dict[str, str] = {
    "strong": "/screen",
    "balanced": "/ebook",
    "high": "/printer",
}


def inspect_pdf(data: bytes, max_pages: int) -> int:
    """PDF 구조 검증 + 암호화 PDF 즉시 거부 + 최대 페이지 수 제한."""
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        raise FileValidationError("손상되었거나 유효하지 않은 PDF 파일입니다.") from exc

    if reader.is_encrypted:
        raise FileValidationError("암호화된 PDF는 보안 및 무흔적 정책상 지원하지 않습니다.")

    page_count = len(reader.pages)
    if page_count <= 0:
        raise FileValidationError("페이지가 없는 PDF 파일입니다.")
    if page_count > max_pages:
        raise FileValidationError(f"PDF 최대 허용 페이지 수({max_pages}페이지)를 초과했습니다.")
    return page_count


def _resolve_dict(obj: Any) -> DictionaryObject | None:
    try:
        resolved = obj.get_object() if hasattr(obj, "get_object") else obj
    except Exception:
        return None
    return resolved if isinstance(resolved, DictionaryObject) else None


def _has_dangerous_action(action_obj: Any, visited: set[int] | None = None, depth: int = 0) -> bool:
    """/Next로 연결된 후속 동작 체인까지 따라가며 실행형 액션(JS/Launch 등) 존재 여부를 확인합니다."""
    if action_obj is None:
        return False
    if depth > 32:
        return True  # 비정상적으로 깊은 체인은 위험으로 간주
    visited = visited if visited is not None else set()
    try:
        resolved = action_obj.get_object() if hasattr(action_obj, "get_object") else action_obj
    except Exception:
        return True
    if id(resolved) in visited:
        return False
    visited.add(id(resolved))
    if isinstance(resolved, ArrayObject):
        return any(_has_dangerous_action(item, visited, depth + 1) for item in resolved)
    if not isinstance(resolved, DictionaryObject):
        return False
    if str(resolved.get(NameObject("/S"), "")) in _DANGEROUS_ACTIONS:
        return True
    return _has_dangerous_action(resolved.get(NameObject("/Next")), visited, depth + 1)


def _scrub_xobjects(resources_obj: Any, visited: set[int], depth: int = 0) -> None:
    if depth > 10:
        return
    resources = _resolve_dict(resources_obj)
    if resources is None:
        return
    xobjects = _resolve_dict(resources.get(NameObject("/XObject")))
    if xobjects is None:
        return
    for xobj_ref in list(xobjects.values()):
        xobj = _resolve_dict(xobj_ref)
        if xobj is None or id(xobj) in visited:
            continue
        visited.add(id(xobj))
        for meta_key in ("/Metadata", "/PieceInfo", "/AA"):
            if NameObject(meta_key) in xobj:
                del xobj[NameObject(meta_key)]
        if NameObject("/Resources") in xobj:
            _scrub_xobjects(xobj[NameObject("/Resources")], visited, depth + 1)


def _scrub_pdf_metadata(writer: PdfWriter, *, gc_unreferenced: bool = True) -> None:
    """문서·페이지·XObject 단위의 모든 메타데이터(XMP/PieceInfo) 및 실행형 액션(JS/Launch)을 제거합니다."""
    writer._info = None
    root = writer._root_object
    for root_key in ("/Metadata", "/PieceInfo", "/OpenAction", "/AA", "/SpiderInfo"):
        if NameObject(root_key) in root:
            del root[NameObject(root_key)]

    names = _resolve_dict(root.get(NameObject("/Names")))
    if names is not None:
        for dangerous_name in ("/JavaScript", "/JS", "/EmbeddedFiles"):
            if NameObject(dangerous_name) in names:
                del names[NameObject(dangerous_name)]

    acroform = _resolve_dict(root.get(NameObject("/AcroForm")))
    if acroform is not None:
        for form_key in ("/AA", "/XFA"):
            if NameObject(form_key) in acroform:
                del acroform[NameObject(form_key)]

    visited: set[int] = set()
    for page in writer.pages:
        for page_key in ("/Metadata", "/PieceInfo", "/AA", "/Thumb"):
            if NameObject(page_key) in page:
                del page[NameObject(page_key)]

        annots = page.get(NameObject("/Annots"))
        try:
            resolved_annots = annots.get_object() if hasattr(annots, "get_object") else annots
        except Exception:
            resolved_annots = None
        if isinstance(resolved_annots, ArrayObject):
            kept = []
            for annot_ref in resolved_annots:
                annot = _resolve_dict(annot_ref)
                if annot is None:
                    continue
                # 페이지 첨부파일은 숨은 개인정보/악성 페이로드 통로이므로 주석째 제거
                if str(annot.get(NameObject("/Subtype"), "")) == "/FileAttachment":
                    continue
                if NameObject("/AA") in annot:
                    del annot[NameObject("/AA")]
                if _has_dangerous_action(annot.get(NameObject("/A"))):
                    del annot[NameObject("/A")]
                kept.append(annot_ref)
            resolved_annots[:] = kept

        if NameObject("/Resources") in page:
            _scrub_xobjects(page[NameObject("/Resources")], visited)

    if gc_unreferenced:
        writer.compress_identical_objects(remove_duplicates=False, remove_unreferenced=True)


def _write_clean_pdf(writer: PdfWriter, *, gc_unreferenced: bool = True) -> bytes:
    _scrub_pdf_metadata(writer, gc_unreferenced=gc_unreferenced)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def merge_pdfs(paths: list[Path], max_total_pages: int) -> bytes:
    if len(paths) < 2:
        raise FileValidationError("PDF 병합에는 최소 2개의 파일이 필요합니다.")

    writer = PdfWriter()
    total_pages = 0
    for path in paths:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            raise FileValidationError("암호화된 PDF는 병합할 수 없습니다.")
        total_pages += len(reader.pages)
        if total_pages > max_total_pages:
            raise FileValidationError(f"병합 결과는 최대 {max_total_pages}페이지까지 허용됩니다.")
        for page in reader.pages:
            writer.add_page(page)

    return _write_clean_pdf(writer)


def parse_page_ranges(
    ranges_expr: str, total_pages: int, max_output_pages: int | None = None
) -> list[list[int]]:
    """'1-3, 5, 7-9' 형태를 0-based 페이지 인덱스 그룹 리스트로 변환하며 중복 증폭 상한을 검증합니다."""
    if not ranges_expr or not ranges_expr.strip():
        raise FileValidationError("분할할 페이지 범위를 입력해 주세요. (예: 1-3, 5, 7-9)")

    page_budget = max_output_pages if max_output_pages is not None else total_pages
    groups: list[list[int]] = []
    extracted_pages = 0

    for raw_part in ranges_expr.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            pieces = part.split("-", 1)
            if not (pieces[0].strip().isdigit() and pieces[1].strip().isdigit()):
                raise FileValidationError(f"잘못된 페이지 범위 형식입니다: {part}")
            start, end = int(pieces[0].strip()), int(pieces[1].strip())
            if start < 1 or end > total_pages or start > end:
                raise FileValidationError(f"페이지 범위({part})가 문서 범위(1-{total_pages})를 벗어났습니다.")
            span = list(range(start - 1, end))
        else:
            if not part.isdigit():
                raise FileValidationError(f"잘못된 페이지 번호입니다: {part}")
            page_num = int(part)
            if page_num < 1 or page_num > total_pages:
                raise FileValidationError(f"페이지 번호({page_num})가 문서 범위(1-{total_pages})를 벗어났습니다.")
            span = [page_num - 1]

        extracted_pages += len(span)
        if extracted_pages > page_budget or len(groups) + 1 > page_budget:
            raise FileValidationError(
                f"분할 결과의 총 추출 페이지 수는 최대 {page_budget}페이지까지 허용됩니다."
            )
        groups.append(span)

    if not groups:
        raise FileValidationError("유효한 페이지 범위가 없습니다.")
    return groups


def split_pdf(
    path: Path,
    *,
    mode: str,
    ranges: str | None = None,
    every_n: int | None = None,
    max_output_pages: int | None = None,
) -> tuple[bytes, str, str]:
    """PDF 분할. 결과가 1개면 PDF, 2개 이상이면 ZIP으로 묶어 (bytes, media_type, filename) 반환."""
    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        raise FileValidationError("암호화된 PDF는 분할할 수 없습니다.")
    total_pages = len(reader.pages)
    budget = max_output_pages if max_output_pages is not None else total_pages
    if total_pages > budget:
        raise FileValidationError(f"PDF 최대 허용 페이지 수({budget}페이지)를 초과했습니다.")

    if mode == "every_page":
        groups = [[i] for i in range(total_pages)]
    elif mode == "every_n":
        step = every_n or 0
        if step < 1 or step > total_pages:
            raise FileValidationError(f"분할 단위(every_n)는 1에서 {total_pages} 사이여야 합니다.")
        groups = [list(range(i, min(i + step, total_pages))) for i in range(0, total_pages, step)]
    elif mode == "ranges":
        groups = parse_page_ranges(ranges or "", total_pages, max_output_pages=budget)
    elif mode == "extract":
        raw_groups = parse_page_ranges(ranges or "", total_pages, max_output_pages=budget)
        groups = [[p for span in raw_groups for p in span]]
    else:
        raise FileValidationError("분할 모드는 extract, ranges, every_page, every_n 중 하나여야 합니다.")

    chunks: list[tuple[str, bytes]] = []
    for idx, page_indices in enumerate(groups, start=1):
        writer = PdfWriter()
        for p_idx in page_indices:
            writer.add_page(reader.pages[p_idx])
        chunks.append((f"split_{idx:03d}.pdf", _write_clean_pdf(writer)))

    if len(chunks) == 1:
        single_name = "selected_pages.pdf" if mode == "extract" else "split_result.pdf"
        return chunks[0][1], "application/pdf", single_name

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in chunks:
            zf.writestr(name, payload)
    return zip_buf.getvalue(), "application/zip", "split_pages.zip"


def _compress_with_pypdf_fallback(path: Path) -> bytes:
    reader = PdfReader(str(path), strict=False)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    for page in writer.pages:
        page.compress_content_streams(level=9)
    # _scrub_pdf_metadata를 먼저 수행한 뒤 중복/미참조 객체를 한 번에 정리
    _scrub_pdf_metadata(writer, gc_unreferenced=False)
    writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def compress_pdf(
    path: Path,
    *,
    level: str = "balanced",
    timeout_seconds: int = 45,
) -> tuple[bytes, str]:
    """Ghostscript(-dSAFER) 기반 PDF 압축 + 메타데이터 제거. gs 미설치 환경에서는 pypdf 폴백."""
    if level not in GS_PRESETS:
        raise FileValidationError("압축 강도는 strong, balanced, high 중 하나여야 합니다.")

    original_size = path.stat().st_size
    gs_bin = shutil.which("gs")

    if gs_bin:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".pdf", delete=False) as tmp_out:
            out_path = Path(tmp_out.name)
        try:
            cmd = [
                gs_bin,
                "-dSAFER",
                "-dNOPAUSE",
                "-dBATCH",
                "-dNOOUTERSAVE",
                "-dQUIET",
                "-sDEVICE=pdfwrite",
                "-dCompatibilityLevel=1.4",
                f"-dPDFSETTINGS={GS_PRESETS[level]}",
                "-dDetectDuplicateImages=true",
                "-dCompressFonts=true",
                "-dSubsetFonts=true",
                f"-sOutputFile={out_path}",
                "-f",
                str(path),
            ]
            # 멀티스레드 환경의 preexec_fn fork 데드락을 피하기 위해 Linux prlimit 래퍼 사용
            if sys.platform == "linux":
                prlimit_bin = shutil.which("prlimit")
                if prlimit_bin:
                    mem_limit = 768 * 1024 * 1024
                    cmd = [
                        prlimit_bin,
                        f"--cpu={timeout_seconds}",
                        f"--as={mem_limit}",
                        "--",
                        *cmd,
                    ]
            # DB_PASSWORD, ADMIN_API_TOKEN 등 부모 시크릿 환경변수가 Ghostscript에 노출되지 않도록 격리
            clean_env = {
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                "TMPDIR": str(path.parent),
                "TEMP": str(path.parent),
                "TMP": str(path.parent),
                "LC_ALL": "C",
            }
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                timeout=timeout_seconds,
                env=clean_env,
            )
            if proc.returncode != 0 or not out_path.exists() or out_path.stat().st_size == 0:
                raise RuntimeError("PDF 압축 처리 중 오류가 발생했습니다.")

            # Ghostscript가 남긴 Producer 메타데이터 및 잔존 액션도 제거
            scrubbed = _compress_with_pypdf_fallback(out_path)
            return (scrubbed if len(scrubbed) < original_size else _scrub_original(path)), "ghostscript"
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("PDF 압축 제한 시간을 초과했습니다.") from exc
        finally:
            out_path.unlink(missing_ok=True)

    # shortcut: 로컬 개발(macOS 등)에 gs 미설치 시 pypdf 스트림 압축 폴백; 운영 Docker 이미지에는 ghostscript 포함
    compressed = _compress_with_pypdf_fallback(path)
    return compressed, "pypdf-fallback"


def _scrub_original(path: Path) -> bytes:
    reader = PdfReader(str(path), strict=False)
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    return _write_clean_pdf(writer)


def _render_fallback_page_jpeg(page: Any, page_num: int) -> bytes:
    """Ghostscript 미설치 로컬 환경을 위한 경량 페이지 비율/레이아웃 썸네일 렌더러."""
    try:
        box = page.mediabox
        pw = max(1.0, float(box.width))
        ph = max(1.0, float(box.height))
    except Exception:
        pw, ph = 595.0, 842.0

    ratio = pw / ph
    if ratio >= 1.0:
        w = 300
        h = max(170, min(300, int(round(w / ratio))))
    else:
        h = 340
        w = max(180, min(300, int(round(h * ratio))))

    canvas = Image.new("RGB", (w, h), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([(0, 0), (w - 1, h - 1)], outline=(226, 224, 216), width=2)
    draw.rectangle([(20, 22), (w - 20, 42)], fill=(240, 238, 232))

    # 텍스트 유무에 따라 문서 라인 밀도를 시각적으로 표현
    try:
        raw_text = (page.extract_text() or "").strip()
    except Exception:
        raw_text = ""

    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    line_count = min(10, max(4, len(lines)))
    y = 60
    for idx in range(line_count):
        if y > h - 44:
            break
        line_len_ratio = 0.58 if idx == line_count - 1 else (0.86 if idx % 2 == 0 else 0.76)
        x_end = 20 + int((w - 40) * line_len_ratio)
        draw.rounded_rectangle([(20, y), (x_end, y + 7)], radius=3, fill=(228, 226, 220))
        y += 18

    ascii_hint = ""
    if lines:
        ascii_only = "".join(ch if 32 <= ord(ch) < 127 else " " for ch in lines[0]).strip()
        ascii_hint = ascii_only[:26]
    if ascii_hint:
        draw.text((24, 26), ascii_hint, fill=(99, 98, 94))
    draw.text((20, h - 24), f"PAGE {page_num:02d}", fill=(140, 138, 132))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=82, optimize=True)
    return buf.getvalue()


def render_pdf_previews(
    path: Path,
    *,
    file_id: str,
    start_page: int = 1,
    end_page: int = 24,
    max_batch: int = 24,
    timeout_seconds: int = 30,
) -> dict[str, Any]:
    """PDF 페이지별 저해상도 JPEG 미리보기 배치를 생성(세션 tmpfs 캐시)하여 반환합니다."""
    reader = PdfReader(str(path), strict=False)
    if reader.is_encrypted:
        raise FileValidationError("암호화된 PDF는 미리보기를 지원하지 않습니다.")

    total_pages = len(reader.pages)
    if total_pages <= 0:
        raise FileValidationError("페이지가 없는 PDF 파일입니다.")
    if start_page < 1 or start_page > total_pages:
        raise FileValidationError(f"시작 페이지({start_page})가 문서 범위(1-{total_pages})를 벗어났습니다.")

    clamped_end = min(total_pages, max(start_page, end_page), start_page + max_batch - 1)
    session_dir = path.parent

    def _thumb_path(p: int) -> Path:
        return session_dir / f"thumb_{file_id}_{p:03d}.jpg"

    missing = [p for p in range(start_page, clamped_end + 1) if not _thumb_path(p).exists()]
    gs_bin = shutil.which("gs")
    engine = "ghostscript" if gs_bin else "pillow-fallback"

    if missing and gs_bin:
        first_m, last_m = min(missing), max(missing)
        tmp_dir = Path(tempfile.mkdtemp(dir=session_dir, prefix=".gs_prev_"))
        try:
            out_pattern = tmp_dir / "out_%03d.jpg"
            # -dPDFFitPage -g320x452로 비정상 MediaBox(초대형 캔버스 DoS) 메모리 폭증을 원천 차단
            cmd = [
                gs_bin,
                "-dSAFER",
                "-dNOPAUSE",
                "-dBATCH",
                "-dNOOUTERSAVE",
                "-dQUIET",
                "-sDEVICE=jpeg",
                "-dJPEGQ=80",
                "-dTextAlphaBits=4",
                "-dGraphicsAlphaBits=4",
                "-dPDFFitPage",
                "-g320x452",
                f"-dFirstPage={first_m}",
                f"-dLastPage={last_m}",
                f"-sOutputFile={out_pattern}",
                "-f",
                str(path),
            ]
            if sys.platform == "linux":
                prlimit_bin = shutil.which("prlimit")
                if prlimit_bin:
                    mem_limit = 512 * 1024 * 1024
                    cmd = [prlimit_bin, f"--cpu={timeout_seconds}", f"--as={mem_limit}", "--", *cmd]

            clean_env = {
                "PATH": "/usr/bin:/bin:/usr/local/bin",
                "TMPDIR": str(tmp_dir),
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "LC_ALL": "C",
            }
            proc = subprocess.run(
                cmd,
                shell=False,
                capture_output=True,
                timeout=timeout_seconds,
                env=clean_env,
            )
            if proc.returncode == 0:
                for offset, page_num in enumerate(range(first_m, last_m + 1), start=1):
                    rendered = tmp_dir / f"out_{offset:03d}.jpg"
                    target = _thumb_path(page_num)
                    if rendered.exists() and rendered.stat().st_size > 0 and not target.exists():
                        os.chmod(rendered, 0o600)
                        os.replace(rendered, target)
            else:
                engine = "pillow-fallback"
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("PDF 미리보기 렌더링 제한 시간을 초과했습니다.") from exc
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # gs 미설치 환경 또는 누락 페이지 폴백 생성
    for page_num in range(start_page, clamped_end + 1):
        target = _thumb_path(page_num)
        if not target.exists():
            jpg_bytes = _render_fallback_page_jpeg(reader.pages[page_num - 1], page_num)
            target.write_bytes(jpg_bytes)
            os.chmod(target, 0o600)

    pages_payload: list[dict[str, Any]] = []
    for page_num in range(start_page, clamped_end + 1):
        raw = _thumb_path(page_num).read_bytes()
        b64 = base64.b64encode(raw).decode("ascii")
        pages_payload.append({"page": page_num, "image": f"data:image/jpeg;base64,{b64}"})

    return {
        "total_pages": total_pages,
        "start_page": start_page,
        "end_page": clamped_end,
        "engine": engine,
        "pages": pages_payload,
    }
