"""百度千帆「智能识图」：全网反向图搜（官方接口，按次计费）。

POST https://qianfan.baidubce.com/v2/tools/image_general
Authorization: Bearer <QIANFAN_API_KEY>（bce-v3/ALTAK-…）
Body: {"image_b64": "<base64>"}

响应收敛成 websearch 通用的 provider / matches / best_guess_labels 结构。
"""

from __future__ import annotations

import base64
import time
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image

from app import search_settings
from app.config import settings
from app.tools import base

QIANFAN_URL = "https://qianfan.baidubce.com/v2/tools/image_general"


def api_key() -> str:
    return (
        search_settings.key("qianfan_api_key")
        or settings.qianfan_api_key
        or settings.qianfan_secret_key
        or ""
    ).strip()


def _image_bytes(path: str | Path, *, max_side: int = 800, budget: int = 100_000) -> bytes:
    with Image.open(path) as source:
        image = source.convert("RGB")
    if max(image.size) > max_side:
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    payload = b""
    for quality in (85, 75, 65, 55, 45):
        buffer = BytesIO()
        image.save(buffer, format="JPEG", quality=quality)
        payload = buffer.getvalue()
        if len(payload) <= budget:
            break
    return payload


def _classify(url: str) -> str:
    from app.tools.websearch import classify_domain

    return classify_domain(url)


def normalize(payload: dict, latency_s: float = 0.0) -> dict:
    code = str(payload.get("code"))
    if code != "0":
        raise base.ToolUnavailable(
            f"千帆智能识图失败：code={payload.get('code')} msg={payload.get('message')}"
        )
    data = payload.get("data") or {}
    results = (data.get("rag_data") or {}).get("search_results") or []
    matches: list[dict] = []
    seen: set[str] = set()
    same = similar = 0
    for item in results:
        if not isinstance(item, dict):
            continue
        url = str(item.get("fromurl") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        match_type = "full" if str(item.get("item_cate")) == "CATE_SAME" else "similar"
        same += match_type == "full"
        similar += match_type != "full"
        matches.append(
            {
                "url": url,
                "title": str(item.get("title") or "")[:300],
                "match_type": match_type,
                "domain_kind": _classify(url),
                "thumbnail": str(item.get("objurl") or ""),
                "site_name": str(item.get("site_name") or ""),
            }
        )
    context = data.get("query_context") or {}
    words = [
        str(item.get("word") or "")
        for item in context.get("guesswords") or []
        if isinstance(item, dict) and item.get("word")
    ]
    return {
        "provider": "qianfan_image_general",
        "matches": matches,
        "best_guess_labels": words[:5],
        "_meta": {
            "exact_matches": same,
            "visual_matches": similar,
            "latency_s": round(latency_s, 3),
        },
    }


def search(path: str | Path) -> dict:
    key = api_key()
    if not key:
        raise base.ToolUnavailable("未配置千帆 API Key（QIANFAN_API_KEY / QIANFAN_SECRET_KEY）")
    started = time.perf_counter()
    response = httpx.post(
        QIANFAN_URL,
        headers={"Authorization": f"Bearer {key}"},
        json={"image_b64": base64.b64encode(_image_bytes(path)).decode("ascii")},
        timeout=settings.qianfan_timeout,
    )
    if response.status_code >= 400:
        raise base.ToolUnavailable(
            f"千帆智能识图 HTTP {response.status_code}: {response.text[:200]}"
        )
    return normalize(response.json(), time.perf_counter() - started)
