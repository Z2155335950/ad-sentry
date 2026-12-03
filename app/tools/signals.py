"""工具结果 → 风险信号（Finding 候选）。定级照 PROMPT §8/§11，措辞不出现「侵权」。"""

from __future__ import annotations

from app.config import settings
from app.tools import base, websearch


def _frame_evidence(frame: dict) -> dict:
    return {
        "kind": "timestamp",
        "t_start": frame.get("timestamp"),
        "note": f"关键帧 #{frame.get('index')}（分镜 {frame.get('scene_index')}）",
    }


def websearch_signals(result: base.ToolResult, *, frame: dict) -> list[dict]:
    if not result.usable or result.status == "empty":
        return []
    assessed = websearch.assess(result.data)
    if not assessed["level"]:
        return []
    # 与元素风险链同一口径：图库 full/partial 才 P0；公开网络同图 P2（中风险
    # 线索，需人工确认授权）；只有品牌官网 strong 或弱视觉相似落 P3（待确认）。
    finding_level = websearch.finding_level(result.data) or "P3"

    matches = assessed["matches"]
    best = matches[0]
    official_strong = any(
        match.get("domain_kind") == "official"
        and str(match.get("match_type") or "").lower()
        not in websearch.WEAK_MATCH_TYPES
        for match in (result.data.get("matches") or [])
    )
    public_strong = next(
        (
            match
            for match in (result.data.get("matches") or [])
            if str(match.get("match_type") or "").lower()
            not in websearch.WEAK_MATCH_TYPES
            and match.get("domain_kind") != "official"
        ),
        best,
    )
    domain_labels = {
        "stock": "图库站点",
        "free_stock": "免费图库",
        "official": "品牌官网",
        "ecommerce": "电商站点",
        "social": "社交平台",
        "blog": "博客",
        "unknown": "来源未知",
    }
    evidence = [
        {
            "kind": "reference",
            "ref_url": match["url"],
            "ref_record_id": match.get("ref_record_id") or f"web:{match['match_type']}",
            "note": " · ".join(
                part
                for part in (
                    match.get("title"),
                    domain_labels.get(match.get("domain_kind"), "来源未知"),
                    f"{match['match_type']} match",
                    match.get("note"),
                )
                if part
            ),
        }
        for match in matches
    ]
    evidence.append(_frame_evidence(frame))

    if finding_level == "P0":
        suggestion = (
            f"检测到疑似版权图像：检索到图库站点页面「{best.get('title') or best['url']}」，"
            "建议上线前核实素材授权来源。"
        )
    elif finding_level == "P2":
        if public_strong.get("domain_kind") == "free_stock":
            suggestion = (
                f"检索到免费图库来源「{public_strong.get('title') or public_strong['url']}」，"
                "免费许可仍需核对署名、肖像与商标条款后再投放。"
            )
        else:
            suggestion = (
                f"检索到公开网络同图线索「{public_strong.get('title') or public_strong['url']}」，"
                "来源与授权范围需人工确认后再投放。"
            )
    elif official_strong:
        suggestion = "检索到品牌官网来源，确认是否为本品牌授权素材。"
    else:
        suggestion = "画面与公开图像存在视觉相似，建议补充素材来源说明后再投放。"

    return [
        {
            "tool": "image_search",
            "category": "copyright_image",
            "level": finding_level,
            "confidence": assessed["confidence"],
            "suggestion": suggestion,
            "dedupe_key": f"copyright_image:{best['url']}",
            "evidence": evidence,
        }
    ]


def celebrity_signals(result: base.ToolResult, *, frame: dict) -> list[dict]:
    if not result.usable or result.status == "empty":
        return []
    signals = []
    for celebrity in result.data.get("celebrities") or []:
        confidence = float(celebrity.get("confidence") or 0.0)
        if confidence < settings.celebrity_min_confidence:
            continue
        name = celebrity.get("name") or "未具名公众人物"
        evidence = [
            {
                "kind": "reference",
                "ref_record_id": f"rekognition:{name}",
                "note": f"AWS Rekognition 名人识别（{result.mode}），置信 {confidence:.2f}",
            }
        ]
        if celebrity.get("bbox"):
            evidence.append(
                {"kind": "bbox", "bbox": celebrity["bbox"], "note": "人脸区域"}
            )
        evidence.append(_frame_evidence(frame))
        signals.append(
            {
                "tool": "celebrity",
                "category": "celebrity",
                "level": "P1",
                "confidence": confidence,
                "suggestion": f"疑似出现公众人物「{name}」，肖像授权与使用范围需确认。",
                "dedupe_key": f"celebrity:{name}",
                "evidence": evidence,
            }
        )
    return signals


def _bbox_area(value) -> float:
    try:
        x1, y1, x2, y2 = (float(part) for part in str(value).split(","))
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def face_present_signals(result: base.ToolResult, *, frame: dict) -> list[dict]:
    """本地人脸检测：只提示“有人脸”，不识别身份，定级固定 P2。"""
    if not result.usable or result.data.get("provider") != "local_face":
        return []
    faces = result.data.get("faces") or []
    if not faces:
        return []

    largest = max(faces, key=lambda face: _bbox_area(face.get("bbox")))
    evidence = [
        {
            "kind": "metadata",
            "note": "本地人脸检测（不识别身份，不外传人脸）",
        }
    ]
    if largest.get("bbox"):
        evidence.append(
            {"kind": "bbox", "bbox": largest["bbox"], "note": "人脸区域"}
        )
    evidence.append(_frame_evidence(frame))
    return [
        {
            "tool": "celebrity",
            "category": "celebrity",
            "level": "P2",
            "confidence": None,
            "suggestion": (
                "画面出现人脸，涉及肖像权，请确认肖像授权与使用范围；"
                "若为 AI 生成人脸，按平台要求标注。"
            ),
            "dedupe_key": "celebrity:face_present",
            "evidence": evidence,
        }
    ]


def music_signals(windows: list[dict], results: list[base.ToolResult]) -> list[dict]:
    identified: dict[str, dict] = {}
    no_match_windows: list[dict] = []

    for window, result in zip(windows, results, strict=False):
        if not result.usable or result.status == "empty":
            continue
        data = result.data or {}
        status = data.get("status")
        if status == "identified" and data.get("title"):
            key = f"{data['title']}|{','.join(data.get('artists') or [])}"
            identified.setdefault(key, {**data, "window": window})
        elif status == "no_match":
            no_match_windows.append(window)

    signals = []
    for entry in list(identified.values())[:2]:
        artist = "、".join(entry.get("artists") or []) or "未知艺术家"
        window = entry["window"]
        evidence = [
            {
                "kind": "reference",
                "ref_record_id": f"acrcloud:{entry['title']}",
                "note": " · ".join(
                    part
                    for part in (
                        f"ACRCloud 识别：{entry['title']} - {artist}",
                        f"厂牌 {entry.get('label')}" if entry.get("label") else None,
                        f"匹配度 {entry['score']:.2f}" if entry.get("score") is not None else None,
                    )
                    if part
                ),
            },
            {
                "kind": "timestamp",
                "t_start": window["start"],
                "t_end": window["end"],
                "note": f"音频窗口 {window['index'] + 1}",
            },
        ]
        signals.append(
            {
                "tool": "music",
                "category": "bgm",
                "level": "P2",
                "confidence": entry.get("score"),
                "suggestion": (
                    f"识别到背景音乐《{entry['title']}》（{artist}），"
                    "请核对 BGM 授权范围与投放地域。"
                ),
                "dedupe_key": f"bgm:{entry['title']}",
                "evidence": evidence,
            }
        )

    if not identified and no_match_windows:
        window = no_match_windows[0]
        signals.append(
            {
                "tool": "music",
                "category": "bgm",
                "level": "P2",
                "confidence": None,
                "suggestion": "未识别出背景音乐，上线前请确认音源授权。",
                "dedupe_key": "bgm:unknown",
                "evidence": [
                    {
                        "kind": "metadata",
                        "note": "ACRCloud 未匹配（code 1001），无法核验授权",
                    },
                    {
                        "kind": "timestamp",
                        "t_start": window["start"],
                        "t_end": window["end"],
                        "note": "首个未识别窗口",
                    },
                ],
            }
        )
    return signals
