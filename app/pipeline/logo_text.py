"""OCR 品牌行 → logo 锁定区（元素拆分用）。

广告里的品牌 logo 大多以「品牌锁定区」出现：一行品牌字 + 相邻的 11.11 图形、
联合品牌名、Slogan，人工标注通常把整块区域算一个 logo。本模块负责：

- 品牌词表：内置常见中外品牌别名；``LOGO_BRAND_LEXICON`` 可指向额外 JSON
  （``{"brands": [{"mark": "...", "aliases": [...]}]}`` 或 ``{"品牌": ["别名", ...]}``）；
- 行级命中：品牌 token 占该行正文（去空白标点）≥ ``LOGO_TEXT_MIN_SHARE``，
  且不是 ``@`` 句柄 / 「代言人」「官网」「详情」等引流文案；
- 锁定区：从品牌行出发，吸收同带、水平间距 ≤ ``LOGO_LOCKUP_GROW_RATIO`` × 行高、
  且高度 ≥ ``LOGO_LOCKUP_MIN_HEIGHT_RATIO`` × 种子行高的相邻 OCR 行（小字号 Slogan
  不并入），再向上/下扩 ``LOGO_TEXT_EXPAND_UP`` / ``_DOWN`` 倍行高。

规则在 17 条代理集上标定：命中 12/23 个 logo 真值、误报 1（未命中主因是纯图形标，
OCR 读不到字）。未命中阈值时一律退回普通文字元素，不影响原有链路。
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from app.config import settings

# 常见品牌与别名。只做「是不是品牌词」的判断，不承担商标注册信息（那在 brands.json）。
SEED_BRANDS: dict[str, list[str]] = {
    "京东": ["京东", "JD"],
    "迪桑特": ["迪桑特", "DESCENTE"],
    "Columbia": ["Columbia"],
    "方太": ["方太", "FOTILE"],
    "芝华仕": ["芝华仕", "CHEERS"],
    "极壳": ["极壳"],
    "Panasonic": ["Panasonic", "松下"],
    "MINISO": ["MINISO", "名创优品"],
    "华为": ["华为", "HUAWEI"],
    "小米": ["小米", "Xiaomi"],
    "美团": ["美团"],
    "霸王茶姬": ["霸王茶姬", "CHAGEE"],
    "安踏": ["安踏", "ANTA"],
    "李宁": ["李宁", "LI-NING"],
    "特步": ["特步", "XTEP"],
    "波司登": ["波司登", "BOSIDENG"],
    "优衣库": ["优衣库", "UNIQLO"],
    "无印良品": ["无印良品", "MUJI"],
    "ZARA": ["ZARA"],
    "宜家": ["宜家", "IKEA"],
    "OPPO": ["OPPO"],
    "vivo": ["vivo"],
    "Nike": ["Nike", "耐克"],
    "adidas": ["adidas", "阿迪达斯"],
    "Apple": ["Apple", "苹果"],
    "兰蔻": ["兰蔻", "LANCOME"],
    "欧莱雅": ["欧莱雅", "L'OREAL"],
    "雅诗兰黛": ["雅诗兰黛", "ESTEE LAUDER"],
    "可口可乐": ["可口可乐", "Coca-Cola"],
    "麦当劳": ["麦当劳", "McDonald's"],
    "肯德基": ["肯德基", "KFC"],
    "星巴克": ["星巴克", "Starbucks"],
    "瑞幸": ["瑞幸", "luckin"],
    "喜茶": ["喜茶", "HEYTEA"],
    "蜜雪冰城": ["蜜雪冰城", "MIXUE"],
    "伊利": ["伊利"],
    "蒙牛": ["蒙牛"],
    "海尔": ["海尔", "Haier"],
    "美的": ["美的", "Midea"],
    "格力": ["格力", "GREE"],
    "比亚迪": ["比亚迪", "BYD"],
    "奇瑞": ["奇瑞", "CHERY", "Chery"],
    "瑞虎": ["瑞虎", "TIGGO", "Tiggo"],
    "特斯拉": ["特斯拉", "Tesla"],
    "蔚来": ["蔚来", "NIO"],
    "小鹏": ["小鹏", "XPENG"],
    "宝马": ["宝马", "BMW"],
    "奔驰": ["奔驰", "Mercedes-Benz"],
    "奥迪": ["奥迪", "Audi"],
    "大众": ["大众", "Volkswagen"],
    "丰田": ["丰田", "Toyota"],
    "本田": ["本田", "Honda"],
    "索尼": ["索尼", "SONY"],
    "三星": ["三星", "SAMSUNG"],
    "联想": ["联想", "Lenovo"],
    "泡泡玛特": ["泡泡玛特", "POP MART"],
    "老凤祥": ["老凤祥"],
    "周大福": ["周大福"],
}

# 句柄、引流与免责文案：即使含品牌 token 也不升级为 logo
EXCLUDED_MARKERS = (
    "@",
    "代言人",
    "官网",
    "详情",
    "搜索",
    "链接",
    "关注",
    "账号",
    "抖音",
    "微博",
    "小红书",
    "微信",
)
_LATIN_RE = re.compile(r"[A-Za-z0-9 .'&+-]+")


def alnum_len(text: str) -> int:
    """正文长度：去掉空白与标点后的字符数（中英文均按 1 计）。"""
    return len(re.sub(r"[\s\W_]+", "", text))


def is_excluded(text: str) -> bool:
    lowered = text.lower()
    if lowered.startswith("http") or "://" in lowered:
        return True
    return any(marker in text for marker in EXCLUDED_MARKERS)


def _extra_aliases(path_text: str, mtime: float) -> dict[str, list[str]]:
    if not path_text:
        return {}
    path = Path(path_text)
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    merged: dict[str, list[str]] = {}
    for item in payload.get("brands") or []:
        if isinstance(item, dict) and item.get("mark"):
            merged[str(item["mark"])] = [str(a) for a in item.get("aliases") or []]
    for brand, aliases in payload.items():
        if brand in {"brands", "schema", "meta"}:
            continue
        if isinstance(aliases, list):
            merged.setdefault(str(brand), []).extend(str(a) for a in aliases)
    return merged


@lru_cache(maxsize=4)
def _lexicon(path_text: str, _mtime: float) -> tuple[tuple[str, str, bool], ...]:
    """返回 ((alias, canonical_brand, is_latin), ...)，按别名长度降序。"""
    brands: dict[str, list[str]] = {key: list(value) for key, value in SEED_BRANDS.items()}
    for brand, aliases in _extra_aliases(path_text, _mtime).items():
        brands.setdefault(brand, []).extend(aliases)
    entries: list[tuple[str, str, bool]] = []
    seen: set[tuple[str, str]] = set()
    for brand, aliases in brands.items():
        for alias in [brand, *aliases]:
            alias = str(alias).strip()
            if len(alias) < 2:
                continue
            key = (alias.lower(), brand)
            if key in seen:
                continue
            seen.add(key)
            entries.append((alias, brand, bool(_LATIN_RE.fullmatch(alias))))
    entries.sort(key=lambda item: len(item[0]), reverse=True)
    return tuple(entries)


def lexicon() -> tuple[tuple[str, str, bool], ...]:
    path_text = str(settings.logo_brand_lexicon or "")
    try:
        mtime = Path(path_text).stat().st_mtime if path_text else 0.0
    except OSError:
        mtime = 0.0
    return _lexicon(path_text, mtime)


def match_brand(text: str) -> tuple[str | None, int, str]:
    """在文本里找最长品牌别名，返回 (品牌, 命中长度, 别名)。"""
    if not text:
        return None, 0, ""
    lowered = text.lower()
    best: tuple[str | None, int, str] = (None, 0, "")
    for alias, brand, is_latin in lexicon():
        if is_latin:
            pattern = (
                r"(?<![A-Za-z0-9])" + re.escape(alias.lower()) + r"(?![A-Za-z0-9])"
            )
            found = re.search(pattern, lowered)
            length = len(alias) if found else 0
        else:
            length = len(alias) if alias in text else 0
        if length > best[1]:
            best = (brand, length, alias)
    return best


_LEADING_JUNK = re.compile(r"^[^\w一-鿿]+")


def position_ok(text: str, alias: str) -> bool:
    """品牌词是否在行首或行尾：广告语中间顺带提到品牌不算 logo。"""
    cleaned = _LEADING_JUNK.sub("", text).lower()
    probe = alias.lower()
    return cleaned.startswith(probe) or cleaned.endswith(probe)


def qualified(
    text: str, matched_len: int, alias: str, min_share: float
) -> tuple[bool, float]:
    """行级闸门：品牌词占正文 ≥ min_share，且（占比 ≥0.5 或位于行首/行尾）。"""
    if not text or is_excluded(text):
        return False, 0.0
    share = matched_len / max(1, alnum_len(text))
    if share < min_share:
        return False, share
    if share < 0.5 and not position_ok(text, alias):
        return False, share
    return True, share


def brand_line(text: str, min_share: float) -> tuple[str | None, float]:
    """判断 OCR 行是否品牌行，返回 (品牌, 占比)。"""
    brand, matched, alias = match_brand(text)
    if not brand:
        return None, 0.0
    ok, share = qualified(text, matched, alias, min_share)
    return (brand if ok else None), share


def _union(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> tuple[float, float, float, float]:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))


def grow_lockup(
    seed: tuple[float, float, float, float],
    boxes: list[tuple[float, float, float, float]],
    gap_ratio: float,
    min_height_ratio: float = 0.70,
) -> tuple[float, float, float, float]:
    """从品牌行出发吸收同带相邻 OCR 行：垂直重叠 ≥50%、水平间距 ≤ gap_ratio×行高，
    且高度不低于种子行的 ``min_height_ratio``（避免把字号更小的 Slogan 并进 logo）。"""
    current = seed
    seed_height = max(0.0, seed[3] - seed[1])
    changed = True
    while changed:
        changed = False
        for other in boxes:
            if other == current:
                continue
            if (
                current[0] <= other[0]
                and current[1] <= other[1]
                and current[2] >= other[2]
                and current[3] >= other[3]
            ):
                continue
            height = min(current[3] - current[1], other[3] - other[1])
            y_overlap = min(current[3], other[3]) - max(current[1], other[1])
            if height <= 0 or y_overlap < 0.5 * height:
                continue
            if seed_height > 0 and other[3] - other[1] < min_height_ratio * seed_height:
                continue
            gap = max(other[0] - current[2], current[0] - other[2])
            limit = gap_ratio * max(current[3] - current[1], other[3] - other[1])
            if gap > limit:
                continue
            current = _union(current, other)
            changed = True
    return current


def expand_lockup(
    bbox: tuple[float, float, float, float], up: float, down: float
) -> tuple[float, float, float, float]:
    """向上下扩行高的倍数，把品牌字上方的图形（如 11.11）纳入锁定区。"""
    x1, y1, x2, y2 = bbox
    height = y2 - y1
    return (
        max(0.0, x1),
        max(0.0, y1 - up * height),
        min(1.0, x2),
        min(1.0, y2 + down * height),
    )
