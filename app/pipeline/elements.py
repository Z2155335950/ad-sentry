"""素材元素拆分与逐元素反查（FDE-01）。

把一张合成广告图拆成独立元素：产品主体、背景、人物、logo、水印/文字与装饰元素；
每个元素单独裁剪落盘，并对裁剪图做一次反向图搜。拆分是启发式组合，不依赖重型分割模型；
可选 BiRefNet 抠图（``app/pipeline/matting.py``）在模型文件存在时替换前景分割：

- 前景/背景：可选 BiRefNet 前景概率 → 多 seed GrabCut，背景 inpaint；
- 自动边界：GrabCut / 连通域 mask 取轮廓，另存归一化多边形与 alpha 抠图；
- 人物：本地 Haar 人脸检测 + 全身级联 + OpenCV HOG 行人提案（``element_person_hog``，
  默认开启），补并排人物被连通域并块、侧脸/背影检测不到脸的情况；
- logo：复用工具层 logo 信号的 bbox；
- 水印/文字：OCR 行 + 水印关键词；
- 装饰元素：高饱和连通区域，避开已识别元素。
- 可选 CLIP 类型纠正（``element_clip_kind_mode``）：复用 logo 视觉模型，把产品/装饰/
  其他组件在 logo/product/decoration 里重新归类，不改框、不新增元素。
- 可选千问 VL 语义提案（``element_vlm_mode``）：大模型看图输出人物/产品/纯图形 logo
  等语义框，supplement 模式只补启发式没覆盖的区域，框仍走 GrabCut 出轮廓；默认 off，
  默认只回放已录制样例（``app/tools/qwen_vl.py``），不联网、不耗 token。

元素级检索只跟随 ``IMAGE_SEARCH_PROVIDER``：``local_library`` 走本地 pHash 图库，
``google`` 走 Google Vision；没有元素级 mock fixture，所以 mock 模式如实返回不可用，
不伪造命中。人工新增/修正的框由 ``add_manual`` / ``update_element`` 写入。
"""

from __future__ import annotations

import logging
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy import delete
from sqlmodel import Session, select

from app.config import settings
from app.models import (
    ELEMENT_KIND_LABELS,
    Asset,
    Element,
    ElementKind,
    ElementMatch,
    ElementOutline,
    Evidence,
    Finding,
    MediaType,
    utcnow,
)
from app.pipeline import (
    element_risk,
    extract,
    fastsam,
    ffmpeg,
    logo_clip,
    logo_text,
    matting,
    planner,
)
from app.tools import (
    brand_domains,
    celebrity,
    features,
    imagelib,
    noise_domains,
    qwen_vl,
    trademark,
    websearch,
)
from app.tools.base import ToolRuntime, file_sha256, image_search_provider

logger = logging.getLogger(__name__)

Component = tuple[tuple[float, float, float, float], Any, int]
SIMILARITY_BY_MATCH = {
    "full": 0.95,
    "partial": 0.80,
    "page": 0.65,
    "similar": 0.50,
    "visually_similar": 0.50,
}
WATERMARK_RE = re.compile(
    r"(©|copyright|watermark|水印|AI\s*生成|AI[- ]?generated|shutterstock|gettyimages|"
    r"getty|视觉中国|vcg|adobe\s*stock|dreamstime|123rf|alamy|depositphotos|demo)",
    re.IGNORECASE,
)
# 社媒账号、域名、角标常出现在图片边角，OCR 只读到文字，不会带 © 等关键词。
WATERMARK_HANDLE_RE = re.compile(
    r"(^\s*@|\.com\b|\.cn\b|\.net\b|\.org\b)",
    re.IGNORECASE,
)


def is_watermark_text(text: str) -> bool:
    """OCR 行是否更像水印/账号/域名，而不是广告正文。"""
    return bool(WATERMARK_RE.search(text) or WATERMARK_HANDLE_RE.search(text))
KIND_LIMITS = {
    ElementKind.product.value: 2,
    ElementKind.background.value: 1,
    ElementKind.person.value: 4,
    ElementKind.logo.value: 3,
    ElementKind.watermark.value: 4,
    ElementKind.text.value: 6,
    ElementKind.decoration.value: 4,
    ElementKind.other.value: 2,
}
KIND_ORDER = {
    ElementKind.product.value: 0,
    ElementKind.person.value: 1,
    ElementKind.logo.value: 2,
    ElementKind.watermark.value: 3,
    ElementKind.text.value: 4,
    ElementKind.decoration.value: 5,
    ElementKind.background.value: 6,
    ElementKind.other.value: 7,
}

# 拆分输出清理：页面/评分只看清理后的元素；人工元素不参与。
# 类型上限沿用生成阶段的 KIND_LIMITS，避免为了观感误删真文字/真装饰、伤召回；
# 观感问题主要由元素页精简视图折叠文字/装饰解决。
CLEANUP_KIND_LIMITS = dict(KIND_LIMITS)
CLEANUP_DEDUPE_IOU = 0.80
CLEANUP_MAX_LOGO_AREA = 0.25
CLEANUP_MAX_DECORATION_AREA = 0.60

_ASSET_LOCKS: dict[int, threading.Lock] = {}
_ASSET_LOCKS_GUARD = threading.Lock()


def _asset_lock(asset_id: int) -> threading.Lock:
    """同一素材的拆分串行化，避免元素页与 worker 各拆一次写出重复元素。"""
    with _ASSET_LOCKS_GUARD:
        return _ASSET_LOCKS.setdefault(int(asset_id), threading.Lock())


@dataclass
class ElementCandidate:
    kind: str
    bbox: tuple[float, float, float, float]
    label: str
    confidence: float | None
    source: str
    image: Image.Image | None = None
    # 自动边界：归一化多边形 + 透明底裁剪图（产品/人物/装饰/背景）
    outline: list[tuple[float, float]] | None = None
    cutout: Image.Image | None = None
    outline_method: str = "rect"


def parse_bbox(value) -> tuple[float, float, float, float] | None:
    """把逗号字符串 / 四元列表收敛为归一化 (x1,y1,x2,y2)，非法返回 None。"""
    if value is None:
        return None
    try:
        if isinstance(value, str):
            parts = [float(part) for part in value.replace(";", ",").split(",")]
        else:
            parts = [float(part) for part in value]
    except (TypeError, ValueError):
        return None
    if len(parts) != 4:
        return None
    x1, y1, x2, y2 = parts
    x1, x2 = sorted((x1, x2))
    y1, y2 = sorted((y1, y2))
    x1, y1 = max(0.0, min(1.0, x1)), max(0.0, min(1.0, y1))
    x2, y2 = max(0.0, min(1.0, x2)), max(0.0, min(1.0, y2))
    if x2 - x1 < 0.002 or y2 - y1 < 0.002:
        return None
    return (round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4))


def format_bbox(bbox: tuple[float, float, float, float]) -> str:
    return ",".join(f"{part:.4f}" for part in bbox)


def normalize_kind(value: str) -> str | None:
    try:
        return ElementKind(str(value).strip().lower()).value
    except ValueError:
        return None


def _iou(left: tuple[float, float, float, float], right) -> float:
    other = parse_bbox(right)
    if other is None:
        return 0.0
    x1 = max(left[0], other[0])
    y1 = max(left[1], other[1])
    x2 = min(left[2], other[2])
    y2 = min(left[3], other[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    intersection = (x2 - x1) * (y2 - y1)
    union = (
        (left[2] - left[0]) * (left[3] - left[1])
        + (other[2] - other[0]) * (other[3] - other[1])
        - intersection
    )
    return intersection / union if union > 0 else 0.0


def _box_area(bbox: tuple[float, float, float, float]) -> float:
    return max(0.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))


def _expand(
    bbox: tuple[float, float, float, float], pad: float
) -> tuple[float, float, float, float]:
    x1, y1, x2, y2 = bbox
    dx, dy = (x2 - x1) * pad, (y2 - y1) * pad
    return parse_bbox((x1 - dx, y1 - dy, x2 + dx, y2 + dy)) or bbox


def _contains_box(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    ratio: float = 0.8,
) -> bool:
    """inner 的中心落在 outer 内，或 inner 的大部分面积被 outer 覆盖。"""
    cx = (inner[0] + inner[2]) / 2
    cy = (inner[1] + inner[3]) / 2
    center_inside = outer[0] <= cx <= outer[2] and outer[1] <= cy <= outer[3]
    if center_inside:
        return True
    x1 = max(outer[0], inner[0])
    y1 = max(outer[1], inner[1])
    x2 = min(outer[2], inner[2])
    y2 = min(outer[3], inner[3])
    if x2 <= x1 or y2 <= y1:
        return False
    inter = (x2 - x1) * (y2 - y1)
    area = max(1e-6, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return inter / area >= ratio


def _overlaps_boxes(
    bbox: tuple[float, float, float, float],
    boxes: list[tuple[float, float, float, float]],
    *,
    iou: float = 0.2,
    contains: bool = True,
) -> bool:
    bbox_area = max(
        1e-6, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
    )
    for other in boxes:
        if _iou(bbox, other) > iou:
            return True
        if not contains:
            continue
        other_area = max(
            1e-6, (other[2] - other[0]) * (other[3] - other[1])
        )
        # 只有「小框落在大框里」才算包含；避免大组件中心恰好落在小文字框里被误杀。
        if bbox_area <= other_area * 1.5 and _contains_box(other, bbox):
            return True
    return False


def _component_core_std(image: Image.Image, mask) -> float:
    """腐蚀 mask 后只统计内部像素；避免边缘/背景把纯色图形的高标准差带进来。"""
    try:
        import cv2
        import numpy as np

        arr = np.array(image.convert("RGB"))
        core = cv2.erode(mask, np.ones((9, 9), np.uint8))
        pixels = arr[core > 0] if (core > 0).any() else arr[mask > 0]
        if pixels.size == 0:
            return 0.0
        return float(pixels.reshape(-1, 3).std(axis=0).mean())
    except Exception:
        return 255.0


def _component_edge_density(image: Image.Image, mask) -> float:
    """mask 内 Canny 边缘占比；纯色矩形/椭圆内部几乎没有边缘。"""
    try:
        import cv2
        import numpy as np

        arr = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 60, 160)
        selected = mask > 0
        if not selected.any():
            return 1.0
        return float((edges[selected] > 0).mean())
    except Exception:
        return 1.0


def _component_is_flat(image: Image.Image, mask) -> bool:
    """判断组件是否像纯色装饰图形：内部几乎无纹理或边缘极少。

    产品照片（瓶子、海报、人物）内部有标签/阴影/纹理，core std 与边缘密度都更高；
    纯色矩形/椭圆 core std 接近 0，边缘密度也低。阈值保守，避免把真实产品误判为装饰。
    """
    return _component_core_std(image, mask) < 5.0 or _component_edge_density(
        image, mask
    ) < 0.022


def _load_image(path: str | Path) -> Image.Image:
    with Image.open(path) as image:
        return image.convert("RGB").copy()


def _crop(image: Image.Image, bbox: tuple[float, float, float, float]) -> Image.Image:
    width, height = image.size
    x1, y1, x2, y2 = bbox
    left = max(0, min(width - 1, int(x1 * width)))
    top = max(0, min(height - 1, int(y1 * height)))
    right = max(left + 1, min(width, int(x2 * width)))
    bottom = max(top + 1, min(height, int(y2 * height)))
    return image.crop((left, top, right, bottom))


def _seed_boxes(
    ocr_lines: list[dict] | None,
    signals: list[dict] | None,
    face_boxes: list[str] | None,
) -> list[tuple[float, float, float, float]]:
    """从 logo / 人脸框收集 GrabCut 前景种子。

    OCR 文字框不参与前景种子：文字是独立元素，作为种子会把产品/海报切碎；
    文字/水印/logo 仍由 OCR 单独生成候选，并在候选去重时避开前景组件。
    """
    seeds: list[tuple[float, float, float, float]] = []
    for signal in signals or []:
        if signal.get("category") not in {"logo", "celebrity"}:
            continue
        for evidence in signal.get("evidence") or []:
            bbox = parse_bbox(evidence.get("bbox"))
            if bbox is not None:
                seeds.append(_expand(bbox, 0.05))
    for value in face_boxes or []:
        bbox = parse_bbox(value)
        if bbox is not None:
            seeds.append(_expand(bbox, 0.12))
    return seeds[:8]


def _grabcut_mask(
    image: Image.Image, seeds: list[tuple[float, float, float, float]]
) -> Any | None:
    """多 seed GrabCut：种子框作确定前景，边框作确定背景；无种子时退回居中矩形。"""
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    width, height = image.size
    if width < 24 or height < 24:
        return None
    max_side = max(width, height)
    # 小图保持原分辨率（640 以内），大图降到 512 换取速度；避免把 640x480 的
    # 小图也降到 512 后把相邻装饰图形合并。
    if max_side <= 640:
        scale = 1.0
    else:
        scale = min(1.0, settings.element_grabcut_side / max_side)
    work = image
    if scale < 1.0:
        work = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    arr = cv2.cvtColor(np.array(work), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    mask = np.zeros((h, w), np.uint8)
    bgd = np.zeros((1, 65), np.float64)
    fgd = np.zeros((1, 65), np.float64)
    try:
        cv2.setRNGSeed(settings.element_grabcut_seed)
        if seeds:
            mask[:, :] = cv2.GC_PR_BGD
            band = max(1, int(min(h, w) * 0.04))
            mask[:band, :] = cv2.GC_BGD
            mask[-band:, :] = cv2.GC_BGD
            mask[:, :band] = cv2.GC_BGD
            mask[:, -band:] = cv2.GC_BGD
            for x1, y1, x2, y2 in seeds:
                left = max(0, min(w - 2, int(x1 * w)))
                top = max(0, min(h - 2, int(y1 * h)))
                right = max(left + 2, min(w, int(x2 * w)))
                bottom = max(top + 2, min(h, int(y2 * h)))
                mask[top:bottom, left:right] = cv2.GC_PR_FGD
                cx = (left + right) // 2
                cy = (top + bottom) // 2
                half_w = max(1, int((right - left) * 0.25))
                half_h = max(1, int((bottom - top) * 0.25))
                mask[
                    max(0, cy - half_h) : min(h, cy + half_h),
                    max(0, cx - half_w) : min(w, cx + half_w),
                ] = cv2.GC_FGD
            if not (mask == cv2.GC_FGD).any() and not (mask == cv2.GC_PR_FGD).any():
                raise ValueError("empty seeds")
            cv2.grabCut(
                arr,
                mask,
                None,
                bgd,
                fgd,
                settings.element_grabcut_iterations + 1,
                cv2.GC_INIT_WITH_MASK,
            )
        else:
            rect = (
                max(1, int(w * 0.05)),
                max(1, int(h * 0.05)),
                max(2, int(w * 0.90)),
                max(2, int(h * 0.90)),
            )
            cv2.grabCut(
                arr,
                mask,
                rect,
                bgd,
                fgd,
                settings.element_grabcut_iterations,
                cv2.GC_INIT_WITH_RECT,
            )
        fg = np.where(
            (mask == cv2.GC_FGD) | (mask == cv2.GC_PR_FGD), 1, 0
        ).astype("uint8")
    except Exception as exc:
        logger.debug("GrabCut 失败: %s", exc)
        return None
    ratio = float(fg.mean())
    if ratio < 0.02 or ratio > 0.95:
        return None
    return cv2.resize(fg * 255, (width, height), interpolation=cv2.INTER_NEAREST)


def _mask_components(image: Image.Image, mask) -> list[Component]:
    """把前景 mask 拆成连通域；每个显著连通块都是一个独立候选。"""
    if mask is None:
        return []
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    height, width = mask.shape[:2]
    kernel = np.ones((3, 3), np.uint8)
    work = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel, iterations=1)
    work = cv2.morphologyEx(work, cv2.MORPH_OPEN, kernel, iterations=1)
    count, labels, stats, _centroids = cv2.connectedComponentsWithStats(
        (work > 0).astype("uint8"), 8
    )
    total = height * width
    components: list[Component] = []
    for index in range(1, count):
        x, y, bw, bh, area = stats[index]
        if area < max(64, total * 0.003) or area > total * 0.85:
            continue
        if bw < 6 or bh < 6:
            continue
        bbox = parse_bbox((x / width, y / height, (x + bw) / width, (y + bh) / height))
        if bbox is None:
            continue
        component = np.where(labels == index, 255, 0).astype("uint8")
        components.append((bbox, component, int(area)))
    components.sort(key=lambda item: item[2], reverse=True)
    return components


def _watershed_components(image: Image.Image) -> list[Component]:
    """GrabCut 失败时的兜底：Otsu + 距离变换 + 分水岭，产出独立区域。"""
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    width, height = image.size
    scale = min(1.0, settings.element_cutout_max_side / max(width, height))
    work = image
    if scale < 1.0:
        work = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    arr = cv2.cvtColor(np.array(work), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    _, thresh = cv2.threshold(
        gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU
    )
    kernel = np.ones((3, 3), np.uint8)
    opening = cv2.morphologyEx(thresh, cv2.MORPH_OPEN, kernel, iterations=2)
    sure_bg = cv2.dilate(opening, kernel, iterations=3)
    distance = cv2.distanceTransform(opening, cv2.DIST_L2, 5)
    if distance.max() <= 0:
        return []
    _, sure_fg = cv2.threshold(distance, 0.3 * distance.max(), 255, 0)
    sure_fg = np.uint8(sure_fg)
    unknown = cv2.subtract(sure_bg, sure_fg)
    _, markers = cv2.connectedComponents(sure_fg)
    markers = markers + 1
    markers[unknown == 255] = 0
    try:
        markers = cv2.watershed(arr, markers)
    except Exception as exc:
        logger.debug("分水岭失败: %s", exc)
        return []
    total = h * w
    components: list[Component] = []
    # 分水岭可能产生大量细碎区域，限制候选数量，避免兜底路径拖慢主流程。
    max_label = min(int(markers.max()), 200)
    for index in range(2, max_label + 1):
        region = np.where(markers == index, 255, 0).astype("uint8")
        area = int(region.sum() / 255)
        if area < max(64, total * 0.003) or area > total * 0.6:
            continue
        ys, xs = np.where(region > 0)
        if len(xs) == 0:
            continue
        bbox = parse_bbox(
            (xs.min() / w, ys.min() / h, (xs.max() + 1) / w, (ys.max() + 1) / h)
        )
        if bbox is None:
            continue
        region_full = cv2.resize(region, (width, height), interpolation=cv2.INTER_NEAREST)
        components.append((bbox, region_full, area))
    components.sort(key=lambda item: item[2], reverse=True)
    return components


def _color_component(
    image: Image.Image,
    text_regions: list[tuple[float, float, float, float]],
    face_regions: list[tuple[float, float, float, float]],
) -> tuple[tuple[float, float, float, float], Any] | None:
    """LAB 颜色聚类找主体，用于产品框退化成大半张图时的替代候选。"""
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    width, height = image.size
    scale = min(1.0, 256 / max(width, height))
    if scale < 1.0:
        work = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    else:
        work = image
    arr = np.array(work)
    h, w = arr.shape[:2]
    if h < 16 or w < 16:
        return None
    lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB).reshape(-1, 3).astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 10, 1.0)
    cv2.setRNGSeed(settings.element_grabcut_seed)
    try:
        _compactness, labels, centers = cv2.kmeans(
            lab, 3, None, criteria, 3, cv2.KMEANS_PP_CENTERS
        )
    except Exception:
        return None
    labels = labels.reshape(h, w)
    border = np.concatenate([labels[0, :], labels[-1, :], labels[:, 0], labels[:, -1]])
    background = {
        int(value)
        for value in np.unique(border)
        if float((border == value).mean()) >= 0.30
    }
    if not background:
        return None
    best: tuple[float, tuple[float, float, float, float], Any] | None = None
    for index in range(3):
        if index in background:
            continue
        region = labels == index
        area = float(region.mean())
        if area < 0.03 or area > 0.45:
            continue
        ys, xs = np.where(region)
        if len(xs) == 0:
            continue
        bbox = (
            float(xs.min()) / w,
            float(ys.min()) / h,
            float(xs.max() + 1) / w,
            float(ys.max() + 1) / h,
        )
        bbox_area = max(1e-6, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
        fill = area / bbox_area
        if fill < 0.30:
            continue
        if any(
            _contains_box(bbox, region_box) or _iou(bbox, region_box) > 0.4
            for region_box in [*text_regions, *face_regions]
        ):
            continue
        distance = min(
            float(np.linalg.norm(centers[index] - centers[bg])) for bg in background
        )
        score = distance * fill
        if best is None or score > best[0]:
            best = (score, bbox, region)
    if best is None:
        return None
    _score, bbox, region = best
    mask = cv2.resize(
        region.astype(np.uint8) * 255,
        (width, height),
        interpolation=cv2.INTER_NEAREST,
    )
    return bbox, mask


def _watershed_product(
    image: Image.Image,
    text_regions: list[tuple[float, float, float, float]],
    face_regions: list[tuple[float, float, float, float]],
) -> tuple[tuple[float, float, float, float], Any] | None:
    """产品框退化成大半张图时，从分水岭紧凑区域里挑一个替代主体。"""
    total = image.width * image.height
    best: tuple[float, tuple[float, float, float, float], Any] | None = None
    for bbox, component, area in _watershed_components(image):
        ratio = area / max(1, total)
        if ratio < 0.005 or ratio > 0.40:
            continue
        bbox_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
        if bbox_area > 0.45:
            continue
        if any(
            _contains_box(bbox, region) or _iou(bbox, region) > 0.4
            for region in [*text_regions, *face_regions]
        ):
            continue
        if best is None or ratio > best[0]:
            best = (ratio, bbox, component)
    if best is None:
        return None
    _ratio, bbox, component = best
    return bbox, component


def _background_image(image: Image.Image, mask) -> Image.Image | None:
    """用 inpaint 抹掉前景，得到可单独反查的背景元素。"""
    if mask is None:
        return None
    try:
        import cv2
        import numpy as np

        arr = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
        # 先膨胀再 inpaint：抠图边界常压在原物体上，紧贴 mask 修补会留下原物体描边。
        mask = cv2.dilate(mask, np.ones((5, 5), np.uint8), iterations=2)
        out = cv2.inpaint(arr, mask, 5, cv2.INPAINT_TELEA)
        return Image.fromarray(cv2.cvtColor(out, cv2.COLOR_BGR2RGB))
    except Exception as exc:
        logger.debug("背景 inpaint 失败: %s", exc)
        return None


def _mask_to_outline(mask) -> list[tuple[float, float]] | None:
    """从二值 mask 取最大外轮廓，简化为归一化多边形。"""
    if mask is None:
        return None
    try:
        import cv2
    except Exception:
        return None
    try:
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    except Exception:
        return None
    if not contours:
        return None
    contour = max(contours, key=cv2.contourArea)
    height, width = mask.shape[:2]
    if cv2.contourArea(contour) < height * width * 0.003:
        return None
    epsilon = 0.01 * cv2.arcLength(contour, True)
    approx = cv2.approxPolyDP(contour, epsilon, True)
    if len(approx) < 3:
        return None
    points = [
        (round(float(point[0][0]) / width, 4), round(float(point[0][1]) / height, 4))
        for point in approx
    ]
    return points if len(points) >= 3 else None


def _crop_mask_to_bbox(mask, bbox, pad: float = 0.02):
    """把实例 mask 裁到提案框内。

    FastSAM 的 mask 常带远处的背景响应；不裁就取最大轮廓，会让元素轮廓和
    透明抠图跑到画面另一处。裁完没有有效像素时返回 None，调用方回退矩形。
    """
    if mask is None:
        return None
    try:
        import numpy as np
    except Exception:
        return mask
    height, width = mask.shape[:2]
    x1 = max(0, int((bbox[0] - pad) * width))
    y1 = max(0, int((bbox[1] - pad) * height))
    x2 = min(width, int((bbox[2] + pad) * width) + 1)
    y2 = min(height, int((bbox[3] + pad) * height) + 1)
    if x2 <= x1 or y2 <= y1:
        return None
    cropped = np.zeros_like(mask)
    cropped[y1:y2, x1:x2] = mask[y1:y2, x1:x2]
    return cropped if cropped.any() else None


def _masked_cutout(image: Image.Image, mask, feather: float = 1.2) -> Image.Image | None:
    """把 mask 写进 alpha 通道，得到透明底元素图；feather 做软边，避免锯齿。"""
    if mask is None:
        return None
    try:
        import cv2
        import numpy as np

        rgba = np.array(image.convert("RGBA"))
        if mask.shape[:2] != rgba.shape[:2]:
            return None
        alpha = mask
        if feather > 0:
            alpha = cv2.GaussianBlur(mask, (0, 0), feather)
        rgba[:, :, 3] = np.clip(alpha, 0, 255).astype("uint8")
        return Image.fromarray(rgba, "RGBA")
    except Exception as exc:
        logger.debug("透明裁剪失败: %s", exc)
        return None


def _matter_prob(image: Image.Image) -> Any | None:
    """可选 BiRefNet 前景概率图；任何失败返回 None，调用方回退 GrabCut。"""
    try:
        return matting.predict(image)
    except Exception as exc:  # 抠图是增强项，不允许打断拆分
        logger.debug("BiRefNet 抠图不可用: %s", exc)
        return None


def _prob_to_mask(prob) -> Any | None:
    """前景概率 → 二值 mask；占比异常（几乎全黑/全白）视为抠图失败。"""
    if prob is None:
        return None
    try:
        ratio = float((prob > 0.5).mean())
    except Exception:
        return None
    if (
        ratio < settings.element_matter_min_ratio
        or ratio > settings.element_matter_max_ratio
    ):
        logger.debug("BiRefNet 前景占比 %.3f 异常，回退 GrabCut", ratio)
        return None
    return ((prob > 0.5) * 255).astype("uint8")


def _component_alpha(component, prob, mode: str | None = None) -> Any:
    """连通域 × 前景概率 → 软边 alpha；无概率图时原样返回二值 mask。

    cutout 模式下只优化「BiRefNet 也认为是前景」的组件（平均概率 ≥0.35）；
    否则保留 GrabCut 结果，避免把 GrabCut 发现而 BiRefNet 漏掉的产品抠成透明。
    """
    if prob is None or component is None:
        return component
    try:
        import numpy as np

        if (mode or matting.mode()) == "cutout":
            inside = component > 0
            if not inside.any() or float(prob[inside].mean()) < 0.35:
                return component
        alpha = component.astype(np.float32) / 255.0 * prob * 255.0
        return np.clip(alpha, 0, 255).astype("uint8")
    except Exception:
        return component


def _inverse_alpha(prob) -> Any | None:
    """背景 alpha = 1 - 前景概率，保留原图里前景之外的软边。"""
    if prob is None:
        return None
    try:
        import numpy as np

        return np.clip((1.0 - prob) * 255.0, 0, 255).astype("uint8")
    except Exception:
        return None


def _refine_with_matter(image: Image.Image, prob, bbox):
    """用前景概率在框内贴边；框内前景占比异常时返回 (None, None) 交回 GrabCut。"""
    try:
        import numpy as np

        width, height = image.size
        x1, y1, x2, y2 = bbox
        left = max(0, min(width - 2, int(x1 * width)))
        top = max(0, min(height - 2, int(y1 * height)))
        right = max(left + 2, min(width, int(x2 * width)))
        bottom = max(top + 2, min(height, int(y2 * height)))
        region = prob[top:bottom, left:right] > 0.5
        if region.size == 0:
            return None, None
        ratio = float(region.mean())
        if ratio < 0.02 or ratio > 0.92:
            return None, None
        mask = np.zeros((height, width), "uint8")
        mask[top:bottom, left:right] = region.astype("uint8") * 255
        points = _mask_to_outline(mask)
        alpha = np.zeros((height, width), "uint8")
        alpha[top:bottom, left:right] = np.where(
            region, prob[top:bottom, left:right] * 255.0, 0.0
        )
        cutout = _masked_cutout(image, alpha, feather=0.0)
        if points is None or cutout is None:
            return None, None
        return points, cutout
    except Exception as exc:
        logger.debug("BiRefNet 边界细化失败: %s", exc)
        return None, None


def _refine_mask(
    image: Image.Image, bbox: tuple[float, float, float, float]
) -> tuple[list[tuple[float, float]] | None, Image.Image | None]:
    """框内贴边：FastSAM 实例 mask（可选）→ BiRefNet 概率图 → GrabCut。"""
    if fastsam.mode() != "off":
        try:
            instance = fastsam.mask_for_bbox(image, bbox)
        except Exception as exc:
            instance = None
            logger.debug("FastSAM 框选贴边失败: %s", exc)
        if instance is not None:
            points = _mask_to_outline(instance)
            cutout = _masked_cutout(image, instance)
            if points is not None and cutout is not None:
                return points, cutout
    prob = _matter_prob(image)
    if prob is not None:
        points, cutout = _refine_with_matter(image, prob, bbox)
        if points is not None and cutout is not None:
            return points, cutout
    try:
        import cv2
        import numpy as np
    except Exception:
        return None, None
    width, height = image.size
    if width < 24 or height < 24:
        return None, None
    scale = min(1.0, settings.element_cutout_max_side / max(width, height))
    work = image
    if scale < 1.0:
        work = image.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    arr = cv2.cvtColor(np.array(work), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    x1, y1, x2, y2 = bbox
    left = max(0, min(w - 2, int(x1 * w)))
    top = max(0, min(h - 2, int(y1 * h)))
    rect_w = max(3, min(w - left, int((x2 - x1) * w)))
    rect_h = max(3, min(h - top, int((y2 - y1) * h)))
    mask = np.zeros((h, w), np.uint8)
    bgd = np.zeros((1, 65), np.float64)
    fgd = np.zeros((1, 65), np.float64)
    try:
        cv2.grabCut(
            arr,
            mask,
            (left, top, rect_w, rect_h),
            bgd,
            fgd,
            2,
            cv2.GC_INIT_WITH_RECT,
        )
        fg = np.where((mask == 2) | (mask == 0), 0, 1).astype("uint8")
    except Exception as exc:
        logger.debug("边界细化 GrabCut 失败: %s", exc)
        return None, None
    if fg.mean() < 0.02 or fg.mean() > 0.92:
        return None, None
    mask_full = cv2.resize(fg * 255, (width, height), interpolation=cv2.INTER_NEAREST)
    points = _mask_to_outline(mask_full)
    cutout = _masked_cutout(image, mask_full)
    if points is None or cutout is None:
        return None, None
    return points, cutout


def _decoration_candidates(
    image: Image.Image,
    occupied: list[tuple[float, float, float, float]],
    limit: int = 2,
) -> list[ElementCandidate]:
    try:
        import cv2
        import numpy as np
    except Exception:
        return []
    arr = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
    h, w = arr.shape[:2]
    hsv = cv2.cvtColor(arr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array([0, 140, 90]), np.array([180, 255, 255]))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    total = h * w
    candidates: list[ElementCandidate] = []
    for contour in sorted(contours, key=cv2.contourArea, reverse=True):
        area = cv2.contourArea(contour)
        if area < total * 0.003 or area > total * 0.08:
            continue
        x, y, bw, bh = cv2.boundingRect(contour)
        if bw < 8 or bh < 8:
            continue
        aspect = bw / bh
        if aspect < 0.2 or aspect > 5.0:
            continue
        if area / (bw * bh) < 0.45:
            continue
        bbox = parse_bbox((x / w, y / h, (x + bw) / w, (y + bh) / h))
        if bbox is None or _overlaps_boxes(bbox, occupied, iou=0.2, contains=True):
            continue
        shape_mask = np.zeros((h, w), np.uint8)
        cv2.drawContours(shape_mask, [contour], -1, 255, -1)
        candidates.append(
            ElementCandidate(
                kind=ElementKind.decoration.value,
                bbox=bbox,
                label="装饰元素",
                confidence=0.35,
                source="auto:decoration",
                outline=_mask_to_outline(shape_mask),
                cutout=_masked_cutout(image, shape_mask),
                outline_method="contour",
            )
        )
        if len(candidates) >= limit:
            break
    return candidates


def _can_merge_text(
    first: list[float], second: list[float]
) -> bool:
    """同一列、字号接近、间距很小的两行文字可以并成一个文案块。"""
    height_a = first[3] - first[1]
    height_b = second[3] - second[1]
    width_a = first[2] - first[0]
    width_b = second[2] - second[0]
    if min(height_a, height_b, width_a, width_b) <= 0:
        return False
    height = max(height_a, height_b)
    gap = max(second[1] - first[3], first[1] - second[3], 0.0)
    if min(height_a, height_b) / height < 0.40:
        return False
    same_font = min(height_a, height_b) / height >= 0.80
    tight_gap = gap <= 0.6 * min(height_a, height_b)
    loose_gap = same_font and gap <= 1.2 * height
    if not (tight_gap or loose_gap):
        return False
    if min(width_a, width_b) / max(width_a, width_b) < 0.50:
        return False
    overlap = max(0.0, min(first[2], second[2]) - max(first[0], second[0]))
    return overlap / max(1e-6, min(width_a, width_b)) >= 0.50


def _can_merge_vertical_text(
    first: list[float], second: list[float]
) -> bool:
    """并排的竖排文字列：高度接近、纵向大幅重叠、横向间距很小。"""
    height_a = first[3] - first[1]
    height_b = second[3] - second[1]
    width_a = first[2] - first[0]
    width_b = second[2] - second[0]
    if min(height_a, height_b, width_a, width_b) <= 0:
        return False
    # 只处理竖长条，避免把普通横排文案的相邻列并掉。
    if height_a < width_a * 1.5 or height_b < width_b * 1.5:
        return False
    height = max(height_a, height_b)
    if min(height_a, height_b) / height < 0.60:
        return False
    vertical_overlap = max(
        0.0, min(first[3], second[3]) - max(first[1], second[1])
    )
    if vertical_overlap / min(height_a, height_b) < 0.50:
        return False
    horizontal_gap = max(second[0] - first[2], first[0] - second[2], 0.0)
    return horizontal_gap <= 0.60 * min(width_a, width_b)


def _merge_text_blocks(texts: list[ElementCandidate]) -> list[ElementCandidate]:
    """把相邻 OCR 行合并成文案块，贴近人工标注的粒度。"""
    items: list[list] = [[list(candidate.bbox), candidate] for candidate in texts]
    changed = True
    while changed:
        changed = False
        merged: list[list] = []
        used = [False] * len(items)
        for index, (bbox, candidate) in enumerate(items):
            if used[index]:
                continue
            current = bbox
            for other_index in range(index + 1, len(items)):
                if used[other_index]:
                    continue
                other_bbox = items[other_index][0]
                if not (
                    _can_merge_text(current, other_bbox)
                    or _can_merge_vertical_text(current, other_bbox)
                ):
                    continue
                current = [
                    min(current[0], other_bbox[0]),
                    min(current[1], other_bbox[1]),
                    max(current[2], other_bbox[2]),
                    max(current[3], other_bbox[3]),
                ]
                used[other_index] = True
                changed = True
            merged.append([current, candidate])
            used[index] = True
        items = merged
    items.sort(
        key=lambda item: -(
            (item[0][2] - item[0][0]) * (item[0][3] - item[0][1])
        )
    )
    deduped: list[list] = []
    for bbox, candidate in items:
        if any(_iou(bbox, other) >= 0.70 for other, _ in deduped):
            continue
        deduped.append([bbox, candidate])
    items = deduped
    filtered: list[list] = []
    kept: list[tuple[list[float], float]] = []
    for bbox, candidate in items:
        area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
        if any(
            other_area >= area * 1.5 and _contains_box(other, bbox)
            for other, other_area in kept
        ):
            continue
        filtered.append([bbox, candidate])
        kept.append((bbox, area))
    filtered = filtered[: KIND_LIMITS[ElementKind.text.value]]
    filtered.sort(key=lambda item: (item[0][1], item[0][0]))
    return [
        ElementCandidate(
            kind=ElementKind.text.value,
            bbox=tuple(bbox),
            label=candidate.label,
            confidence=candidate.confidence,
            source="auto:ocr",
        )
        for bbox, candidate in filtered
    ]


def _ocr_brand_label(text: str, catalog) -> tuple[str | None, int, str]:
    """OCR 行里的品牌：商标词表优先，其次内置品牌词表；返回 (品牌, 命中长度, 别名)。"""
    if catalog is not None:
        try:
            for match in trademark.match_text(text, catalog=catalog):
                if match.brand.tier not in ("generic", "competitor"):
                    mark = match.brand.mark
                    return mark, len(mark), mark
        except Exception:
            pass
    return logo_text.match_brand(text)


def _text_candidates(ocr_lines: list[dict]) -> list[ElementCandidate]:
    entries: list[dict] = []
    for line in ocr_lines or []:
        text = str(line.get("text") or "").strip()
        bbox = parse_bbox(line.get("bbox"))
        if not text or bbox is None:
            continue
        # 椭圆/圆形常被 OCR 读成单个 "O"；单字符不作为文字元素，除非命中水印关键词。
        if len(text.strip()) < 2 and not is_watermark_text(text):
            continue
        try:
            confidence = float(line.get("confidence"))
        except (TypeError, ValueError):
            confidence = None
        entries.append({"text": text, "bbox": bbox, "confidence": confidence})
    if not entries:
        return []

    try:
        catalog = trademark.load_catalog()
    except Exception:
        catalog = None

    # 品牌行 → logo 锁定区：品牌词占正文比例过闸后，吸收同带相邻 OCR 行并向上纳入
    # 11.11 之类的图形，贴近人工标注「整块品牌锁定区算一个 logo」的粒度。
    boxes = [entry["bbox"] for entry in entries]
    seed_indices: set[int] = set()
    seeds: list[tuple[int, str]] = []
    for index, entry in enumerate(entries):
        text = entry["text"]
        if logo_text.is_excluded(text):
            continue
        brand, matched, alias = _ocr_brand_label(text, catalog)
        if not brand:
            continue
        ok, _share = logo_text.qualified(
            text, matched, alias, settings.logo_text_min_share
        )
        if ok:
            seeds.append((index, brand))
    if len(seeds) > KIND_LIMITS[ElementKind.logo.value]:
        seeds = sorted(
            seeds,
            key=lambda item: _box_area(entries[item[0]]["bbox"]),
            reverse=True,
        )[: KIND_LIMITS[ElementKind.logo.value]]

    logos: list[ElementCandidate] = []
    logo_boxes: list[tuple[float, float, float, float]] = []
    for index, brand in seeds:
        seed_indices.add(index)
        entry = entries[index]
        lockup = logo_text.grow_lockup(
            entry["bbox"],
            boxes,
            settings.logo_lockup_grow_ratio,
            settings.logo_lockup_min_height_ratio,
        )
        lockup = logo_text.expand_lockup(
            lockup, settings.logo_text_expand_up, settings.logo_text_expand_down
        )
        if any(_iou(lockup, kept) > 0.5 for kept in logo_boxes):
            continue
        logo_boxes.append(lockup)
        logos.append(
            ElementCandidate(
                kind=ElementKind.logo.value,
                bbox=lockup,
                label=brand[:40],
                confidence=entry["confidence"] or 0.6,
                source="auto:ocr",
            )
        )

    watermarks: list[ElementCandidate] = []
    texts: list[ElementCandidate] = []
    for index, entry in enumerate(entries):
        if index in seed_indices:
            continue
        text = entry["text"]
        bbox = entry["bbox"]
        confidence = entry["confidence"]
        if is_watermark_text(text):
            if len(watermarks) < KIND_LIMITS[ElementKind.watermark.value]:
                watermarks.append(
                    ElementCandidate(
                        kind=ElementKind.watermark.value,
                        bbox=bbox,
                        label=text[:24],
                        confidence=confidence or 0.6,
                        source="auto:ocr",
                    )
                )
        elif len(texts) < KIND_LIMITS[ElementKind.text.value] * 4:
            texts.append(
                ElementCandidate(
                    kind=ElementKind.text.value,
                    bbox=bbox,
                    label=text[:24],
                    confidence=confidence,
                    source="auto:ocr",
                )
            )
    return logos + watermarks + _merge_text_blocks(texts)



def _contained_overlap(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> float:
    """交叠面积 / 较小框面积：识别「一个框套在另一个框里」的重复候选。"""
    x1 = max(a[0], b[0])
    y1 = max(a[1], b[1])
    x2 = min(a[2], b[2])
    y2 = min(a[3], b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    intersection = (x2 - x1) * (y2 - y1)
    smaller = min(_box_area(a), _box_area(b))
    return intersection / smaller if smaller > 0 else 0.0


def _clip_kind_candidates(
    image: Image.Image, candidates: list[ElementCandidate]
) -> list[ElementCandidate]:
    """可选 CLIP 类型纠正：把自动产出的产品/装饰/其他组件重新归类。

    只在 {logo, product, decoration} 里选（watermark/text prompt 不参与，避免抢走
    组件框）；概率低于阈值或结论不变时保持原类型。框不动，只改类型，交由 ``_dedupe``
    按类型上限裁剪。
    """
    if logo_clip.kind_mode() == "off" or not logo_clip.available():
        return candidates
    targets = [
        candidate
        for candidate in candidates
        if candidate.kind
        in {ElementKind.product.value, ElementKind.decoration.value, ElementKind.other.value}
        and candidate.source.startswith("auto:")
        and not candidate.source.startswith("auto:vlm")
    ]
    if not targets:
        return candidates
    try:
        results = logo_clip.classify_kinds(
            image, [candidate.bbox for candidate in targets]
        )
    except Exception as exc:  # 类型纠正是增强项，失败保留原类型
        logger.debug("CLIP 类型纠正失败: %s", exc)
        return candidates
    kind_labels = {
        ElementKind.logo.value: "品牌标识",
        ElementKind.product.value: "产品主体",
        ElementKind.decoration.value: "装饰元素",
    }
    for candidate, (label, prob) in zip(targets, results, strict=False):
        if label not in kind_labels or label == candidate.kind:
            continue
        if prob < settings.element_clip_kind_threshold:
            continue
        candidate.kind = label
        candidate.label = kind_labels[label]
        candidate.confidence = round(prob, 3)
        candidate.source = f"{candidate.source}:clip"
    return candidates


def _logo_clip_candidates(
    image: Image.Image, candidates: list[ElementCandidate]
) -> list[ElementCandidate]:
    """可选 CLIP 视觉复核：强梯度候选 → 零样本 logo 分类，补 OCR 读不到字的图形标。"""
    if logo_clip.mode() == "off" or not logo_clip.available():
        return []
    try:
        occupied = [
            candidate.bbox
            for candidate in candidates
            if candidate.kind != ElementKind.background.value
        ]
        boxes = []
        for bbox in logo_clip.proposals(image):
            if any(
                _iou(bbox, other) > 0.25 or _contained_overlap(bbox, other) >= 0.6
                for other in occupied
            ):
                continue
            boxes.append(bbox)
        if not boxes:
            return []
        results = logo_clip.score(image, boxes)
        found: list[ElementCandidate] = []
        for bbox, (label, prob) in zip(boxes, results, strict=False):
            if label != "logo" or prob < settings.logo_clip_threshold:
                continue
            found.append(
                ElementCandidate(
                    kind=ElementKind.logo.value,
                    bbox=bbox,
                    label="视觉复核 logo",
                    confidence=round(prob, 3),
                    source="auto:clip",
                )
            )
        return found
    except Exception as exc:  # 视觉复核是增强项，失败不影响拆分
        logger.debug("CLIP logo 复核失败: %s", exc)
        return []


def _face_candidates(
    frame_path: str | Path,
    image: Image.Image,
    boxes: list[str] | None = None,
) -> list[ElementCandidate]:
    if boxes is None:
        try:
            boxes = celebrity.detect_faces(frame_path)
        except Exception as exc:
            logger.debug("人脸检测失败 %s: %s", frame_path, exc)
            return []
    candidates = []
    for value in boxes:
        bbox = parse_bbox(value)
        if bbox is None:
            continue
        person_bbox = _expand(bbox, 0.12)
        outline, cutout = _refine_mask(image, person_bbox)
        candidates.append(
            ElementCandidate(
                kind=ElementKind.person.value,
                bbox=person_bbox,
                label="人物",
                confidence=0.80,
                source="auto:face",
                outline=outline,
                cutout=cutout,
                outline_method="grabcut" if outline else "rect",
            )
        )
    return candidates


def _body_candidates(image: Image.Image) -> list[ElementCandidate]:
    """没有正脸时用 OpenCV 全身级联补人物元素；失败就交给人工框选。"""
    try:
        import cv2
        import numpy as np

        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_fullbody.xml"
        cascade = cv2.CascadeClassifier(str(cascade_path))
        if cascade.empty():
            return []
        arr = cv2.cvtColor(np.array(image), cv2.COLOR_RGB2BGR)
        gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
        height, width = gray.shape[:2]
        bodies = cascade.detectMultiScale(
            gray,
            scaleFactor=1.08,
            minNeighbors=4,
            minSize=(max(32, width // 12), max(64, height // 8)),
        )
    except Exception as exc:
        logger.debug("全身检测不可用: %s", exc)
        return []
    candidates = []
    for x, y, w, h in bodies:
        bbox = parse_bbox((x / width, y / height, (x + w) / width, (y + h) / height))
        if bbox is None:
            continue
        person_bbox = _expand(bbox, 0.05)
        outline, cutout = _refine_mask(image, person_bbox)
        candidates.append(
            ElementCandidate(
                kind=ElementKind.person.value,
                bbox=person_bbox,
                label="人物",
                confidence=0.55,
                source="auto:body",
                outline=outline,
                cutout=cutout,
                outline_method="grabcut" if outline else "rect",
            )
        )
    return candidates


def _hog_person_candidates(
    image: Image.Image,
    mask,
    person_boxes: list[tuple[float, float, float, float]],
) -> list[ElementCandidate]:
    """HOG 行人提案：补「并排人物被并成一块」和「侧脸/背影检测不到脸」的漏检。

    门控：SVM 权重 ≥ ``element_person_hog_min_weight``、框内至少
    ``element_person_hog_min_coverage`` 落在前景 mask、与已有人物框 IoU ≤0.3。
    只有 mask 可用时才跑（无前景参考时误检太多）；失败静默返回空列表。
    """
    if not settings.element_person_hog or mask is None:
        return []
    try:
        import cv2
        import numpy as np

        arr = cv2.cvtColor(np.array(image.convert("RGB")), cv2.COLOR_RGB2BGR)
        height, width = arr.shape[:2]
        scale = min(1.0, 800 / max(width, height))
        work = arr
        if scale < 1.0:
            work = cv2.resize(
                arr, (max(1, int(width * scale)), max(1, int(height * scale)))
            )
        work_h, work_w = work.shape[:2]
        hog = cv2.HOGDescriptor()
        hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
        rects, weights = hog.detectMultiScale(
            work, winStride=(8, 8), padding=(8, 8), scale=1.05
        )
        rects = np.asarray(rects).reshape(-1, 4)
        weights = np.asarray(weights).reshape(-1)
    except Exception as exc:
        logger.debug("HOG 行人检测不可用: %s", exc)
        return []

    found: list[ElementCandidate] = []
    accepted = list(person_boxes)
    for index in np.argsort(weights)[::-1]:
        weight = float(weights[index])
        if weight < settings.element_person_hog_min_weight:
            continue
        x, y, bw, bh = rects[index]
        bbox = parse_bbox(
            (x / work_w, y / work_h, (x + bw) / work_w, (y + bh) / work_h)
        )
        if bbox is None:
            continue
        box_w = bbox[2] - bbox[0]
        box_h = bbox[3] - bbox[1]
        if box_w <= 0 or box_h / box_w < 1.5:
            continue
        left = max(0, min(width - 1, int(bbox[0] * width)))
        top = max(0, min(height - 1, int(bbox[1] * height)))
        right = max(left + 1, min(width, int(bbox[2] * width)))
        bottom = max(top + 1, min(height, int(bbox[3] * height)))
        region = mask[top:bottom, left:right]
        coverage = float((region > 0).mean()) if region.size else 0.0
        if coverage < settings.element_person_hog_min_coverage:
            continue
        if any(_iou(bbox, other) > 0.3 for other in accepted):
            continue
        shape = np.zeros_like(mask)
        shape[top:bottom, left:right] = region
        outline = _mask_to_outline(shape)
        found.append(
            ElementCandidate(
                kind=ElementKind.person.value,
                bbox=bbox,
                label="人物",
                confidence=round(min(0.85, 0.55 + 0.1 * weight), 3),
                source="auto:hog",
                outline=outline,
                cutout=_masked_cutout(image, shape),
                outline_method="hog" if outline else "rect",
            )
        )
        accepted.append(bbox)
        if len(found) >= settings.element_person_hog_max:
            break
    return found


def _vlm_element_candidates(
    frame_path: str | Path,
    image: Image.Image,
    candidates: list[ElementCandidate],
) -> list[ElementCandidate]:
    """可选千问 VL 语义提案：补启发式没有框出来的语义元素。

    supplement 模式只收与现有元素（背景除外）IoU ≤ ``element_vlm_supplement_iou``
    且不被现有框包含的新框，避免重复框和幻觉框拉低精确率；primary 模式全收，
    由 ``_dedupe`` 按类型与置信度裁剪。默认只采纳 person/product/logo；面积最大的
    ``element_vlm_refine_max`` 个产品/人物框会复用 ``_refine_mask`` 贴边，
    其余保持矩形。失败静默返回空列表。
    """
    mode = qwen_vl.mode()
    if mode == "off":
        return []
    try:
        items = qwen_vl.detect_elements(frame_path)
    except Exception as exc:  # 语义提案是增强项，失败不影响拆分
        logger.debug("千问 VL 元素提案不可用: %s", exc)
        return []
    existing = [
        candidate
        for candidate in candidates
        if candidate.kind != ElementKind.background.value
    ]
    allowed = _vlm_allowed_kinds()
    refined_kinds = {
        ElementKind.product.value,
        ElementKind.person.value,
        ElementKind.decoration.value,
    }
    accepted: list[tuple[str, tuple[float, float, float, float], str]] = []
    for item in items:
        kind = normalize_kind(item.get("kind"))
        bbox = parse_bbox(item.get("bbox"))
        if kind is None or bbox is None:
            continue
        if allowed and kind not in allowed:
            continue
        if mode == "supplement" and any(
            _iou(bbox, other.bbox) > settings.element_vlm_supplement_iou
            # 同类嵌套才算重复；不同类保留（logo 在产品里、人物叠在场景里都是独立元素）
            or (
                other.kind == kind
                and _contained_overlap(bbox, other.bbox) >= 0.7
            )
            for other in existing
        ):
            continue
        label = str(item.get("label") or "").strip()[:40]
        accepted.append((kind, bbox, label))
        pseudo = ElementCandidate(kind=kind, bbox=bbox, label="", confidence=0.0, source="auto:vlm")
        existing.append(pseudo)
    # 贴边是可选演示项：每个框一次 GrabCut，全开会让 p50 多 10 秒以上
    refine_budget = max(0, int(settings.element_vlm_refine_max or 0))
    refine_ids: set[int] = set()
    if refine_budget:
        candidates_by_area = sorted(
            range(len(accepted)),
            key=lambda index: -(
                (accepted[index][1][2] - accepted[index][1][0])
                * (accepted[index][1][3] - accepted[index][1][1])
            ),
        )
        for index in candidates_by_area:
            if len(refine_ids) >= refine_budget:
                break
            if accepted[index][0] in refined_kinds:
                refine_ids.add(index)
    found: list[ElementCandidate] = []
    for index, (kind, bbox, label) in enumerate(accepted):
        outline = None
        cutout = None
        if index in refine_ids:
            outline, cutout = _refine_mask(image, bbox)
        found.append(
            ElementCandidate(
                kind=kind,
                bbox=bbox,
                label=label or ELEMENT_KIND_LABELS.get(kind, kind),
                confidence=qwen_vl.confidence_for(kind),
                source="auto:vlm",
                outline=outline,
                cutout=cutout,
                outline_method="grabcut" if outline else "rect",
            )
        )
    return found


def _mask_coverage(mask, bbox: tuple[float, float, float, float]) -> float | None:
    """归一化 bbox 内前景 mask 的占比；mask 缺失时返回 None。"""
    if mask is None:
        return None
    try:
        height, width = mask.shape[:2]
    except Exception:
        return None
    x1 = max(0, min(width, int(round(bbox[0] * width))))
    y1 = max(0, min(height, int(round(bbox[1] * height))))
    x2 = max(0, min(width, int(round(bbox[2] * width))))
    y2 = max(0, min(height, int(round(bbox[3] * height))))
    region = mask[y1:y2, x1:x2]
    if region.size == 0:
        return 0.0
    return float((region > 0).mean())


def _suppress_false_elements(
    image: Image.Image,
    mask,
    candidates: list[ElementCandidate],
) -> list[ElementCandidate]:
    """抑制产品/人物的典型误报，不改已有候选的框，只决定留不留。

    - HOG 人物框被更大的同类框包含：同一人被重复提案，删小框；
    - 大块身体组件没有脸/HOG/VLM 人物支撑且宽高比接近方形：多半是背景块；
    - VLM 产品在人物框内且面积很小：衣服/配饰被误标成产品；
    - VLM 产品/人物落在前景 mask 之外：背景物体被误标；
    - 面积 >0.40 的产品框包住人物：整图前景被当成产品（车+人并块的反向情形）；
    - 面积 <0.05 的产品框与 logo/文字高度重叠：包装文字/标识碎片被当成产品；
    - 自动 cutout 产品的低前景覆盖、近整图低覆盖、小碎片或文案占主导：不准入。
    """
    persons = [
        candidate
        for candidate in candidates
        if candidate.kind == ElementKind.person.value
    ]
    logos_texts = [
        candidate
        for candidate in candidates
        if candidate.kind in {ElementKind.logo.value, ElementKind.text.value}
    ]
    text_boxes = [
        candidate.bbox
        for candidate in logos_texts
        if candidate.kind == ElementKind.text.value
        and _bbox_area(candidate.bbox) >= float(settings.element_text_min_area)
    ]
    kept: list[ElementCandidate] = []
    for candidate in candidates:
        area = _bbox_area(candidate.bbox)
        width = candidate.bbox[2] - candidate.bbox[0]
        height = candidate.bbox[3] - candidate.bbox[1]
        coverage = _mask_coverage(mask, candidate.bbox)
        if candidate.kind == ElementKind.person.value:
            if candidate.source == "auto:hog" and any(
                other is not candidate
                and _bbox_area(other.bbox) > area * 1.2
                and _contained_overlap(candidate.bbox, other.bbox) >= 0.8
                for other in persons
            ):
                continue
            if (
                candidate.source == "auto:vlm"
                and coverage is not None
                and coverage < 0.08
                and area < 0.10
            ):
                continue
            if (
                candidate.source == "auto:body-component"
                and area > 0.25
                and width >= height * 0.9
                and not any(
                    other is not candidate
                    and other.source != "auto:body-component"
                    and _iou(candidate.bbox, other.bbox) > 0.0
                    for other in persons
                )
            ):
                continue
        elif candidate.kind == ElementKind.product.value:
            if candidate.source == "auto:cutout":
                # 连通域不到画面 2.5% 的矩形，多是包装/装饰碎片。
                if area < 0.025:
                    continue
                # 面积较大的产品框若一半以上落在独立 OCR 文案上，优先按文案而非产品处理。
                if area >= 0.30 and sum(
                    max(0.0, min(candidate.bbox[2], box[2]) - max(candidate.bbox[0], box[0]))
                    * max(0.0, min(candidate.bbox[3], box[3]) - max(candidate.bbox[1], box[1]))
                    for box in text_boxes
                ) / area >= 0.50:
                    continue
            if candidate.source == "auto:cutout" and coverage is not None:
                # bbox 内前景不足 45%，不能把背景拼块冒充产品。
                if coverage < 0.45:
                    continue
                # 近整图的大框若连通域仍覆盖不到 70%，多为背景拼块。
                if area >= 0.60 and coverage < 0.70:
                    continue
            if candidate.source == "auto:vlm":
                if area < 0.15 and any(
                    _contained_overlap(candidate.bbox, person.bbox) >= 0.6
                    for person in persons
                ):
                    continue
                if coverage is not None and coverage < 0.08 and area < 0.20:
                    continue
            if area > 0.40 and any(
                _contained_overlap(person.bbox, candidate.bbox) >= 0.5
                for person in persons
            ):
                continue
            if area < 0.05 and any(
                _iou(candidate.bbox, other.bbox) >= 0.5 for other in logos_texts
            ):
                continue
        kept.append(candidate)
    return kept


def _vlm_allowed_kinds() -> set[str]:
    raw = str(settings.element_vlm_kinds or "")
    kinds = {normalize_kind(part) for part in raw.split(",")}
    return {kind for kind in kinds if kind}


FASTSAM_LABELS = {
    ElementKind.product.value: "产品主体（FastSAM）",
    ElementKind.person.value: "人物（FastSAM）",
    ElementKind.logo.value: "品牌标识（FastSAM）",
    ElementKind.decoration.value: "装饰元素（FastSAM）",
}


def _fastsam_allowed_kinds() -> set[str]:
    raw = str(settings.element_fastsam_kinds or "")
    kinds = {normalize_kind(part) for part in raw.split(",")}
    return {kind for kind in kinds if kind}


def _fastsam_element(
    proposal,
    kind: str,
    confidence: float,
    image: Image.Image,
    *,
    source: str = "auto:fastsam",
) -> ElementCandidate:
    """实例提案 → 元素候选：bbox 用 FastSAM 实例框，轮廓/抠图用实例 mask。"""
    mask = fastsam.full_size_mask(proposal, image.size)
    mask = _crop_mask_to_bbox(mask, proposal.bbox)
    outline = _mask_to_outline(mask) if mask is not None else None
    cutout = _masked_cutout(image, mask) if mask is not None else None
    return ElementCandidate(
        kind=kind,
        bbox=proposal.bbox,
        label=FASTSAM_LABELS.get(kind, ELEMENT_KIND_LABELS.get(kind, kind)),
        confidence=confidence,
        source=source,
        outline=outline,
        cutout=cutout,
        outline_method="fastsam" if outline else "rect",
    )


def _fastsam_candidates(
    image: Image.Image, candidates: list[ElementCandidate]
) -> list[ElementCandidate]:
    """可选 FastSAM 实例提案：refine 替换同类粗框，supplement 只补空槽。

    类别由现有 CLIP 零样本分类给出（只认 person/product/logo/decoration）；
    模型缺失、CLIP 不可用或推理失败时原样返回，不打断启发式链路。
    """
    mode = fastsam.mode()
    if mode == "off":
        return candidates
    if not logo_clip.available():
        logger.debug("FastSAM 已开启但 CLIP 模型缺失，跳过实例提案")
        return candidates
    try:
        proposals = fastsam.proposals_for(image)
    except Exception as exc:  # 提案是增强项
        logger.debug("FastSAM 提案不可用: %s", exc)
        return candidates
    if not proposals:
        return candidates
    try:
        scored = logo_clip.score(image, [proposal.bbox for proposal in proposals])
    except Exception as exc:
        logger.debug("FastSAM 提案分类失败: %s", exc)
        return candidates
    if len(scored) != len(proposals):
        return candidates
    allowed = _fastsam_allowed_kinds()
    threshold = float(settings.element_fastsam_clip_threshold)
    overlap_threshold = float(settings.element_fastsam_supplement_iou)
    accepted = [
        (proposal, label, prob)
        for proposal, (label, prob) in zip(proposals, scored, strict=False)
        if label in allowed and prob >= threshold
    ]
    if not accepted:
        return candidates
    accepted.sort(key=lambda item: -item[2])
    budget = max(0, int(settings.element_fastsam_max_elements or 0))
    used = 0
    updated = list(candidates)
    if mode == "refine":
        replaced: set[int] = set()
        for proposal, label, prob in accepted:
            if used >= budget:
                break
            best: tuple[float, int] | None = None
            for index, candidate in enumerate(updated):
                if index in replaced or candidate.kind != label:
                    continue
                overlap = _iou(proposal.bbox, candidate.bbox)
                if overlap >= overlap_threshold and (
                    best is None or overlap > best[0]
                ):
                    best = (overlap, index)
            if best is not None:
                replaced.add(best[1])
                updated[best[1]] = _fastsam_element(
                    proposal, label, prob, image, source="auto:fastsam:refine"
                )
                used += 1
    for proposal, label, prob in accepted:
        if used >= budget:
            break
        same = [candidate for candidate in updated if candidate.kind == label]
        if any(_iou(proposal.bbox, candidate.bbox) >= overlap_threshold for candidate in same):
            continue
        if len(same) >= KIND_LIMITS.get(label, 2):
            continue
        updated.append(_fastsam_element(proposal, label, prob, image))
        used += 1
    return updated


def _bbox_area(bbox: tuple[float, float, float, float]) -> float:
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def _containment_ratio(
    inner: tuple[float, float, float, float],
    outer: tuple[float, float, float, float],
) -> float:
    x1 = max(inner[0], outer[0])
    y1 = max(inner[1], outer[1])
    x2 = min(inner[2], outer[2])
    y2 = min(inner[3], outer[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    area = _bbox_area(inner)
    return (x2 - x1) * (y2 - y1) / area if area > 0 else 0.0


def _pick_product_refinement(
    product_bbox: tuple[float, float, float, float],
    proposals,
    scored,
    *,
    min_prob: float,
    contain_required: float,
    min_area: float,
    max_area: float,
    min_coverage: float = 0.0,
):
    """在退化产品框内选「最大的 product 实例」；返回 (proposal, prob) 或 None。"""
    picks = []
    for proposal, (label, prob) in zip(proposals, scored, strict=False):
        if label != ElementKind.product.value or float(prob) < min_prob:
            continue
        bbox = proposal.bbox
        area = _bbox_area(bbox)
        if not (min_area <= area <= max_area):
            continue
        if _containment_ratio(bbox, product_bbox) < contain_required:
            continue
        # containment 只保证实例大部分在原框内；还要保证原框大部分被实例
        # 覆盖，否则可能用半辆车替换整辆车。
        if _containment_ratio(product_bbox, bbox) < min_coverage:
            continue
        picks.append((area, float(prob), proposal))
    if not picks:
        return None
    _area, prob, proposal = max(picks, key=lambda item: (item[0], item[1]))
    return proposal, prob


def _product_refine(
    image: Image.Image, candidates: list[ElementCandidate]
) -> list[ElementCandidate]:
    """产品框退化时用 FastSAM+CLIP 的精修框替换，只替换不新增。

    大型广告的整图前景常把产品、人物、装饰并成一块，最大连通域做产品框会
    变成近全图大框（17 条代理集产品 IoU 多数 <0.3）。这里对面积 > 0.40 的
    产品框，在框内找最大的 product 实例替换；模型缺失/推理失败原样返回。
    """
    if not settings.element_product_refine:
        return candidates
    products = [
        candidate
        for candidate in candidates
        if candidate.kind == ElementKind.product.value
    ]
    if not products:
        return candidates
    target = max(products, key=lambda candidate: _bbox_area(candidate.bbox))
    area = _bbox_area(target.bbox)
    if area <= float(settings.element_product_refine_area):
        return candidates
    if not (fastsam.available() and logo_clip.available()):
        return candidates
    very_large = area > float(settings.element_product_refine_very_large)
    contain_required = float(
        settings.element_product_refine_contain
        if very_large
        else settings.element_product_refine_contain_large
    )
    try:
        proposals = fastsam.proposals_for(image, force=True)
        if not proposals:
            return candidates
        min_area = float(settings.element_product_refine_min_area)
        max_area = float(settings.element_product_refine_max_area)
        shortlist = [
            proposal
            for proposal in proposals
            if min_area <= _bbox_area(proposal.bbox) <= max_area
            and _containment_ratio(proposal.bbox, target.bbox) >= contain_required
        ]
        if not shortlist:
            return candidates
        scored = logo_clip.score(
            image, [proposal.bbox for proposal in shortlist]
        )
        if len(scored) != len(shortlist):
            return candidates
    except Exception as exc:  # noqa: BLE001 - 精修失败保底原框
        logger.debug("产品框精修失败: %s", exc)
        return candidates
    picked = _pick_product_refinement(
        target.bbox,
        shortlist,
        scored,
        min_prob=float(settings.element_product_refine_min_prob),
        contain_required=contain_required,
        min_area=min_area,
        max_area=max_area,
        min_coverage=float(settings.element_product_refine_min_coverage),
    )
    if picked is None:
        return candidates
    proposal, prob = picked
    refined = _fastsam_element(
        proposal,
        ElementKind.product.value,
        prob,
        image,
        source="auto:fastsam:product-refine",
    )
    logger.debug("产品框精修 %s -> %s（CLIP %.2f）", target.bbox, refined.bbox, prob)
    return [
        refined if candidate is target else candidate for candidate in candidates
    ]


def _signal_candidates(signals: list[dict], frame_meta: dict) -> list[ElementCandidate]:
    timestamp = frame_meta.get("timestamp")
    candidates: list[ElementCandidate] = []
    for signal in signals or []:
        category = signal.get("category")
        if category not in {"logo", "celebrity"}:
            continue
        bbox = None
        stamp = None
        for evidence in signal.get("evidence") or []:
            if bbox is None and evidence.get("bbox"):
                bbox = parse_bbox(evidence["bbox"])
            if stamp is None and evidence.get("t_start") is not None:
                try:
                    stamp = float(evidence["t_start"])
                except (TypeError, ValueError):
                    stamp = None
        if bbox is None:
            continue
        if timestamp is not None and stamp is not None:
            if abs(stamp - float(timestamp)) > 1.0:
                continue
        key = str(signal.get("dedupe_key") or "")
        if category == "logo":
            label = key.split(":", 1)[1] if key.startswith("logo:") else "品牌标识"
            kind, source = ElementKind.logo.value, "auto:logo"
        else:
            label = key.split(":", 1)[1] if key.startswith("celebrity:") else "人物"
            if not label or label == "face_present":
                label = "人物"
            kind, source = ElementKind.person.value, "auto:signal"
        candidates.append(
            ElementCandidate(
                kind=kind,
                bbox=bbox,
                label=label[:40],
                confidence=signal.get("confidence"),
                source=source,
            )
        )
    return candidates


def _dedupe(candidates: list[ElementCandidate]) -> list[ElementCandidate]:
    ordered = sorted(
        candidates,
        key=lambda item: item.confidence
        if isinstance(item.confidence, (int, float))
        else 0.0,
        reverse=True,
    )
    kept: list[ElementCandidate] = []
    counts: dict[str, int] = {}
    for candidate in ordered:
        limit = KIND_LIMITS.get(candidate.kind, 2)
        if counts.get(candidate.kind, 0) >= limit:
            continue
        if any(
            candidate.kind == other.kind and _iou(candidate.bbox, other.bbox) > 0.55
            for other in kept
        ):
            continue
        kept.append(candidate)
        counts[candidate.kind] = counts.get(candidate.kind, 0) + 1
    kept.sort(key=lambda item: (KIND_ORDER.get(item.kind, 9), -(item.confidence or 0.0)))
    limit = settings.element_max_per_frame
    if len(kept) <= limit:
        return kept
    # 背景与 logo 是必输出/高价值项：新增元素不应把它们挤出单帧上限，其余按原顺序截断
    protected = [
        item
        for item in kept
        if item.kind in {ElementKind.background.value, ElementKind.logo.value}
    ]
    protected_ids = {id(item) for item in protected}
    others = [item for item in kept if id(item) not in protected_ids]
    trimmed = others[: max(0, limit - len(protected))] + protected
    trimmed.sort(key=lambda item: (KIND_ORDER.get(item.kind, 9), -(item.confidence or 0.0)))
    return trimmed


def _precision_filter(candidates: list[ElementCandidate]) -> list[ElementCandidate]:
    """精度优先的最后一刀：自动文字碎片和自动装饰不输出。

    17 条代理集上文字碎片贡献 27 个误报里的大多数，装饰 3 个预测 0 命中；
    人工元素不经过这里，仍可手动补文字/装饰。
    """
    kept: list[ElementCandidate] = []
    text_min_area = float(settings.element_text_min_area)
    for candidate in candidates:
        if (
            candidate.kind == ElementKind.text.value
            and candidate.source == "auto:ocr"
            and _bbox_area(candidate.bbox) < text_min_area
        ):
            continue
        if (
            candidate.kind == ElementKind.decoration.value
            and not settings.element_emit_decoration
        ):
            continue
        kept.append(candidate)
    return kept


def split_frame(
    frame_path: str | Path,
    *,
    ocr_lines: list[dict] | None = None,
    signals: list[dict] | None = None,
    frame_meta: dict | None = None,
) -> list[ElementCandidate]:
    """把单帧拆成元素候选；纯函数，不读写数据库，便于单测。"""
    path = Path(frame_path)
    try:
        image = _load_image(path)
    except Exception as exc:
        logger.warning("元素拆分读取图片失败 %s: %s", path, exc)
        return []

    face_boxes: list[str] = []
    try:
        face_boxes = celebrity.detect_faces(path)
    except Exception as exc:
        logger.debug("人脸检测失败 %s: %s", path, exc)

    # 由强到弱：BiRefNet 前景概率（split 模式）→ 多 seed GrabCut → 分水岭兜底。
    # cutout 模式保留 GrabCut 的发现结果（bbox 不变），概率图只用于软边 alpha。
    mode = matting.mode()
    prob = _matter_prob(image) if mode in {"split", "cutout"} else None
    mask = _prob_to_mask(prob) if mode == "split" else None
    outline_method = "birefnet" if mask is not None else "grabcut"
    if mask is None:
        seeds = _seed_boxes(ocr_lines, signals, face_boxes)
        mask = _grabcut_mask(image, seeds)
        outline_method = "grabcut"
        if seeds:
            global_mask = _grabcut_mask(image, [])
            if global_mask is not None:
                try:
                    import cv2

                    mask = (
                        global_mask
                        if mask is None
                        else cv2.bitwise_or(mask, global_mask)
                    )
                except Exception:
                    mask = mask if mask is not None else global_mask
    components = _mask_components(image, mask) if mask is not None else []
    if not components:
        components = _watershed_components(image)
        outline_method = "watershed"

    union_mask = None
    if components:
        try:
            import numpy as np

            union_mask = np.zeros_like(components[0][1])
            for _bbox, component, _area in components:
                union_mask = np.maximum(union_mask, component)
        except Exception:
            union_mask = None

    background = _background_image(image, union_mask)
    face_regions = [
        parsed for value in face_boxes if (parsed := parse_bbox(value)) is not None
    ]
    text_regions = [
        parsed
        for line in (ocr_lines or [])
        if len(str(line.get("text") or "").strip()) >= 2
        and (parsed := parse_bbox(line.get("bbox"))) is not None
    ]

    candidates: list[ElementCandidate] = []
    product_indices: set[int] = set()
    person_component_indices: set[int] = set()
    if components:
        for index, (bbox, component, area) in enumerate(components):
            if len(product_indices) >= KIND_LIMITS[ElementKind.product.value]:
                break
            if any(
                _iou(bbox, face) > 0.3 or _contains_box(bbox, face)
                for face in face_regions
            ):
                area_ratio = area / max(1, image.width * image.height)
                bbox_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                if area_ratio >= 0.02 and bbox_area <= 0.65:
                    person_component_indices.add(index)
                continue
            if _overlaps_boxes(
                bbox, text_regions, iou=0.5, contains=True
            ):
                continue
            area_ratio = area / max(1, image.width * image.height)
            # 太小的前景组件不当产品：水花/碎片会被 GrabCut 当显著性前景，
            # 但面积不足以支撑「产品主体」，交给后面的未识别前景处理。
            if area_ratio < settings.element_product_min_area:
                continue
            is_flat = _component_is_flat(image, component)
            if is_flat and not (
                area_ratio >= 0.2
                and _component_core_std(image, component) >= 10.0
            ):
                continue
            if area_ratio > 0.45 and is_flat:
                fallback = _watershed_product(image, text_regions, face_regions)
                if fallback is not None:
                    bbox, component = fallback
                elif (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]) > 0.55:
                    refined = _color_component(image, text_regions, face_regions)
                    if refined is not None:
                        bbox, component = refined
            product_indices.add(index)
            product_outline = _mask_to_outline(component)
            candidates.append(
                ElementCandidate(
                    kind=ElementKind.product.value,
                    bbox=bbox,
                    label=(
                        "产品主体"
                        if len(product_indices) == 1
                        else f"产品主体 {len(product_indices)}"
                    ),
                    confidence=0.60 - 0.05 * (len(product_indices) - 1),
                    source="auto:cutout",
                    outline=product_outline,
                    cutout=_masked_cutout(image, _component_alpha(component, prob)),
                    outline_method=outline_method if product_outline else "rect",
                )
            )
    else:
        candidates.append(
            ElementCandidate(
                kind=ElementKind.product.value,
                bbox=(0.12, 0.12, 0.88, 0.88),
                label="产品主体（中心区域）",
                confidence=0.30,
                source="auto:fallback",
            )
        )
    person_boxes: list[tuple[float, float, float, float]] = []
    for index in sorted(person_component_indices):
        bbox, component, _area = components[index]
        outline = _mask_to_outline(component)
        candidates.append(
            ElementCandidate(
                kind=ElementKind.person.value,
                bbox=bbox,
                label="人物",
                confidence=0.65,
                source="auto:body-component",
                outline=outline,
                cutout=_masked_cutout(image, _component_alpha(component, prob)),
                outline_method=outline_method if outline else "rect",
            )
        )
        person_boxes.append(bbox)
    if person_boxes:
        # 人物身体组件里常见「衣服/配饰碎片」被当产品，过滤掉小面积重叠框。
        candidates = [
            candidate
            for candidate in candidates
            if not (
                candidate.kind == ElementKind.product.value
                and (candidate.bbox[2] - candidate.bbox[0])
                * (candidate.bbox[3] - candidate.bbox[1])
                < 0.15
                and any(_contains_box(body, candidate.bbox) for body in person_boxes)
            )
        ]
    remaining = [
        item
        for index, item in enumerate(components)
        if index not in product_indices and index not in person_component_indices
    ]

    background_cutout = None
    background_alpha = _inverse_alpha(prob) if mode == "split" else None
    if background_alpha is not None:
        try:
            background_cutout = _masked_cutout(image, background_alpha, feather=0.0)
        except Exception:
            background_cutout = None
    elif union_mask is not None:
        try:
            background_cutout = _masked_cutout(image, 255 - union_mask)
        except Exception:
            background_cutout = None
    candidates.append(
        ElementCandidate(
            kind=ElementKind.background.value,
            bbox=(0.0, 0.0, 1.0, 1.0),
            label="背景",
            confidence=0.40,
            source="auto:cutout" if background is not None else "auto:fallback",
            image=background,
            cutout=background_cutout,
            outline=None,
            outline_method=(
                "rect"
                if background_cutout is None
                else ("birefnet-inverse" if prob is not None else "grabcut-inverse")
            ),
        )
    )
    uncovered_faces = [
        value
        for value in face_boxes
        if (parsed := parse_bbox(value)) is not None
        and not any(_contains_box(body, parsed) for body in person_boxes)
    ]
    candidates.extend(_face_candidates(path, image, boxes=uncovered_faces))
    if not any(candidate.kind == ElementKind.person.value for candidate in candidates):
        candidates.extend(_body_candidates(image))
    person_boxes = [
        candidate.bbox
        for candidate in candidates
        if candidate.kind == ElementKind.person.value
    ]
    candidates.extend(_hog_person_candidates(image, mask, person_boxes))
    candidates.extend(_signal_candidates(signals or [], frame_meta or {}))
    candidates.extend(_text_candidates(ocr_lines or []))
    candidates.extend(_vlm_element_candidates(path, image, candidates))
    occupied = [
        candidate.bbox
        for candidate in candidates
        if candidate.kind != ElementKind.background.value
    ]

    decoration_count = 0
    other_count = 0
    for component_bbox, component_mask, _area in remaining:
        if _overlaps_boxes(component_bbox, occupied, iou=0.2, contains=True):
            continue
        is_flat = _component_is_flat(image, component_mask)
        area_ratio = _area / max(1, image.width * image.height)
        # 大块未分类前景和过小碎片都不再冒充「装饰」：装饰只留给平坦形状/
        # 高饱和色块（_decoration_candidates）和中等大小的非平坦组件。
        if area_ratio > 0.20 or (
            area_ratio < settings.element_product_min_area and not is_flat
        ):
            if other_count >= KIND_LIMITS[ElementKind.other.value]:
                continue
            kind = ElementKind.other.value
            label = "未识别前景"
            confidence = 0.20
            other_count += 1
        elif is_flat or decoration_count < KIND_LIMITS[ElementKind.decoration.value]:
            kind = ElementKind.decoration.value
            label = "装饰元素"
            confidence = 0.35
            decoration_count += 1
        elif other_count < KIND_LIMITS[ElementKind.other.value]:
            kind = ElementKind.other.value
            label = "其他元素"
            confidence = 0.30
            other_count += 1
        else:
            break
        outline = _mask_to_outline(component_mask)
        candidates.append(
            ElementCandidate(
                kind=kind,
                bbox=component_bbox,
                label=label,
                confidence=confidence,
                source="auto:component",
                outline=outline,
                cutout=_masked_cutout(image, _component_alpha(component_mask, prob)),
                outline_method=outline_method if outline else "rect",
            )
        )
        occupied.append(component_bbox)

    candidates.extend(_decoration_candidates(image, occupied))
    candidates = _clip_kind_candidates(image, candidates)
    candidates = _fastsam_candidates(image, candidates)
    candidates = _product_refine(image, candidates)
    candidates.extend(_logo_clip_candidates(image, candidates))
    candidates = _suppress_false_elements(
        image, union_mask if union_mask is not None else mask, candidates
    )
    candidates = _precision_filter(candidates)
    return _dedupe(candidates)


def _element_dir(asset: Asset) -> Path:
    return Path(settings.data_dir) / "elements" / asset.sha256


def _rel_data(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(settings.data_dir).resolve()).as_posix()
    except ValueError:
        return path.resolve().as_posix()


def stored_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = Path(settings.data_dir) / path
    return path


def allowed_path(path: str | Path) -> bool:
    try:
        resolved = Path(path).resolve()
    except OSError:
        return False
    roots = (Path(settings.data_dir).resolve(), Path(settings.fixtures_dir).resolve())
    return any(resolved == root or resolved.is_relative_to(root) for root in roots)


def frame_info_for_asset(asset: Asset, frame_index: int = 0) -> tuple[Path, dict]:
    extraction = extract.load_extraction(asset.sha256)
    frames = (extraction or {}).get("frames") or []
    if frames:
        frame = frames[min(max(0, frame_index), len(frames) - 1)]
        return extract.frame_file(asset, frame), frame
    if asset.media_type == MediaType.image.value:
        return Path(asset.path), {
            "index": 0,
            "timestamp": 0.0,
            "scene_index": 0,
            "ocr": [],
        }
    target = _element_dir(asset) / f"frame_{frame_index:02d}.jpg"
    ffmpeg.extract_frame(asset.path, 0.0, target)
    return target, {
        "index": frame_index,
        "timestamp": 0.0,
        "scene_index": 0,
        "ocr": [],
    }


def _frames_for_build(asset: Asset, extraction: dict | None) -> list[tuple[Path, dict]]:
    frames = (extraction or {}).get("frames") or []
    if frames:
        ordered = sorted(frames, key=lambda frame: float(frame.get("timestamp") or 0.0))
        if asset.media_type == MediaType.image.value:
            ordered = ordered[:1]
        else:
            ordered = ordered[: max(1, settings.element_max_frames)]
        return [(extract.frame_file(asset, frame), frame) for frame in ordered]
    path, meta = frame_info_for_asset(asset, 0)
    return [(path, meta)]


def _signals_from_findings(session: Session, asset: Asset) -> list[dict]:
    signals: list[dict] = []
    findings = session.exec(select(Finding).where(Finding.asset_id == asset.id)).all()
    for finding in findings:
        if finding.category not in {"logo", "celebrity"}:
            continue
        evidence = []
        for row in session.exec(
            select(Evidence).where(Evidence.finding_id == finding.id)
        ).all():
            item = {"kind": row.kind}
            if row.bbox:
                item["bbox"] = row.bbox
            if row.t_start is not None:
                item["t_start"] = row.t_start
            if row.ref_url:
                item["ref_url"] = row.ref_url
            if row.ref_record_id:
                item["ref_record_id"] = row.ref_record_id
            if row.note:
                item["note"] = row.note
            evidence.append(item)
        signals.append(
            {
                "category": finding.category,
                "confidence": finding.confidence,
                "dedupe_key": finding.dedupe_key,
                "evidence": evidence,
                "suggestion": finding.suggestion,
            }
        )
    return signals


def _save_outline(
    session: Session,
    element: Element,
    points: list[tuple[float, float]] | None,
    cutout: Image.Image | None,
    method: str,
) -> ElementOutline | None:
    """把透明底裁剪图与多边形轮廓存到 ElementOutline（有则更新，无则新建）。"""
    if cutout is None:
        return None
    existing = session.exec(
        select(ElementOutline).where(ElementOutline.element_id == element.id)
    ).first()
    old_cutout = (
        stored_path(existing.cutout_path)
        if existing is not None and existing.cutout_path
        else None
    )
    crop_path = stored_path(element.crop_path)
    directory = crop_path.parent
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{crop_path.stem}_cut_{uuid.uuid4().hex[:6]}.png"
    path = directory / name
    try:
        cutout.convert("RGBA").save(path, format="PNG")
    except Exception as exc:
        logger.warning("透明裁剪落盘失败 %s: %s", path, exc)
        return None
    payload_points = (
        [[round(float(x), 4), round(float(y), 4)] for x, y in points]
        if points
        else None
    )
    if existing is None:
        outline = ElementOutline(
            element_id=element.id,
            points=payload_points,
            cutout_path=_rel_data(path),
            method=method,
        )
        session.add(outline)
    else:
        outline = existing
        outline.points = payload_points
        outline.cutout_path = _rel_data(path)
        outline.method = method
        session.add(outline)
    session.flush()
    if old_cutout is not None and old_cutout != path:
        if allowed_path(old_cutout) and old_cutout.is_file():
            old_cutout.unlink(missing_ok=True)
    return outline


def _persist_candidates(
    session: Session,
    asset: Asset,
    job_id: int | None,
    frame_path: Path,
    frame_meta: dict,
    candidates: list[ElementCandidate],
) -> list[Element]:
    try:
        image = _load_image(frame_path)
    except Exception:
        image = None
    directory = _element_dir(asset)
    directory.mkdir(parents=True, exist_ok=True)
    elements: list[Element] = []
    for index, candidate in enumerate(candidates):
        crop = candidate.image
        if crop is None and image is not None:
            crop = _crop(image, candidate.bbox)
        if crop is None:
            continue
        name = (
            f"f{int(frame_meta.get('index') or 0):02d}_{candidate.kind}_"
            f"{index:02d}_{uuid.uuid4().hex[:6]}.png"
        )
        path = directory / name
        try:
            crop.convert("RGB").save(path, format="PNG")
        except Exception as exc:
            logger.warning("元素裁剪落盘失败 %s: %s", path, exc)
            continue
        element = Element(
            asset_id=asset.id,
            job_id=job_id,
            frame_index=int(frame_meta.get("index") or 0),
            timestamp=frame_meta.get("timestamp"),
            kind=candidate.kind,
            label=candidate.label,
            bbox=format_bbox(candidate.bbox),
            crop_path=_rel_data(path),
            frame_path=_rel_data(frame_path),
            confidence=candidate.confidence,
            source=candidate.source,
            search_status="pending",
        )
        session.add(element)
        session.flush()
        _save_outline(
            session,
            element,
            candidate.outline,
            candidate.cutout,
            candidate.outline_method,
        )
        elements.append(element)
    return elements


def _delete_outline_rows(session: Session, element_id: int) -> None:
    outline = session.exec(
        select(ElementOutline).where(ElementOutline.element_id == element_id)
    ).first()
    if outline is None:
        return
    if outline.cutout_path:
        cutout = stored_path(outline.cutout_path)
        if allowed_path(cutout) and cutout.is_file():
            cutout.unlink(missing_ok=True)
    session.delete(outline)


def _delete_element_rows(session: Session, element: Element) -> None:
    _delete_outline_rows(session, element.id)
    session.execute(delete(ElementMatch).where(ElementMatch.element_id == element.id))
    if element.crop_path:
        path = stored_path(element.crop_path)
        if allowed_path(path) and path.is_file():
            path.unlink(missing_ok=True)
    session.delete(element)


def _delete_auto(session: Session, asset: Asset) -> None:
    rows = session.exec(select(Element).where(Element.asset_id == asset.id)).all()
    for element in rows:
        if (element.source or "").startswith("manual"):
            continue
        _delete_element_rows(session, element)
    session.commit()


def element_search_mode() -> str:
    """元素级检索跟随 IMAGE_SEARCH_PROVIDER，不读整帧 mock。"""
    if not (settings.elements_enabled and settings.element_search_enabled):
        return "off"
    if not settings.tools_enabled or (settings.tools_mode or "").lower() == "off":
        return "off"
    provider = image_search_provider()
    if provider == "local_library":
        return "local"
    if provider == "baidu_qianfan":
        from app.tools import baidu_qianfan

        return "live" if baidu_qianfan.api_key() else "unavailable"
    if provider == "baidu_image_search":
        from app.tools import baidu_image_search

        ak, sk = baidu_image_search.credentials()
        return "live" if ak and sk else "unavailable"
    if provider == "serpapi":
        # cache_only 时没有 key 也能回放样例；未录制的裁剪图会在调用时返回 unavailable
        configured = bool(settings.serpapi_api_key or settings.serpapi_cache_only)
        return "live" if configured else "unavailable"
    if provider == "google":
        configured = bool(
            settings.google_vision_api_key or settings.google_application_credentials
        )
        return "live" if configured else "unavailable"
    return "unavailable"


def search_mode_hint() -> str:
    mode = element_search_mode()
    if mode == "local":
        return "本地 pHash 图库（不联网）"
    if mode == "live":
        provider = image_search_provider()
        if provider == "serpapi":
            if settings.serpapi_cache_only:
                return "SerpAPI Google Lens（样例回放，不消耗额度）"
            return "SerpAPI Google Lens 实时反查"
        if provider == "baidu_qianfan":
            return "百度千帆智能识图（全网，按次计费）"
        if provider == "baidu_image_search":
            return "百度图像搜索（自建图库）"
        return "Google Vision 元素级反查"
    if mode == "off":
        return "元素检索已关闭"
    return "未配置可用的图搜 provider"


def _store_matches(
    session: Session,
    element: Element,
    data: dict,
    mode: str,
) -> list[ElementMatch]:
    provider = str(
        data.get("provider")
        or ("local_library" if mode == "local" else "google_vision")
    )
    distance = data.get("distance")
    # 跳转包装/代理缩略图/缓存页不计入证据；保留原始 data 供审计，只过滤落库。
    matches, noise_dropped = noise_domains.split_matches(data.get("matches") or [])
    # 品牌线索取元素标签、同素材的文字/logo/水印标签与 Lens guess；命中品牌官网
    # 子域/地区站（chagee.us、vn.chagee.com…）的条目标 official，排序置顶。
    sibling_labels = session.exec(
        select(Element.label).where(
            Element.asset_id == element.asset_id,
            Element.kind.in_(
                (
                    ElementKind.text.value,
                    ElementKind.logo.value,
                    ElementKind.watermark.value,
                )
            ),
        )
    ).all()
    brand_domains.annotate_matches(
        matches,
        " ".join(
            part
            for part in [
                element.label or "",
                *(data.get("best_guess_labels") or []),
                *sibling_labels,
            ]
            if part
        ),
    )
    rows: list[ElementMatch] = []
    seen: set[str] = set()
    for match in matches:
        url = str(match.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        similarity = match.get("similarity")
        if similarity is None:
            if distance is not None:
                try:
                    similarity = round(max(0.0, 1.0 - float(distance) / 64.0), 3)
                except (TypeError, ValueError):
                    similarity = None
            else:
                similarity = SIMILARITY_BY_MATCH.get(str(match.get("match_type") or ""), 0.5)
        rows.append(
            ElementMatch(
                element_id=element.id,
                provider=provider,
                url=url,
                title=str(match.get("title") or ""),
                domain_kind=str(
                    match.get("domain_kind") or websearch.classify_domain(url)
                ),
                match_type=str(match.get("match_type") or ""),
                similarity=similarity,
                note=match.get("note"),
            )
        )
    rows.sort(
        key=lambda row: (
            0 if row.domain_kind == "official" else 1,
            -(row.similarity if row.similarity is not None else -1),
        )
    )
    for row in rows[: settings.element_search_top_k]:
        session.add(row)
    element.search_status = "ok" if rows else "empty"
    if rows:
        note = f"{provider} 命中 {len(rows)} 条"
    else:
        note = f"{provider} 未命中"
    if noise_dropped:
        note += f"；已忽略技术噪声 {noise_dropped} 条"
    element.search_note = note
    return rows


def _bbox_area_ratio(value: str | None) -> float:
    bbox = parse_bbox(value)
    if bbox is None:
        return 0.0
    return max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1])


def search_element(
    session: Session,
    element: Element,
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
) -> Element:
    if on_stage:
        on_stage("search")
    area = _bbox_area_ratio(element.bbox)
    limit = None
    if element.kind == ElementKind.person.value:
        limit = settings.element_person_max_search_area
    elif element.kind == ElementKind.product.value:
        limit = settings.element_product_max_search_area
    if limit is not None and area > limit:
        session.execute(
            delete(ElementMatch).where(
                ElementMatch.element_id == element.id,
                ElementMatch.provider != "official_site",
            )
        )
        element.search_status = "whole"
        element.search_note = (
            f"元素框占画面 {area:.0%}，接近整图，已跳过独立检索；请参考整图来源"
        )
        element.updated_at = utcnow()
        session.add(element)
        session.commit()
        return element
    session.execute(
        delete(ElementMatch).where(
            ElementMatch.element_id == element.id,
            ElementMatch.provider != "official_site",
        )
    )
    mode = element_search_mode()
    if mode in {"off", "unavailable"}:
        element.search_status = mode
        element.search_note = (
            "元素检索已关闭"
            if mode == "off"
            else "未配置可用的图搜 provider；切 IMAGE_SEARCH_PROVIDER=local_library 或 google"
        )
        element.updated_at = utcnow()
        session.add(element)
        session.commit()
        return element

    path = stored_path(element.crop_path)
    if not path.exists():
        element.search_status = "error"
        element.search_note = "元素裁剪文件不存在"
        element.updated_at = utcnow()
        session.add(element)
        session.commit()
        return element

    job_id = element.job_id
    # 先提交删除旧命中的事务：WAL 仍只有一个写者，占着写锁等 6–9s 外部请求
    # 会让并发元素检索互相阻塞（busy_timeout 5s）。
    session.commit()
    runtime = runtime or ToolRuntime(session, job_id)
    exact = websearch.exact_pass_enabled("element")

    def run() -> dict | None:
        if mode == "local":
            return imagelib.match(path, max_distance=settings.local_library_max_distance)
        return websearch.live_search(path)

    result = runtime.call(
        tool="element_search",
        input_hash=(
            f"{image_search_provider()}:"
            f"{file_sha256(path)}:{element.id}:exact={int(exact)}:"
            f"orb={int(websearch.orb_enabled())}"
        ),
        fn=run,
        cost_usd=0.0 if mode == "local" else websearch.search_cost_usd(exact=exact),
        mode=mode,
        timeout=websearch.search_timeout(),
    )
    if result.status in {"skipped", "unavailable", "error"}:
        element.search_status = "unavailable" if result.status != "error" else "error"
        element.search_note = result.error or result.status
    elif not result.data:
        element.search_status = "empty"
        element.search_note = "本地图库未命中" if mode == "local" else f"{mode} 未返回结果"
    else:
        _store_matches(session, element, result.data, mode)
    element.updated_at = utcnow()
    session.add(element)
    session.commit()
    return element


def _search_elements_full(
    session: Session,
    elements: list[Element],
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
) -> None:
    """逐元素检索：live 下并发，local/mock 保持串行。

    串行沿用调用方的 runtime；并发时每个元素在自己的 Session 里检索，避免
    SQLAlchemy Session 跨线程共享。``search_element`` 在发外部请求前已提交
    删除旧命中的事务，不会占着 SQLite 写锁等 HTTP。
    """
    if not elements:
        return
    concurrency = max(1, int(settings.element_search_concurrency or 1))
    if concurrency <= 1 or element_search_mode() != "live" or len(elements) <= 1:
        job_id = next(
            (element.job_id for element in elements if element.job_id is not None),
            None,
        )
        runtime = runtime or ToolRuntime(session, job_id)
        for element in elements:
            search_element(session, element, runtime, on_stage=on_stage)
        return

    # 结束调用方可能持有的只读事务；并发线程各自写库（WAL + busy_timeout）。
    session.commit()
    bind = session.get_bind()
    element_ids = [element.id for element in elements if element.id is not None]
    if not element_ids:
        return

    def _one(element_id: int) -> None:
        with Session(bind) as worker_session:
            element = worker_session.get(Element, element_id)
            if element is None:
                return
            try:
                search_element(worker_session, element, on_stage=None)
            except Exception:  # noqa: BLE001 - 单个元素失败不拖垮整批
                logger.warning("元素 %s 检索失败", element_id, exc_info=True)

    if on_stage:
        on_stage("search")
    with ThreadPoolExecutor(max_workers=min(concurrency, len(element_ids))) as pool:
        list(pool.map(_one, element_ids))
    session.expire_all()


def _fast_mode() -> bool:
    strategy = (settings.element_search_strategy or "element").lower()
    return strategy == "fast" and element_search_mode() == "live"


def manual_mode() -> bool:
    """省额度模式：只对 live 付费 provider 生效，本地/回放仍自动检索。"""
    strategy = (settings.element_search_strategy or "").lower()
    return strategy == "manual" and element_search_mode() == "live"


def search_strategy() -> str:
    return (settings.element_search_strategy or "manual").lower()


def _search_candidate_rule(element: Element) -> bool:
    """补搜候选的通用规则：关键类型、未接近整图。"""
    allowed = {
        kind.strip()
        for kind in (settings.element_fast_target_kinds or "").split(",")
        if kind.strip()
    }
    if allowed and element.kind not in allowed:
        return False
    area = _bbox_area_ratio(element.bbox)
    if (
        element.kind == ElementKind.person.value
        and area > settings.element_person_max_search_area
    ):
        return False
    if (
        element.kind == ElementKind.product.value
        and area > settings.element_product_max_search_area
    ):
        return False
    return True


def search_candidates(elements: list[Element]) -> list[Element]:
    """补搜候选：产品/人物/logo，且面积没有接近整图。"""
    return [element for element in elements if _search_candidate_rule(element)]


def _fast_targets(
    elements: list[Element], limit: int | None = None
) -> list[Element]:
    """快速模式补搜对象：未归属的关键元素，按类型优先级取前 N 个。

    ``limit`` 由 planner 给出（额度余额可能比配置上限更小）；为 ``None`` 时
    沿用 ``ELEMENT_FAST_TARGETED``。
    """
    pool = search_candidates(elements)
    priority = {"product": 0, "person": 1, "logo": 2}
    pool.sort(key=lambda item: (priority.get(item.kind, 9), -_bbox_area_ratio(item.bbox)))
    cap = settings.element_fast_targeted if limit is None else limit
    return pool[: max(0, int(cap or 0))]


_SUGGEST_STATUSES = {"manual", "not_searched", "unavailable", "error"}


def search_suggestions(
    elements: list[Element], limit: int | None = None
) -> list[Element]:
    """人工补搜建议：没归属上、还没检索过的关键元素，按既定优先级排序。"""
    pool = [
        element
        for element in elements
        if element.search_status in _SUGGEST_STATUSES
        and _search_candidate_rule(element)
    ]
    priority = {"product": 0, "person": 1, "logo": 2}
    pool.sort(key=lambda item: (priority.get(item.kind, 9), -_bbox_area_ratio(item.bbox)))
    cap = settings.element_suggest_max if limit is None else limit
    return pool[: max(0, int(cap or 0))]


def suggestion_payload(element: Element) -> dict:
    reason = {
        "manual": "整图候选未归属",
        "not_searched": "未单独检索",
        "unavailable": "上次检索不可用",
        "error": "上次检索失败",
    }.get(element.search_status, "待补搜")
    return {
        "id": element.id,
        "kind": element.kind,
        "label": element.label,
        "bbox": element.bbox,
        "reason": reason,
        "search_status": element.search_status,
    }


def search_selected(
    session: Session,
    elements: list[Element],
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
) -> None:
    """人工勾选/建议元素后的补搜入口：直接按元素检索，不再经过自动策略。"""
    _search_elements_full(session, elements, runtime, on_stage=on_stage)


def run_fast_element_search(
    session: Session,
    elements: list[Element],
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
    asset: Asset,
) -> None:
    """快速模式的元素级来源（后台执行）：整图反查 → ORB 归属 → 少量补搜。

    job 同步链路只负责拆分并把元素标为 pending；本函数由 worker 完成后的
    后台任务调用，整图结果优先复用工具层已经写入的 ToolCache / SerpAPI 缓存。
    """
    if on_stage:
        on_stage("search")
    frame_path, frame_meta = frame_info_for_asset(asset, 0)
    job_id = next(
        (element.job_id for element in elements if element.job_id is not None),
        None,
    )
    runtime = runtime or ToolRuntime(session, job_id)
    plan = planner.load(session, asset.id) or {}

    whole: dict = {}
    try:
        result = websearch.search_image(
            runtime,
            frame_path,
            asset_sha256=asset.sha256,
            scene_index=int(frame_meta.get("scene_index") or 0),
            timestamp=float(frame_meta.get("timestamp") or 0.0),
        )
        if result.usable:
            whole = result.data or {}
    except Exception:  # noqa: BLE001 - 整图检索不可用时仍走补搜
        logger.info("快速模式整图检索不可用", exc_info=True)

    matches = [match for match in (whole.get("matches") or []) if isinstance(match, dict)]
    crops: dict[int, Path] = {}
    for element in elements:
        if element.id is None:
            continue
        path = stored_path(element.crop_path)
        if path.exists():
            crops[element.id] = path

    attributed: dict[int, list[dict]] = {}
    if matches and crops:
        try:
            attributed = features.attribute_to_queries(
                crops,
                matches,
                candidate_limit=settings.element_fast_candidates,
                top_per_query=settings.element_fast_attribute_top,
                fetch_timeout=settings.element_fast_fetch_timeout,
            )
        except Exception:  # noqa: BLE001 - 归属失败降级为补搜
            logger.warning("快速模式 ORB 归属失败，降级补搜", exc_info=True)

    element_ids = [element.id for element in elements if element.id is not None]
    if element_ids:
        session.execute(
            delete(ElementMatch).where(
                ElementMatch.element_id.in_(element_ids),
                ElementMatch.provider != "official_site",
            )
        )
        session.commit()

    needs: list[Element] = [
        element for element in elements if not attributed.get(element.id)
    ]
    skip_paid = bool(plan.get("skip_paid_elements"))
    target_limit = plan.get("max_element_searches")
    if manual_mode() or skip_paid:
        targets = []
    elif target_limit is not None:
        targets = _fast_targets(needs, limit=int(target_limit))
    else:
        targets = _fast_targets(needs)
    target_ids = {element.id for element in targets}
    for element in elements:
        hits = attributed.get(element.id) or []
        if hits:
            _store_matches(
                session,
                element,
                {
                    "provider": "whole_image_orb",
                    "matches": hits,
                    "best_guess_labels": whole.get("best_guess_labels") or [],
                },
                "live",
            )
            element.search_note = (
                f"快速模式：整图反查 {len(matches)} 条候选，"
                f"ORB 归属 {len(hits)} 条（未单独调用元素图搜）"
            )
            element.updated_at = utcnow()
            session.add(element)
            session.commit()
        else:
            if element.id in target_ids:
                element.search_status = "pending"
                element.search_note = "快速模式：整图候选未归属，后台补搜中"
            elif skip_paid:
                element.search_status = "not_searched"
                element.search_note = "整图已命中图库同图，自动补搜已跳过（补搜预计不改变结论）"
            elif manual_mode():
                if _search_candidate_rule(element):
                    element.search_status = "manual"
                    element.search_note = "待人工补搜：整图候选未归属（自动补搜已关闭）"
                else:
                    element.search_status = "not_searched"
                    element.search_note = "未单独检索（非关键元素，自动补搜已关闭）"
            elif target_limit == 0 and _search_candidate_rule(element):
                element.search_status = "not_searched"
                element.search_note = "本小时额度不足，自动补搜已跳过"
            else:
                # 不把“没查”伪装成“查过没命中”：装饰/文字等非关键元素如实标未检查。
                element.search_status = "not_searched"
                element.search_note = "未单独检索（整图候选未归属；非关键元素不补搜）"
            element.updated_at = utcnow()
            session.add(element)
            session.commit()

    if targets:
        _search_elements_full(session, targets, runtime, on_stage=None)


def _mark_elements_pending(session: Session, elements: list[Element]) -> None:
    """同步链路：清旧来源、把元素标成 pending，交给后台归属/补搜。"""
    if not elements:
        return
    element_ids = [element.id for element in elements if element.id is not None]
    if element_ids:
        session.execute(
            delete(ElementMatch).where(
                ElementMatch.element_id.in_(element_ids),
                ElementMatch.provider != "official_site",
            )
        )
        session.commit()
    note = (
        "整图归属后待人工补搜（自动补搜已关闭）"
        if manual_mode()
        else "元素级来源后台处理中（整图反查已完成）"
    )
    for element in elements:
        element.search_status = "pending"
        element.search_note = note
        element.updated_at = utcnow()
        session.add(element)
    session.commit()


def _planned_elements(
    elements: list[Element], limit: int | None
) -> tuple[list[Element], list[Element]]:
    """按计划上限切分元素：关键候选优先，其余按原顺序；返回 (检索, 跳过)。"""
    if limit is None or limit >= len(elements):
        return elements, []
    ranked = search_candidates(elements)
    seen = {element.id for element in ranked}
    ranked.extend(element for element in elements if element.id not in seen)
    return ranked[: max(0, limit)], ranked[max(0, limit) :]


def _mark_elements_skipped(
    session: Session, elements: list[Element], note: str
) -> None:
    """按计划跳过的元素：如实标未检索，不伪装成已查或待补。"""
    for element in elements:
        if element.id is None:
            continue
        element.search_status = "not_searched"
        element.search_note = note
        element.updated_at = utcnow()
        session.add(element)
    session.commit()


def _search_elements(
    session: Session,
    elements: list[Element],
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
    asset: Asset | None = None,
    plan: dict | None = None,
) -> None:
    """元素检索入口：live 且 strategy=fast/manual 时只标 pending，来源由后台补。"""
    if not elements:
        return
    if plan is not None:
        if plan.get("strategy") == "off":
            if on_stage:
                on_stage("search")
            _mark_elements_skipped(
                session,
                elements,
                "图搜 provider 未启用或未配置，未发起元素检索",
            )
            return
        if plan.get("live") and plan.get("strategy") in {"manual", "fast"}:
            # 即使整图已判高也交给后台做 ORB 归属（本地），补搜目标会按计划归零。
            if on_stage:
                on_stage("search")
            _mark_elements_pending(session, elements)
            return
        if plan.get("skip_paid_elements"):
            if on_stage:
                on_stage("search")
            _mark_elements_skipped(
                session,
                elements,
                "整图已命中图库同图，自动补搜已跳过（补搜预计不改变结论）",
            )
            return
        targets, skipped = _planned_elements(
            elements, plan.get("max_element_searches")
        )
        if skipped:
            _mark_elements_skipped(session, skipped, "本小时额度不足，未检索")
        if targets:
            _search_elements_full(session, targets, runtime, on_stage=on_stage)
        return
    if asset is not None and (_fast_mode() or manual_mode()):
        if on_stage:
            on_stage("search")
        _mark_elements_pending(session, elements)
        return
    _search_elements_full(session, elements, runtime, on_stage=on_stage)


def list_elements(session: Session, asset_id: int) -> list[Element]:
    return list(
        session.exec(
            select(Element).where(Element.asset_id == asset_id).order_by(Element.id)
        ).all()
    )


def element_payload(session: Session, element: Element) -> dict:
    matches = list(
        session.exec(
            select(ElementMatch)
            .where(ElementMatch.element_id == element.id)
            .order_by(ElementMatch.id)
        ).all()
    )
    matches.sort(
        key=lambda row: (
            0 if row.domain_kind == "official" else 1,
            -(row.similarity if row.similarity is not None else -1),
        )
    )
    outline = session.exec(
        select(ElementOutline).where(ElementOutline.element_id == element.id)
    ).first()
    cutout_url = (
        f"/api/elements/{element.id}/cutout"
        if outline is not None and outline.cutout_path
        else None
    )
    risk = element_risk.assess_element(session, element, matches=matches)
    return {
        "id": element.id,
        "asset_id": element.asset_id,
        "job_id": element.job_id,
        "frame_index": element.frame_index,
        "timestamp": element.timestamp,
        "kind": element.kind,
        "kind_label": ELEMENT_KIND_LABELS.get(element.kind, element.kind),
        "label": element.label,
        "bbox": element.bbox,
        "confidence": element.confidence,
        "source": element.source,
        "search_status": element.search_status,
        "search_note": element.search_note,
        "crop_url": f"/api/elements/{element.id}/crop",
        "cutout_url": cutout_url,
        "frame_url": f"/api/elements/{element.id}/frame",
        "outline": (
            {
                "points": outline.points or [],
                "method": outline.method,
                "cutout_url": cutout_url,
            }
            if outline is not None
            else None
        ),
        "risk": risk,
        "matches": [
            {
                "id": match.id,
                "provider": match.provider,
                "url": match.url,
                "title": match.title,
                "domain_kind": match.domain_kind,
                "match_type": match.match_type,
                "similarity": match.similarity,
                "note": match.note,
            }
            for match in matches
        ],
    }


def _build(
    session: Session,
    asset: Asset,
    job_id: int | None,
    extraction: dict | None,
    signals: list[dict],
    runtime: ToolRuntime | None,
    *,
    search: bool = True,
    on_stage=None,
) -> list[Element]:
    elements: list[Element] = []
    for frame_path, frame_meta in _frames_for_build(asset, extraction):
        if on_stage:
            on_stage("split")
        candidates = split_frame(
            frame_path,
            ocr_lines=frame_meta.get("ocr") or [],
            signals=signals,
            frame_meta=frame_meta,
        )
        elements.extend(
            _persist_candidates(
                session, asset, job_id, frame_path, frame_meta, candidates
            )
        )
    session.commit()
    elements = cleanup_auto_elements(session, asset, elements)
    plan = None
    if settings.element_search_enabled:
        try:
            plan = planner.build(session, asset, job_id, signals, elements)
            planner.save(session, asset, job_id, plan)
        except Exception:  # noqa: BLE001 - 计划失败不能拖垮拆分，回退默认策略
            logger.warning("job %s 调度计划生成失败，按默认策略检索", job_id, exc_info=True)
    if search and settings.element_search_enabled:
        _search_elements(
            session, elements, runtime, on_stage=on_stage, asset=asset, plan=plan
        )
    return elements


def build_for_job(
    session: Session,
    asset: Asset,
    job_id: int | None,
    extraction: dict | None,
    signals: list[dict],
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
) -> list[Element]:
    if not settings.elements_enabled:
        return []
    with _asset_lock(asset.id):
        _delete_auto(session, asset)
        return _build(
            session,
            asset,
            job_id,
            extraction,
            signals,
            runtime,
            on_stage=on_stage,
        )


def _box_area(box: tuple[float, float, float, float] | None) -> float:
    if not box:
        return 0.0
    x1, y1, x2, y2 = box
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _ocr_bbox_for_label(
    lines: list[dict], label: str
) -> tuple[float, float, float, float] | None:
    """在 OCR 行里找品牌标签对应的真实框；取面积最小的一行，避免锁定区过大。"""
    wanted = (label or "").strip()
    if not wanted:
        return None
    best: tuple[float, float, float, float] | None = None
    for line in lines:
        if not isinstance(line, dict):
            continue
        text = str(line.get("text") or "").strip()
        box = line.get("bbox")
        if not text or not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        if text == wanted or wanted in text or text in wanted:
            candidate = tuple(float(value) for value in box)
            if best is None or _box_area(candidate) < _box_area(best):
                best = candidate
    return best


def cleanup_auto_elements(
    session: Session,
    asset: Asset,
    elements: list[Element] | None = None,
) -> list[Element]:
    """清理自动拆分输出：巨框 logo 修正、巨框装饰/文字碎片删除、去重与类型上限。

    只处理 ``source != "manual"`` 的元素；人工框保留。清理在拆分落库后、检索前执行，
    也用于已有素材的读取路径，保证重复拆分的旧数据被收敛。
    """
    rows = elements if elements is not None else list_elements(session, asset.id)
    auto = [
        element
        for element in rows
        if not (element.source or "").startswith("manual")
    ]
    if not auto:
        return rows
    extraction = extract.load_extraction(asset.sha256) or {}
    ocr_lines = (extraction.get("ocr") or {}).get("lines") or []
    delete_ids: set[int] = set()

    # 1) 品牌锁定区可能把 logo 扩到近全图；用 OCR 行框修正，没有对应行则删除
    for element in auto:
        if element.kind != ElementKind.logo.value:
            continue
        box = parse_bbox(element.bbox)
        if box is None or _box_area(box) <= CLEANUP_MAX_LOGO_AREA:
            continue
        corrected = _ocr_bbox_for_label(ocr_lines, element.label)
        if corrected is None:
            delete_ids.add(element.id)
            continue
        x1, y1, x2, y2 = corrected
        margin = 0.01
        new_box = (
            max(0.0, x1 - margin),
            max(0.0, y1 - margin),
            min(1.0, x2 + margin),
            min(1.0, y2 + margin),
        )
        try:
            update_element(
                session,
                element,
                bbox=format_bbox(new_box),
                search=False,
            )
        except Exception as exc:  # noqa: BLE001 - 单条修正失败不拖垮页面
            logger.warning("清理巨框 logo 失败 %s: %s", element.id, exc)
            delete_ids.add(element.id)

    # 2) 删除覆盖大半画面的“装饰”和面积接近 0 的文字碎片
    survivors: list[Element] = []
    for element in auto:
        if element.id in delete_ids:
            continue
        box = parse_bbox(element.bbox)
        area = _box_area(box)
        if (
            element.kind == ElementKind.decoration.value
            and not settings.element_emit_decoration
        ):
            delete_ids.add(element.id)
            continue
        if element.kind == ElementKind.decoration.value and area > CLEANUP_MAX_DECORATION_AREA:
            delete_ids.add(element.id)
            continue
        if element.kind == ElementKind.text.value and area < float(
            settings.element_text_min_area
        ):
            delete_ids.add(element.id)
            continue
        survivors.append(element)

    # 3) 同类型近似去重 + 类型上限；置信度和面积高的优先
    kept: list[Element] = []
    for kind in KIND_ORDER:
        group = [element for element in survivors if element.kind == kind]
        group.sort(
            key=lambda element: (
                float(element.confidence or 0.0),
                _box_area(parse_bbox(element.bbox)),
            ),
            reverse=True,
        )
        chosen: list[Element] = []
        seen_watermark_labels: set[str] = set()
        for element in group:
            box = parse_bbox(element.bbox)
            if box is None:
                delete_ids.add(element.id)
                continue
            if kind == ElementKind.watermark.value:
                # 整图平铺的图库水印会被 OCR 拆成多个同文本框；同文本只保留
                # 置信度/面积最高的一个代表框，避免同一水印重复进人工复核队列。
                label_key = " ".join((element.label or "").casefold().split())
                if label_key:
                    if label_key in seen_watermark_labels:
                        delete_ids.add(element.id)
                        continue
                    seen_watermark_labels.add(label_key)
            if any(
                _iou(box, other_box) > CLEANUP_DEDUPE_IOU
                for other in chosen
                if (other_box := parse_bbox(other.bbox)) is not None
            ):
                delete_ids.add(element.id)
                continue
            if len(chosen) >= CLEANUP_KIND_LIMITS.get(kind, 2):
                delete_ids.add(element.id)
                continue
            chosen.append(element)
        kept.extend(chosen)

    if delete_ids:
        for element in auto:
            if element.id in delete_ids:
                _delete_element_rows(session, element)
        session.commit()
    return [element for element in rows if element.id not in delete_ids]


def ensure_for_asset(
    session: Session,
    asset: Asset,
    *,
    job_id: int | None = None,
    runtime: ToolRuntime | None = None,
    force: bool = False,
    search: bool = True,
) -> list[Element]:
    if not settings.elements_enabled:
        return []
    with _asset_lock(asset.id):
        existing = list_elements(session, asset.id)
        if existing and not force:
            if any(
                not (element.source or "").startswith("manual")
                for element in existing
            ):
                return cleanup_auto_elements(session, asset, existing)
            return existing
        if force:
            _delete_auto(session, asset)
        extraction = extract.load_extraction(asset.sha256)
        signals = _signals_from_findings(session, asset)
        return _build(
            session,
            asset,
            job_id,
            extraction,
            signals,
            runtime,
            search=search,
        )


def _create_from_bbox(
    session: Session,
    asset: Asset,
    *,
    kind: str,
    bbox: tuple[float, float, float, float],
    frame_index: int,
    label: str,
    source: str,
) -> Element:
    """按框创建人工元素：裁剪、贴边 mask、落盘、检索；新增/合并/拆分共用。"""
    frame_path, frame_meta = frame_info_for_asset(asset, frame_index)
    image = _load_image(frame_path)
    crop = _crop(image, bbox)
    outline, cutout = _refine_mask(image, bbox)
    directory = _element_dir(asset)
    directory.mkdir(parents=True, exist_ok=True)
    tag = source.replace(":", "_")
    name = f"{tag}_{kind}_{uuid.uuid4().hex[:8]}.png"
    path = directory / name
    crop.convert("RGB").save(path, format="PNG")
    element = Element(
        asset_id=asset.id,
        job_id=None,
        frame_index=int(frame_meta.get("index") or 0),
        timestamp=frame_meta.get("timestamp"),
        kind=kind,
        label=label[:80],
        bbox=format_bbox(bbox),
        crop_path=_rel_data(path),
        frame_path=_rel_data(frame_path),
        confidence=None,
        source=source,
        search_status="pending",
    )
    session.add(element)
    session.flush()
    _save_outline(
        session,
        element,
        outline,
        cutout,
        "grabcut" if outline else "rect",
    )
    session.commit()
    session.refresh(element)
    if settings.element_search_enabled:
        search_element(session, element)
    return element


def _union_bbox(items: list[Element]) -> tuple[float, float, float, float]:
    boxes = [parse_bbox(item.bbox) for item in items]
    valid = [box for box in boxes if box is not None]
    if not valid:
        raise ValueError("元素缺少有效 bbox")
    return (
        min(box[0] for box in valid),
        min(box[1] for box in valid),
        max(box[2] for box in valid),
        max(box[3] for box in valid),
    )


def merge_elements(
    session: Session,
    asset: Asset,
    element_ids: list[int],
    *,
    kind: str | None = None,
    label: str | None = None,
) -> Element:
    """把同一帧的多个元素合并成一个；用于修掉过分割。"""
    if not settings.elements_enabled:
        raise ValueError("元素拆分未启用")
    ids = list(dict.fromkeys(element_ids))
    if len(ids) < 2:
        raise ValueError("至少选择两个元素")
    items: list[Element] = []
    for element_id in ids:
        element = session.get(Element, element_id)
        if element is None or element.asset_id != asset.id:
            raise ValueError("元素不存在或不属于该素材")
        items.append(element)
    if len({int(item.frame_index or 0) for item in items}) > 1:
        raise ValueError("只能合并同一帧的元素")

    if kind is not None:
        normalized = normalize_kind(kind)
        if normalized is None:
            raise ValueError("未知元素类型")
    else:
        kinds = {item.kind for item in items}
        normalized = items[0].kind if len(kinds) == 1 else ElementKind.other.value

    if label is None:
        labels: list[str] = []
        for item in items:
            if item.label and item.label not in labels:
                labels.append(item.label)
        label = "合并 · " + " + ".join(labels[:3]) if labels else "合并元素"

    merged = _create_from_bbox(
        session,
        asset,
        kind=normalized,
        bbox=_union_bbox(items),
        frame_index=int(items[0].frame_index or 0),
        label=label,
        source="manual:merge",
    )
    for item in items:
        _delete_element_rows(session, item)
    session.commit()
    planner.invalidate(session, asset.id)
    return merged


def split_element(
    session: Session,
    element: Element,
    *,
    bbox: str,
    kind: str | None = None,
    label: str | None = None,
) -> Element:
    """从现有元素中按新框拆出一个元素；原元素保留，用户可再调整/删除。"""
    if not settings.elements_enabled:
        raise ValueError("元素拆分未启用")
    asset = session.get(Asset, element.asset_id)
    if asset is None:
        raise ValueError("元素所属素材不存在")
    parsed = parse_bbox(bbox)
    if parsed is None:
        raise ValueError("bbox 格式应为 x1,y1,x2,y2（0–1）")
    if kind is not None:
        normalized = normalize_kind(kind)
    else:
        normalized = element.kind
    if normalized is None:
        raise ValueError("未知元素类型")
    base_label = element.label or ELEMENT_KIND_LABELS.get(normalized, normalized)
    created = _create_from_bbox(
        session,
        asset,
        kind=normalized,
        bbox=parsed,
        frame_index=int(element.frame_index or 0),
        label=label or f"{base_label}（拆分）",
        source="manual:split",
    )
    planner.invalidate(session, asset.id)
    return created


def add_manual(
    session: Session,
    asset: Asset,
    *,
    kind: str,
    bbox: str,
    frame_index: int = 0,
    label: str = "",
) -> Element:
    if not settings.elements_enabled:
        raise ValueError("元素拆分未启用")
    normalized = normalize_kind(kind)
    if normalized is None:
        raise ValueError("未知元素类型")
    parsed = parse_bbox(bbox)
    if parsed is None:
        raise ValueError("bbox 格式应为 x1,y1,x2,y2（0–1）")
    created = _create_from_bbox(
        session,
        asset,
        kind=normalized,
        bbox=parsed,
        frame_index=frame_index,
        label=label.strip() or ELEMENT_KIND_LABELS.get(normalized, normalized),
        source="manual",
    )
    planner.invalidate(session, asset.id)
    return created


def _brush_binary(mask_png: bytes, size: tuple[int, int]):
    """画笔 PNG → 与原图同尺寸的二值 mask；空蒙版/异常尺寸抛 ValueError。"""
    try:
        import numpy as np

        with Image.open(BytesIO(mask_png)) as raw:
            if (
                raw.width > 4096
                or raw.height > 4096
                or raw.width * raw.height > 16_000_000
            ):
                raise ValueError("画笔蒙版尺寸过大")
            raw.load()
            mask_image = raw.convert("RGBA")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("画笔蒙版无法解析为图片") from exc

    alpha = mask_image.getchannel("A")
    mask_source = alpha if alpha.getextrema()[0] < 255 else mask_image.convert("L")
    mask_source = mask_source.resize(size, Image.Resampling.NEAREST)
    binary = np.where(np.array(mask_source) > 32, 255, 0).astype("uint8")
    if float((binary > 0).mean()) < 0.0005:
        raise ValueError("画笔没有画出有效区域")
    return binary


def _brush_geometry(image: Image.Image, binary):
    """二值 mask → (归一化 bbox, 轮廓点, 透明抠图)。"""
    import numpy as np

    ys, xs = np.where(binary > 0)
    width, height = image.size
    left = int(xs.min())
    top = int(ys.min())
    right = min(width, int(xs.max()) + 1)
    bottom = min(height, int(ys.max()) + 1)
    bbox = (left / width, top / height, right / width, bottom / height)
    points = _mask_to_outline(binary)
    cutout = _masked_cutout(image, binary)
    if cutout is None:
        raise ValueError("画笔区域无法生成抠图，请重试或画大一点")
    if points is None:
        # 人脸/logo/文字等小元素常低于通用轮廓面积阈值（全图 0.3%）；画笔区域
        # 是人工确认的，退回矩形轮廓，避免小元素永远保存不了
        points = [
            (left / width, top / height),
            (right / width, top / height),
            (right / width, bottom / height),
            (left / width, bottom / height),
        ]
    return bbox, points, cutout


def add_brush(
    session: Session,
    asset: Asset,
    *,
    kind: str,
    mask_png: bytes,
    frame_index: int = 0,
    label: str = "",
) -> Element:
    """按画笔蒙版新建元素：蒙版决定 bbox、alpha 抠图与轮廓，不再走 GrabCut。"""
    if not settings.elements_enabled:
        raise ValueError("元素拆分未启用")
    normalized = normalize_kind(kind)
    if normalized is None:
        raise ValueError("未知元素类型")
    frame_path, frame_meta = frame_info_for_asset(asset, frame_index)
    image = _load_image(frame_path)
    binary = _brush_binary(mask_png, image.size)
    bbox, points, cutout = _brush_geometry(image, binary)

    crop = _crop(image, bbox)
    directory = _element_dir(asset)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"manual_brush_{normalized}_{uuid.uuid4().hex[:8]}.png"
    path = directory / name
    crop.convert("RGB").save(path, format="PNG")
    element = Element(
        asset_id=asset.id,
        job_id=None,
        frame_index=int(frame_meta.get("index") or 0),
        timestamp=frame_meta.get("timestamp"),
        kind=normalized,
        label=(label.strip() or f"{ELEMENT_KIND_LABELS.get(normalized, normalized)}（画笔）")[:80],
        bbox=format_bbox(bbox),
        crop_path=_rel_data(path),
        frame_path=_rel_data(frame_path),
        confidence=None,
        source="manual:brush",
        search_status="pending",
    )
    session.add(element)
    session.flush()
    _save_outline(session, element, points, cutout, "brush")
    session.commit()
    session.refresh(element)
    if settings.element_search_enabled:
        search_element(session, element)
    return element


def refine_brush(
    session: Session,
    element: Element,
    *,
    mask_png: bytes,
) -> Element:
    """用画笔蒙版修边已有元素：更新 bbox/抠图/轮廓，清空旧来源后重检。"""
    if not settings.elements_enabled:
        raise ValueError("元素拆分未启用")
    asset = session.get(Asset, element.asset_id)
    if asset is None:
        raise ValueError("元素所属素材不存在")
    frame_path, frame_meta = frame_info_for_asset(asset, int(element.frame_index or 0))
    image = _load_image(frame_path)
    binary = _brush_binary(mask_png, image.size)
    bbox, points, cutout = _brush_geometry(image, binary)

    crop = _crop(image, bbox)
    directory = _element_dir(asset)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"manual_brush_refine_{element.kind}_{uuid.uuid4().hex[:8]}.png"
    path = directory / name
    crop.convert("RGB").save(path, format="PNG")

    element.bbox = format_bbox(bbox)
    element.crop_path = _rel_data(path)
    element.frame_path = _rel_data(frame_path)
    element.timestamp = frame_meta.get("timestamp") or element.timestamp
    element.search_status = "pending"
    element.search_note = ""
    element.updated_at = utcnow()
    session.add(element)
    session.execute(delete(ElementMatch).where(ElementMatch.element_id == element.id))
    session.flush()
    _save_outline(session, element, points, cutout, "brush")
    session.commit()
    session.refresh(element)
    if settings.element_search_enabled:
        search_element(session, element)
    return element


def update_element(
    session: Session,
    element: Element,
    *,
    kind: str | None = None,
    bbox: str | None = None,
    label: str | None = None,
    search: bool = True,
) -> Element:
    changed = False
    if kind is not None:
        normalized = normalize_kind(kind)
        if normalized is None:
            raise ValueError("未知元素类型")
        if normalized != element.kind:
            element.kind = normalized
            changed = True
    if bbox is not None:
        parsed = parse_bbox(bbox)
        if parsed is None:
            raise ValueError("bbox 格式应为 x1,y1,x2,y2（0–1）")
        if format_bbox(parsed) != element.bbox:
            old_path = stored_path(element.crop_path)
            frame_path = stored_path(element.frame_path)
            image = _load_image(frame_path)
            crop = _crop(image, parsed)
            outline, cutout = _refine_mask(image, parsed)
            directory = old_path.parent
            if not directory.exists():
                asset = session.get(Asset, element.asset_id)
                if asset is None:
                    raise ValueError("元素所属素材不存在")
                directory = _element_dir(asset)
            directory.mkdir(parents=True, exist_ok=True)
            name = f"f{element.frame_index:02d}_{element.kind}_{uuid.uuid4().hex[:6]}.png"
            new_path = directory / name
            crop.convert("RGB").save(new_path, format="PNG")
            element.bbox = format_bbox(parsed)
            element.crop_path = _rel_data(new_path)
            if allowed_path(old_path) and old_path.is_file():
                old_path.unlink(missing_ok=True)
            if cutout is None:
                _delete_outline_rows(session, element.id)
            else:
                _save_outline(
                    session,
                    element,
                    outline,
                    cutout,
                    "grabcut" if outline else "rect",
                )
            changed = True
    if label is not None:
        element.label = label.strip()[:80]
        changed = True
    if not changed:
        return element
    session.execute(delete(ElementMatch).where(ElementMatch.element_id == element.id))
    element.search_status = "pending"
    element.search_note = ""
    element.updated_at = utcnow()
    session.add(element)
    session.commit()
    session.refresh(element)
    planner.invalidate(session, element.asset_id)
    if search and settings.element_search_enabled:
        search_element(session, element)
    return element


def delete_element(session: Session, element: Element) -> None:
    asset_id = element.asset_id
    _delete_element_rows(session, element)
    session.commit()
    planner.invalidate(session, asset_id)


def search_all(
    session: Session,
    asset: Asset,
    runtime: ToolRuntime | None = None,
    *,
    on_stage=None,
) -> list[Element]:
    elements = list_elements(session, asset.id)
    _search_elements(session, elements, runtime, on_stage=on_stage, asset=asset)
    if elements and settings.official_site_auto_check:
        from app.pipeline import official_check

        try:
            official_check.auto_run(session, asset, elements)
        except Exception as exc:  # noqa: BLE001 - 自动复核不能打断主流水线
            logger.warning("自动官网复核失败：%s", exc)
    return elements
