from __future__ import annotations

import io
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from typing import Any

import pypdf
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
            for annot_ref in resolved_annots:
                annot = _resolve_dict(annot_ref)
                if annot is None:
                    continue
                if NameObject("/AA") in annot:
                    del annot[NameObject("/AA")]
                action = _resolve_dict(annot.get(NameObject("/A")))
                if action is not None and str(action.get(NameObject("/S"), "")) in _DANGEROUS_ACTIONS:
                    del annot[NameObject("/A")]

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
    else:
        raise FileValidationError("분할 모드는 ranges, every_page, every_n 중 하나여야 합니다.")

    chunks: list[tuple[str, bytes]] = []
    for idx, page_indices in enumerate(groups, start=1):
        writer = PdfWriter()
        for p_idx in page_indices:
            writer.add_page(reader.pages[p_idx])
        chunks.append((f"split_{idx:03d}.pdf", _write_clean_pdf(writer)))

    if len(chunks) == 1:
        return chunks[0][1], "application/pdf", "split_result.pdf"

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
