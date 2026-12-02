"""网页端图搜设置：provider 切换与 key 记忆（GET 只回掩码）。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app import search_settings
from app.config import settings
from app.tools import base

router = APIRouter()


def _payload() -> dict:
    current = search_settings.provider()
    env_configured = {
        "serpapi_api_key": bool((settings.serpapi_api_key or "").strip()),
        "google_vision_api_key": bool(
            (settings.google_vision_api_key or "").strip()
            or (settings.google_application_credentials or "").strip()
        ),
        "qianfan_api_key": bool(
            (settings.qianfan_api_key or "").strip()
            or (settings.qianfan_secret_key or "").strip()
        ),
        "baidu_ak": bool((settings.baidu_image_search_ak or "").strip()),
        "baidu_sk": bool((settings.baidu_image_search_sk or "").strip()),
    }
    return {
        "provider": current,
        "label": search_settings.selected_label(),
        "effective_provider": base.image_search_provider(),
        "options": search_settings.options(),
        "configured": {
            name: search_settings.configured(name)
            for name in search_settings.ALLOWED_FIELDS
        },
        "masks": search_settings.masked(),
        "env_configured": env_configured,
    }


class ImageSearchSettingsIn(BaseModel):
    provider: str = "auto"
    keys: dict[str, str] = {}
    clear: list[str] = []


@router.get("/api/settings/image-search")
def get_image_search_settings() -> dict:
    return _payload()


@router.put("/api/settings/image-search")
def put_image_search_settings(payload: ImageSearchSettingsIn) -> dict:
    try:
        search_settings.update(payload.provider, payload.keys, payload.clear)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _payload()
