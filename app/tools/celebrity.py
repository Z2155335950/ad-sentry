"""公众人物：AWS Rekognition RecognizeCelebrities（PROMPT §8.4）。

合规约束：
- 只对检测到的人脸裁剪后外发，不发送整帧；
- 只落库姓名 / 置信度 / bbox / 时间戳，不落人脸图像或特征；
- 未命中不做任何推断。
mock 读 `fixtures/cache/celebrity.json`（按素材 sha256 + 分镜索引）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx

from app.config import settings
from app.tools import base

logger = logging.getLogger(__name__)

COST_PER_IMAGE_USD = 0.001
MIN_FACE_PIXELS = 32

_SKIN_LOWER = (0, 133, 77)
_SKIN_UPPER = (255, 173, 127)
_eye_cascade = None
_eye_lock = threading.Lock()


def _skin_ratio(bgr) -> float:
    """YCrCb 肤色占比；用于过滤 Haar 在水花/纹理上的误报。"""
    import cv2

    ycrcb = cv2.cvtColor(bgr, cv2.COLOR_BGR2YCrCb)
    mask = cv2.inRange(ycrcb, _SKIN_LOWER, _SKIN_UPPER)
    return float((mask > 0).mean())


def _eye_count(bgr) -> int:
    """人脸框上半部的双眼计数；低肤色（黑白/蓝调）人像的兜底证据。"""
    global _eye_cascade
    try:
        import cv2

        if _eye_cascade is None:
            path = Path(cv2.data.haarcascades) / "haarcascade_eye_tree_eyeglasses.xml"
            _eye_cascade = cv2.CascadeClassifier(str(path))
        if _eye_cascade.empty():
            return 0
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        height, width = gray.shape[:2]
        upper = gray[: max(1, int(height * 0.65)), :]
        size = max(8, min(upper.shape[:2]) // 6)
        with _eye_lock:
            eyes = _eye_cascade.detectMultiScale(upper, 1.1, 4, minSize=(size, size))
        return len(eyes)
    except Exception:
        return 0


def _face_verified(image, x: int, y: int, width: int, height: int) -> bool:
    """Haar 框的二次验证：贴边、肤色或双眼，至少一项通过。

    Haar 没有置信度，水花、纹理和画面边缘的图案会产生误报。这里保留
    「肤色足够」或「双眼齐全」的框；两者都没有的框不生成人物元素，也不出
    肖像权信号。阈值可配，黑白/蓝调人像可关闭验证或调低肤色阈值。
    """
    if not settings.celebrity_face_verify:
        return True
    img_h, img_w = image.shape[:2]
    margin_x = int(settings.celebrity_face_edge_margin * img_w)
    margin_y = int(settings.celebrity_face_edge_margin * img_h)
    if (
        x <= margin_x
        or y <= margin_y
        or x + width >= img_w - margin_x
        or y + height >= img_h - margin_y
    ):
        return False
    crop = image[y : y + height, x : x + width]
    if crop.size == 0:
        return False
    if _skin_ratio(crop) >= settings.celebrity_face_min_skin:
        return True
    if (
        settings.celebrity_face_min_eyes > 0
        and _eye_count(crop) >= settings.celebrity_face_min_eyes
    ):
        return True
    return False


def detect_faces(image_path: str | Path) -> list[str]:
    """本地 Haar 级联找人脸，返回归一化 bbox；不可用时返回空列表。"""
    try:
        import cv2
        import numpy as np

        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        cascade = cv2.CascadeClassifier(str(cascade_path))
        image = cv2.imread(str(image_path))
        if image is None:
            # Windows 中文/非 ASCII 路径下 cv2.imread 会失败，用 imdecode 兜底
            raw = np.fromfile(str(image_path), dtype=np.uint8)
            image = cv2.imdecode(raw, cv2.IMREAD_COLOR) if raw.size else None
        if image is None or cascade.empty():
            return []
        height, width = image.shape[:2]
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        faces = cascade.detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=5, minSize=(MIN_FACE_PIXELS, MIN_FACE_PIXELS)
        )
    except Exception as exc:  # 人脸检测只是裁剪优化，失败就不外发
        logger.debug("人脸检测不可用 %s: %s", image_path, exc)
        return []
    boxes = []
    rejected = 0
    for x, y, w, h in faces:
        if not _face_verified(image, int(x), int(y), int(w), int(h)):
            rejected += 1
            continue
        boxes.append(
            f"{x / width:.3f},{y / height:.3f},{(x + w) / width:.3f},{(y + h) / height:.3f}"
        )
    if rejected:
        logger.debug("人脸二次验证过滤 %s：%d 个框", image_path, rejected)
    return boxes


def crop_face_bytes(image_path: Path, bbox: str, pad_ratio: float = 0.2) -> bytes:
    """裁剪人脸到内存，绝不落盘（PROMPT §2：人脸图像与特征不落盘）。"""
    from io import BytesIO

    from PIL import Image

    x1, y1, x2, y2 = (float(part) for part in bbox.split(","))
    pad_x = (x2 - x1) * pad_ratio
    pad_y = (y2 - y1) * pad_ratio
    with Image.open(image_path) as image:
        width, height = image.size
        left = max(0, int((x1 - pad_x) * width))
        top = max(0, int((y1 - pad_y) * height))
        right = min(width, int((x2 + pad_x) * width))
        bottom = min(height, int((y2 + pad_y) * height))
        crop = image.crop((left, top, right, bottom))
        buffer = BytesIO()
        crop.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def local_detect(image_path: str | Path) -> dict:
    """只做本地人脸检测：返回 bbox，不识别身份、不裁剪、不外发。"""
    faces = detect_faces(image_path)
    return {
        "provider": "local_face",
        "faces": [{"bbox": box, "confidence": None} for box in faces],
        "celebrities": [],
    }


def _sign(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _signature(secret_key: str, date_stamp: str, region: str, service: str, string: str) -> str:
    key = _sign(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    key = _sign(key, region)
    key = _sign(key, service)
    key = _sign(key, "aws4_request")
    return hmac.new(key, string.encode("utf-8"), hashlib.sha256).hexdigest()


def _sigv4_headers(body: bytes) -> tuple[dict, str]:
    region = settings.aws_region
    host = f"rekognition.{region}.amazonaws.com"
    amz_date = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    date_stamp = amz_date[:8]
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {
        "content-type": "application/x-amz-json-1.1",
        "host": host,
        "x-amz-date": amz_date,
        "x-amz-target": "RekognitionService.RecognizeCelebrities",
    }
    signed_headers = ";".join(sorted(headers))
    canonical_headers = "".join(f"{key}:{headers[key]}\n" for key in sorted(headers))
    canonical_request = (
        f"POST\n/\n\n{canonical_headers}\n{signed_headers}\n{payload_hash}"
    )
    scope = f"{date_stamp}/{region}/rekognition/aws4_request"
    string_to_sign = (
        f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n"
        f"{hashlib.sha256(canonical_request.encode('utf-8')).hexdigest()}"
    )
    signature = _signature(
        settings.aws_secret_access_key, date_stamp, region, "rekognition", string_to_sign
    )
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={settings.aws_access_key_id}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    return headers, host


def normalize_response(payload: dict) -> dict:
    celebrities = []
    for face in payload.get("CelebrityFaces") or []:
        box = face.get("BoundingBox") or {}
        left = float(box.get("Left", 0.0))
        top = float(box.get("Top", 0.0))
        width = float(box.get("Width", 0.0))
        height = float(box.get("Height", 0.0))
        celebrities.append(
            {
                "name": face.get("Name"),
                "confidence": round(float(face.get("MatchConfidence") or 0.0) / 100, 3),
                "bbox": f"{left:.3f},{top:.3f},{left + width:.3f},{top + height:.3f}",
            }
        )
    return {
        "provider": "aws_rekognition",
        "celebrities": celebrities,
        "unrecognized_faces": len(payload.get("UnrecognizedFaces") or []),
    }


def _live_recognize(face_bytes: bytes) -> dict:
    if not (settings.aws_access_key_id and settings.aws_secret_access_key):
        raise base.ToolUnavailable("未配置 AWS 凭证")
    body = json.dumps(
        {"Image": {"Bytes": base64.b64encode(face_bytes).decode()}}
    ).encode("utf-8")
    headers, host = _sigv4_headers(body)
    response = httpx.post(
        f"https://{host}/",
        content=body,
        headers=headers,
        timeout=settings.timeout_celebrity,
    )
    response.raise_for_status()
    return normalize_response(response.json())


def recognize(
    runtime: base.ToolRuntime,
    frame_path: str | Path,
    *,
    asset_sha256: str,
    scene_index: int,
    timestamp: float,
) -> base.ToolResult:
    path = Path(frame_path)
    mode = base.effective_mode("celebrity", asset_sha256, scene_index)
    faces = detect_faces(path) if mode in {"live", "local"} else []

    def run() -> dict | None:
        if mode == "local":
            return local_detect(path)
        if mode == "demo":
            return base.demo_entry("celebrity", asset_sha256, scene_index)
        if mode == "mock":
            return base.mock_entry("celebrity", asset_sha256, scene_index)
        if not faces:
            return None
        return _live_recognize(crop_face_bytes(path, faces[0]))

    return runtime.call(
        tool="celebrity",
        input_hash=f"{asset_sha256}:{scene_index}:{timestamp:.2f}",
        fn=run,
        cost_usd=0.0 if mode == "local" else COST_PER_IMAGE_USD,
        mode=mode,
        timeout=settings.timeout_celebrity + 2,
    )
