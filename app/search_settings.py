"""网页端可切换的图搜 provider 与 key（不入库、不下发原文）。

设置写在本机 ``data/image_search_settings.json``，三个验证服务共享同一份：
- provider: auto / serpapi / google / baidu_qianfan / baidu_image_search / local_library
- keys: 按字段名保存，GET 接口只返回是否配置与末四位。

Yandex 官方 Cloud Search API 目前只有文本搜索，未提供以图搜图端点，故不开放。
"""

from __future__ import annotations

import json
import threading
from pathlib import Path

from app.config import settings

_LOCK = threading.Lock()

PROVIDERS = {
    "auto": "自动（按 .env）",
    "local_library": "本地图库（免费）",
    "serpapi": "SerpAPI Google Lens",
    "google": "Google Vision",
    "baidu_qianfan": "百度千帆智能识图（全网）",
    "baidu_image_search": "百度图像搜索（自建图库）",
    "yandex": "Yandex（暂未接入）",
}

PROVIDER_FIELDS = {
    "serpapi": ("serpapi_api_key",),
    "google": ("google_vision_api_key",),
    "baidu_qianfan": ("qianfan_api_key",),
    "baidu_image_search": ("baidu_ak", "baidu_sk"),
}

FIELD_LABELS = {
    "serpapi_api_key": "SerpAPI Key",
    "google_vision_api_key": "Google Vision API Key",
    "qianfan_api_key": "千帆 API Key（bce-v3/…）",
    "baidu_ak": "百度 AK",
    "baidu_sk": "百度 SK",
}

FIELD_PLACEHOLDERS = {
    "serpapi_api_key": "粘贴 SerpAPI key",
    "google_vision_api_key": "粘贴 Google Cloud API key",
    "qianfan_api_key": "bce-v3/ALTAK-…",
    "baidu_ak": "百度智能云 Access Key",
    "baidu_sk": "百度智能云 Secret Key",
}

ALLOWED_FIELDS = set(FIELD_LABELS)


def _path() -> Path:
    return Path(settings.image_search_settings_file)


def _defaults() -> dict:
    return {"provider": "auto", "keys": {}}


def _read() -> dict:
    path = _path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _defaults()
    if not isinstance(data, dict):
        return _defaults()
    keys = data.get("keys")
    return {
        "provider": str(data.get("provider") or "auto").lower(),
        "keys": {
            str(name): str(value)
            for name, value in (keys.items() if isinstance(keys, dict) else [])
            if name in ALLOWED_FIELDS and str(value).strip()
        },
    }


def _write(data: dict) -> None:
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def load() -> dict:
    with _LOCK:
        return _read()


def provider() -> str:
    return load()["provider"]


def key(name: str) -> str:
    return load()["keys"].get(name, "")


def selected_label() -> str:
    return PROVIDERS.get(provider(), provider())


def update(
    provider_name: str,
    keys: dict[str, str] | None = None,
    clear: list[str] | None = None,
) -> dict:
    provider_name = (provider_name or "auto").strip().lower()
    if provider_name not in PROVIDERS:
        raise ValueError(f"未知图搜 provider：{provider_name}")
    if provider_name == "yandex":
        raise ValueError("Yandex 暂未接入：官方 Cloud Search API 没有以图搜图端点")
    with _LOCK:
        data = _read()
        data["provider"] = provider_name
        stored = data["keys"]
        for name in clear or []:
            if name in ALLOWED_FIELDS:
                stored.pop(name, None)
        for name, value in (keys or {}).items():
            if name not in ALLOWED_FIELDS:
                continue
            value = str(value or "").strip()
            if value:
                stored[name] = value
        _write(data)
        return data


def masked() -> dict:
    data = load()
    result = {}
    for name, value in data["keys"].items():
        if value:
            tail = value[-4:] if len(value) >= 4 else "****"
            result[name] = f"已保存 ****{tail}"
    return result


def configured(name: str) -> bool:
    return bool(key(name))


def options() -> list[dict]:
    return [
        {
            "id": name,
            "label": label,
            "disabled": name == "yandex",
            "fields": [
                {
                    "name": field,
                    "label": FIELD_LABELS[field],
                    "placeholder": FIELD_PLACEHOLDERS[field],
                }
                for field in PROVIDER_FIELDS.get(name, ())
            ],
        }
        for name, label in PROVIDERS.items()
    ]
