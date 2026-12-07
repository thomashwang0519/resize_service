from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

from app.security import FileValidationError

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
    HEIF_ENABLED = True
except ImportError:
    HEIF_ENABLED = False


@dataclass(frozen=True)
class ResizeResult:
    data: bytes
    output_format: str
    media_type: str
    ext: str
    width: int
    height: int
    quality_used: int | None


def inspect_image(data: bytes, max_pixels: int) -> tuple[int, int]:
    """이미지 파서 무결성 및 Decompression Bomb(최대 픽셀 수) 검증."""
    Image.MAX_IMAGE_PIXELS = max_pixels
    try:
        with Image.open(io.BytesIO(data)) as img:
            w, h = img.size
            if w <= 0 or h <= 0 or w * h > max_pixels:
                raise FileValidationError("허용된 최대 이미지 해상도를 초과했습니다.")
            if getattr(img, "n_frames", 1) > 1:
                img.seek(0)
            img.load()
            return w, h
    except FileValidationError:
        raise
    except Image.DecompressionBombError as exc:
        raise FileValidationError("비정상적으로 큰 이미지(Decompression Bomb)는 처리할 수 없습니다.") from exc
    except Exception as exc:
        raise FileValidationError("손상되었거나 읽을 수 없는 이미지 파일입니다.") from exc


def _strip_metadata_and_normalize(img: Image.Image, target_format: str) -> Image.Image:
    """EXIF 회전만 픽셀에 반영한 뒤 모든 메타데이터(GPS·기기정보·XMP)를 제거합니다."""
    transposed = ImageOps.exif_transpose(img)
    if target_format == "jpeg":
        if transposed.mode in ("RGBA", "LA") or (
            transposed.mode == "P" and "transparency" in transposed.info
        ):
            rgba = transposed.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            clean = bg
        else:
            clean = transposed.convert("RGB")
    else:
        if transposed.mode not in ("RGB", "RGBA"):
            clean = transposed.convert("RGBA" if "transparency" in transposed.info else "RGB")
        else:
            clean = transposed.copy()

    # 개인정보가 남을 수 있는 info 딕셔너리 전부 초기화
    clean.info.clear()
    return clean


def _apply_fit(img: Image.Image, width: int, height: int, fit_mode: str) -> Image.Image:
    if fit_mode == "cover":
        return ImageOps.fit(img, (width, height), method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
    if fit_mode == "exact":
        return img.resize((width, height), resample=Image.Resampling.LANCZOS)
    # contain: 비율 유지하며 (width, height) 박스 안에 맞춤
    copy = img.copy()
    copy.thumbnail((width, height), resample=Image.Resampling.LANCZOS)
    return copy


def _encode_jpeg(img: Image.Image, quality: int) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
    return buf.getvalue()


def _encode_png(img: Image.Image, *, compress_level: int = 9, optimize: bool = True) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=optimize, compress_level=compress_level)
    return buf.getvalue()


def _fit_jpeg_to_target(img: Image.Image, max_bytes: int) -> tuple[bytes, int, int, int]:
    """JPEG 품질 이진 탐색(95→15)으로 목표 바이트 이하 최고 화질을 찾고, 초과 시 단계 축소합니다."""
    current = img
    for _ in range(7):
        best_bytes = _encode_jpeg(current, 95)
        if len(best_bytes) <= max_bytes:
            return best_bytes, current.width, current.height, 95

        lo, hi = 15, 94
        candidate: bytes | None = None
        candidate_q = 15
        while lo <= hi:
            mid = (lo + hi) // 2
            encoded = _encode_jpeg(current, mid)
            if len(encoded) <= max_bytes:
                candidate = encoded
                candidate_q = mid
                lo = mid + 1
            else:
                hi = mid - 1

        if candidate is not None:
            return candidate, current.width, current.height, candidate_q

        # 최소 품질에서도 초과하면 해상도를 85%씩 단계 축소
        new_w = max(64, int(current.width * 0.85))
        new_h = max(64, int(current.height * 0.85))
        if new_w == current.width and new_h == current.height:
            break
        current = current.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)

    fallback = _encode_jpeg(current, 15)
    return fallback, current.width, current.height, 15


def _fit_png_to_target(img: Image.Image, max_bytes: int) -> tuple[bytes, int, int]:
    """PNG 압축 후 목표 초과 시 팔레트 양자화 및 비례 축소로 CPU 과소비를 방지합니다."""
    encoded = _encode_png(img, compress_level=6, optimize=False)
    if len(encoded) <= max_bytes:
        return encoded, img.width, img.height

    current = img
    for _ in range(6):
        quantized = current.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
        encoded = _encode_png(quantized, compress_level=6, optimize=False)
        if len(encoded) <= max_bytes:
            return encoded, current.width, current.height

        ratio = min(0.85, max(0.35, (max_bytes / max(1, len(encoded))) ** 0.5 * 1.15))
        new_w = max(64, int(current.width * ratio))
        new_h = max(64, int(current.height * ratio))
        if new_w == current.width and new_h == current.height:
            break
        current = current.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)

    final_q = current.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
    encoded = _encode_png(final_q, compress_level=9, optimize=True)
    return encoded, current.width, current.height


def resize_image(
    path: Path,
    *,
    width: int,
    height: int,
    fit_mode: str = "contain",
    output_format: str = "jpeg",
    max_size_kb: int | None = None,
    max_pixels: int = 40_000_000,
) -> ResizeResult:
    fmt = "jpeg" if output_format.lower() in {"jpg", "jpeg"} else "png"
    if fit_mode not in {"contain", "cover", "exact"}:
        raise FileValidationError("fit_mode는 contain, cover, exact 중 하나여야 합니다.")
    if width <= 0 or height <= 0 or width * height > max_pixels:
        raise FileValidationError("출력 해상도가 허용된 최대 픽셀 수를 초과했습니다.")

    Image.MAX_IMAGE_PIXELS = max_pixels
    with Image.open(path) as src:
        src_w, src_h = src.size
        if src_w <= 0 or src_h <= 0 or src_w * src_h > max_pixels:
            raise FileValidationError("허용된 최대 이미지 해상도를 초과했습니다.")
        clean = _strip_metadata_and_normalize(src, fmt)

    resized = _apply_fit(clean, width, height, fit_mode)

    if fmt == "jpeg":
        if max_size_kb:
            data, out_w, out_h, q = _fit_jpeg_to_target(resized, max_size_kb * 1024)
        else:
            data = _encode_jpeg(resized, 90)
            out_w, out_h, q = resized.width, resized.height, 90
        return ResizeResult(
            data=data,
            output_format="jpeg",
            media_type="image/jpeg",
            ext="jpg",
            width=out_w,
            height=out_h,
            quality_used=q,
        )

    if max_size_kb:
        data, out_w, out_h = _fit_png_to_target(resized, max_size_kb * 1024)
    else:
        data = _encode_png(resized)
        out_w, out_h = resized.width, resized.height
    return ResizeResult(
        data=data,
        output_format="png",
        media_type="image/png",
        ext="png",
        width=out_w,
        height=out_h,
        quality_used=None,
    )
