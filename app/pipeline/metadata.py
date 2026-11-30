"""图片元信息线索：EXIF / XMP / PNG 文本块 → 辅助风险线索。

赛题工具能力第 3 条要求从元信息中提取图库水印、版权声明、相机型号等辅助线索。
本模块只读本地文件、不外传，复用已安装的 Pillow，不新增依赖；解析失败只返回
``error`` + warnings，不阻塞抽取主链路。

产物写入 ``extraction.json`` 的 ``metadata`` 字段，页面与 CSV 直接消费：

- ``fields``：可读字段（EXIF / XMP / PNG 文本 / JPEG 注释）；
- ``clues``：每个字段的风险倾向分类（stock / copyright / ai / camera / software …）；
- ``flags``：按线索归类的聚合法，供页面高亮与 CSV 摘要；
- ``summary``：一行摘要，供元素页与 CSV 展示。
"""

from __future__ import annotations

import html
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

STOCK_RE = re.compile(
    r"(getty|shutterstock|视觉中国|vcg|adobe\s*stock|istock|dreamstime|123rf|"
    r"alamy|depositphotos|pond5|图虫|站酷海洛|corbis|masterfile|stockphoto)",
    re.IGNORECASE,
)
AI_RE = re.compile(
    r"(ai\s*生成|ai[- ]?generated|midjourney|stable\s*diffusion|dall[- ]?e|"
    r"adobe\s*firefly|firefly|豆包|文心一格|通义万相|krea|flux)",
    re.IGNORECASE,
)
COPYRIGHT_RE = re.compile(r"(©|copyright|版权|著作权|all rights reserved)", re.IGNORECASE)
LICENSE_RE = re.compile(r"(licen[cs]e|licensed\s+to|授权|许可)", re.IGNORECASE)
URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)

EXIF_LABELS: dict[str, str] = {
    "Make": "相机品牌",
    "Model": "相机型号",
    "LensModel": "镜头",
    "Software": "软件",
    "Artist": "作者",
    "Copyright": "版权声明",
    "ImageDescription": "图像描述",
    "UserComment": "用户注释",
    "DateTime": "修改时间",
    "DateTimeOriginal": "拍摄时间",
    "DateTimeDigitized": "数字化时间",
    "XPAuthor": "作者（XP）",
    "XPComment": "注释（XP）",
    "XPTitle": "标题（XP）",
    "XPSubject": "主题（XP）",
    "HostComputer": "处理主机",
    "DocumentName": "文档名",
}

XMP_LABELS: dict[str, str] = {
    "dc:rights": "版权声明",
    "dc:creator": "创作者",
    "dc:title": "标题",
    "dc:description": "描述",
    "xmp:CreatorTool": "创作软件",
    "xmpRights:Marked": "权利标记",
    "xmpRights:WebStatement": "权利声明链接",
    "photoshop:Credit": "署名/来源",
    "photoshop:Source": "来源",
}

PNG_LABELS: dict[str, str] = {
    "Author": "作者",
    "Artist": "作者",
    "Copyright": "版权声明",
    "CopyrightNotice": "版权声明",
    "Description": "描述",
    "Comment": "注释",
    "Software": "软件",
    "Creator": "创作软件",
    "Title": "标题",
    "Disclaimer": "免责声明",
    "Source": "来源",
    "Creation Time": "创建时间",
}

INFO_LABELS: dict[str, str] = {
    "Description": "描述",
    "Title": "标题",
    "Author": "作者",
    "Artist": "作者",
    "Copyright": "版权声明",
    "Software": "软件",
}

CAMERA_KEYS = {"Make", "Model", "LensModel"}
SOFTWARE_KEYS = {"Software", "xmp:CreatorTool", "Creator"}
AUTHOR_KEYS = {"Artist", "XPAuthor", "dc:creator", "Author"}
DATE_KEYS = {"DateTime", "DateTimeOriginal", "DateTimeDigitized", "Creation Time"}

_MAX_FIELDS = 40
_MAX_VALUE = 300


def _decode_bytes(raw: bytes) -> str:
    """EXIF/PNG 文本可能是 UTF-8、UTF-16LE、GBK 或带编码前缀的 UserComment。"""
    if not raw:
        return ""
    sample = raw[:40]
    if sample.count(b"\x00") >= max(2, len(sample) // 3):
        return raw.decode("utf-16-le", errors="ignore").strip("\x00 \t\r\n")
    for encoding in ("utf-8", "gb18030", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _text(value: Any, *, encoding: str | None = None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        if encoding is None:
            for prefix, hint in (
                (b"ASCII\x00\x00\x00", "ascii"),
                (b"UNICODE\x00", "utf-16-le"),
                (b"JIS\x00\x00\x00\x00\x00", "shift_jis"),
            ):
                if value.startswith(prefix):
                    value = value[len(prefix) :]
                    encoding = hint
                    break
        value = value.decode(encoding, errors="replace") if encoding else _decode_bytes(value)
    elif isinstance(value, (tuple, list)):
        value = " ".join(_text(item) for item in value if item is not None)
    elif not isinstance(value, str):
        value = str(value)
    value = value.replace("\x00", "").strip()
    return value[:_MAX_VALUE]


def _exif_fields(img) -> list[dict]:
    from PIL import ExifTags

    fields: list[dict] = []
    try:
        exif = img.getexif()
    except Exception:
        return fields
    if not exif:
        return fields

    def add(source: str, tag_id, raw) -> None:
        name = ExifTags.TAGS.get(tag_id, str(tag_id))
        label = EXIF_LABELS.get(name)
        encoding = "utf-16-le" if name.startswith("XP") else None
        value = _text(raw, encoding=encoding)
        if label and value:
            fields.append({"source": source, "key": name, "label": label, "value": value})

    for tag_id, raw in exif.items():
        add("exif", tag_id, raw)

    ifd_enum = getattr(ExifTags, "IFD", None)
    if ifd_enum is not None:
        try:
            for tag_id, raw in (exif.get_ifd(ifd_enum.Exif) or {}).items():
                add("exif", tag_id, raw)
        except Exception:  # 子 IFD 解析失败只丢这部分字段
            logger.debug("EXIF 子 IFD 解析失败", exc_info=True)
    return fields


def _has_gps(img) -> bool:
    from PIL import ExifTags

    ifd_enum = getattr(ExifTags, "IFD", None)
    if ifd_enum is None:
        return False
    try:
        return bool(img.getexif().get_ifd(ifd_enum.GPSInfo))
    except Exception:
        return False


def _xmp_text(img) -> str:
    parts: list[str] = []
    info = getattr(img, "info", {}) or {}
    xmp = info.get("xmp")
    if isinstance(xmp, bytes):
        parts.append(_decode_bytes(xmp))
    elif isinstance(xmp, str):
        parts.append(xmp)
    text_map = getattr(img, "text", {}) or {}
    for key in ("XML:com.adobe.xmp", "XMP", "xmp"):
        value = text_map.get(key)
        if value:
            parts.append(str(value))
    tag_v2 = getattr(img, "tag_v2", {}) or {}
    value = tag_v2.get(700)  # TIFF/WebP 的 XMP 标签
    if isinstance(value, bytes):
        parts.append(_decode_bytes(value))
    elif isinstance(value, str):
        parts.append(value)
    return "\n".join(part for part in parts if part)


def _xmp_fields(xml: str) -> list[dict]:
    fields: list[dict] = []
    if not xml:
        return fields
    for key, label in XMP_LABELS.items():
        match = re.search(
            r"<" + re.escape(key) + r"\b[^>]*>(.*?)</" + re.escape(key) + r">",
            xml,
            re.IGNORECASE | re.DOTALL,
        )
        raw = match.group(1) if match else ""
        if not raw:
            attr = re.search(
                re.escape(key) + r"\s*=\s*[\"']([^\"']+)[\"']", xml, re.IGNORECASE
            )
            raw = attr.group(1) if attr else ""
        if not raw:
            continue
        value = html.unescape(" ".join(re.sub(r"<[^>]+>", " ", raw).split()))
        value = _text(value)
        if value:
            fields.append({"source": "xmp", "key": key, "label": label, "value": value})
    return fields


def _png_fields(img) -> list[dict]:
    fields: list[dict] = []
    text_map = getattr(img, "text", {}) or {}
    for key, raw in text_map.items():
        if key in {"XML:com.adobe.xmp", "Raw profile type exif", "Raw profile type xmp"}:
            continue
        label = PNG_LABELS.get(key) or PNG_LABELS.get(key.lower()) or "PNG 文本"
        value = _text(raw)
        if value:
            fields.append({"source": "png", "key": key, "label": label, "value": value})
    return fields


def _info_fields(img) -> list[dict]:
    fields: list[dict] = []
    info = getattr(img, "info", {}) or {}
    for key, label in INFO_LABELS.items():
        value = _text(info.get(key))
        if value:
            fields.append({"source": "info", "key": key, "label": label, "value": value})
    comment = _text(info.get("comment"))
    if comment:
        fields.append({"source": "jpeg", "key": "Comment", "label": "注释", "value": comment})
    return fields


def _dedupe(fields: list[dict]) -> list[dict]:
    seen: set[tuple[str, str, str]] = set()
    result: list[dict] = []
    for field in fields:
        key = (field["source"], field["key"], field["value"])
        if key in seen:
            continue
        seen.add(key)
        result.append(field)
        if len(result) >= _MAX_FIELDS:
            break
    return result


def _classify(field: dict) -> tuple[str, bool]:
    """返回 (线索类别, 是否风险倾向)。风险倾向只表示值得人工核对。"""
    key = field["key"]
    text = f"{key} {field['value']}"
    if STOCK_RE.search(text):
        return "stock", True
    if AI_RE.search(text):
        return "ai", True
    if COPYRIGHT_RE.search(text):
        return "copyright", True
    if key == "xmpRights:Marked" and field["value"].strip().lower() in {"true", "1"}:
        return "copyright", True
    if LICENSE_RE.search(text):
        return "license", False
    if key in CAMERA_KEYS:
        return "camera", False
    if key in SOFTWARE_KEYS:
        return "software", False
    if key in AUTHOR_KEYS:
        return "author", False
    if key in DATE_KEYS:
        return "dates", False
    return "other", False


def _first(fields: list[dict], keys: set[str]) -> str:
    for field in fields:
        if field["key"] in keys and field["value"]:
            return field["value"]
    return ""


def _build_flags(fields: list[dict]) -> dict:
    flags = {
        "stock_watermark": [],
        "copyright_notice": [],
        "ai_generated": [],
        "license_hint": [],
        "camera": "",
        "software": "",
        "author": "",
        "dates": [],
        "urls": [],
        "gps": False,
    }
    for field in fields:
        category, _risk = _classify(field)
        value = field["value"]
        if category == "stock":
            flags["stock_watermark"].append(value)
        elif category == "copyright":
            flags["copyright_notice"].append(value)
        if category == "ai" and value not in flags["ai_generated"]:
            flags["ai_generated"].append(value)
        if category == "license":
            flags["license_hint"].append(value)
        if category == "dates" and value not in flags["dates"]:
            flags["dates"].append(value)
        for url in URL_RE.findall(value):
            if url not in flags["urls"] and len(flags["urls"]) < 5:
                flags["urls"].append(url)

    make = _first(fields, {"Make"})
    model = _first(fields, {"Model"})
    lens = _first(fields, {"LensModel"})
    flags["camera"] = " ".join(part for part in (make, model or lens) if part)
    flags["software"] = _first(fields, SOFTWARE_KEYS)
    flags["author"] = _first(fields, AUTHOR_KEYS)
    return flags


def _summary(fields: list[dict], flags: dict) -> str:
    parts: list[str] = []
    if flags["camera"]:
        parts.append(f"相机 {flags['camera']}")
    if flags["software"]:
        parts.append(f"软件 {flags['software']}")
    if flags["author"]:
        parts.append(f"作者 {flags['author']}")
    notices = list(flags["stock_watermark"]) + [
        value for value in flags["copyright_notice"] if value not in flags["stock_watermark"]
    ]
    if notices:
        parts.append(f"版权声明 {notices[0]}")
    if flags["ai_generated"]:
        parts.append(f"AI 线索 {flags['ai_generated'][0]}")
    if flags["gps"]:
        parts.append("含 GPS 定位")
    if not parts and fields:
        parts.append(f"{fields[0]['label']} {fields[0]['value']}")
    return "；".join(parts)[:_MAX_VALUE]


def extract_metadata(path: str | Path) -> dict:
    """读取图片元信息；任何异常只降级为 status=error + warning。"""
    result: dict = {
        "status": "skipped",
        "format": None,
        "fields": [],
        "clues": [],
        "flags": {},
        "summary": "",
        "warnings": [],
    }
    try:
        from PIL import Image
    except Exception as exc:  # Pillow 缺失时如实降级
        result["status"] = "unavailable"
        result["warnings"].append(f"metadata:pilow_unavailable:{exc}"[:300])
        return result

    try:
        with Image.open(path) as img:
            result["format"] = img.format
            fields = _exif_fields(img)
            fields.extend(_xmp_fields(_xmp_text(img)))
            fields.extend(_png_fields(img))
            fields.extend(_info_fields(img))
            gps = _has_gps(img)
    except Exception as exc:
        logger.warning("元信息解析失败: %s", path, exc_info=True)
        result["status"] = "error"
        result["warnings"].append(f"metadata:{type(exc).__name__}: {exc}"[:300])
        return result

    fields = _dedupe(fields)
    flags = _build_flags(fields)
    flags["gps"] = gps
    clues = [
        {
            "category": category,
            "risk": risk,
            "source": field["source"],
            "field": field["key"],
            "label": field["label"],
            "value": field["value"],
        }
        for field in fields
        for category, risk in [_classify(field)]
    ]
    summary = _summary(fields, flags)
    if not fields:
        summary = "未检测到 EXIF/XMP/PNG 元信息线索"
    result.update(
        {
            "status": "ok" if fields else "empty",
            "fields": fields,
            "clues": clues,
            "flags": flags,
            "summary": summary,
        }
    )
    return result


def metadata_signals(metadata: dict | None) -> list[dict]:
    """把元信息中的风险倾向线索转成 Finding 候选（P2，中风险信号）。

    元信息可以被编辑或继承自模板，只作辅助线索；图库/版权声明与 AI 生成线索
    分别合成一条信号，避免同一素材刷出多条低价值 Finding。
    """
    if not metadata or metadata.get("status") != "ok":
        return []
    flags = metadata.get("flags") or {}
    fields = metadata.get("fields") or []
    signals: list[dict] = []

    notices = list(flags.get("stock_watermark") or [])
    notices.extend(
        value
        for value in flags.get("copyright_notice") or []
        if value not in notices
    )
    if notices:
        evidence = []
        for field in fields:
            if field.get("value") in notices[:3]:
                evidence.append(
                    {
                        "kind": "metadata",
                        "note": (
                            f"{field['label']}（{field['source']}:{field['key']}）："
                            f"{field['value']}"
                        ),
                    }
                )
        for url in (flags.get("urls") or [])[:3]:
            evidence.append(
                {"kind": "reference", "ref_url": url, "note": "元信息中的权利声明链接"}
            )
        if not evidence:
            evidence = [{"kind": "metadata", "note": "元信息命中图库/版权关键词"}]
        signals.append(
            {
                "tool": "metadata",
                "category": "copyright_image",
                "level": "P2",
                "confidence": None,
                "suggestion": (
                    f"元信息包含疑似图库/版权声明「{notices[0]}」，"
                    "请核对原始素材授权；元信息可被改写，仅作辅助线索。"
                ),
                "dedupe_key": "metadata:copyright",
                "evidence": evidence,
            }
        )

    if flags.get("ai_generated"):
        value = flags["ai_generated"][0]
        signals.append(
            {
                "tool": "metadata",
                "category": "ai_generated",
                "level": "P2",
                "confidence": None,
                "suggestion": (
                    f"元信息显示素材可能由 AI 生成（{value}），"
                    "请按投放平台要求标注或补充来源说明。"
                ),
                "dedupe_key": "metadata:ai",
                "evidence": [{"kind": "metadata", "note": f"AI 生成线索：{value}"}],
            }
        )
    return signals
