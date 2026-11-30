"""SerpAPI Google Lens 反向图搜：上传本地图 → image_id → 搜索；默认只回放录制样例。

额度保护是这个模块的第一目标：
- ``SERPAPI_CACHE_ONLY=true``（默认）时只读 ``fixtures/cache/serpapi/<sha256>.json``；
  没有录制结果就返回 ``ToolUnavailable``，绝不偷偷消耗额度；
- 录制用 ``scripts/record_serpapi_sample.py --live`` 显式触发，一次录制可无限回放；
- 上传前把图压到 SerpAPI 要求的 ≤500KB、最长边 1024。

返回结构与 ``websearch.normalize_vision_response`` 一致（provider / matches /
best_guess_labels），元素级检索、风险分级和 CSV 不需要区分来源。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image

from app.config import settings
from app.tools import base

logger = logging.getLogger(__name__)

UPLOAD_URL = "https://serpapi.com/image"
SEARCH_URL = "https://serpapi.com/search"
ACCOUNT_URL = "https://serpapi.com/account"
MAX_UPLOAD_BYTES = 500_000
MAX_SIDE = 1024
MIN_SHORT_SIDE = 64
COST_PER_SEARCH_USD = 0.01


def _api_key() -> str:
    key = (settings.serpapi_api_key or "").strip()
    if not key:
        raise base.ToolUnavailable("未配置 SERPAPI_API_KEY")
    return key


def prepare_upload(path: str | Path) -> bytes:
    """RGBA 铺白底、短边不足放大、限制 1024 长边，压成 ≤500KB 的 JPEG。"""
    with Image.open(path) as source:
        image = source.convert("RGBA")
    background = Image.new("RGB", image.size, (255, 255, 255))
    background.paste(image, mask=image.getchannel("A"))
    width, height = background.size
    if min(width, height) < MIN_SHORT_SIDE:
        factor = max(2, math.ceil(MIN_SHORT_SIDE / max(1, min(width, height))))
        background = background.resize(
            (width * factor, height * factor), Image.Resampling.LANCZOS
        )
    longest = max(background.size)
    if longest > MAX_SIDE:
        scale = MAX_SIDE / longest
        background = background.resize(
            (max(1, int(background.width * scale)), max(1, int(background.height * scale))),
            Image.Resampling.LANCZOS,
        )
    for quality in (85, 78, 70, 62, 55, 48):
        buffer = BytesIO()
        background.save(buffer, format="JPEG", quality=quality, optimize=True)
        if len(buffer.getvalue()) <= MAX_UPLOAD_BYTES:
            return buffer.getvalue()
    # 极端纹理图：继续缩小直到满足 500KB，保证上传不会被服务端拒绝
    while max(background.size) > 128:
        background = background.resize(
            (max(1, int(background.width * 0.8)), max(1, int(background.height * 0.8))),
            Image.Resampling.LANCZOS,
        )
        buffer = BytesIO()
        background.save(buffer, format="JPEG", quality=70, optimize=True)
        if len(buffer.getvalue()) <= MAX_UPLOAD_BYTES:
            return buffer.getvalue()
    return buffer.getvalue()


def normalize_response(payload: dict) -> dict:
    """把 Google Lens 响应收敛成 websearch 的统一结构。

    exact_matches → full；visual_matches / products → similar（弱命中，避免把
    “看起来像”误判成 P0/P1）。字段优先取 link（来源页），其次 image/thumbnail。
    """
    from app.tools.websearch import classify_domain

    matches: list[dict] = []
    seen: set[str] = set()

    def add(item: dict, match_type: str) -> None:
        if not isinstance(item, dict):
            return
        url = str(item.get("link") or item.get("url") or "").strip()
        if not url or url in seen:
            return
        seen.add(url)
        title = item.get("title") or item.get("source") or ""
        matches.append(
            {
                "url": url,
                "title": str(title)[:300],
                "match_type": match_type,
                "domain_kind": classify_domain(url),
                "thumbnail": item.get("thumbnail") or item.get("image") or "",
                "source": item.get("source") or "",
            }
        )

    for item in payload.get("exact_matches") or []:
        add(item, "full")
    for item in payload.get("visual_matches") or []:
        add(item, "similar")
    for item in payload.get("products") or []:
        add(item, "similar")

    labels: list[str] = []
    for item in payload.get("knowledge_graph") or []:
        if isinstance(item, dict) and item.get("title"):
            labels.append(str(item["title"]))
    for item in payload.get("text_results") or []:
        if isinstance(item, dict) and item.get("text"):
            labels.append(str(item["text"]))
            break
    return {
        "provider": "serpapi_google_lens",
        "matches": matches,
        "best_guess_labels": labels[:5],
    }


def upload_image(data: bytes) -> str:
    key = _api_key()
    response = httpx.post(
        UPLOAD_URL,
        data={"api_key": key},
        files={"image": ("query.jpg", data, "image/jpeg")},
        timeout=settings.timeout_image_search,
    )
    response.raise_for_status()
    payload = response.json()
    image_id = str(payload.get("image_id") or "").strip()
    if not image_id:
        raise base.ToolError(f"SerpAPI 上传未返回 image_id: {payload}")
    return image_id


def search_image_id(image_id: str) -> dict:
    key = _api_key()
    response = httpx.get(
        SEARCH_URL,
        params={
            "engine": "google_lens",
            "image_id": image_id,
            "type": "all",
            "hl": settings.serpapi_hl or "zh-cn",
            "api_key": key,
        },
        timeout=settings.timeout_image_search,
    )
    response.raise_for_status()
    return response.json()


def account() -> dict:
    """查询剩余额度；不消耗搜索次数，用于录制前确认 key 有效。"""
    response = httpx.get(
        ACCOUNT_URL,
        params={"api_key": _api_key()},
        timeout=settings.timeout_image_search,
    )
    response.raise_for_status()
    return response.json()


def cache_dir() -> Path:
    return Path(settings.serpapi_cache_dir)


def cache_path(image_path: str | Path) -> Path:
    digest = hashlib.sha256(Path(image_path).read_bytes()).hexdigest()
    return cache_dir() / f"{digest}.json"


def load_cached(image_path: str | Path) -> dict | None:
    path = cache_path(image_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("SerpAPI 样例缓存读取失败 %s: %s", path, exc)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("matches"), list):
        return None
    return payload


def save_cached(image_path: str | Path, data: dict) -> Path:
    path = cache_path(image_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".{int(time.time())}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def search_cached(image_path: str | Path, *, allow_live: bool) -> dict:
    """先读样例缓存；允许 live 时才上传并搜索，结果写回缓存。"""
    path = Path(image_path)
    cached = load_cached(path)
    if cached is not None:
        return cached
    if not allow_live:
        raise base.ToolUnavailable(
            "SerpAPI 处于样例回放模式：该图片还没有录制结果；"
            "如需真实搜索，用 scripts/record_serpapi_sample.py --live 录制一次"
        )
    started = time.perf_counter()
    image_id = upload_image(prepare_upload(path))
    payload = search_image_id(image_id)
    data = normalize_response(payload)
    data["_meta"] = {
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "query_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "source_path": path.as_posix(),
        "exact_matches": len(payload.get("exact_matches") or []),
        "visual_matches": len(payload.get("visual_matches") or []),
        "latency_s": round(time.perf_counter() - started, 3),
    }
    save_cached(path, data)
    logger.info(
        "SerpAPI 录制完成：%s，命中 %d 条（%.2fs）",
        path,
        len(data["matches"]),
        data["_meta"]["latency_s"],
    )
    return data
