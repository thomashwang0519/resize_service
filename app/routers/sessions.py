from __future__ import annotations

import asyncio
import json
from typing import Any

from fastapi import APIRouter, File, Header, HTTPException, Request, Response, UploadFile

from app.security import (
    FileValidationError,
    extract_and_validate_extension,
    extract_client_ip,
    generate_session_token,
    hash_session_token,
    is_valid_token_format,
    validate_magic_bytes,
)
from app.services.image_service import HEIF_ENABLED, inspect_image
from app.services.pdf_service import inspect_pdf

router = APIRouter(prefix="/api/sessions", tags=["sessions"])

CHUNK_SIZE = 64 * 1024


def _get_session_lock(request: Request, token_hash: str) -> asyncio.Lock:
    locks: dict[str, asyncio.Lock] = request.app.state.session_locks
    lock = locks.get(token_hash)
    if lock is None:
        lock = asyncio.Lock()
        locks[token_hash] = lock
    return lock


async def require_active_session(request: Request, token: str | None) -> tuple[str, dict[str, Any]]:
    """헤더 세션 토큰 검증 및 활성 세션 조회."""
    if not is_valid_token_format(token):
        raise HTTPException(status_code=401, detail="유효한 세션 토큰이 필요합니다.")
    assert token is not None
    token_hash = hash_session_token(token)
    session = await asyncio.to_thread(request.app.state.repo.get_active_session, token_hash)
    if not session:
        lock = request.app.state.session_locks.get(token_hash)
        if lock is not None:
            async with lock:
                await asyncio.to_thread(request.app.state.storage.delete_session_dir, token_hash)
                request.app.state.session_locks.pop(token_hash, None)
        else:
            await asyncio.to_thread(request.app.state.storage.delete_session_dir, token_hash)
        raise HTTPException(status_code=404, detail="세션이 만료되었거나 이미 삭제되었습니다.")
    return token_hash, session


async def _read_bounded(upload: UploadFile, max_bytes: int) -> bytes:
    """Content-Length 위조에 대비해 스트리밍으로 실제 바이트 수를 검사합니다."""
    buf = bytearray()
    while True:
        chunk = await upload.read(CHUNK_SIZE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise FileValidationError(
                f"파일 크기가 최대 허용 용량({max_bytes // (1024 * 1024)}MB)을 초과했습니다."
            )
    if not buf:
        raise FileValidationError("빈 파일은 업로드할 수 없습니다.")
    return bytes(buf)


@router.post("/upload")
async def upload_files(
    request: Request,
    files: list[UploadFile] = File(...),
    x_session_token: str | None = Header(default=None),
):
    settings = request.app.state.settings
    repo = request.app.state.repo
    storage = request.app.state.storage

    if not files:
        raise HTTPException(status_code=400, detail="업로드할 파일을 선택해 주세요.")
    if len(files) > settings.max_session_files:
        raise HTTPException(
            status_code=400,
            detail=f"세션당 최대 {settings.max_session_files}개 파일까지 업로드할 수 있습니다.",
        )

    # DB 세션 생성 및 바이트 읽기 전에 파일 확장자/디코더 지원 여부를 먼저 차단
    exts: list[str] = []
    try:
        for upload in files:
            ext = extract_and_validate_extension(upload.filename)
            if ext == "heic" and not HEIF_ENABLED:
                raise FileValidationError("현재 서버 환경에 HEIC 디코더(pillow-heif)가 설치되어 있지 않습니다.")
            exts.append(ext)
    except FileValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    used_workspace_bytes = await asyncio.to_thread(storage.total_workspace_bytes)
    if used_workspace_bytes >= settings.max_workspace_bytes:
        expired = await asyncio.to_thread(repo.delete_expired_sessions)
        for exp_hash in expired:
            await asyncio.to_thread(storage.delete_session_dir, exp_hash)
            request.app.state.session_locks.pop(exp_hash, None)
        used_workspace_bytes = await asyncio.to_thread(storage.total_workspace_bytes)
        if used_workspace_bytes >= settings.max_workspace_bytes:
            raise HTTPException(
                status_code=503,
                detail="서버 임시 작업 공간이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
            )

    created_new = False
    need_new_session = True
    token = ""
    token_hash = ""

    if x_session_token:
        if not is_valid_token_format(x_session_token):
            raise HTTPException(status_code=401, detail="유효하지 않은 세션 토큰 형식입니다.")
        token = x_session_token
        token_hash = hash_session_token(token)
        session = await asyncio.to_thread(repo.get_active_session, token_hash)
        if session:
            need_new_session = False
        else:
            await asyncio.to_thread(storage.delete_session_dir, token_hash)
            request.app.state.session_locks.pop(token_hash, None)

    if need_new_session:
        client_ip = extract_client_ip(request, trust_proxy=settings.trust_proxy_headers)
        allowed, retry_after = request.app.state.session_create_limiter.check(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="단시간에 너무 많은 세션을 생성했습니다. 잠시 후 다시 시도해 주세요.",
                headers={"Retry-After": str(retry_after)},
            )
        token = generate_session_token()
        token_hash = hash_session_token(token)
        await asyncio.to_thread(repo.create_session, token_hash, settings.session_ttl_minutes)
        created_new = True

    async def _rollback_new_session() -> None:
        if created_new:
            await asyncio.to_thread(storage.delete_session_dir, token_hash)
            await asyncio.to_thread(repo.delete_session, token_hash)
            request.app.state.session_locks.pop(token_hash, None)

    # 동일 세션의 동시 업로드 요청으로 인한 쿼터 초과를 방지하기 위해 세션별 락 적용
    async with _get_session_lock(request, token_hash):
        active = await asyncio.to_thread(repo.get_active_session, token_hash)
        if not active:
            raise HTTPException(status_code=404, detail="세션이 만료되었거나 이미 삭제되었습니다.")

        current_count = int(active["file_count"])
        current_bytes = int(active["total_bytes"])
        if current_count + len(files) > settings.max_session_files:
            await _rollback_new_session()
            raise HTTPException(
                status_code=400,
                detail=f"세션당 최대 {settings.max_session_files}개 파일까지 업로드할 수 있습니다.",
            )

        # 1단계: 모든 파일을 먼저 검증한 뒤(원자성 보장) 저장
        validated: list[dict[str, Any]] = []
        pending_bytes = current_bytes
        added_bytes = 0
        try:
            for upload, ext in zip(files, exts):
                data = await _read_bounded(upload, settings.max_file_bytes)
                if pending_bytes + len(data) > settings.max_session_bytes:
                    raise FileValidationError(
                        f"세션 누적 용량 제한({settings.max_session_size_mb}MB)을 초과했습니다."
                    )
                if used_workspace_bytes + added_bytes + len(data) > settings.max_workspace_bytes:
                    await _rollback_new_session()
                    raise HTTPException(
                        status_code=503,
                        detail="서버 임시 작업 공간이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
                    )

                kind = validate_magic_bytes(data[:16], ext)

                width = height = page_count = None
                async with request.app.state.heavy_semaphore:
                    if kind == "image":
                        width, height = await asyncio.to_thread(
                            inspect_image, data, settings.max_image_pixels
                        )
                    else:
                        page_count = await asyncio.to_thread(
                            inspect_pdf, data, settings.max_pdf_pages
                        )

                pending_bytes += len(data)
                added_bytes += len(data)
                validated.append(
                    {
                        "ext": ext,
                        "kind": kind,
                        "data": data,
                        "width": width,
                        "height": height,
                        "page_count": page_count,
                    }
                )
        except FileValidationError as exc:
            await _rollback_new_session()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # 2단계: 전역 워크스페이스 용량을 원자적으로 예약한 뒤 저장하고 실패 시 롤백
        reserved = await asyncio.to_thread(
            storage.try_reserve_bytes, added_bytes, settings.max_workspace_bytes
        )
        if not reserved:
            await _rollback_new_session()
            raise HTTPException(
                status_code=503,
                detail="서버 임시 작업 공간이 가득 찼습니다. 잠시 후 다시 시도해 주세요.",
            )

        uploaded_items: list[dict[str, Any]] = []
        try:
            for entry in validated:
                item = await asyncio.to_thread(
                    storage.save_file,
                    token_hash,
                    ext=entry["ext"],
                    kind=entry["kind"],
                    data=entry["data"],
                    width=entry["width"],
                    height=entry["height"],
                    page_count=entry["page_count"],
                )
                uploaded_items.append(item)
                current_count += 1
                current_bytes += len(entry["data"])
        except Exception as exc:
            for item in uploaded_items:
                await asyncio.to_thread(storage.delete_file, token_hash, item["file_id"])
            await _rollback_new_session()
            raise HTTPException(status_code=500, detail="파일 임시 저장 중 오류가 발생했습니다.") from exc
        finally:
            await asyncio.to_thread(storage.release_reserved_bytes, added_bytes)

        updated = await asyncio.to_thread(
            repo.update_session_usage,
            token_hash,
            current_count,
            current_bytes,
            settings.session_ttl_minutes,
        )
        if not updated:
            await asyncio.to_thread(storage.delete_session_dir, token_hash)
            request.app.state.session_locks.pop(token_hash, None)
            raise HTTPException(status_code=404, detail="세션이 만료되었거나 이미 삭제되었습니다.")

    return {
        "session_token": token,
        "expires_at": updated["expires_at"].isoformat(),
        "file_count": current_count,
        "total_bytes": current_bytes,
        "files": uploaded_items,
    }


@router.get("/files")
async def list_session_files(
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    token_hash, session = await require_active_session(request, x_session_token)
    files = await asyncio.to_thread(request.app.state.storage.list_files, token_hash)
    return {
        "file_count": int(session["file_count"]),
        "total_bytes": int(session["total_bytes"]),
        "expires_at": session["expires_at"].isoformat(),
        "files": files,
    }


@router.delete("/files/{file_id}")
async def delete_session_file(
    file_id: str,
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    token_hash, _ = await require_active_session(request, x_session_token)
    async with _get_session_lock(request, token_hash):
        result = await asyncio.to_thread(request.app.state.storage.delete_file, token_hash, file_id)
        if result is None:
            raise HTTPException(status_code=404, detail="파일을 찾을 수 없습니다.")
        remaining_count, remaining_bytes = result
        await asyncio.to_thread(
            request.app.state.repo.update_session_usage,
            token_hash,
            remaining_count,
            remaining_bytes,
            request.app.state.settings.session_ttl_minutes,
        )
    return {"file_count": remaining_count, "total_bytes": remaining_bytes}


@router.post("/cleanup", status_code=204)
async def cleanup_session(
    request: Request,
    x_session_token: str | None = Header(default=None),
):
    """페이지 이탈(sendBeacon) 또는 명시적 종료 시 임시 파일과 DB 세션 행을 즉시 완전 삭제합니다."""
    token = x_session_token
    if not token:
        raw_body = await request.body()
        if len(raw_body) > 4096:
            return Response(status_code=413)
        if raw_body:
            text = raw_body.decode("utf-8", errors="ignore").strip()
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    token = parsed.get("token")
            except json.JSONDecodeError:
                token = text

    if is_valid_token_format(token):
        assert token is not None
        token_hash = hash_session_token(token)
        lock = _get_session_lock(request, token_hash)
        async with lock:
            try:
                await asyncio.to_thread(request.app.state.storage.delete_session_dir, token_hash)
                await asyncio.to_thread(request.app.state.repo.delete_session, token_hash)
            finally:
                request.app.state.session_locks.pop(token_hash, None)

    return Response(status_code=204)
