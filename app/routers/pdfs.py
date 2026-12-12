from __future__ import annotations

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from app.routers.sessions import require_active_session
from app.security import FileValidationError
from app.services.pdf_service import compress_pdf, merge_pdfs, render_pdf_previews, split_pdf

router = APIRouter(prefix="/api/pdfs", tags=["pdfs"])


class PdfMergeRequest(BaseModel):
    file_ids: list[str] = Field(..., min_length=2, max_length=10)


class PdfSplitRequest(BaseModel):
    file_id: str = Field(..., min_length=32, max_length=32)
    mode: Literal["extract", "ranges", "every_page", "every_n"] = "ranges"
    ranges: str | None = Field(default=None, max_length=200)
    every_n: int | None = Field(default=None, ge=1, le=100)


class PdfCompressRequest(BaseModel):
    file_id: str = Field(..., min_length=32, max_length=32)
    level: Literal["strong", "balanced", "high"] = "balanced"


def _download_headers(filename: str, input_bytes: int, output_bytes: int, elapsed_ms: int, extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Security-Policy": "sandbox",
        "X-Original-Bytes": str(input_bytes),
        "X-Output-Bytes": str(output_bytes),
        "X-Processing-Ms": str(elapsed_ms),
    }
    if extra:
        headers.update(extra)
    return headers


@router.post("/merge")
async def merge_session_pdfs(
    payload: PdfMergeRequest,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    repo = request.app.state.repo
    storage = request.app.state.storage
    token_hash, session = await require_active_session(request, x_session_token)

    if len(set(payload.file_ids)) != len(payload.file_ids):
        raise HTTPException(status_code=400, detail="동일한 PDF 파일을 중복하여 병합할 수 없습니다.")

    paths = []
    input_bytes = 0
    for fid in payload.file_ids:
        found = await asyncio.to_thread(storage.get_file, token_hash, fid)
        if not found:
            raise HTTPException(status_code=404, detail="병합할 PDF 파일을 찾을 수 없습니다.")
        path, meta = found
        if meta["kind"] != "pdf":
            raise HTTPException(status_code=400, detail="PDF 파일만 병합할 수 있습니다.")
        paths.append(path)
        input_bytes += int(meta["size_bytes"])

    if input_bytes > settings.max_session_bytes:
        raise HTTPException(
            status_code=400,
            detail=f"병합 입력 용량이 세션 제한({settings.max_session_size_mb}MB)을 초과했습니다.",
        )

    started = time.perf_counter()
    try:
        async with request.app.state.heavy_semaphore:
            merged = await asyncio.to_thread(merge_pdfs, paths, settings.max_pdf_pages * 3)
    except FileValidationError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_merge", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_merge", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail="PDF 병합 처리 중 오류가 발생했습니다.") from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    await asyncio.to_thread(repo.record_daily_stat, "pdf_merge", True, input_bytes, len(merged), elapsed_ms)
    await asyncio.to_thread(
        repo.update_session_usage,
        token_hash,
        int(session["file_count"]),
        int(session["total_bytes"]),
        settings.session_ttl_minutes,
    )
    return Response(
        content=merged,
        media_type="application/pdf",
        headers=_download_headers("merged.pdf", input_bytes, len(merged), elapsed_ms),
    )


@router.post("/split")
async def split_session_pdf(
    payload: PdfSplitRequest,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    repo = request.app.state.repo
    storage = request.app.state.storage
    token_hash, session = await require_active_session(request, x_session_token)

    found = await asyncio.to_thread(storage.get_file, token_hash, payload.file_id)
    if not found:
        raise HTTPException(status_code=404, detail="분할할 PDF 파일을 찾을 수 없습니다.")
    path, meta = found
    if meta["kind"] != "pdf":
        raise HTTPException(status_code=400, detail="PDF 파일만 분할할 수 있습니다.")

    input_bytes = int(meta["size_bytes"])
    started = time.perf_counter()
    try:
        async with request.app.state.heavy_semaphore:
            data, media_type, filename = await asyncio.to_thread(
                split_pdf,
                path,
                mode=payload.mode,
                ranges=payload.ranges,
                every_n=payload.every_n,
                max_output_pages=settings.max_pdf_pages,
            )
    except FileValidationError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_split", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_split", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail="PDF 분할 처리 중 오류가 발생했습니다.") from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    await asyncio.to_thread(repo.record_daily_stat, "pdf_split", True, input_bytes, len(data), elapsed_ms)
    await asyncio.to_thread(
        repo.update_session_usage,
        token_hash,
        int(session["file_count"]),
        int(session["total_bytes"]),
        settings.session_ttl_minutes,
    )
    return Response(
        content=data,
        media_type=media_type,
        headers=_download_headers(filename, input_bytes, len(data), elapsed_ms),
    )


@router.get("/{file_id}/previews")
async def preview_session_pdf_pages(
    file_id: str,
    request: Request,
    start: int = Query(default=1, ge=1, le=1000),
    end: int = Query(default=24, ge=1, le=1000),
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    storage = request.app.state.storage
    token_hash, session = await require_active_session(request, x_session_token)

    found = await asyncio.to_thread(storage.get_file, token_hash, file_id)
    if not found:
        raise HTTPException(status_code=404, detail="미리보기할 PDF 파일을 찾을 수 없습니다.")
    path, meta = found
    if meta["kind"] != "pdf":
        raise HTTPException(status_code=400, detail="PDF 파일만 미리보기를 지원합니다.")

    try:
        async with request.app.state.heavy_semaphore:
            payload = await asyncio.to_thread(
                render_pdf_previews,
                path,
                file_id=file_id,
                start_page=start,
                end_page=end,
                max_batch=24,
                timeout_seconds=min(30, settings.gs_timeout_seconds),
            )
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except FileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=400, detail="PDF 미리보기 생성 중 오류가 발생했습니다.") from exc

    await asyncio.to_thread(
        request.app.state.repo.update_session_usage,
        token_hash,
        int(session["file_count"]),
        int(session["total_bytes"]),
        settings.session_ttl_minutes,
    )
    return payload


@router.post("/compress")
async def compress_session_pdf(
    payload: PdfCompressRequest,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    repo = request.app.state.repo
    storage = request.app.state.storage
    token_hash, session = await require_active_session(request, x_session_token)

    found = await asyncio.to_thread(storage.get_file, token_hash, payload.file_id)
    if not found:
        raise HTTPException(status_code=404, detail="압축할 PDF 파일을 찾을 수 없습니다.")
    path, meta = found
    if meta["kind"] != "pdf":
        raise HTTPException(status_code=400, detail="PDF 파일만 압축할 수 있습니다.")

    input_bytes = int(meta["size_bytes"])
    started = time.perf_counter()
    try:
        async with request.app.state.heavy_semaphore:
            data, engine = await asyncio.to_thread(
                compress_pdf,
                path,
                level=payload.level,
                timeout_seconds=settings.gs_timeout_seconds,
            )
    except TimeoutError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_compress", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=504, detail="PDF 압축 제한 시간을 초과했습니다.") from exc
    except FileValidationError as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_compress", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        await asyncio.to_thread(repo.record_daily_stat, "pdf_compress", False, input_bytes, 0, elapsed_ms)
        raise HTTPException(status_code=400, detail="PDF 압축 처리 중 오류가 발생했습니다.") from exc

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    await asyncio.to_thread(repo.record_daily_stat, "pdf_compress", True, input_bytes, len(data), elapsed_ms)
    await asyncio.to_thread(
        repo.update_session_usage,
        token_hash,
        int(session["file_count"]),
        int(session["total_bytes"]),
        settings.session_ttl_minutes,
    )
    return Response(
        content=data,
        media_type="application/pdf",
        headers=_download_headers(
            f"compressed_{payload.level}.pdf",
            input_bytes,
            len(data),
            elapsed_ms,
            extra={"X-Compress-Engine": engine},
        ),
    )
