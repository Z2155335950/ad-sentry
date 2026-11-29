"""本地 pHash 演示图库：在自建索引里查相似图，不联网。

索引 `fixtures/library/index.json` 由用户维护元数据（来源页、标题、许可、类型），
`scripts/make_local_library.py` 负责重算 pHash。匹配结果沿用 `websearch.assess`
的定级规则：图库来源 → P0，未知来源 → P1，仅相似 → P2。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from app.config import settings
from app.pipeline.scene import hamming_hex, phash_of

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LibraryEntry:
    id: str
    path: Path
    phash: str
    source_url: str
    title: str
    license: str
    domain_kind: str


_library_cache: tuple[float, list[LibraryEntry]] | None = None


def index_path() -> Path:
    return Path(settings.local_library_index)


def load_library(force: bool = False) -> list[LibraryEntry]:
    global _library_cache
    path = index_path()
    if not path.exists():
        logger.warning("本地图库索引不存在: %s", path)
        return []
    mtime = path.stat().st_mtime
    if _library_cache is not None and _library_cache[0] == mtime and not force:
        return _library_cache[1]

    payload = json.loads(path.read_text(encoding="utf-8"))
    entries: list[LibraryEntry] = []
    for raw in payload.get("images") or []:
        image_path = (path.parent / str(raw.get("path") or "")).resolve()
        if not image_path.is_file():
            logger.warning("本地图库图片不存在: %s", image_path)
            continue
        phash = str(raw.get("phash") or "")
        if not phash:
            logger.warning("本地图库条目缺少 phash: %s", raw.get("id"))
            continue
        entries.append(
            LibraryEntry(
                id=str(raw.get("id") or image_path.stem),
                path=image_path,
                phash=phash,
                source_url=str(raw.get("source_url") or ""),
                title=str(raw.get("title") or image_path.name),
                license=str(raw.get("license") or "unknown"),
                domain_kind=str(raw.get("domain_kind") or "unknown"),
            )
        )
    _library_cache = (mtime, entries)
    return entries


def match(image_path: str | Path, *, max_distance: int | None = None) -> dict | None:
    """在本地图库找最接近的一张；超过阈值返回 None。"""
    query = phash_of(image_path)
    if not query:
        return None
    entries = load_library()
    if not entries:
        return None

    best: tuple[int, LibraryEntry] | None = None
    for entry in entries:
        distance = hamming_hex(query, entry.phash)
        if best is None or distance < best[0]:
            best = (distance, entry)
    if best is None:
        return None

    distance, entry = best
    threshold = (
        settings.local_library_max_distance if max_distance is None else max_distance
    )
    if distance > threshold:
        return None

    return {
        "provider": "local_library",
        "library_id": entry.id,
        "distance": distance,
        "matches": [
            {
                "url": entry.source_url,
                "title": entry.title,
                "match_type": "full" if distance == 0 else "partial",
                "domain_kind": entry.domain_kind,
                "ref_record_id": f"library:{entry.id}",
                "note": f"本地演示图库命中「{entry.title}」（汉明距离 {distance}）",
            }
        ],
    }
