#!/usr/bin/env python3
"""SerpAPI Google Lens 公开图盲测：可选录制 + Top-N 来源命中报告。

    python scripts/eval_serpapi_blind.py --record            # 录制缺失图（每张 1 次额度）
    python scripts/eval_serpapi_blind.py                     # 只回放已录制缓存
    python scripts/eval_serpapi_blind.py --ids digitaling_01 --limit 1   # 自测单张

默认数据集 ``fixtures/eval_blind/china_public_ads/sources.json``（15 张品牌官网公开图，
逐张有来源页与原图 URL）。命中规则见 ``app/eval/serpapi_blind.py``：默认 Top-10，
报告同时给「严格主机」与「品牌官网域名族」两个口径。
报告写 ``serpapi_blind_report.md`` / ``.json``，本地产物，不进仓库。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from app.config import settings
from app.eval import serpapi_blind
from app.tools import serpapi

ROOT = Path(__file__).resolve().parents[1]


def _image_path(entry: dict) -> Path:
    path = Path(entry["path"])
    return path if path.is_absolute() else ROOT / path


def _index_path() -> Path:
    return Path(settings.serpapi_cache_dir) / "index.json"


def _display_path(image: Path) -> str:
    try:
        return image.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return image.as_posix()


def _update_index(image: Path, data: dict) -> None:
    """与 scripts/record_serpapi_sample.py 同格式，保证样例索引不丢新录制项。"""
    path = _index_path()
    payload = {"schema": 1, "samples": []}
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {"schema": 1, "samples": []}
    sha = (data.get("_meta") or {}).get("query_sha256")
    samples = [item for item in payload.get("samples") or [] if item.get("sha256") != sha]
    samples.append(
        {
            "sha256": sha,
            "image": _display_path(image),
            "recorded_at": (data.get("_meta") or {}).get("recorded_at"),
            "matches": len(data.get("matches") or []),
            "exact_matches": (data.get("_meta") or {}).get("exact_matches", 0),
            "visual_matches": (data.get("_meta") or {}).get("visual_matches", 0),
        }
    )
    payload["schema"] = 1
    payload["samples"] = samples
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _select(entries: list[dict], ids: str | None) -> list[dict]:
    if not ids:
        return entries
    wanted = {part.strip() for part in ids.split(",") if part.strip()}
    return [entry for entry in entries if entry["id"] in wanted]


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="SerpAPI Google Lens 公开图盲测")
    parser.add_argument(
        "--sources", type=Path, default=serpapi_blind.DEFAULT_SOURCES
    )
    parser.add_argument("--record", action="store_true", help="录制缺失图片（每张 1 次额度）")
    parser.add_argument(
        "--exact",
        action="store_true",
        help="评测/录制 exact_matches 精确匹配（独立缓存，同样每张 1 次额度）",
    )
    parser.add_argument("--ids", help="只评测这些 id（逗号分隔），用于自测")
    parser.add_argument("--limit", type=int, default=0, help="最多评测前 N 张")
    parser.add_argument("--top", type=int, default=10)
    parser.add_argument("--sleep", type=float, default=1.0, help="录制间隔秒数")
    parser.add_argument("--report-prefix", default="serpapi_blind_report")
    args = parser.parse_args(argv)

    if not args.sources.is_file():
        print(f"来源文件不存在：{args.sources}")
        return 2
    dataset = args.sources.parent.name
    if args.exact:
        dataset += "（exact_matches）"
    entries = _select(serpapi_blind.load_sources(args.sources), args.ids)
    if args.limit > 0:
        entries = entries[: args.limit]
    if not entries:
        print("没有可评测的条目")
        return 2

    load_cached = serpapi.load_cached_exact if args.exact else serpapi.load_cached
    search_fn = (
        serpapi.search_exact_cached if args.exact else serpapi.search_cached
    )
    missing = [entry for entry in entries if load_cached(_image_path(entry)) is None]
    credits_spent = 0
    credits_left: int | None = None
    credits_start: int | None = None
    errors: dict[str, str] = {}

    if args.record and missing:
        if not settings.serpapi_api_key:
            print("未配置 SERPAPI_API_KEY，无法录制。")
            return 2
        account = serpapi.account()
        left = account.get("total_searches_left")
        if isinstance(left, int) and left < len(missing):
            print(f"额度不足：需要 {len(missing)} 次，账户剩余 {left} 次")
            return 2
        credits_left = left if isinstance(left, int) else None
        credits_start = credits_left
        print(f"开始录制 {len(missing)} 张，预计消耗 {len(missing)} 次额度")
        for entry in missing:
            image = _image_path(entry)
            try:
                data = search_fn(image, allow_live=True)
                if not args.exact:
                    _update_index(image, data)
                meta = data.get("_meta") or {}
                credits_spent += 1
                if credits_left is not None:
                    credits_left -= 1
                print(
                    f"[录制] {entry['id']} exact={meta.get('exact_matches', 0)} "
                    f"visual={meta.get('visual_matches', 0)} "
                    f"latency={meta.get('latency_s', '?')}s"
                    + (f"，预计剩余 {credits_left}" if credits_left is not None else "")
                )
            except Exception as exc:  # 单张失败不拖垮整轮
                errors[entry["id"]] = str(exc)[:300]
                print(f"[失败] {entry['id']}: {exc}")
            time.sleep(max(0.0, args.sleep))
        try:
            fresh = serpapi.account().get("total_searches_left")
            if isinstance(fresh, int):
                credits_left = fresh
        except Exception:
            pass
        # 账户差额才是真实消耗：超时的请求也会计费，不能只数成功录制数
        if credits_start is not None and credits_left is not None:
            credits_spent = max(0, credits_start - credits_left)
    elif args.record:
        print("全部已有录制样例，不需要消耗额度。")

    results = []
    for entry in entries:
        data = load_cached(_image_path(entry))
        result = serpapi_blind.evaluate_entry(entry, data, top_n=args.top)
        if not result.recorded and entry["id"] in errors:
            result.error = errors[entry["id"]]
        results.append(result)

    payload, markdown = serpapi_blind.build_report(
        results,
        dataset=dataset,
        top_n=args.top,
        credits_spent=credits_spent or None,
        credits_left=credits_left,
    )
    md_path = ROOT / f"{args.report_prefix}.md"
    json_path = ROOT / f"{args.report_prefix}.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(markdown)
    print(f"报告：{md_path} / {json_path}")

    summary = payload["summary"]
    if summary["errors"] or summary["not_recorded"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
