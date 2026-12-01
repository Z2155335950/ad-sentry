#!/usr/bin/env python3
"""联网真实彩排：用 .env.demo 跑完整 worker 流水线，记录延迟 / 调用 / 分级。

默认只打印计划，不耗额度；加 ``--live`` 才会真实调用 SerpAPI。
使用独立 SQLite 与 DATA_DIR，避免污染开发库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_PATH = ROOT / "data" / "rehearsal.db"
DATA_DIR = ROOT / "data" / "rehearsal_data"
DEMO_ENV = ROOT / ".env.demo"
DEFAULT_MANIFEST = (
    ROOT / "fixtures" / "eval_blind" / "digitaling_public_ads" / "manifest_reviewed.jsonl"
)
OUT_DIR = ROOT / "data" / "rehearsal"


def _parse_items(path: Path, limit: int, ids: str) -> list[dict]:
    items: list[dict] = []
    wanted = {part.strip() for part in ids.split(",") if part.strip()}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if wanted and row.get("id") not in wanted:
            continue
        image = ROOT / str(row.get("path") or "")
        if not image.is_file():
            continue
        items.append(row)
        if not wanted and len(items) >= limit:
            break
    return items


def _risk_summary(session, asset_id: int) -> dict:
    from app.models import Element, ElementMatch
    from app.pipeline import element_risk
    from sqlmodel import select

    risk = element_risk.assess_asset(session, asset_id)
    elements = session.exec(select(Element).where(Element.asset_id == asset_id)).all()
    ids = [element.id for element in elements if element.id is not None]
    matches = (
        session.exec(select(ElementMatch).where(ElementMatch.element_id.in_(ids))).all()
        if ids
        else []
    )
    return {
        "elements": len(elements),
        "matches": len(matches),
        "high": risk["counts"].get("high", 0),
        "medium": risk["counts"].get("medium", 0),
        "review": risk["counts"].get("review", 0),
        "low": risk["counts"].get("low", 0),
        "with_source": risk.get("with_source", 0),
        "unique_sources": risk.get("unique_sources", 0),
    }


def _tool_summary(session, job_id: int) -> dict:
    from app.models import ToolCall
    from sqlmodel import select

    rows = session.exec(select(ToolCall).where(ToolCall.job_id == job_id)).all()
    by_tool: Counter[str] = Counter()
    cache_hits = 0
    for row in rows:
        by_tool[row.tool] += 1
        if (row.error or "") == "cache_hit":
            cache_hits += 1
    return {
        "calls": len(rows),
        "cache_hits": cache_hits,
        "cost_usd": round(sum(float(row.cost_usd or 0) for row in rows), 4),
        "by_tool": dict(by_tool),
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="demo profile 联网真实彩排")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--ids", default="")
    parser.add_argument("--report-prefix", default="demo_live_rehearsal")
    parser.add_argument("--live", action="store_true", help="真实调用 SerpAPI（耗额度）")
    args = parser.parse_args(argv)

    items = _parse_items(args.manifest, args.limit, args.ids)
    if not items:
        print("没有可用图片", file=sys.stderr)
        return 2
    estimate = len(items) * 3
    print(f"彩排图片：{len(items)} 张；预估外部调用 ≤{estimate} 次（整图 1 + 补搜 ≤2/张）")
    print("口径：digitaling 代理集（真实广告，但非已知侵权；不是留出集）")
    if not args.live:
        print("当前是计划模式，未联网。加 --live 才会真实调用。")
        return 0

    from dotenv import load_dotenv

    load_dotenv(DEMO_ENV, override=False)
    os.environ["SERPAPI_CACHE_ONLY"] = "false"
    os.environ["IMAGE_SEARCH_PROVIDER"] = "serpapi"
    os.environ["TOOLS_MODE"] = "live"
    os.environ["FEISHU_ENABLED"] = "false"
    os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH.as_posix()}"
    os.environ["DATA_DIR"] = str(DATA_DIR)

    from app.db import engine, init_db
    from app.models import Asset, Finding, Job, JobStatus
    from app.tools import serpapi
    from app.workers import postprocess, queue
    from sqlmodel import Session, select

    try:
        balance_before = int(serpapi.account().get("total_searches_left"))
    except Exception as exc:  # noqa: BLE001
        print(f"无法读取 SerpAPI 额度：{exc}", file=sys.stderr)
        return 2
    if balance_before < estimate + 5:
        print(
            f"额度不足：剩余 {balance_before}，预估需要 ≤{estimate} + 余量",
            file=sys.stderr,
        )
        return 2
    print(f"SerpAPI 剩余额度：{balance_before}")

    for suffix in ("", "-wal", "-shm"):
        Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    init_db()

    rows: list[dict] = []
    for index, item in enumerate(items, 1):
        from PIL import Image

        path = ROOT / str(item["path"])
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        with Image.open(path) as raw:
            width, height = raw.size
        with Session(engine) as session:
            asset = Asset(
                sha256=sha,
                media_type="image",
                path=str(path),
                width=width,
                height=height,
            )
            session.add(asset)
            session.commit()
            session.refresh(asset)
            job = Job(asset_id=asset.id, status=JobStatus.queued.value)
            session.add(job)
            session.commit()
            session.refresh(job)
            asset_id, job_id = asset.id, job.id

        started = time.perf_counter()
        queue.process_job(job_id)
        card_elapsed = time.perf_counter() - started
        postprocess.wait_idle(timeout=180)
        total_elapsed = time.perf_counter() - started

        with Session(engine) as session:
            job = session.get(Job, job_id)
            findings = session.exec(
                select(Finding).where(Finding.asset_id == asset_id)
            ).all()
            risk = _risk_summary(session, asset_id)
            tools = _tool_summary(session, job_id)
            row = {
                "id": item.get("id"),
                "elapsed_s": round(card_elapsed, 2),
                "total_s": round(total_elapsed, 2),
                "background_s": round(total_elapsed - card_elapsed, 2),
                "job_status": job.status if job else "missing",
                "job_error": (job.error or "")[:160] if job else "",
                "findings": dict(Counter(finding.level for finding in findings)),
                **risk,
                **tools,
            }
            rows.append(row)
            print(
                f"[{index}/{len(items)}] {row['id']} card={row['elapsed_s']}s "
                f"total={row['total_s']}s job={row['job_status']} "
                f"findings={row['findings']} elements={row['elements']} "
                f"matches={row['matches']} "
                f"risk 高{row['high']}/中{row['medium']}/待{row['review']}/低{row['low']} "
                f"calls={row['calls']}(cache {row['cache_hits']}) ${row['cost_usd']}",
                flush=True,
            )

    try:
        balance_after = int(serpapi.account().get("total_searches_left"))
    except Exception:  # noqa: BLE001
        balance_after = None
    latencies = [row["elapsed_s"] for row in rows]
    total_latencies = [row["total_s"] for row in rows]
    risk_totals = {
        key: sum(row[key] for row in rows)
        for key in ("high", "medium", "review", "low", "with_source", "unique_sources")
    }
    summary = {
        "images": len(rows),
        "p50_s": round(statistics.median(latencies), 2) if latencies else 0,
        "p90_s": round(
            sorted(latencies)[min(len(latencies) - 1, int(len(latencies) * 0.9))], 2
        )
        if latencies
        else 0,
        "max_s": max(latencies, default=0),
        "total_p50_s": round(statistics.median(total_latencies), 2)
        if total_latencies
        else 0,
        "total_p90_s": round(
            sorted(total_latencies)[
                min(len(total_latencies) - 1, int(len(total_latencies) * 0.9))
            ],
            2,
        )
        if total_latencies
        else 0,
        "failed": sum(1 for row in rows if row["job_status"] != "done"),
        "risk": risk_totals,
        "calls": sum(row["calls"] for row in rows),
        "cache_hits": sum(row["cache_hits"] for row in rows),
        "cost_usd": round(sum(row["cost_usd"] for row in rows), 4),
        "credits_before": balance_before,
        "credits_after": balance_after,
        "credits_spent": (
            balance_before - balance_after if balance_after is not None else None
        ),
        "note": "digitaling 代理集真实广告；非已知侵权、非留出集",
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = OUT_DIR / f"{args.report_prefix}.json"
    md_path = OUT_DIR / f"{args.report_prefix}.md"
    json_path.write_text(
        json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    lines = [
        "# 联网真实彩排（demo profile）",
        "",
        f"- 图片：{summary['images']} 张（digitaling 代理集；非已知侵权、非留出集）",
        f"- 端到端耗时：卡片 p50 **{summary['p50_s']}s** / "
        f"p90 **{summary['p90_s']}s** / max {summary['max_s']}s",
        f"- 后台来源完成后：p50 **{summary['total_p50_s']}s** / "
        f"p90 **{summary['total_p90_s']}s**",
        f"- 失败：{summary['failed']}；工具调用 {summary['calls']} 次"
        f"（缓存命中 {summary['cache_hits']}）",
        f"- 额度：{summary['credits_before']} → {summary['credits_after']}"
        f"（消耗 {summary['credits_spent']}）",
        f"- 元素风险：高 {risk_totals['high']} / 中 {risk_totals['medium']} / "
        f"待确认 {risk_totals['review']} / 低 {risk_totals['low']}",
        f"- 元素有来源：{risk_totals['with_source']}；独立来源 {risk_totals['unique_sources']}",
        "",
        "| # | 图片 | 卡片 | 总耗时 | 状态 | 元素 | 来源 | 高/中/待/低 | 调用 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for index, row in enumerate(rows, 1):
        lines.append(
            f"| {index} | {row['id']} | {row['elapsed_s']}s | "
            f"{row['total_s']}s | {row['job_status']} | "
            f"{row['elements']} | {row['matches']} | "
            f"{row['high']}/{row['medium']}/{row['review']}/{row['low']} | {row['calls']} |"
        )
    md_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n汇总：", json.dumps(summary, ensure_ascii=False))
    print(f"报告：{md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
