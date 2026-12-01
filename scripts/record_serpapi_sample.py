#!/usr/bin/env python3
"""录制一份 SerpAPI Google Lens 样例；每张图消耗 1 次搜索额度。

默认不调用，必须显式 ``--live``：

    python scripts/record_serpapi_sample.py fixtures/eval_blind/.../digitaling_01.jpg --live

录制结果写到 ``fixtures/cache/serpapi/<sha256>.json``，之后
``SERPAPI_CACHE_ONLY=true``（默认）即可离线回放，不再消耗额度。
``--exact`` 录制精确匹配（``<sha256>.exact.json``，同样 1 次额度）。
``--check`` 只查询剩余额度，不消耗搜索次数。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.config import settings
from app.tools import serpapi


def _index_path() -> Path:
    return Path(settings.serpapi_cache_dir) / "index.json"


def _display_path(image: Path) -> str:
    try:
        return image.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return image.as_posix()


def _update_index(image: Path, data: dict) -> None:
    path = _index_path()
    payload = {"schema": 1, "samples": []}
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {"schema": 1, "samples": []}
    samples = [
        item
        for item in payload.get("samples") or []
        if item.get("sha256") != data.get("_meta", {}).get("query_sha256")
    ]
    samples.append(
        {
            "sha256": data.get("_meta", {}).get("query_sha256"),
            "image": _display_path(image),
            "recorded_at": data.get("_meta", {}).get("recorded_at"),
            "matches": len(data.get("matches") or []),
            "exact_matches": data.get("_meta", {}).get("exact_matches", 0),
            "visual_matches": data.get("_meta", {}).get("visual_matches", 0),
        }
    )
    payload["schema"] = 1
    payload["samples"] = samples
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="录制 SerpAPI Google Lens 样例")
    parser.add_argument("image", type=Path, nargs="?")
    parser.add_argument("--live", action="store_true", help="真正调用 SerpAPI（消耗 1 次额度）")
    parser.add_argument("--check", action="store_true", help="只查询剩余额度，不搜索")
    parser.add_argument("--force", action="store_true", help="已有缓存也重新录制")
    parser.add_argument(
        "--exact",
        action="store_true",
        help="录制 exact_matches 精确匹配（与 visual 分开缓存，同样消耗 1 次额度）",
    )
    args = parser.parse_args(argv)

    if args.check:
        account = serpapi.account()
        print(
            "SerpAPI 额度："
            f"剩余 {account.get('total_searches_left', '?')} / "
            f"总计 {account.get('searches_per_month', '?')} 次，"
            f"本分钟已用 {account.get('this_minute_usage', '?')}"
        )
        return 0

    if args.image is None:
        parser.error("需要图片路径（或使用 --check）")
    image = args.image
    if not image.is_file():
        print(f"图片不存在：{image}")
        return 1
    if not args.live:
        print("未加 --live，不调用 SerpAPI，也不消耗额度。")
        print(f"将录制：{image}")
        return 0
    if not settings.serpapi_api_key:
        print("未配置 SERPAPI_API_KEY，无法录制。")
        return 1

    if args.exact:
        existing_exact = serpapi.exact_cache_path(image)
        if existing_exact.exists() and not args.force:
            print(f"已有精确匹配录制样例：{existing_exact}（加 --force 可重新录制）")
            return 0
        exact_data = serpapi.search_exact_cached(image, allow_live=True)
        exact_meta = exact_data.get("_meta") or {}
        print(
            f"精确匹配录制完成：命中 {len(exact_data.get('matches') or [])} 条，"
            f"耗时 {exact_meta.get('latency_s', '?')}s"
        )
        print(f"缓存：{existing_exact}")
        return 0

    existing = serpapi.cache_path(image)
    if existing.exists() and not args.force:
        print(f"已有录制样例：{existing}（加 --force 可重新录制）")
        return 0

    data = serpapi.search_cached(image, allow_live=True)
    _update_index(image, data)
    meta = data.get("_meta") or {}
    print(
        f"录制完成：命中 {len(data.get('matches') or [])} 条"
        f"（exact {meta.get('exact_matches', 0)} / visual {meta.get('visual_matches', 0)}），"
        f"耗时 {meta.get('latency_s', '?')}s"
    )
    print(f"缓存：{serpapi.cache_path(image)}")
    print(f"索引：{_index_path()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
