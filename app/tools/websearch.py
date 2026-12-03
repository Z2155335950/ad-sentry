"""版权图像：Google Vision WEB_DETECTION / SerpAPI Google Lens 反向图搜（PROMPT §8.1）。

mock 按「素材 sha256 + 分镜索引」读 `fixtures/cache/image_search.json`；
live 按 `IMAGE_SEARCH_PROVIDER` 分派：`google` 走 Vision，`serpapi` 走 Google Lens；
`local_library` 走本地 pHash 演示图库（`app.tools.imagelib`），不联网。
SerpAPI 默认 cache_only，只回放录制样例，未录制时返回 unavailable，不消耗额度。
未配置时返回 unavailable，由融合层决定是否改用内部 pHash 查重。
"""

from __future__ import annotations

import base64
import logging
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from app.config import settings
from app.tools import base, features, imagelib, noise_domains

logger = logging.getLogger(__name__)

VISION_URL = "https://vision.googleapis.com/v1/images:annotate"
COST_PER_IMAGE_USD = 0.0015

STOCK_DOMAINS = (
    "shutterstock.com",
    "gettyimages.com",
    "gettyimages.cn",
    "istockphoto.com",
    "adobe.com",
    "stock.adobe.com",
    "alamy.com",
    "depositphotos.com",
    "123rf.com",
    "dreamstime.com",
    "freepik.com",
    "vecteezy.com",
    "visualchina.com",
    "vcg.com",
)
# 免费图库：命中是真实来源线索，但许可仍需逐张核对（署名/肖像/商标），
# 因此单独归类，不按付费图库抬到 P0。
FREE_STOCK_DOMAINS = (
    "pexels.com",
    "pixabay.com",
    "unsplash.com",
)
ECOMMERCE_DOMAINS = (
    "amazon.com",
    "amazon.cn",
    "ebay.com",
    "etsy.com",
    "aliexpress.com",
    "shopee.com",
    "lazada.com",
    "taobao.com",
    "tmall.com",
    "jd.com",
    "walmart.com",
    "shopify.com",
)
SOCIAL_DOMAINS = (
    "instagram.com",
    "facebook.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "youtube.com",
    "pinterest.com",
    "weibo.com",
    "xiaohongshu.com",
)
BLOG_DOMAINS = (
    "medium.com",
    "blogspot.com",
    "wordpress.com",
    "substack.com",
    "zhihu.com",
    "csdn.net",
)
NEWS_DOMAINS = (
    "bbc.com",
    "bbc.co.uk",
    "cnn.com",
    "nytimes.com",
    "reuters.com",
    "apnews.com",
    "xinhuanet.com",
    "news.cn",
    "people.com.cn",
    "sina.com.cn",
    "sohu.com",
    "163.com",
)

_STRENGTH = {"full": 3, "page": 2, "partial": 2, "similar": 1}
WEAK_MATCH_TYPES = frozenset({"similar", "visually_similar"})
STRONG_STOCK_TYPES = frozenset({"full", "partial"})


def classify_domain(url: str) -> str:
    parsed = urlsplit(url if "://" in url else f"//{url}")
    host = (parsed.hostname or "").lower()
    if not host:
        return "unknown"
    if noise_domains.is_noise_host(host, parsed.path or ""):
        return "noise"
    for domain in FREE_STOCK_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "free_stock"
    for domain in STOCK_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "stock"
    for domain in ECOMMERCE_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "ecommerce"
    for domain in SOCIAL_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "social"
    for domain in BLOG_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "blog"
    for domain in NEWS_DOMAINS:
        if host == domain or host.endswith("." + domain):
            return "news"
    return "unknown"


def normalize_vision_response(payload: dict) -> dict:
    """把 Vision 响应收敛为与 mock 相同的结构，融合层不关心来源。"""
    responses = payload.get("responses") or []
    web = (responses[0] if responses else {}).get("webDetection") or {}
    matches: list[dict] = []
    seen: set[str] = set()

    def add(url: str, title: str | None, match_type: str) -> None:
        if not url or url in seen:
            return
        seen.add(url)
        matches.append(
            {
                "url": url,
                "title": title,
                "match_type": match_type,
                "domain_kind": classify_domain(url),
            }
        )

    for item in web.get("fullMatchingImages") or []:
        add(item.get("url"), item.get("title"), "full")
    for item in web.get("partialMatchingImages") or []:
        add(item.get("url"), item.get("title"), "partial")
    for item in web.get("pagesWithMatchingImages") or []:
        url = item.get("url")
        title = item.get("pageTitle") or item.get("title")
        nested_full = item.get("fullMatchingImages") or []
        nested_partial = item.get("partialMatchingImages") or []
        match_type = "full" if nested_full else "partial" if nested_partial else "page"
        add(url, title, match_type)
    for item in web.get("visuallySimilarImages") or []:
        add(item.get("url"), item.get("title"), "similar")

    labels = [
        item.get("label")
        for item in web.get("bestGuessLabels") or []
        if item.get("label")
    ]
    return {
        "provider": "google_vision",
        "matches": matches,
        "best_guess_labels": labels,
    }


def assess(normalized: dict) -> dict:
    """按 PROMPT §8.1 定级：full/partial + 图库域名 → P0；匹配页未知来源 → P1；
    仅 visually similar → P2；无命中 → 不产出。

    技术噪声（搜索跳转包装、代理缩略图、缓存页）先剔除，不参与定级。
    """
    matches = [
        item
        for item in (normalized.get("matches") or [])
        if isinstance(item, dict)
        and not noise_domains.is_noise_url(str(item.get("url") or ""))
    ]
    if not matches:
        return {"level": None, "confidence": None, "matches": []}

    # 官方域名命中优先进入证据切片，但定级仍按 match_type 与域名类型判断
    ordered = sorted(
        matches, key=lambda item: 0 if item.get("domain_kind") == "official" else 1
    )
    # 归一化后是 "similar"；手工 mock 里可能写成 "visually_similar"，一并按弱命中处理
    weak_types = WEAK_MATCH_TYPES
    strong = [m for m in ordered if m.get("match_type") not in weak_types]
    stock = [m for m in strong if m.get("domain_kind") == "stock"]
    if stock:
        others = [m for m in strong if m.get("domain_kind") != "stock"]
        return {"level": "P0", "confidence": 0.9, "matches": (stock + others)[:3]}
    if strong:
        return {"level": "P1", "confidence": 0.72, "matches": strong[:3]}
    return {"level": "P2", "confidence": 0.5, "matches": ordered[:3]}


def finding_level(normalized: dict) -> str | None:
    """整图图搜 → Finding 等级，与元素风险链（``_match_chain``）同一口径。

    - 图库 full/partial → P0（高）；
    - 非图库、非官网 strong（full/partial/page）→ P2（中风险线索，需人工确认授权）；
    - 只有品牌官网 strong → P3（待确认：品牌自有来源是归属线索，不是侵权证据）；
    - 只有视觉相似 → P3（待确认）；无命中 → None。

    技术噪声（搜索跳转包装、代理缩略图、缓存页）先剔除，不参与定级。

    整图 Finding 没有 bbox，会应用到所有元素；不在这里收紧规则，exact 命中品牌
    官网或公开转载就会把整张干净广告抬成高风险（2026-12-01 复核：13/15）。
    """
    matches = [
        match
        for match in ((normalized or {}).get("matches") or [])
        if isinstance(match, dict)
        and not noise_domains.is_noise_url(str(match.get("url") or ""))
    ]
    if not matches:
        return None
    strong = [
        match
        for match in matches
        if str(match.get("match_type") or "").lower() not in WEAK_MATCH_TYPES
    ]
    if any(
        match.get("domain_kind") == "stock"
        and str(match.get("match_type") or "").lower() in STRONG_STOCK_TYPES
        for match in strong
    ):
        return "P0"
    if any(match.get("domain_kind") != "official" for match in strong):
        return "P2"
    return "P3"


def _live_search(image_path: Path) -> dict:
    body = {
        "requests": [
            {
                "image": {"content": base64.b64encode(image_path.read_bytes()).decode()},
                "features": [{"type": "WEB_DETECTION", "maxResults": 10}],
            }
        ]
    }
    url, headers = vision_auth()
    response = httpx.post(
        url,
        json=body,
        headers=headers,
        timeout=settings.timeout_image_search,
    )
    response.raise_for_status()
    return normalize_vision_response(response.json())


def _strip_noise(data: dict) -> dict:
    """从命中里剔除技术噪声；缓存文件仍保留原始记录供审计。"""
    if not isinstance(data, dict):
        return data
    kept, dropped = noise_domains.split_matches(data.get("matches") or [])
    data["matches"] = kept
    if dropped:
        data.setdefault("_meta", {})["noise_filtered"] = dropped
    return data


def live_search(image_path: str | Path, *, scope: str = "element") -> dict:
    """元素级反查入口：按 IMAGE_SEARCH_PROVIDER 分派 Vision / SerpAPI。

    SerpAPI 默认 cache_only：只回放录制样例，未录制时抛 ToolUnavailable，
    不会悄悄消耗额度；关闭 SERPAPI_CACHE_ONLY 才真正上传搜索。

    ``scope="whole"`` 表示整图检索；``SERPAPI_EXACT_PASS=whole`` 时只对整图
    追加 exact_matches 第二遍，元素裁剪默认不追加（省额度）。
    """
    provider = base.image_search_provider()
    if provider == "baidu_qianfan":
        from app.tools import baidu_qianfan

        return _strip_noise(baidu_qianfan.search(Path(image_path)))
    if provider == "baidu_image_search":
        from app.tools import baidu_image_search

        return _strip_noise(baidu_image_search.search(Path(image_path)))
    if provider == "serpapi":
        from app.tools import serpapi

        data = serpapi.search_cached(
            Path(image_path), allow_live=not settings.serpapi_cache_only
        )
        if serpapi.exact_pass_enabled(scope):
            try:
                exact = serpapi.search_exact_cached(
                    Path(image_path), allow_live=not settings.serpapi_cache_only
                )
            except base.ToolUnavailable:
                exact = None
            except Exception:
                logger.warning("SerpAPI 精确匹配失败，保留 visual 结果", exc_info=True)
                exact = None
            if exact:
                data = serpapi.merge_exact(data, exact)
        data = _strip_noise(data)
        if features.enabled():
            try:
                orb_stats = features.verify_matches(
                    Path(image_path), data.get("matches") or []
                )
                data.setdefault("_meta", {})["orb"] = orb_stats
            except Exception:
                logger.warning("ORB 复核失败，保留原图搜结果", exc_info=True)
        return data
    if provider == "google":
        return _strip_noise(_live_search(Path(image_path)))
    raise base.ToolUnavailable(f"图搜 provider {provider} 未接入")


def exact_pass_enabled(scope: str) -> bool:
    if base.image_search_provider() != "serpapi":
        return False
    from app.tools import serpapi

    return serpapi.exact_pass_enabled(scope)


def orb_enabled() -> bool:
    return features.enabled()


def search_timeout() -> float:
    """单次图搜在 runtime 里的等待上限，按 provider 对齐自己的 httpx 超时。

    SerpAPI 整图实测 p50 8.07s / p90 12.43s（最大 16.8s）；原先共用
    ``timeout_image_search + 2 = 10s`` 会在现场错杀约 20% 的请求。
    """
    provider = base.image_search_provider()
    if provider == "serpapi":
        timeout_base = settings.serpapi_timeout
    elif provider == "baidu_qianfan":
        timeout_base = settings.qianfan_timeout
    elif provider == "baidu_image_search":
        timeout_base = settings.baidu_image_search_timeout
    else:
        timeout_base = settings.timeout_image_search
    return float(timeout_base) + 2.0


def search_cost_usd(*, exact: bool = False) -> float:
    provider = base.image_search_provider()
    if provider == "serpapi":
        from app.tools import serpapi

        return serpapi.COST_PER_SEARCH_USD * (2 if exact else 1)
    if provider in {"baidu_qianfan", "baidu_image_search"}:
        # 百度的计费口径以后台为准；这里不把未知成本计入 BUDGET 拦截
        return 0.0
    return COST_PER_IMAGE_USD


def recent_search_count() -> int:
    """最近一小时真正外发的 SerpAPI 搜索次数（缓存回放不计）。"""
    if base.image_search_provider() != "serpapi":
        return 0
    from app.tools import serpapi

    return serpapi.recent_search_count()


def vision_auth() -> tuple[str, dict]:
    from app import search_settings

    key = search_settings.key("google_vision_api_key") or settings.google_vision_api_key
    if key:
        return f"{VISION_URL}?key={key}", {}
    if not settings.google_application_credentials:
        raise base.ToolUnavailable("未配置 GOOGLE_VISION_API_KEY / 服务账号")
    try:
        from google.auth.transport.requests import Request as GoogleRequest
        from google.oauth2 import service_account
    except ImportError as exc:
        raise base.ToolUnavailable("服务账号鉴权需要 google-auth") from exc
    credentials = service_account.Credentials.from_service_account_file(
        settings.google_application_credentials,
        scopes=["https://www.googleapis.com/auth/cloud-vision"],
    )
    credentials.refresh(GoogleRequest())
    return VISION_URL, {"Authorization": f"Bearer {credentials.token}"}


def search_image(
    runtime: base.ToolRuntime,
    image_path: str | Path,
    *,
    asset_sha256: str,
    scene_index: int,
    timestamp: float,
) -> base.ToolResult:
    path = Path(image_path)
    mode = base.effective_mode("image_search", asset_sha256, scene_index)
    exact = exact_pass_enabled("whole")

    def run() -> dict | None:
        if mode == "local":
            return imagelib.match(path)
        if mode == "demo":
            return base.demo_entry("image_search", asset_sha256, scene_index)
        if mode == "mock":
            return base.mock_entry("image_search", asset_sha256, scene_index)
        return live_search(path, scope="whole")

    return runtime.call(
        tool="image_search",
        input_hash=(
            f"{base.image_search_provider()}:"
            f"{asset_sha256}:{scene_index}:{timestamp:.2f}:"
            f"exact={int(exact)}:orb={int(orb_enabled())}"
        ),
        fn=run,
        cost_usd=0.0 if mode == "local" else search_cost_usd(exact=exact),
        mode=mode,
        timeout=search_timeout(),
    )
