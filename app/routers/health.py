from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api", tags=["health"])


@router.get("/health")
def health_check(request: Request):
    """내부 엔진/인프라 구성을 노출하지 않고 최소 상태만 반환합니다."""
    db_ok = request.app.state.repo.health_check()
    storage_dir = request.app.state.storage.root_dir
    storage_ok = storage_dir.exists() and storage_dir.is_dir()
    status = "ok" if (db_ok and storage_ok) else "degraded"
    return JSONResponse(status_code=200 if status == "ok" else 503, content={"status": status})
