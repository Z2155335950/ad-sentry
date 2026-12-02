"""把一次 30 张留出集批次的检测结果导出为演示回放 JSON（不含图片）。

数据源：`data/stream_real30.db`（30 张 holdout 的离线批次结果）+
`fixtures/eval_blind/holdout_public_ads/sources.json`（品牌与来源页）。
输出：`fixtures/demo/holdout_30.json`，供 `/demo/holdout` 离线回放。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from app.models import CATEGORY_LABELS

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "stream_real30.db"
SOURCES = ROOT / "fixtures" / "eval_blind" / "holdout_public_ads" / "sources.json"
OUT = ROOT / "fixtures" / "demo" / "holdout_30.json"


def load_sources() -> dict[str, dict]:
    payload = json.loads(SOURCES.read_text(encoding="utf-8"))
    return {
        Path(item["path"]).name: item
        for item in payload.get("items") or []
        if item.get("path")
    }


def latest_summaries(conn: sqlite3.Connection) -> dict[int, dict]:
    summaries: dict[int, dict] = {}
    rows = conn.execute(
        "select asset_id, raw from detection where tool = 'asset_risk' order by id"
    )
    for asset_id, raw in rows:
        try:
            summaries[int(asset_id)] = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            continue
    return summaries


def build(db_path: Path) -> dict:
    sources = load_sources()
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    summaries = latest_summaries(conn)

    items: list[dict] = []
    rows = conn.execute(
        "select position, filename, asset_id from batchitem order by position"
    )
    for row in rows:
        asset_id = row["asset_id"]
        if asset_id is None:
            continue
        asset = conn.execute(
            "select sha256, width, height from asset where id = ?", (asset_id,)
        ).fetchone()
        summary = summaries.get(int(asset_id))
        if asset is None or summary is None:
            continue
        source = sources.get(row["filename"], {})
        findings = [
            {
                "category": finding["category"],
                "category_label": CATEGORY_LABELS.get(
                    finding["category"], finding["category"]
                ),
                "level": finding["level"],
                "confidence": finding["confidence"],
                "suggestion": finding["suggestion"],
            }
            for finding in conn.execute(
                "select category, level, confidence, suggestion from finding "
                "where asset_id = ? order by level, id",
                (asset_id,),
            )
        ]
        kinds = {
            kind: count
            for kind, count in conn.execute(
                "select kind, count(*) from element where asset_id = ? group by kind",
                (asset_id,),
            )
        }
        items.append(
            {
                "filename": row["filename"],
                "brand": source.get("brand", ""),
                "title": source.get("title", ""),
                "source_page": source.get("source_page", ""),
                "image": source.get("path", ""),
                "sha256": asset["sha256"],
                "width": asset["width"],
                "height": asset["height"],
                "level": summary.get("level") or "unchecked",
                "label": summary.get("label") or "未检查",
                "verdict": summary.get("verdict") or "",
                "summary": summary,
                "findings": findings,
                "element_counts": kinds,
                "element_total": sum(kinds.values()),
            }
        )

    level_counts = {"high": 0, "medium": 0, "review": 0, "low": 0, "unchecked": 0}
    for item in items:
        level_counts[item["level"]] = level_counts.get(item["level"], 0) + 1

    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset": "holdout_public_ads",
        "note": "公开品牌官网留出集，仅用于本地离线演示；图片不入库、不随仓库分发。",
        "total": len(items),
        "level_counts": level_counts,
        "elements_total": sum(item["element_total"] for item in items),
        "findings_total": sum(len(item["findings"]) for item in items),
        "items": items,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 30 张留出集演示回放 JSON")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    if not args.db.is_file():
        raise SystemExit(f"找不到批次库：{args.db}")
    payload = build(args.db)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(
        f"写入 {args.out}：{payload['total']} 张 · 元素 {payload['elements_total']} · "
        f"信号 {payload['findings_total']} · 等级 {payload['level_counts']}"
    )


if __name__ == "__main__":
    main()
