"""广告合规：离线违禁词/绝对化用语匹配（不做侵权判定）。

输入是 OCR 逐行文本，输出是带 bbox 的合规提示信号（P2/P3）。词表内置常见
绝对化用语、医疗功效与平台禁词，可用 ``CLAIMS_LEXICON`` 指向 JSON 追加：

    [{"term": "全网最低", "severity": "hard", "note": "绝对化用语"}]

severity：``hard`` → P2（明确禁用/功效断言），``soft`` → P3（绝对化、夸大）。
"""

from __future__ import annotations

import json
import logging
import re
from functools import lru_cache
from pathlib import Path

from app.config import settings
from app.tools import trademark

logger = logging.getLogger(__name__)

# term, severity, note
SEED_CLAIMS: tuple[tuple[str, str, str], ...] = (
    ("国家级", "hard", "绝对化用语"),
    ("最高级", "hard", "绝对化用语"),
    ("最佳", "hard", "绝对化用语"),
    ("顶级", "hard", "绝对化用语"),
    ("世界级", "hard", "绝对化用语"),
    ("万能", "hard", "夸大功效"),
    ("100%有效", "hard", "功效断言"),
    ("百分百有效", "hard", "功效断言"),
    ("根治", "hard", "医疗功效断言"),
    ("治愈", "hard", "医疗功效断言"),
    ("药到病除", "hard", "医疗功效断言"),
    ("无副作用", "hard", "医疗功效断言"),
    ("永久有效", "hard", "夸大承诺"),
    ("绝对安全", "hard", "夸大承诺"),
    ("保证有效", "hard", "夸大承诺"),
    ("史上最", "soft", "绝对化用语"),
    ("全网最低", "soft", "绝对化用语"),
    ("最低价", "soft", "价格绝对化"),
    ("销量第一", "soft", "排名断言"),
    ("效果最好", "soft", "绝对化用语"),
    ("最多人选择", "soft", "排名断言"),
    ("唯一", "soft", "绝对化用语"),
    ("首个", "soft", "绝对化用语"),
    ("首家", "soft", "绝对化用语"),
    ("第一", "soft", "绝对化用语"),
    ("领先", "soft", "比较性表述"),
    ("极致", "soft", "绝对化用语"),
    ("no.1", "soft", "排名断言"),
    ("number one", "soft", "排名断言"),
    ("best", "soft", "绝对化用语"),
    ("top 1", "soft", "排名断言"),
    ("guaranteed", "soft", "夸大承诺"),
    ("miracle", "soft", "夸大功效"),
    ("cure", "soft", "医疗功效断言"),
    ("fda approved", "soft", "资质断言"),
    ("risk-free", "soft", "夸大承诺"),
)

# 「第一」多为序号/地名，出现这些后缀时不算绝对化用语。
_ORDINAL_SUFFIX = re.compile(
    r"^(季度|届|部分|集|章|条|步|批|次|期|天|周|个月|月|年|时间|印象|视角|"
    r"现场|财经|人民医院|书记|作者|产业|梯队)"
)
_LATIN_WORD = re.compile(r"[a-z0-9]+")


def _extra_entries(path_text: str) -> list[tuple[str, str, str]]:
    if not path_text:
        return []
    path = Path(path_text)
    if not path.is_file():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - 坏词表不阻塞流水线
        logger.warning("广告合规词表读取失败 %s: %s", path, exc)
        return []
    entries: list[tuple[str, str, str]] = []
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict):
            continue
        term = str(item.get("term") or "").strip()
        if not term:
            continue
        severity = str(item.get("severity") or "soft").lower()
        entries.append(
            (term, "hard" if severity == "hard" else "soft", str(item.get("note") or "自定义词表"))
        )
    return entries


@lru_cache(maxsize=4)
def _lexicon(path_text: str, _mtime: float) -> tuple[tuple[str, str, str], ...]:
    merged: dict[str, tuple[str, str, str]] = {}
    for term, severity, note in (*SEED_CLAIMS, *_extra_entries(path_text)):
        merged.setdefault(term.casefold(), (term, severity, note))
    entries = list(merged.values())
    # 长词优先，避免「最高级」先命中「高级」之类的子串
    entries.sort(key=lambda item: len(item[0]), reverse=True)
    return tuple(entries)


def lexicon() -> tuple[tuple[str, str, str], ...]:
    path_text = str(settings.claims_lexicon or "")
    try:
        mtime = Path(path_text).stat().st_mtime if path_text else 0.0
    except OSError:
        mtime = 0.0
    return _lexicon(path_text, mtime)


def _ordinal_exempt(text: str, term: str, start: int) -> bool:
    if term != "第一":
        return False
    return bool(_ORDINAL_SUFFIX.match(text[start + len(term):]))


def find_terms(text: str) -> list[tuple[str, str, str, int]]:
    """在文本里找命中词；返回 [(term, severity, note, 位置)]，长词优先。"""
    if not text:
        return []
    lowered = text.casefold()
    found: list[tuple[str, str, str, int]] = []
    covered: list[tuple[int, int]] = []
    for term, severity, note in lexicon():
        probe = term.casefold()
        if _LATIN_WORD.fullmatch(probe):
            pattern = re.compile(rf"(?<![a-z0-9]){re.escape(probe)}(?![a-z0-9])")
            match = pattern.search(lowered)
            start = match.start() if match else -1
        else:
            start = lowered.find(probe)
        if start < 0:
            continue
        if any(left <= start < right for left, right in covered):
            continue
        if _ordinal_exempt(text, term, start):
            continue
        covered.append((start, start + len(probe)))
        found.append((term, severity, note, start))
    found.sort(key=lambda item: item[3])
    return found


def claim_signals(
    frames: list[dict],
    *,
    extra_lexicon: str | None = None,
) -> list[dict]:
    """OCR 逐帧逐行匹配；同一命中词只留首次定位证据。"""
    grouped: dict[str, dict] = {}
    for frame in frames:
        for line in frame.get("ocr") or []:
            text = str(line.get("text") or "")
            if not text:
                continue
            for term, severity, note, _pos in find_terms(text):
                entry = grouped.get(term)
                if entry is not None:
                    continue
                grouped[term] = {
                    "term": term,
                    "severity": severity,
                    "note": note,
                    # OCR 行给的是 list；Evidence.bbox 是逗号字符串，先归一化。
                    "bbox": trademark.format_bbox(line.get("bbox")),
                    "t_start": frame.get("timestamp"),
                }
    if not grouped:
        return []

    signals: list[dict] = []
    for term, entry in sorted(grouped.items(), key=lambda item: item[0]):
        hard = entry["severity"] == "hard"
        evidence: list[dict] = [
            {
                "kind": "metadata",
                "note": f"广告合规离线词表命中（{entry['note']}，{entry['severity']}）",
            }
        ]
        if entry.get("bbox"):
            evidence.append({"kind": "bbox", "bbox": entry["bbox"], "note": "命中文字区域"})
        if entry.get("t_start") is not None:
            evidence.append(
                {
                    "kind": "timestamp",
                    "t_start": entry["t_start"],
                    "note": "关键帧命中（画面文字）",
                }
            )
        signals.append(
            {
                "tool": "ad_claim",
                "category": "ad_claim",
                "level": "P2" if hard else "P3",
                "confidence": None,
                "suggestion": (
                    f"文案出现禁用/高风险表述「{term}」（{entry['note']}），"
                    "上线前请核对平台审核规则与广告法用语。"
                    if hard
                    else f"文案出现绝对化/夸大表述「{term}」，建议核对平台政策后酌情修改。"
                ),
                "dedupe_key": f"ad_claim:{term}",
                "evidence": evidence,
            }
        )
    return signals
