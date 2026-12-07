from __future__ import annotations

import asyncio
import re
import time
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.routers.sessions import require_active_session
from app.security import FileValidationError
from app.services.image_service import resize_image

router = APIRouter(prefix="/api/images", tags=["images"])


class ImageResizeRequest(BaseModel):
    file_id: str = Field(..., min_length=32, max_length=32)
    preset_code: str | None = Field(default=None, max_length=50)
    width: int | None = Field(default=None, ge=16, le=10000)
    height: int | None = Field(default=None, ge=16, le=10000)
    max_size_kb: int | None = Field(default=None, ge=10, le=20480)
    fit_mode: Literal["contain", "cover", "exact"] = "contain"
    output_format: Literal["jpeg", "jpg", "png"] = "jpeg"


@router.post("/resize")
async def resize_uploaded_image(
    payload: ImageResizeRequest,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    repo = request.app.state.repo
    storage = request.app.state.storage

    token_hash, session = await require_active_session(request, x_session_token)
    found = await asyncio.to_thread(storage.get_file, token_hash, payload.file_id)
    if not found:
        raise HTTPException(status_code=404, detail="대상 이미지 파일을 찾을 수 없습니다.")
    file_path, meta = found
    if meta["kind"] != "image":
        raise HTTPException(status_code=400, detail="이미지 파일(png, jpg, jpeg, heic)만 리사이징할 수 있습니다.")

    width = payload.width
    height = payload.height
    max_size_kb = payload.max_size_kb
    fit_mode = payload.fit_mode
    output_format = payload.output_format
    label = "custom"

    if payload.preset_code:
        preset = await asyncio.to_thread(repo.get_preset_by_code, payload.preset_code)
        if not preset:
            raise HTTPException(status_code=404, detail="선택한 규격 프리셋을 찾을 수 없습니다.")
        width = int(preset["width"])
        height = int(preset["height"])
        max_size_kb = preset["max_size_kb"] if payload.max_size_kb is None else payload.max_size_kb
        fit_mode = preset["fit_mode"]
        output_format = preset["output_format"]
        label = re.sub(r"[^a-zA-Z0-9_-]", "", str(preset["code"])) or "preset"

    if not width or not height:
        raise HTTPException(status_code=400, detail="프리셋을 선택하거나 가로/세로 해상도를 입력해 주세요.")
    if width * height > settings.max_image_pixels:
        raise HTTPException(status_code=400, detail="출력 해상도가 허용된 최대 픽셀 수를 초과했습니다.")

    started = time.perf_counter()
    input_bytes = int(meta["size_bytes"])
    try:
        async with request.app.state.heavy_semaphore:
            result = await asyncio.to_thread(
                resize_image,
                file_path,
                width=width,
                height=height,
                fit_mode=fit_mode,
                output_format=output_format,
                max_size_kb=max_size_kb,
                max_pixels=settings.max_image_pixels,
            )
    except FileValidationError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "image_resize", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "image_resize", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail="이미지 변환 중 오류가 발생했습니다.") from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    await asyncio.to_thread(repo.record_daily_stat, "image_resize", True, input_bytes, len(result.data), elapsed_ms)
    await asyncio.to_thread(
        repo.update_session_usage,
        token_hash,
        int(session["file_count"]),
        int(session["total_bytes"]),
        settings.session_ttl_minutes,
    )

    headers = {
        "Content-Disposition": f'attachment; filename="resized_{label}.{result.ext}"',
        "Content-Security-Policy": "sandbox",
        "X-Original-Bytes": str(input_bytes),
        "X-Output-Bytes": str(len(result.data)),
        "X-Output-Width": str(result.width),
        "X-Output-Height": str(result.height),
        "X-Processing-Ms": str(elapsed_ms),
    }
    if result.quality_used is not None:
        headers["X-Quality-Used"] = str(result.quality_used)

    return Response(content=result.data, media_type=result.media_type, headers=headers)
