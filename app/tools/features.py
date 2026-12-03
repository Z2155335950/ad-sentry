"""ORB 局部特征复核：验证图搜命中的缩略图与查询图是否是同一张图。

输入是查询图（整帧或元素裁剪）和匹配自带的 `thumbnail` / `image` URL：
安全抓取缩略图 → ORB 关键点 + BFMatcher ratio test → RANSAC 单应性 → 内点数/内点率。

定级规则是「只升级、不下调」：
- 内点 ≥30 且内点率 ≥30% → `full`，相似度至少 0.90，note「判定同图」；
- 内点 ≥12 且内点率 ≥15% → `partial`，相似度至少 0.80；
- 其余只写 note，不改等级，供人工复核。

抓取是可选外部访问（默认 off），缩略图按 URL 哈希缓存在 ``ORB_CACHE_DIR``，
重复演示不再联网。任何单条失败都静默跳过，不影响图搜主链路。
"""

from __future__ import annotations

import hashlib
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import cv2
import numpy as np
from PIL import Image

from app.config import settings
from app.tools import fetch

logger = logging.getLogger(__name__)

MAX_SIDE = 800
FULL_INLIERS = 30
FULL_RATIO = 0.30
PARTIAL_INLIERS = 12
PARTIAL_RATIO = 0.15
MATCH_RATIO = 0.75


def enabled() -> bool:
    return bool(settings.orb_verify)


def _resize_array(image: Image.Image) -> np.ndarray:
    width, height = image.size
    longest = max(width, height)
    if longest > MAX_SIDE:
        scale = MAX_SIDE / longest
        image = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    return np.array(image)


def _gray_from_path(path: str | Path) -> np.ndarray | None:
    try:
        with Image.open(path) as raw:
            return _resize_array(raw.convert("L"))
    except Exception as exc:
        logger.debug("ORB 查询图读取失败 %s: %s", path, exc)
        return None


def _gray_from_bytes(data: bytes) -> np.ndarray | None:
    try:
        with Image.open(BytesIO(data)) as raw:
            return _resize_array(raw.convert("L"))
    except Exception as exc:
        logger.debug("ORB 缩略图解码失败: %s", exc)
        return None


def query_array(path: str | Path) -> np.ndarray | None:
    """查询图转灰度数组（官网文本通道复用同一套 ORB 预处理）。"""
    return _gray_from_path(path)


def load_candidate(url: str, *, timeout: float = 4.0) -> bytes:
    """抓取候选图并按 URL 哈希缓存（复用 ORB 抓取与 SSRF 防护）。"""
    return _load_candidate(url, timeout)


def candidate_array(data: bytes) -> np.ndarray | None:
    return _gray_from_bytes(data)


def compare(query: np.ndarray, candidate: np.ndarray) -> dict:
    """返回 {status, inliers, good, ratio}；不抛异常，特征不足如实返回。"""
    try:
        orb = cv2.ORB_create(nfeatures=600)
        key_q, des_q = orb.detectAndCompute(query, None)
        key_c, des_c = orb.detectAndCompute(candidate, None)
    except Exception as exc:
        logger.debug("ORB 计算失败: %s", exc)
        return {"status": "error", "inliers": 0, "good": 0, "ratio": 0.0}
    if des_q is None or des_c is None or len(key_q) < 8 or len(key_c) < 8:
        return {"status": "insufficient_features", "inliers": 0, "good": 0, "ratio": 0.0}

    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    good = [
        pair[0]
        for pair in matcher.knnMatch(des_q, des_c, k=2)
        if len(pair) == 2 and pair[0].distance < MATCH_RATIO * pair[1].distance
    ]
    if len(good) < 8:
        return {"status": "no_matches", "inliers": 0, "good": len(good), "ratio": 0.0}

    source = np.float32([key_q[match.queryIdx].pt for match in good]).reshape(-1, 1, 2)
    target = np.float32([key_c[match.trainIdx].pt for match in good]).reshape(-1, 1, 2)
    _matrix, mask = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
    inliers = int(mask.sum()) if mask is not None else 0
    ratio = inliers / len(good)
    return {
        "status": "ok",
        "inliers": inliers,
        "good": len(good),
        "ratio": round(ratio, 3),
    }


def match_visualization(
    query_path: str | Path, data: bytes, *, max_points: int = 50
) -> np.ndarray | None:
    """ORB 内点连线图：查询图（左）与候选图（右）并排，连 RANSAC 内点。

    只画通过单应性验证的内点，便于人工复核「相似是否可信」；特征不足或
    找不到内点时返回 None，由调用方给出「无法可视化」提示。
    """
    query = _gray_from_path(query_path)
    candidate = _gray_from_bytes(data)
    if query is None or candidate is None:
        return None
    try:
        orb = cv2.ORB_create(nfeatures=600)
        key_q, des_q = orb.detectAndCompute(query, None)
        key_c, des_c = orb.detectAndCompute(candidate, None)
        if des_q is None or des_c is None or len(key_q) < 8 or len(key_c) < 8:
            return None
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        good = [
            pair[0]
            for pair in matcher.knnMatch(des_q, des_c, k=2)
            if len(pair) == 2 and pair[0].distance < MATCH_RATIO * pair[1].distance
        ]
        if len(good) < 4:
            return None
        source = np.float32([key_q[match.queryIdx].pt for match in good]).reshape(-1, 1, 2)
        target = np.float32([key_c[match.trainIdx].pt for match in good]).reshape(-1, 1, 2)
        _matrix, mask = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
        if mask is None:
            return None
        inliers = [
            match
            for match, keep in zip(good, mask.ravel().tolist(), strict=False)
            if keep
        ]
        if not inliers:
            return None
        return cv2.drawMatches(
            query,
            key_q,
            candidate,
            key_c,
            inliers[:max_points],
            None,
            matchColor=(40, 160, 90),
            singlePointColor=(120, 120, 120),
            flags=cv2.DrawMatchesFlags_NOT_DRAW_SINGLE_POINTS,
        )
    except Exception as exc:
        logger.debug("ORB 连线图生成失败: %s", exc)
        return None


def _annotate(match: dict, result: dict) -> bool:
    inliers = int(result["inliers"])
    good = int(result["good"])
    ratio = float(result["ratio"])
    note = f"ORB 复核：内点 {inliers}/{good}（{ratio:.0%}）"
    upgraded = False
    if inliers >= FULL_INLIERS and ratio >= FULL_RATIO:
        if match.get("match_type") != "full":
            match["match_type"] = "full"
            upgraded = True
        match["similarity"] = max(float(match.get("similarity") or 0.0), 0.90)
        note += "，判定同图"
    elif inliers >= PARTIAL_INLIERS and ratio >= PARTIAL_RATIO:
        if match.get("match_type") not in {"full", "partial"}:
            match["match_type"] = "partial"
            upgraded = True
        match["similarity"] = max(float(match.get("similarity") or 0.0), 0.80)
        note += "，判定部分同图"
    else:
        note += "，未达同图阈值"
    existing = str(match.get("note") or "").strip()
    match["note"] = f"{existing}；{note}" if existing else note
    match["orb"] = {"inliers": inliers, "good": good, "ratio": round(ratio, 3)}
    return upgraded


def _thumbnail_url(match: dict) -> str:
    # 原图优先；thumbnail 常是 Google 代理（gstatic），部分网络不可达
    return str(match.get("image") or match.get("thumbnail") or "").strip()


def _candidate_urls(match: dict) -> list[str]:
    urls: list[str] = []
    for key in ("image", "thumbnail"):
        url = str(match.get(key) or "").strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def _is_google_proxy(url: str) -> bool:
    # gstatic / googleusercontent 在国内网络经常不可达，直接走来源页抽图
    host = url.split("/", 3)[2].lower() if "://" in url else ""
    return host.endswith("gstatic.com") or host.endswith("googleusercontent.com")


def _load_match_image(
    match: dict,
    timeout: float,
    *,
    page_fallback: bool = False,
    page_images: int = 2,
) -> tuple[bytes, str]:
    """按 image → thumbnail → 来源页抽图 顺序尝试；返回 (图片, 解析出的来源页)。

    直接抓到图片时第二项为空；只有走来源页兜底时才返回页面最终 URL，供调用方
    把 ``google.com/goto`` 这类跳转链接替换成真实来源页。
    """
    last: Exception | None = None
    for url in _candidate_urls(match):
        if _is_google_proxy(url):
            continue
        try:
            return _load_candidate(url, timeout), ""
        except Exception as exc:  # noqa: BLE001 - 换下一个 URL
            last = exc
    if page_fallback:
        page = str(match.get("url") or "").strip()
        if page.startswith(("http://", "https://")):
            try:
                from app.tools import official_site  # 局部导入避免模块循环

                html, final_url = fetch.fetch_text(page, timeout=timeout)
                for url in official_site.extract_image_urls(
                    html, final_url, limit=max(1, page_images)
                ):
                    try:
                        return _load_candidate(url, timeout), final_url
                    except Exception as exc:  # noqa: BLE001 - 换下一张
                        last = exc
            except Exception as exc:  # noqa: BLE001 - 页面抓取失败
                last = exc
    if last is not None:
        raise last
    raise ValueError("candidate has no image url")


def attribute_to_queries(
    queries: dict[int, str | Path],
    matches: list[dict],
    *,
    candidate_limit: int = 8,
    top_per_query: int = 3,
    fetch_timeout: float = 4.0,
) -> dict[int, list[dict]]:
    """整图反查候选 → 本地 ORB 归属到元素裁剪（附录 C 快速模式）。

    候选图按 URL 去重后并发抓取一次，ORB 描述子只算一次；每个元素裁剪与候选
    做 ratio test + RANSAC 单应性，达到 partial 阈值才归属。返回
    ``{query_key: [归属 match, ...]}``，match 已带 ORB 内点与升级后的
    match_type / similarity（full ≥0.90、partial ≥0.80）。

    不依赖 ``ORB_VERIFY`` 开关：快速模式本身就靠这条链路把整图来源落到元素。
    """
    if not queries or not matches:
        return {}
    targets: list[dict] = []
    seen_urls: set[str] = set()
    weak = {"similar", "visually_similar"}
    domain_rank = {
        "stock": 0,
        "free_stock": 1,
        "official": 1,
        "ecommerce": 2,
        "news": 3,
        "social": 4,
        "blog": 5,
        "unknown": 6,
    }
    ordered = sorted(
        (match for match in matches if isinstance(match, dict)),
        key=lambda match: (
            0 if str(match.get("match_type") or "").lower() not in weak else 1,
            domain_rank.get(str(match.get("domain_kind") or "unknown"), 6),
        ),
    )
    for match in ordered:
        key = _thumbnail_url(match)
        if not key or key in seen_urls:
            continue
        seen_urls.add(key)
        targets.append(match)
        if len(targets) >= max(0, int(candidate_limit)):
            break
    if not targets:
        return {}

    loaded: list[tuple[dict, np.ndarray, str]] = []
    page_limit = max(0, int(settings.element_fast_page_fallback))
    page_images = max(1, int(settings.element_fast_page_images))
    with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
        futures = {
            pool.submit(
                _load_match_image,
                match,
                fetch_timeout,
                page_fallback=index < page_limit,
                page_images=page_images,
            ): match
            for index, match in enumerate(targets)
        }
        for future in as_completed(futures):
            try:
                data, resolved = future.result()
            except Exception as exc:  # noqa: BLE001 - 单条候选抓取失败跳过
                logger.debug("快速模式候选图抓取失败: %s", exc)
                continue
            gray = _gray_from_bytes(data)
            if gray is not None:
                loaded.append((futures[future], gray, resolved))
    if not loaded:
        return {}

    orb = cv2.ORB_create(nfeatures=600)
    candidate_features: list[tuple[dict, np.ndarray, np.ndarray, str]] = []
    for match, gray, resolved in loaded:
        keypoints, descriptors = orb.detectAndCompute(gray, None)
        if descriptors is not None and keypoints is not None and len(keypoints) >= 8:
            candidate_features.append((match, keypoints, descriptors, resolved))
    if not candidate_features:
        return {}

    matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
    result: dict[int, list[dict]] = {}
    for key, path in queries.items():
        query_gray = _gray_from_path(path)
        if query_gray is None:
            continue
        key_q, des_q = orb.detectAndCompute(query_gray, None)
        if des_q is None or key_q is None or len(key_q) < 8:
            continue
        hits: list[dict] = []
        for match, key_c, des_c, resolved in candidate_features:
            pairs = matcher.knnMatch(des_q, des_c, k=2)
            good = [
                pair[0]
                for pair in pairs
                if len(pair) == 2 and pair[0].distance < MATCH_RATIO * pair[1].distance
            ]
            if len(good) < 8:
                continue
            source = np.float32([key_q[m.queryIdx].pt for m in good]).reshape(-1, 1, 2)
            target = np.float32([key_c[m.trainIdx].pt for m in good]).reshape(-1, 1, 2)
            _matrix, mask = cv2.findHomography(source, target, cv2.RANSAC, 3.0)
            inliers = int(mask.sum()) if mask is not None else 0
            ratio = inliers / len(good)
            if inliers < PARTIAL_INLIERS or ratio < PARTIAL_RATIO:
                continue
            stats = {
                "status": "ok",
                "inliers": inliers,
                "good": len(good),
                "ratio": round(ratio, 3),
            }
            copy = dict(match)
            if resolved:
                host = (urlsplit(str(copy.get("url") or "")).hostname or "").lower()
                if host.endswith("google.com"):
                    from app.tools import websearch  # 局部导入避免模块循环

                    copy["url"] = resolved
                    copy["domain_kind"] = websearch.classify_domain(resolved)
            _annotate(copy, stats)
            note = str(copy.get("note") or "")
            copy["note"] = f"整图候选归属；{note}" if note else "整图候选归属"
            hits.append(copy)
        if hits:
            hits.sort(
                key=lambda item: (
                    -int(item["orb"]["inliers"]),
                    -float(item["orb"]["ratio"]),
                )
            )
            result[key] = hits[: max(1, int(top_per_query))]
    if result:
        _resolve_goto_urls(result, fetch_timeout)
    return result


def _resolve_goto_urls(
    attributed: dict[int, list[dict]], timeout: float
) -> None:
    """把归属命中里的 google.com/goto 跳转换成来源页最终 URL（最多 3 条）。"""
    from app.tools import websearch  # 局部导入避免模块循环

    pending = [
        url
        for url in {
            str(item.get("url") or "")
            for hits in attributed.values()
            for item in hits
            if "google.com/goto" in str(item.get("url") or "")
        }
    ][:3]
    if not pending:
        return
    resolved: dict[str, str] = {}
    for url in pending:
        try:
            _html, final_url = fetch.fetch_text(url, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 解析失败保留原链接
            logger.debug("goto 解析失败 %s: %s", url[:80], exc)
            continue
        if final_url and final_url != url:
            resolved[url] = final_url
    for hits in attributed.values():
        for item in hits:
            final_url = resolved.get(str(item.get("url") or ""))
            if final_url:
                item["url"] = final_url
                item["domain_kind"] = websearch.classify_domain(final_url)


def _cache_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    return Path(settings.orb_cache_dir) / f"{digest}.img"


def _load_candidate(url: str, timeout: float) -> bytes:
    cached = _cache_path(url)
    if cached.is_file():
        return cached.read_bytes()
    data = fetch.fetch_image_bytes(url, timeout=timeout)
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_bytes(data)
    return data


def _verify_one(query: np.ndarray, match: dict, timeout: float) -> bool:
    url = _thumbnail_url(match)
    if not url:
        return False
    try:
        data = _load_candidate(url, timeout)
    except Exception as exc:
        logger.debug("ORB 缩略图抓取失败 %s: %s", url[:80], exc)
        return False
    candidate = _gray_from_bytes(data)
    if candidate is None:
        return False
    result = compare(query, candidate)
    if result["status"] != "ok":
        return False
    _annotate(match, result)
    return True


def verify_matches(
    query_path: str | Path,
    matches: list[dict],
    *,
    top_k: int | None = None,
    timeout: float | None = None,
) -> dict:
    """对 Top-N 命中的缩略图做 ORB 复核；失败静默跳过，返回统计。"""
    if not enabled() or not matches:
        return {"enabled": enabled(), "attempted": 0, "verified": 0, "upgraded": 0}
    limit = settings.orb_verify_max_matches if top_k is None else top_k
    fetch_timeout = (
        settings.orb_verify_fetch_timeout if timeout is None else timeout
    )
    query = _gray_from_path(query_path)
    if query is None:
        return {"enabled": True, "attempted": 0, "verified": 0, "upgraded": 0}

    targets = [
        match
        for match in matches
        if isinstance(match, dict) and _thumbnail_url(match)
    ][: max(0, int(limit))]
    if not targets:
        return {"enabled": True, "attempted": 0, "verified": 0, "upgraded": 0}

    verified = 0
    upgraded = 0
    with ThreadPoolExecutor(max_workers=min(3, len(targets))) as pool:
        before = {id(match): match.get("match_type") for match in targets}
        futures = {
            pool.submit(_verify_one, query, match, fetch_timeout): match
            for match in targets
        }
        for future in as_completed(futures):
            try:
                ok = future.result()
            except Exception as exc:  # 单条失败不影响其他候选
                logger.debug("ORB 复核异常: %s", exc)
                ok = False
            if ok:
                verified += 1
                if futures[future].get("match_type") != before[id(futures[future])]:
                    upgraded += 1
    return {
        "enabled": True,
        "attempted": len(targets),
        "verified": verified,
        "upgraded": upgraded,
    }
