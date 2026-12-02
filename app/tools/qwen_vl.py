"""千问 VL（DashScope OpenAI 兼容接口）元素提案：大模型出语义框，不负责抠图。

- 只输出 bbox；调用方（``pipeline/elements.py``）用现有 GrabCut 贴边、生成轮廓与 alpha。
- 成本保护与 SerpAPI 样例回放一致：默认 ``ELEMENT_VLM_CACHE_ONLY=true``，只读
  ``fixtures/cache/qwen_vl/<图片 sha256>.json``；没有录制结果就返回 ``ToolUnavailable``，
  不联网、不耗 token。录制用 ``scripts/record_qwen_vl_sample.py <图片> --live``。
- 坐标兼容模型的三种习惯：0–1000 网格（提示词要求，默认）、像素（>1000）、
  0–1 浮点（≤1.5），统一收敛成归一化 0–1。
- 模型只提案，不做判定：返回的 kind/label 会再经过调用方的 IoU 门控与类型上限裁剪。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image

from app.config import settings
from app.models import ELEMENT_KIND_LABELS
from app.tools import base

logger = logging.getLogger(__name__)

MAX_SIDE_LIMIT = 2048
MIN_BOX_NORMALIZED = 0.002
MAX_BOX_AREA = 0.95

_KIND_ALIASES = {
    "product": "product",
    "商品": "product",
    "产品": "product",
    "产品主体": "product",
    "主体": "product",
    "person": "person",
    "people": "person",
    "人物": "person",
    "模特": "person",
    "logo": "logo",
    "brand": "logo",
    "brand logo": "logo",
    "标识": "logo",
    "标志": "logo",
    "品牌": "logo",
    "text": "text",
    "文字": "text",
    "文案": "text",
    "标题": "text",
    "watermark": "watermark",
    "水印": "watermark",
    "copyright": "watermark",
    "版权信息": "watermark",
    "decoration": "decoration",
    "装饰": "decoration",
    "装饰元素": "decoration",
    "图形": "decoration",
    "图案": "decoration",
    "other": "other",
    "其他": "other",
    "其它": "other",
    "background": "background",
    "背景": "background",
}

_KIND_CONFIDENCE = {
    "person": 0.70,
    "product": 0.62,
    "logo": 0.60,
    "text": 0.50,
    "watermark": 0.45,
    "decoration": 0.40,
    "other": 0.35,
}
# 背景由拆分流程用前景反选生成，模型不要输出；即使输出了也在这里丢掉
_DROP_KINDS = {"background"}


def mode() -> str:
    value = str(settings.element_vlm_mode or "off").strip().lower()
    return value if value in {"off", "supplement", "primary"} else "off"


def enabled() -> bool:
    return mode() != "off"


def confidence_for(kind: str) -> float:
    return _KIND_CONFIDENCE.get(kind, 0.35)


def normalize_kind(value) -> str | None:
    text = str(value or "").strip().casefold()
    if not text:
        return None
    if text in _KIND_ALIASES:
        return _KIND_ALIASES[text]
    for alias, kind in _KIND_ALIASES.items():
        if alias and alias in text:
            return kind
    return None


def _api_key() -> str:
    key = (settings.dashscope_api_key or "").strip()
    if not key:
        raise base.ToolUnavailable("未配置 DASHSCOPE_API_KEY")
    return key


def build_prompt(width: int, height: int, limit: int | None = None) -> str:
    cap = max(1, min(50, limit if limit is not None else settings.element_vlm_max_elements))
    return (
        "你是广告素材审阅助手。请找出画面中所有可独立反查版权的元素，"
        "严格按 JSON 数组输出，不要输出解释或 Markdown 代码块。\n"
        '每个元素格式：{"type": "...", "label": "简短描述或品牌名", '
        '"bbox": [x1, y1, x2, y2]}\n'
        "type 只能取：product（产品/商品）、person（人物）、logo（品牌标识/图形标）、"
        "text（广告文字）、watermark（水印/版权标记）、decoration（装饰图形）、"
        "other（其他）。\n"
        "不要输出背景，不要把多个物体合并成一个框，同一物体只输出一次。\n"
        f"图像尺寸为 {width}x{height} 像素。bbox 使用相对该尺寸的 0–1000 归一化坐标"
        "（x=0 最左、x=1000 最右；y=0 最上、y=1000 最下），"
        "格式为 [x1, y1, x2, y2]。\n"
        f"最多输出 {cap} 个元素；没有合适元素时输出 []。"
    )


def encode_image(path: str | Path) -> tuple[str, int, int]:
    """RGBA 铺白底、限制最长边后转 JPEG data URI；返回 (data_uri, 宽, 高)。"""
    with Image.open(path) as source:
        image = source.convert("RGBA")
    background = Image.new("RGB", image.size, (255, 255, 255))
    background.paste(image, mask=image.getchannel("A"))
    width, height = background.size
    longest = max(width, height)
    limit = max(256, min(int(settings.element_vlm_max_side or 1024), MAX_SIDE_LIMIT))
    if longest > limit:
        scale = limit / longest
        background = background.resize(
            (max(1, int(width * scale)), max(1, int(height * scale))),
            Image.Resampling.LANCZOS,
        )
    buffer = BytesIO()
    background.save(buffer, format="JPEG", quality=85, optimize=True)
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{data}", background.width, background.height


def _extract_json(text: str):
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    fenced = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S | re.I)
    if fenced:
        cleaned = fenced.group(1).strip()
    try:
        return json.loads(cleaned)
    except ValueError:
        pass
    for left, right in (("[", "]"), ("{", "}")):
        start, end = cleaned.find(left), cleaned.rfind(right)
        if start != -1 and end > start:
            try:
                return json.loads(cleaned[start : end + 1])
            except ValueError:
                continue
    return None


def _coords(value) -> tuple[float, float, float, float] | None:
    try:
        if isinstance(value, dict):
            for keys in (
                ("x1", "y1", "x2", "y2"),
                ("left", "top", "right", "bottom"),
                ("xmin", "ymin", "xmax", "ymax"),
            ):
                if all(key in value for key in keys):
                    return (
                        float(value[keys[0]]),
                        float(value[keys[1]]),
                        float(value[keys[2]]),
                        float(value[keys[3]]),
                    )
            nested = value.get("bbox")
            return _coords(nested) if nested is not None else None
        if isinstance(value, str):
            parts = [part for part in re.split(r"[,;\s]+", value.strip()) if part]
        else:
            parts = list(value)
        if len(parts) != 4:
            return None
        return (float(parts[0]), float(parts[1]), float(parts[2]), float(parts[3]))
    except (TypeError, ValueError):
        return None


def _iou(left, right) -> float:
    lx1, ly1, lx2, ly2 = left
    rx1, ry1, rx2, ry2 = right
    ix1, iy1 = max(lx1, rx1), max(ly1, ry1)
    ix2, iy2 = min(lx2, rx2), min(ly2, ry2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    intersection = (ix2 - ix1) * (iy2 - iy1)
    union = (lx2 - lx1) * (ly2 - ly1) + (rx2 - rx1) * (ry2 - ry1) - intersection
    return intersection / union if union > 0 else 0.0


def normalize_elements(
    content: str, width: int, height: int, *, limit: int | None = None
) -> list[dict]:
    """把模型输出收敛成 [{"kind", "label", "bbox": 归一化 0–1 四元组}]。"""
    if width <= 0 or height <= 0:
        return []
    payload = _extract_json(content)
    if isinstance(payload, dict):
        for key in ("elements", "items", "results", "boxes"):
            if isinstance(payload.get(key), list):
                payload = payload[key]
                break
        else:
            payload = [payload] if payload.get("bbox") is not None else []
    if not isinstance(payload, list):
        return []

    entries: list[tuple[str, dict, tuple[float, float, float, float]]] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        kind = normalize_kind(item.get("type") or item.get("kind") or item.get("label"))
        if kind is None or kind in _DROP_KINDS:
            continue
        coords = _coords(item.get("bbox") if "bbox" in item else item)
        if coords is None:
            continue
        entries.append((kind, item, coords))
    if not entries:
        return []

    max_coord = max(max(abs(value) for value in coords) for _kind, _item, coords in entries)
    # 千问 VL 的 grounding 习惯是 0–1000 归一化网格（实测 1024x576 图给出 y=986）；
    # 提示词也按 0–1000 要求，因此 ≤1000 默认按网格解释；>1000 视为像素；
    # ≤1.5 视为 0–1 浮点。三种写法的归一化结果都在这里收敛。
    if max_coord <= 1.5:
        scale_x, scale_y = float(width), float(height)
    elif max_coord > 1000:
        scale_x = scale_y = 1.0
    else:
        scale_x, scale_y = width / 1000.0, height / 1000.0

    cap = max(
        1, min(50, limit if limit is not None else settings.element_vlm_max_elements)
    )
    result: list[dict] = []
    for kind, item, coords in entries:
        x1, y1, x2, y2 = coords
        left, right = sorted((x1 * scale_x, x2 * scale_x))
        top, bottom = sorted((y1 * scale_y, y2 * scale_y))
        box = (
            max(0.0, min(1.0, left / width)),
            max(0.0, min(1.0, top / height)),
            max(0.0, min(1.0, right / width)),
            max(0.0, min(1.0, bottom / height)),
        )
        if box[2] - box[0] < MIN_BOX_NORMALIZED or box[3] - box[1] < MIN_BOX_NORMALIZED:
            continue
        if (box[2] - box[0]) * (box[3] - box[1]) > MAX_BOX_AREA:
            continue
        if any(_iou(box, other["bbox"]) > 0.6 for other in result):
            continue
        label_text = str(item.get("label") or "").strip()[:40]
        if not label_text or normalize_kind(label_text) == kind:
            label_text = ELEMENT_KIND_LABELS.get(kind, kind)
        result.append(
            {
                "kind": kind,
                "label": label_text,
                # 存成 list，缓存 JSON 往返后结构不变
                "bbox": [round(value, 4) for value in box],
            }
        )
        if len(result) >= cap:
            break
    return result


def chat(data_uri: str, prompt: str) -> str:
    key = _api_key()
    url = settings.element_vlm_base_url.rstrip("/") + "/chat/completions"
    body = {
        "model": settings.element_vlm_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": data_uri}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0,
        # 输出只有元素 JSON，限 1024 token 防模型跑偏时无限生成
        "max_tokens": 1024,
    }
    response = httpx.post(
        url,
        headers={"Authorization": f"Bearer {key}"},
        json=body,
        timeout=settings.element_vlm_timeout,
    )
    response.raise_for_status()
    payload = response.json()
    choices = payload.get("choices") or []
    message = (choices[0] if choices else {}).get("message") or {}
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict)
        )
    if not content:
        raise base.ToolError("千问 VL 未返回内容")
    return str(content)


def cache_dir() -> Path:
    return Path(settings.element_vlm_cache_dir)


def cache_path(image_path: str | Path) -> Path:
    digest = hashlib.sha256(Path(image_path).read_bytes()).hexdigest()
    return cache_dir() / f"{digest}.json"


def load_cached(image_path: str | Path) -> dict | None:
    path = cache_path(image_path)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("千问 VL 样例缓存读取失败 %s: %s", path, exc)
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("elements"), list):
        return None
    return payload


def save_cached(image_path: str | Path, data: dict) -> Path:
    path = cache_path(image_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + f".{int(time.time())}.tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)
    return path


def detect_elements(image_path: str | Path, *, allow_live: bool | None = None) -> list[dict]:
    """先读样例缓存；允许 live 时才调用千问 VL，并把归一化结果写回缓存。"""
    path = Path(image_path)
    cached = load_cached(path)
    if cached is not None:
        meta = cached.get("_meta") or {}
        width = int(meta.get("width") or 0)
        height = int(meta.get("height") or 0)
        raw = cached.get("raw")
        # 缓存保留原始响应：解析规则升级后，旧样例无需重新录制即可按新规则重算
        if raw and width > 0 and height > 0:
            return normalize_elements(str(raw), width, height)
        return list(cached.get("elements") or [])
    if allow_live is None:
        allow_live = not settings.element_vlm_cache_only
    if not allow_live:
        raise base.ToolUnavailable(
            "千问 VL 处于样例回放模式：该图片还没有录制结果；"
            "如需真实调用，用 scripts/record_qwen_vl_sample.py --live 录制一次"
        )
    started = time.perf_counter()
    data_uri, width, height = encode_image(path)
    raw = chat(data_uri, build_prompt(width, height))
    elements = normalize_elements(raw, width, height)
    payload = {
        "provider": "qwen_vl",
        "model": settings.element_vlm_model,
        "elements": elements,
        "raw": raw,
        "_meta": {
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "query_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "source_path": path.as_posix(),
            "width": width,
            "height": height,
            "element_count": len(elements),
            "latency_s": round(time.perf_counter() - started, 3),
        },
    }
    save_cached(path, payload)
    logger.info(
        "千问 VL 录制完成：%s，元素 %d 个（%.2fs）",
        path,
        len(elements),
        payload["_meta"]["latency_s"],
    )
    return elements
