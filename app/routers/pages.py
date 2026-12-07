from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

BASE_DIR = Path(__file__).resolve().parent.parent.parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

router = APIRouter(tags=["pages"])


@router.get("/", response_class=HTMLResponse)
def index_page(request: Request):
    settings = request.app.state.settings
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "max_file_mb": settings.max_file_size_mb,
            "max_session_mb": settings.max_session_size_mb,
            "max_session_files": settings.max_session_files,
            "max_pdf_pages": settings.max_pdf_pages,
            "ttl_minutes": settings.session_ttl_minutes,
        },
    )
