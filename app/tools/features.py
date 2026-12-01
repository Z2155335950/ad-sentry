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
