"""品牌官网文本通道：官网文字检索 → 抓页面图片 → ORB 同图核验。

图片索引（Google Lens / 百度）找不到官网时，用文字索引兜底：把品牌名
（来自 OCR、Lens 标签或人工输入）拼成 ``site:<官网根域> <品牌>`` 的文本检索，
抓取官网结果页里的图片 URL，逐张与查询图做 ORB 比对。页面必须属于品牌官网
域名族，图片达到 ``features`` 的同图/部分同图阈值才算核验命中。

额度与缓存：
- 文本检索走 SerpAPI（``engine=google``），每次 1 次额度；默认只回放
  ``fixtures/cache/serpapi_text/<sha256(query)>.json``，``allow_live=True`` 才录制；
- 页面 HTML 按 URL 哈希缓存在 ``data/official_site_cache``，图片复用
  ``features`` 的 ORB 缓存，重复评测不联网；
- 品牌必须由调用方给出（自动识别是前置问题：OCR/Lens 标签都没有品牌时无法建查询）。
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import settings
from app.tools import base, brand_domains, features, fetch

SEARCH_URL = "https://serpapi.com/search"
PAGE_CACHE_DIR = Path("./data/official_site_cache")
MAX_PAGES = 5
MAX_IMAGES_PER_PAGE = 48
MAX_TOTAL_IMAGES = 48
PAGE_TIMEOUT = 8.0
IMAGE_TIMEOUT = 6.0
TEXT_TIMEOUT = 45.0

_META_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ATTR_RE = re.compile(r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*(\"[^\"]*\"|'[^']*'|[^\s>]+)")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _cache_path(engine: str, query: str) -> Path:
    return Path(settings.serpapi_text_cache_dir) / f"{_digest(f'{engine}:{query}')}.json"


def _legacy_cache_path(query: str) -> Path:
    """2026-12-01 之前的缓存只按 query 哈希，不带 engine 前缀。"""
    return Path(settings.serpapi_text_cache_dir) / f"{_digest(query)}.json"


def _read_payload(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def load_cached(query: str, *, engine: str = "google") -> dict | None:
    payload = _read_payload(_cache_path(engine, query))
    if payload is not None:
        return payload
    # 兼容旧键；必须核对 engine/query，避免把 google 的结果回放给 baidu。
    legacy = _read_payload(_legacy_cache_path(query))
    if legacy is None:
        return None
    if str(legacy.get("engine") or "") != engine:
        return None
    if str(legacy.get("query") or query) != query:
        return None
    return legacy


def save_cached(query: str, data: dict, *, engine: str = "google") -> Path:
    path = _cache_path(engine, query)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def cached_query_for_brand(brand: str) -> dict | None:
    """离线回放：找一条已缓存的同品牌文本查询，优先结果最多的。

    只在缓存键与查询都可回放时返回；返回的 query 可直接作为
    ``search_official(query_override=...)`` 使用，避免自动复核再花额度。
    """
    directory = Path(settings.serpapi_text_cache_dir)
    if not directory.is_dir():
        return None
    best: dict | None = None
    for path in directory.glob("*.json"):
        payload = _read_payload(path)
        if not payload:
            continue
        engine = str(payload.get("engine") or "")
        query = str(payload.get("query") or "")
        results = payload.get("results") or []
        if engine not in {"google", "baidu"} or not results:
            continue
        if brand not in brand_domains.find_brands(query):
            continue
        if best is None or len(results) > int(best["results"]):
            best = {
                "query": query,
                "engine": engine,
                "results": len(results),
                "unscoped": not query.startswith("site:"),
            }
    return best


def _parse_results(payload: dict) -> list[dict]:
    results: list[dict] = []
    for item in payload.get("organic_results") or []:
        if not isinstance(item, dict):
            continue
        link = str(item.get("link") or "").strip()
        if not link:
            continue
        results.append(
            {
                "position": item.get("position"),
                "title": str(item.get("title") or "")[:200],
                "link": link,
                "snippet": str(item.get("snippet") or "")[:300],
            }
        )
    return results


def search_text(
    query: str, *, engine: str = "google", allow_live: bool = False
) -> dict:
    """SerpAPI 文本检索（google / baidu）；默认只回放缓存。"""
    cached = load_cached(query, engine=engine)
    if cached is not None:
        return cached
    if not allow_live:
        raise base.ToolUnavailable(
            "官网文本检索样例未录制；用 --live 录制一次（每次 1 次 SerpAPI 额度）"
        )
    key = (settings.serpapi_api_key or "").strip()
    if not key:
        raise base.ToolUnavailable("未配置 SERPAPI_API_KEY")
    params = {
        "engine": engine,
        "q": query,
        "hl": settings.serpapi_hl or "zh-cn",
        "api_key": key,
    }
    if engine == "google":
        params["num"] = 10
    else:
        params["rn"] = 10
    started = time.perf_counter()
    response = httpx.get(
        SEARCH_URL,
        params=params,
        timeout=max(settings.serpapi_timeout, TEXT_TIMEOUT),
    )
    response.raise_for_status()
    payload = response.json()
    data = {
        "engine": engine,
        "query": query,
        "results": _parse_results(payload),
        "_meta": {
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "latency_s": round(time.perf_counter() - started, 2),
        },
    }
    save_cached(query, data, engine=engine)
    return data


def _attrs(tag: str) -> dict[str, str]:
    return {
        match.group(1).lower(): match.group(2).strip("\"'")
        for match in _ATTR_RE.finditer(tag)
    }


def extract_image_urls(
    html_text: str, base_url: str, *, limit: int = MAX_IMAGES_PER_PAGE
) -> list[str]:
    """从 HTML 里抽 og:image / <img> / srcset 的绝对图片 URL。"""
    found: list[str] = []
    seen: set[str] = set()

    def add(raw: str | None) -> None:
        if not raw:
            return
        value = html_lib.unescape(raw).strip()
        if not value or value.startswith("data:"):
            return
        url = urljoin(base_url, value)
        if urlsplit(url).scheme not in {"http", "https"} or url in seen:
            return
        seen.add(url)
        found.append(url)

    for tag in _META_RE.findall(html_text):
        attrs = _attrs(tag)
        prop = (attrs.get("property") or attrs.get("name") or "").lower()
        if prop in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"}:
            add(attrs.get("content"))
        if len(found) >= limit:
            return found[:limit]
    for tag in _IMG_RE.findall(html_text):
        attrs = _attrs(tag)
        for key in ("src", "data-src", "data-original", "data-lazy-src"):
            if attrs.get(key):
                add(attrs[key])
                break
        srcset = attrs.get("srcset") or attrs.get("data-srcset")
        if srcset:
            add(srcset.split(",")[0].strip().split(" ")[0])
        if len(found) >= limit:
            break
    return found[:limit]


def _page_cache_path(url: str) -> Path:
    return PAGE_CACHE_DIR / f"{_digest(url)}.json"


def fetch_page_cached(url: str, *, timeout: float = PAGE_TIMEOUT) -> tuple[str, str]:
    path = _page_cache_path(url)
    if path.is_file():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return str(payload["html"]), str(payload["final_url"])
        except (OSError, ValueError, KeyError):
            pass
    text, final_url = fetch.fetch_text(url, timeout=timeout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"url": url, "final_url": final_url, "html": text}, ensure_ascii=False),
        encoding="utf-8",
    )
    return text, final_url


def _level(inliers: int, ratio: float) -> str:
    if inliers >= features.FULL_INLIERS and ratio >= features.FULL_RATIO:
        return "same"
    if inliers >= features.PARTIAL_INLIERS and ratio >= features.PARTIAL_RATIO:
        return "partial"
    return "none"


def verify_images(
    query_path: str | Path,
    image_urls: list[str],
    *,
    max_images: int = MAX_TOTAL_IMAGES,
    timeout: float = IMAGE_TIMEOUT,
) -> list[dict]:
    """逐张抓取页面图片并与查询图做 ORB；返回每张的结果，按内点降序。"""
    query = features.query_array(query_path)
    if query is None:
        return []
    rows: list[dict] = []
    for url in image_urls[:max_images]:
        row = {"url": url, "status": "error", "inliers": 0, "good": 0, "ratio": 0.0}
        try:
            data = features.load_candidate(url, timeout=timeout)
        except Exception as exc:  # 单张失败不影响其他图片
            row["error"] = str(exc)[:140]
            rows.append(row)
            continue
        candidate = features.candidate_array(data)
        if candidate is None:
            row["status"] = "decode_error"
            rows.append(row)
            continue
        result = features.compare(query, candidate)
        row.update(result)
        row["level"] = _level(int(result["inliers"]), float(result["ratio"]))
        rows.append(row)
    rows.sort(key=lambda item: (item["inliers"], item["ratio"]), reverse=True)
    return rows


def build_query(brand: str, query_terms: str = "", *, unscoped: bool = False) -> str:
    roots = brand_domains.BRAND_DOMAINS.get(brand) or ()
    if not roots:
        return ""
    if unscoped:
        # 自然查询：搜索引擎对「site: + 中文词」收窄过猛，先查全网再按域名族过滤
        return f"{brand} {query_terms}".strip() if query_terms else brand
    # site: 已经限定品牌官网；再拼品牌名会让百度等引擎把结果收窄到 0
    if query_terms:
        return f"site:{roots[0]} {query_terms}".strip()
    return f"site:{roots[0]} {brand}".strip()


def search_official(
    brand: str,
    query_path: str | Path,
    *,
    query_terms: str = "",
    engine: str = "google",
    unscoped: bool = False,
    allow_live: bool = False,
    query_override: str | None = None,
    max_pages: int = MAX_PAGES,
    max_images: int = MAX_TOTAL_IMAGES,
) -> dict:
    """按品牌官网域名族做文本检索 + 页面图片 ORB 核验。"""
    roots = brand_domains.BRAND_DOMAINS.get(brand) or ()
    if not roots:
        return {"brand": brand, "skipped": "没有官网根域，无法做文本检索"}
    root = roots[0]
    query = query_override or build_query(brand, query_terms, unscoped=unscoped)
    try:
        search = search_text(query, engine=engine, allow_live=allow_live)
    except base.ToolUnavailable as exc:
        return {"brand": brand, "query": query, "engine": engine, "error": str(exc)}
    labels = brand_domains.official_labels(frozenset({brand}))
    pages: list[dict] = []
    seen_images: set[str] = set()
    best: dict | None = None
    for result in search.get("results") or []:
        link = str(result.get("link") or "")
        if not brand_domains.host_in_family(brand_domains.host_of(link), labels):
            continue
        if len(pages) >= max_pages:
            break
        page: dict = {"url": link, "title": result.get("title")}
        try:
            html_text, final_url = fetch_page_cached(link)
        except Exception as exc:
            page["error"] = str(exc)[:140]
            pages.append(page)
            continue
        urls = [
            url
            for url in extract_image_urls(html_text, final_url, limit=max_images)
            if url not in seen_images
        ]
        urls = urls[: max(0, max_images - len(seen_images))]
        seen_images.update(urls)
        rows = verify_images(query_path, urls, max_images=len(urls))
        page["final_url"] = final_url
        page["images"] = len(urls)
        page["best"] = rows[0] if rows else None
        pages.append(page)
        if rows and (best is None or rows[0]["inliers"] > best["inliers"]):
            best = {**rows[0], "page": final_url}
    return {
        "brand": brand,
        "root": root,
        "query": query,
        "engine": engine,
        "results": len(search.get("results") or []),
        "pages": pages,
        "best": best,
        "level": (best or {}).get("level", "none"),
    }
