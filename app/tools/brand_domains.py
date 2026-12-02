"""品牌官网域名族：同一品牌的主域、子域与地区站都算「官方来源」。

图搜结果里官方页经常以 ``global.chagee.com``、``vn.chagee.com``、``chagee.us``
这类子域/地区站出现，严格比较来源主机（``chagee.com``）会漏判。本模块把
「品牌 → 官网域名族」集中到一处：

- 品牌词表复用 ``logo_text.SEED_BRANDS`` 的别名（OCR、元素标签、Google Lens
  的 ``best_guess_labels`` 都能命中）；
- ``BRAND_DOMAINS`` 补常见品牌的官网根域（含地区站）；子域由标签匹配自动覆盖；
- 未收录根域的品牌用拉丁别名做动态匹配（如 ``STARBUCKS`` → ``starbucks.com``），
  中文别名必须靠根域表；
- 匹配结果把 ``domain_kind`` 标成 ``official``，用于来源分类和排序；
  风险定级的相似度阈值不变。

盲测口径里 ``family_for_hosts`` 从真值来源主机反推域名族，用来区分
「严格同主机」和「品牌官网族」两种命中，报告两个数，避免把口径放宽后自欺。
"""

from __future__ import annotations

import re
from functools import cache, lru_cache
from urllib.parse import urlsplit

from app.pipeline.logo_text import SEED_BRANDS

# 品牌 → 官网根域（地区站单独列；子域自动覆盖）
BRAND_DOMAINS: dict[str, tuple[str, ...]] = {
    "华为": ("huawei.com", "huawei.cn"),
    "小米": ("mi.com", "mi.com.cn", "xiaomi.com"),
    "OPPO": ("oppo.com", "oppo.cn"),
    "荣耀": ("honor.com",),
    "理想": ("lixiang.com",),
    "vivo": ("vivo.com", "vivo.com.cn"),
    "霸王茶姬": (
        "chagee.com",
        "chagee.us",
        "chagee.com.my",
        "chagee.com.sg",
        "chagee.co.th",
    ),
    "安踏": ("anta.com", "anta.cn", "anta.com.cn"),
    "李宁": ("lining.com", "li-ning.com"),
    "特步": ("xtep.com", "xtep.com.cn"),
    "Nike": ("nike.com", "nike.cn"),
    "adidas": ("adidas.com", "adidas.cn", "adidas.com.cn"),
    "优衣库": ("uniqlo.com", "uniqlo.cn"),
    "京东": ("jd.com",),
    "美团": ("meituan.com",),
    "瑞幸": ("luckincoffee.com", "lkcoffee.com", "luckin.com.cn"),
    "喜茶": ("heytea.com",),
    "蜜雪冰城": ("mxbc.com",),
    "Apple": ("apple.com", "apple.com.cn"),
    "比亚迪": ("byd.com", "bydauto.com.cn"),
    "蔚来": ("nio.com", "nio.cn"),
    "小鹏": ("xiaopeng.com", "heyxpeng.com"),
    "索尼": ("sony.com", "sony.com.cn"),
    "三星": ("samsung.com", "samsung.com.cn"),
    "联想": ("lenovo.com", "lenovo.com.cn"),
    "海尔": ("haier.com", "haier.com.cn"),
    "美的": ("midea.com", "midea.com.cn"),
    "格力": ("gree.com", "gree.com.cn"),
    "伊利": ("yili.com",),
    "蒙牛": ("mengniu.com.cn", "mengniu.com"),
    "星巴克": ("starbucks.com", "starbucks.com.cn"),
    "麦当劳": ("mcdonalds.com", "mcdonalds.com.cn"),
    "肯德基": ("kfc.com", "kfc.com.cn"),
}

# 域名里不承载品牌信息的标签：子域前缀、CDN、通用词与顶级域
_GENERIC_LABELS = frozenset(
    {
        "www",
        "cdn",
        "img",
        "image",
        "images",
        "pic",
        "pics",
        "static",
        "assets",
        "media",
        "api",
        "m",
        "mobile",
        "prod",
        "fds",
        "cnbj1",
        "official",
        "shop",
        "store",
    }
)
_TLD_LABELS = frozenset(
    {
        "com",
        "cn",
        "net",
        "org",
        "us",
        "my",
        "sg",
        "hk",
        "tw",
        "th",
        "ph",
        "id",
        "co",
        "uk",
        "jp",
        "kr",
        "de",
        "fr",
        "ru",
        "io",
        "ai",
        "me",
        "cc",
        "xyz",
        "info",
        "biz",
        "app",
        "site",
        "shop",
        "top",
        "vip",
        "live",
        "fun",
        "club",
        "online",
        "art",
        "dev",
        "edu",
        "gov",
    }
)
_CJK_RE = re.compile(r"[㐀-鿿]")
_NORM_RE = re.compile(r"[^a-z0-9]")


def _norm(token: str) -> str:
    return _NORM_RE.sub("", token.casefold())


def host_of(url: str) -> str:
    if not url:
        return ""
    parsed = urlsplit(url if "://" in url else f"//{url}")
    return (parsed.hostname or "").casefold()


def host_labels(host: str) -> set[str]:
    return {_norm(part) for part in host.split(".") if part} - {""}


@lru_cache(maxsize=1)
def _latin_alias_map() -> dict[str, tuple[str, ...]]:
    """canonical 品牌 → 归一化后的拉丁别名（长度 ≥2）。"""
    mapping: dict[str, tuple[str, ...]] = {}
    for canonical, aliases in SEED_BRANDS.items():
        tokens = []
        for alias in [canonical, *aliases]:
            if _CJK_RE.search(alias):
                continue
            token = _norm(alias)
            if len(token) >= 2:
                tokens.append(token)
        if tokens:
            mapping[canonical] = tuple(dict.fromkeys(tokens))
    return mapping


@lru_cache(maxsize=1)
def _root_labels() -> dict[str, tuple[str, ...]]:
    """canonical 品牌 → 官网根域的一级标签。"""
    mapping: dict[str, tuple[str, ...]] = {}
    for canonical, roots in BRAND_DOMAINS.items():
        labels = []
        for root in roots:
            first = root.split(".")[0]
            if first and first not in _GENERIC_LABELS:
                labels.append(_norm(first))
        if labels:
            mapping[canonical] = tuple(dict.fromkeys(labels))
    return mapping


@cache
def _brand_labels(brand: str) -> frozenset[str]:
    labels = set(_root_labels().get(brand, ()))
    labels.update(_latin_alias_map().get(brand, ()))
    return frozenset(label for label in labels if len(label) >= 2)


@cache
def _alias_pattern(alias: str) -> re.Pattern[str]:
    return re.compile(
        r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])", re.IGNORECASE
    )


@lru_cache(maxsize=256)
def find_brands(text: str) -> frozenset[str]:
    """从 OCR 文本 / 元素标签 / Lens guess 里找品牌，返回 canonical 品牌名。"""
    if not text:
        return frozenset()
    lowered = text.casefold()
    found: set[str] = set()
    for canonical, aliases in SEED_BRANDS.items():
        for alias in [canonical, *aliases]:
            if _CJK_RE.search(alias):
                if alias.casefold() in lowered:
                    found.add(canonical)
                    break
            elif _alias_pattern(alias).search(text):
                found.add(canonical)
                break
    return frozenset(found)


def official_labels(brands: frozenset[str] | set[str]) -> frozenset[str]:
    labels: set[str] = set()
    for brand in brands:
        labels.update(_brand_labels(brand))
    return frozenset(labels)


def host_in_family(host: str, labels: frozenset[str] | set[str]) -> bool:
    """主机任一标签命中域名族标签，即视为同族（子域、地区站自动覆盖）。"""
    if not host or not labels:
        return False
    return bool(host_labels(host) & {_norm(label) for label in labels if label})


def is_official_url(url: str, brands: frozenset[str] | set[str]) -> bool:
    return host_in_family(host_of(url), official_labels(brands))


def brands_for_hosts(hosts: list[str] | set[str]) -> frozenset[str]:
    """从 URL/主机列表里认出已知品牌（官网根域匹配）。"""
    found: set[str] = set()
    for item in hosts:
        host = host_of(item) if "://" in (item or "") else (item or "")
        if not host:
            continue
        for brand in BRAND_DOMAINS:
            if host_in_family(host, _root_labels().get(brand, ())):
                found.add(brand)
    return frozenset(found)


def infer_brand_from_matches(matches: list[dict]) -> str:
    """从图搜全量结果推断素材品牌（不是“来源品牌”）。

    只把官网根域命中的品牌列为候选；候选多于一个时按结果标题里的品牌
    提及占比消歧。竞品检索结果（例如安踏鞋返回 Nike/adidas）通常标题占比
    低，直接放弃，交给人工兜底；宁可漏跑，不把竞品当素材品牌。
    """
    if not matches:
        return ""
    urls = [
        str(item.get("url") or "")
        for item in matches
        if isinstance(item, dict)
    ]
    candidates = set(brands_for_hosts(urls))
    if not candidates:
        return ""
    titles = [
        str(item.get("title") or "")
        for item in matches
        if isinstance(item, dict)
    ]
    counts = {
        brand: sum(1 for title in titles if brand in find_brands(title))
        for brand in candidates
    }
    if len(candidates) == 1:
        brand = next(iter(candidates))
        return brand if counts.get(brand, 0) >= 1 else ""
    total = max(1, sum(1 for title in titles if title.strip()))
    top = max(counts, key=lambda brand: counts[brand])
    top_count = counts[top]
    second = max(
        (count for brand, count in counts.items() if brand != top),
        default=0,
    )
    if top_count >= 2 and top_count / total >= 0.20 and top_count >= 2 * second:
        return top
    return ""


def family_for_hosts(hosts: list[str] | set[str]) -> frozenset[str]:
    """从真值来源主机反推域名族（盲测用）。

    命中已知品牌根域时返回该品牌的全部标签（含地区站）；否则退回主机自身的
    品牌标签（去掉 www/cdn 等通用前缀和顶级域）。
    """
    labels: set[str] = set()
    known = brands_for_hosts(hosts)
    for brand in known:
        labels.update(_brand_labels(brand))
    for item in hosts:
        host = host_of(item) if "://" in (item or "") else (item or "")
        if not host or brands_for_hosts([host]):
            continue
        labels.update(
            label
            for label in host_labels(host)
            if label not in _GENERIC_LABELS
            and label not in _TLD_LABELS
            and len(label) >= 3
        )
    return frozenset(labels)


def annotate_matches(matches: list[dict], hints: str) -> list[dict]:
    """把命中品牌官网域名族的条目标成 ``official`` 并补 note（幂等）。"""
    brands = find_brands(hints or "")
    if not brands:
        return matches
    labels = official_labels(brands)
    name = "、".join(sorted(brands))
    for match in matches:
        if not isinstance(match, dict) or match.get("domain_kind") == "official":
            continue
        if not host_in_family(host_of(str(match.get("url") or "")), labels):
            continue
        match["domain_kind"] = "official"
        note = str(match.get("note") or "")
        suffix = f"品牌官网域名（{name}）"
        match["note"] = f"{note}；{suffix}" if note else suffix
    return matches


def annotate_matches_own_titles(matches: list[dict]) -> list[dict]:
    """用单条结果自身的标题与主机域名族互证，标出品牌官网（幂等）。

    Lens 的 exact 结果常常没有 ``best_guess_labels``；只用「任意标题里出现的
    品牌」去标全量结果，会把电商/媒体页误标成该品牌官网（例如标题提到京东的
    商品页）。这里要求同一行的主机与标题属于同一个品牌才标 official。
    """
    for match in matches:
        if not isinstance(match, dict) or match.get("domain_kind") == "official":
            continue
        url = str(match.get("url") or "")
        host_brands = brands_for_hosts([url])
        if not host_brands:
            continue
        title_brands = find_brands(str(match.get("title") or ""))
        overlap = host_brands & title_brands
        if not overlap:
            continue
        match["domain_kind"] = "official"
        name = "、".join(sorted(overlap))
        note = str(match.get("note") or "")
        suffix = f"品牌官网域名（{name}）"
        match["note"] = f"{note}；{suffix}" if note else suffix
    return matches
