from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, load_settings
from app.db import DatabaseRepository
from app.routers import health, images, pages, pdfs, presets, sessions
from app.security import SlidingWindowRateLimiter, extract_client_ip
from app.services.storage import WorkspaceStorage

BASE_DIR = Path(__file__).resolve().parent.parent


class _PayloadTooLargeError(Exception):
    pass


class _BodySizeLimitMiddleware:
    """multipart/JSON 파싱 전에 Content-Length 및 실제 스트리밍 바이트 상한을 강제합니다."""

    def __init__(self, app: Any, max_upload_bytes: int) -> None:
        self.app = app
        self.max_upload_bytes = max_upload_bytes

    def _limit_for_path(self, path: str) -> int:
        if path == "/api/sessions/upload":
            return self.max_upload_bytes
        if path == "/api/sessions/cleanup":
            return 4 * 1024
        return 64 * 1024

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._limit_for_path(scope.get("path", ""))
        seen_cl: int | None = None
        for header_name, header_val in scope.get("headers", ()):
            if header_name == b"content-length":
                try:
                    declared = int(header_val.decode("ascii").strip())
                except (UnicodeDecodeError, ValueError):
                    res = JSONResponse(status_code=400, content={"detail": "잘못된 Content-Length 헤더입니다."})
                    await res(scope, receive, send)
                    return
                if declared < 0 or (seen_cl is not None and seen_cl != declared):
                    res = JSONResponse(status_code=400, content={"detail": "잘못된 Content-Length 헤더입니다."})
                    await res(scope, receive, send)
                    return
                seen_cl = declared
                if declared > limit:
                    res = JSONResponse(status_code=413, content={"detail": "요청 본문이 허용 크기를 초과했습니다."})
                    await res(scope, receive, send)
                    return

        received = 0
        exceeded = False
        response_started = False

        async def guarded_receive() -> dict[str, Any]:
            nonlocal received, exceeded
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    exceeded = True
                    raise _PayloadTooLargeError
            return message

        async def guarded_send(message: dict[str, Any]) -> None:
            nonlocal response_started
            if exceeded:
                return
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _PayloadTooLargeError:
            pass

        if exceeded and not response_started:
            res = JSONResponse(status_code=413, content={"detail": "요청 본문이 허용 크기를 초과했습니다."})
            await res(scope, receive, send)


async def _cleanup_loop(app: FastAPI, interval_seconds: int = 60) -> None:
    """만료된 DB 세션 HARD DELETE + tmpfs 폴더 및 고아 디렉토리 주기 정리."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            expired_hashes = await asyncio.to_thread(app.state.repo.delete_expired_sessions)
            for token_hash in expired_hashes:
                lock = app.state.session_locks.get(token_hash)
                if lock is not None:
                    async with lock:
                        await asyncio.to_thread(app.state.storage.delete_session_dir, token_hash)
                        app.state.session_locks.pop(token_hash, None)
                else:
                    await asyncio.to_thread(app.state.storage.delete_session_dir, token_hash)

            active_hashes = await asyncio.to_thread(app.state.repo.list_active_session_hashes)
            await asyncio.to_thread(app.state.storage.sweep_orphan_dirs, active_hashes, 30)
        except Exception:
            # 일시적 DB 순단 시 백그라운드 루프가 죽지 않도록 유지
            continue


def create_app(
    settings: Settings | None = None,
    repo: Any | None = None,
    enable_cleanup_loop: bool = True,
) -> FastAPI:
    cfg = settings or load_settings()
    repository = repo or DatabaseRepository(cfg)
    storage = WorkspaceStorage(cfg.workspace_dir)
    limiter = SlidingWindowRateLimiter(max_requests=cfg.rate_limit_per_minute, window_seconds=60)
    cleanup_limiter = SlidingWindowRateLimiter(
        max_requests=max(60, cfg.rate_limit_per_minute * 2), window_seconds=60
    )
    health_limiter = SlidingWindowRateLimiter(
        max_requests=max(60, cfg.rate_limit_per_minute * 2), window_seconds=60
    )
    session_create_limiter = SlidingWindowRateLimiter(
        max_requests=cfg.max_new_sessions_per_minute, window_seconds=60
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        if hasattr(repository, "open"):
            repository.open()
        cleanup_task: asyncio.Task[None] | None = None
        if enable_cleanup_loop:
            cleanup_task = asyncio.create_task(_cleanup_loop(app, interval_seconds=60))
        try:
            yield
        finally:
            if cleanup_task is not None:
                cleanup_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await cleanup_task
            if hasattr(repository, "close"):
                repository.close()

    app = FastAPI(
        title="Zero-Log Photo & PDF Toolkit",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.repo = repository
    app.state.storage = storage
    app.state.rate_limiter = limiter
    app.state.cleanup_rate_limiter = cleanup_limiter
    app.state.health_rate_limiter = health_limiter
    app.state.session_create_limiter = session_create_limiter
    app.state.heavy_semaphore = asyncio.Semaphore(cfg.heavy_job_concurrency)
    app.state.session_locks = {}

    app.add_middleware(
        _BodySizeLimitMiddleware,
        max_upload_bytes=cfg.max_session_bytes + 2 * 1024 * 1024,
    )

    @app.middleware("http")
    async def security_and_rate_limit_middleware(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api/"):
            client_ip = extract_client_ip(request, trust_proxy=cfg.trust_proxy_headers)
            if path == "/api/sessions/cleanup":
                active_limiter = cleanup_limiter
            elif path == "/api/health":
                active_limiter = health_limiter
            else:
                active_limiter = limiter
            allowed, retry_after = active_limiter.check(client_ip)
            if not allowed:
                return JSONResponse(
                    status_code=429,
                    content={"detail": "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요."},
                    headers={"Retry-After": str(retry_after)},
                )

        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")

        if path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        else:
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
            )
        return response

    static_dir = BASE_DIR / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    app.include_router(pages.router)
    app.include_router(health.router)
    app.include_router(presets.router)
    app.include_router(sessions.router)
    app.include_router(images.router)
    app.include_router(pdfs.router)

    return app


app = create_app()
