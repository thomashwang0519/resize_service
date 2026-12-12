from __future__ import annotations

import hashlib
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent.parent.parent
STATIC_DIR = BASE_DIR / "static"
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(tags=["pages"])


def _compute_asset_version() -> str:
    """정적 파일(CSS/JS/SVG) 내용 해시 기반 캐시 버스팅 토큰을 생성합니다."""
    digest = hashlib.sha256()
    for name in ("styles.css", "app.js", "favicon.svg"):
        target = STATIC_DIR / name
        if target.exists():
            digest.update(target.read_bytes())
    return digest.hexdigest()[:10]


ASSET_VERSION = _compute_asset_version()


@router.api_route("/favicon.ico", methods=["GET", "HEAD"], include_in_schema=False)
def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


@router.get("/", response_class=HTMLResponse)
def index_page(request: Request):
    settings = request.app.state.settings
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "asset_version": ASSET_VERSION,
            "max_file_mb": settings.max_file_size_mb,
            "max_session_mb": settings.max_session_size_mb,
            "max_session_files": settings.max_session_files,
            "max_pdf_pages": settings.max_pdf_pages,
            "ttl_minutes": settings.session_ttl_minutes,
        },
    )
