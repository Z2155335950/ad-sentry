"""百度智能云「图像搜索」AK/SK：检索自建图库（不是全网反查）。

- OAuth: POST https://aip.baidubce.com/oauth/2.0/token
- 检索: POST https://aip.baidubce.com/rest/2.0/image-search/v1/search
  form: access_token / image(base64) / rn

结果里的 ``brief`` 是入库时写入的自定义串（通常是 JSON，含来源 URL）。
没有入库过图片时结果为空；没有 URL 的条目无法作为证据，会被跳过。
"""

from __future__ import annotations

import base64
import json
import threading
import time
from pathlib import Path

import httpx

from app import search_settings
from app.config import settings
from app.tools import base

TOKEN_URL = "https://aip.baidubce.com/oauth/2.0/token"
SEARCH_URL = "https://aip.baidubce.com/rest/2.0/image-search/v1/search"

_token_lock = threading.Lock()
_token_cache: dict[str, float | str] = {"token": "", "expires_at": 0.0}


def credentials() -> tuple[str, str]:
    ak = (search_settings.key("baidu_ak") or settings.baidu_image_search_ak or "").strip()
    sk = (search_settings.key("baidu_sk") or settings.baidu_image_search_sk or "").strip()
    return ak, sk


def _access_token(ak: str, sk: str) -> str:
    now = time.time()
    with _token_lock:
        token = str(_token_cache.get("token") or "")
        if token and float(_token_cache.get("expires_at") or 0) > now + 60:
            return token
        response = httpx.post(
            TOKEN_URL,
            params={
                "grant_type": "client_credentials",
                "client_id": ak,
                "client_secret": sk,
            },
            timeout=settings.baidu_image_search_timeout,
        )
        if response.status_code >= 400:
            raise base.ToolUnavailable(
                f"百度图像搜索取 token 失败：HTTP {response.status_code} {response.text[:200]}"
            )
        payload = response.json()
        token = str(payload.get("access_token") or "")
        if not token:
            raise base.ToolUnavailable(
                f"百度图像搜索取 token 失败：{payload.get('error_description') or payload}"
            )
        _token_cache["token"] = token
        _token_cache["expires_at"] = now + float(payload.get("expires_in") or 2_592_000)
        return token


def _brief_fields(brief: str) -> dict:
    text = (brief or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        return data
    if text.startswith(("http://", "https://")):
        return {"url": text}
    return {"title": text}


def _classify(url: str) -> str:
    from app.tools.websearch import classify_domain

    return classify_domain(url)


def normalize(payload: dict, latency_s: float = 0.0) -> dict:
    if payload.get("error_code"):
        raise base.ToolUnavailable(
            f"百度图像搜索失败：{payload.get('error_code')} {payload.get('error_msg')}"
        )
    items = payload.get("result") or payload.get("result_list") or []
    matches: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        brief = _brief_fields(str(item.get("brief") or ""))
        url = str(
            item.get("url")
            or item.get("link")
            or brief.get("url")
            or brief.get("link")
            or brief.get("source_url")
            or ""
        ).strip()
        if not url or url in seen:
            continue
        seen.add(url)
        try:
            score = float(item.get("score") or 0.0)
        except (TypeError, ValueError):
            score = 0.0
        match_type = "full" if score >= 0.9 else ("partial" if score >= 0.6 else "similar")
        matches.append(
            {
                "url": url,
                "title": str(
                    item.get("title")
                    or brief.get("title")
                    or brief.get("name")
                    or ""
                )[:300],
                "match_type": match_type,
                "domain_kind": _classify(url),
                "thumbnail": str(item.get("thumbnail") or brief.get("thumbnail") or ""),
            }
        )
    return {
        "provider": "baidu_image_search",
        "matches": matches,
        "_meta": {
            "visual_matches": len(matches),
            "latency_s": round(latency_s, 3),
        },
    }


def search(path: str | Path) -> dict:
    ak, sk = credentials()
    if not (ak and sk):
        raise base.ToolUnavailable("未配置百度图像搜索 AK/SK")
    token = _access_token(ak, sk)
    started = time.perf_counter()
    response = httpx.post(
        SEARCH_URL,
        params={"access_token": token},
        data={
            "image": base64.b64encode(Path(path).read_bytes()).decode("ascii"),
            "rn": 10,
        },
        timeout=settings.baidu_image_search_timeout,
    )
    if response.status_code >= 400:
        raise base.ToolUnavailable(
            f"百度图像搜索 HTTP {response.status_code}: {response.text[:200]}"
        )
    return normalize(response.json(), time.perf_counter() - started)
