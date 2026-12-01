#!/usr/bin/env python3
"""录制一份千问 VL 元素提案样例；默认不调用，必须显式 ``--live``。

    python scripts/record_qwen_vl_sample.py fixtures/eval_blind/.../digitaling_20.jpg --live

录制结果写到 ``fixtures/cache/qwen_vl/<sha256>.json``，之后
``ELEMENT_VLM_MODE=supplement`` + ``ELEMENT_VLM_CACHE_ONLY=true``（默认）即可离线回放，
不联网、不耗 token。每次 ``--live`` 是一次 DashScope 调用（按 token 计费）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from app.config import settings
from app.tools import qwen_vl


def _index_path() -> Path:
    return qwen_vl.cache_dir() / "index.json"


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
    sha256 = (data.get("_meta") or {}).get("query_sha256")
    samples = [
        item for item in payload.get("samples") or [] if item.get("sha256") != sha256
    ]
    samples.append(
        {
            "sha256": sha256,
            "image": _display_path(image),
            "recorded_at": (data.get("_meta") or {}).get("recorded_at"),
            "model": data.get("model"),
            "elements": len(data.get("elements") or []),
        }
    )
    payload["schema"] = 1
    payload["samples"] = samples
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="录制千问 VL 元素提案样例")
    parser.add_argument("image", type=Path, nargs="?")
    parser.add_argument("--live", action="store_true", help="真正调用千问 VL（按 token 计费）")
    parser.add_argument("--force", action="store_true", help="已有缓存也重新录制")
    args = parser.parse_args(argv)

    if args.image is None:
        parser.error("需要图片路径")
    image = args.image
    if not image.is_file():
        print(f"图片不存在：{image}")
        return 1
    if not args.live:
        print("未加 --live，不调用千问 VL。")
        print(f"将录制：{image}")
        print(f"缓存位置：{qwen_vl.cache_path(image)}")
        print(f"当前模型：{settings.element_vlm_model}")
        return 0
    if not settings.dashscope_api_key:
        print("未配置 DASHSCOPE_API_KEY，无法录制。")
        return 1

    existing = qwen_vl.cache_path(image)
    if existing.exists() and not args.force:
        print(f"已有录制样例：{existing}（加 --force 可重新录制）")
        return 0
    existing.unlink(missing_ok=True)

    elements = qwen_vl.detect_elements(image, allow_live=True)
    data = json.loads(existing.read_text(encoding="utf-8"))
    _update_index(image, data)
    meta = data.get("_meta") or {}
    print(
        f"录制完成：元素 {len(elements)} 个，"
        f"耗时 {meta.get('latency_s', '?')}s，模型 {data.get('model', '?')}"
    )
    for item in elements:
        print(f"- {item['kind']}: {item['label']} bbox={item['bbox']}")
    print(f"缓存：{existing}")
    print(f"索引：{_index_path()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
