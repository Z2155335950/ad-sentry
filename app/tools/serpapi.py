"""SerpAPI Google Lens 反向图搜：上传本地图 → image_id → 搜索；默认只回放录制样例。

额度保护是这个模块的第一目标：
- ``SERPAPI_CACHE_ONLY=true``（默认）时只读 ``fixtures/cache/serpapi/<sha256>.json``；
  没有录制结果就返回 ``ToolUnavailable``，绝不偷偷消耗额度；
- 录制用 ``scripts/record_serpapi_sample.py --live`` 显式触发，一次录制可无限回放；
- 上传前把图压到 SerpAPI 要求的 ≤500KB、最长边 1024。

精确匹配（``type=exact_matches``）单独缓存为 ``<sha256>.exact.json``，
由 ``SERPAPI_EXACT_PASS=off|whole|all`` 控制是否追加第二遍；exact → full，
note 标明「像素级重复」，可参与 P0/P1 定级。

返回结构与 ``websearch.normalize_vision_response`` 一致（provider / matches /
best_guess_labels），元素级检索、风险分级和 CSV 不需要区分来源。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
from collections import deque
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image

from app.config import settings
from app.tools import base

logger = logging.getLogger(__name__)

_recent_lock = threading.Lock()
_recent_searches: deque[float] = deque()


def _note_search() -> None:
    """记录一次真正外发的搜索（缓存回放不计）。仅用于页面提示，不做硬限流。"""
    now = time.time()
    with _recent_lock:
        _recent_searches.append(now)
        while _recent_searches and now - _recent_searches[0] > 3600:
            _recent_searches.popleft()


def recent_search_count(window: float = 3600.0) -> int:
    now = time.time()
    cutoff = now - window
    with _recent_lock:
        while _recent_searches and _recent_searches[0] <= cutoff:
            _recent_searches.popleft()
        return len(_recent_searches)


def reset_recent_searches() -> None:
    with _recent_lock:
        _recent_searches.clear()

UPLOAD_URL = "https://serpapi.com/image"
SEARCH_URL = "https://serpapi.com/search"
ACCOUNT_URL = "https://serpapi.com/account"
MAX_UPLOAD_BYTES = 500_000
MAX_SIDE = 1024
MIN_SHORT_SIDE = 64
COST_PER_SEARCH_USD = 0.01
# exact_matches 单图可能返回几百条；合并时只取前 N 条，避免挤占 visual 结果
EXACT_MERGE_LIMIT = 10


def _api_key() -> str:
    from app import search_settings

    key = (search_settings.key("serpapi_api_key") or settings.serpapi_api_key or "").strip()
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


def normalize_response(payload: dict, *, search_type: str = "all") -> dict:
    """把 Google Lens 响应收敛成 websearch 的统一结构。

    exact_matches → full（额外标注「精确匹配（像素级重复）」）；
    visual_matches / products → similar（弱命中，避免把「看起来像」误判成
    P0/P1）。``search_type=exact_matches`` 时只收精确匹配，忽略视觉相似。
    """
    from app.tools.websearch import classify_domain

    matches: list[dict] = []
    seen: set[str] = set()

    def add(item: dict, match_type: str, note: str | None = None) -> None:
        if not isinstance(item, dict):
            return
        url = str(item.get("link") or item.get("url") or "").strip()
        if not url or url in seen:
            return
        seen.add(url)
        title = item.get("title") or item.get("source") or ""
        entry = {
            "url": url,
            "title": str(title)[:300],
            "match_type": match_type,
            "domain_kind": classify_domain(url),
            "thumbnail": item.get("thumbnail") or "",
            # 原图 URL 供 ORB 复核优先抓取；thumbnail 常是 Google 代理，部分网络不可达
            "image": item.get("image") or "",
            "source": item.get("source") or "",
        }
        if note:
            entry["note"] = note
        matches.append(entry)

    exact_items = payload.get("exact_matches")
    if isinstance(exact_items, list) and search_type in {"all", "exact_matches"}:
        for item in exact_items:
            add(item, "full", note="Google Lens 精确匹配（像素级重复）")
    if search_type in {"all", "visual_matches"}:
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
    from app.tools import brand_domains

    result = {
        "provider": "serpapi_google_lens",
        "matches": matches,
        "best_guess_labels": labels[:5],
    }
    brand_domains.annotate_matches(matches, " ".join(labels))
    brand_domains.annotate_matches_own_titles(matches)
    return result


def annotate_official(data: dict) -> dict:
    """回放缓存时补做品牌官网标注（旧缓存记录的是录制时的域名分类）。

    exact 结果常常没有 guess 标签；用「结果自身标题 + 主机域名族互证」补标，
    让回放与实时请求得到同一套 domain_kind。
    """
    from app.tools import brand_domains

    matches = [match for match in (data.get("matches") or []) if isinstance(match, dict)]
    labels = data.get("best_guess_labels") or []
    brand_domains.annotate_matches(matches, " ".join(str(label) for label in labels))
    brand_domains.annotate_matches_own_titles(matches)
    return data


def upload_image(data: bytes) -> str:
    key = _api_key()
    response = httpx.post(
        UPLOAD_URL,
        data={"api_key": key},
        files={"image": ("query.jpg", data, "image/jpeg")},
        timeout=settings.serpapi_timeout,
    )
    response.raise_for_status()
    payload = response.json()
    image_id = str(payload.get("image_id") or "").strip()
    if not image_id:
        raise base.ToolError(f"SerpAPI 上传未返回 image_id: {payload}")
    return image_id


def search_image_id(image_id: str, *, search_type: str = "all") -> dict:
    key = _api_key()
    response = httpx.get(
        SEARCH_URL,
        params={
            "engine": "google_lens",
            "image_id": image_id,
            "type": search_type,
            "hl": settings.serpapi_hl or "zh-cn",
            "api_key": key,
        },
        timeout=settings.serpapi_timeout,
    )
    response.raise_for_status()
    return response.json()


def account() -> dict:
    """查询剩余额度；不消耗搜索次数，用于录制前确认 key 有效。"""
    response = httpx.get(
        ACCOUNT_URL,
        params={"api_key": _api_key()},
        timeout=settings.serpapi_timeout,
    )
    response.raise_for_status()
    return response.json()


def cache_dir() -> Path:
    return Path(settings.serpapi_cache_dir)


def _digest(image_path: str | Path) -> str:
    return hashlib.sha256(Path(image_path).read_bytes()).hexdigest()


def cache_path(image_path: str | Path) -> Path:
    return cache_dir() / f"{_digest(image_path)}.json"


def exact_cache_path(image_path: str | Path) -> Path:
    """精确匹配单独一个缓存文件，避免破坏已有的 visual 样例。"""
    return cache_dir() / f"{_digest(image_path)}.exact.json"


def _list_len(value) -> int:
    return len(value) if isinstance(value, list) else 0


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
    return annotate_official(payload)


def save_cached(image_path: str | Path, data: dict) -> Path:
    path = cache_path(image_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".{int(time.time())}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def load_cached_exact(image_path: str | Path) -> dict | None:
    path = exact_cache_path(image_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("SerpAPI 精确匹配缓存读取失败 %s: %s", path, exc)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("matches"), list):
        return None
    return annotate_official(payload)


def save_cached_exact(image_path: str | Path, data: dict) -> Path:
    path = exact_cache_path(image_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".{int(time.time())}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def exact_pass_enabled(scope: str) -> bool:
    """SERPAPI_EXACT_PASS=off|whole|all；whole 只对整图检索生效。"""
    mode = str(settings.serpapi_exact_pass or "off").strip().lower()
    if mode == "all":
        return True
    return mode == "whole" and scope == "whole"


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
    _note_search()
    data = normalize_response(payload)
    data["_meta"] = {
        "search_type": "all",
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "query_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "source_path": path.as_posix(),
        "exact_matches": _list_len(payload.get("exact_matches")),
        "visual_matches": _list_len(payload.get("visual_matches")),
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


def search_exact_cached(image_path: str | Path, *, allow_live: bool) -> dict:
    """Google Lens 精确匹配（像素级重复）单独录制/回放，每张图多耗 1 次额度。"""
    path = Path(image_path)
    cached = load_cached_exact(path)
    if cached is not None:
        return cached
    if not allow_live:
        raise base.ToolUnavailable(
            "SerpAPI 精确匹配样例未录制；"
            "如需真实搜索，用 scripts/record_serpapi_sample.py --exact --live 录制一次"
        )
    started = time.perf_counter()
    image_id = upload_image(prepare_upload(path))
    payload = search_image_id(image_id, search_type="exact_matches")
    _note_search()
    data = normalize_response(payload, search_type="exact_matches")
    data["_meta"] = {
        "search_type": "exact_matches",
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "query_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "source_path": path.as_posix(),
        "exact_matches": _list_len(payload.get("exact_matches")),
        "latency_s": round(time.perf_counter() - started, 3),
    }
    save_cached_exact(path, data)
    logger.info(
        "SerpAPI 精确匹配录制完成：%s，命中 %d 条（%.2fs）",
        path,
        len(data["matches"]),
        data["_meta"]["latency_s"],
    )
    return data


def merge_exact(visual: dict, exact: dict) -> dict:
    """精确匹配排在最前，同一 URL 去重；保留 visual 的元信息并记录 exact 状态。"""
    merged: list[dict] = []
    seen: set[str] = set()
    all_exact = [
        item for item in exact.get("matches") or [] if isinstance(item, dict)
    ]
    exact_matches = all_exact[:EXACT_MERGE_LIMIT]
    for item in exact_matches:
        url = str(item.get("url") or "").strip()
        if url and url not in seen:
            seen.add(url)
            merged.append(item)
    for item in visual.get("matches") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if url and url not in seen:
            seen.add(url)
            merged.append(item)
    labels = list(visual.get("best_guess_labels") or []) or list(
        exact.get("best_guess_labels") or []
    )
    meta = dict(visual.get("_meta") or {})
    meta["exact_pass"] = {
        "status": "applied",
        "matches": len(all_exact),
        "merged": len(exact_matches),
        "recorded_at": (exact.get("_meta") or {}).get("recorded_at"),
    }
    return {
        "provider": visual.get("provider") or exact.get("provider") or "serpapi_google_lens",
        "matches": merged,
        "best_guess_labels": labels,
        "_meta": meta,
    }
