from __future__ import annotations

import re
from typing import Literal

from fastapi import APIRouter, Header, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app.security import verify_admin_token

router = APIRouter(prefix="/api", tags=["presets"])

_CODE_RE = re.compile(r"^[a-z0-9_]{2,50}$")


class PresetPayload(BaseModel):
    code: str | None = Field(default=None, min_length=2, max_length=50)
    name: str = Field(..., min_length=1, max_length=100)
    category: Literal["id_photo", "government", "sns", "custom"] = "custom"
    width: int = Field(..., ge=16, le=10000)
    height: int = Field(..., ge=16, le=10000)
    max_size_kb: int | None = Field(default=None, ge=10, le=20480)
    fit_mode: Literal["contain", "cover", "exact"] = "cover"
    output_format: Literal["jpeg", "png"] = "jpeg"
    description: str = Field(default="", max_length=255)
    sort_order: int = Field(default=100, ge=0, le=9999)
    is_active: bool = True


@router.get("/presets")
def get_presets(request: Request):
    presets = request.app.state.repo.list_presets(active_only=True)
    return {"presets": presets}


@router.post("/admin/presets", status_code=201)
def create_preset(
    payload: PresetPayload,
    request: Request,
    authorization: str | None = Header(default=None),
):
    settings = request.app.state.settings
    verify_admin_token(authorization, settings.admin_api_token)
    if not payload.code or not _CODE_RE.match(payload.code):
        raise HTTPException(status_code=400, detail="code는 소문자·숫자·밑줄 2~50자여야 합니다.")
    if payload.width * payload.height > settings.max_image_pixels:
        raise HTTPException(status_code=400, detail="프리셋 해상도가 허용 최대 픽셀 수를 초과했습니다.")
    try:
        created = request.app.state.repo.create_preset(payload.model_dump())
    except Exception as exc:
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(status_code=409, detail="이미 존재하는 프리셋 코드입니다.") from exc
        raise HTTPException(status_code=500, detail="프리셋 생성에 실패했습니다.") from exc
    return {"preset": created}


@router.put("/admin/presets/{preset_id}")
def update_preset(
    payload: PresetPayload,
    request: Request,
    preset_id: int = Path(..., ge=1, le=2_147_483_647),
    authorization: str | None = Header(default=None),
):
    settings = request.app.state.settings
    verify_admin_token(authorization, settings.admin_api_token)
    if payload.width * payload.height > settings.max_image_pixels:
        raise HTTPException(status_code=400, detail="프리셋 해상도가 허용 최대 픽셀 수를 초과했습니다.")
    updated = request.app.state.repo.update_preset(preset_id, payload.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="프리셋을 찾을 수 없습니다.")
    return {"preset": updated}


@router.delete("/admin/presets/{preset_id}", status_code=204)
def delete_preset(
    request: Request,
    preset_id: int = Path(..., ge=1, le=2_147_483_647),
    authorization: str | None = Header(default=None),
):
    verify_admin_token(authorization, request.app.state.settings.admin_api_token)
    if not request.app.state.repo.delete_preset(preset_id):
        raise HTTPException(status_code=404, detail="프리셋을 찾을 수 없습니다.")
    return None
