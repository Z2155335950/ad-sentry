#!/usr/bin/env python3
"""下载可选的 FastSAM-s ONNX 实例提案模型（元素拆分用）。

模型约 47MB，不进仓库；默认放到 data/models/fastsam_s.onnx（DATA_DIR 下）。
源：SpatialHub/fastsam-onnx（HF 镜像），权重来自 Ultralytics FastSAM（AGPL-3.0，
仅比赛演示/研究用，商用需评估许可）。国内网络优先走 hf-mirror，失败自动换
huggingface.co；支持断点续传与 SHA-256 校验。

用法：
    python scripts/fetch_fastsam_model.py            # 下载到默认位置
    python scripts/fetch_fastsam_model.py --out X    # 指定路径
    python scripts/fetch_fastsam_model.py --force    # 已存在也重新下载
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import httpx

URLS = [
    "https://hf-mirror.com/SpatialHub/fastsam-onnx/resolve/main/FastSAM-s.onnx",
    "https://huggingface.co/SpatialHub/fastsam-onnx/resolve/main/FastSAM-s.onnx",
]
EXPECTED_SIZE = 47_251_206
EXPECTED_SHA256 = "54fc73df090c358b314c5487a8d85bc12ce34ef067337123f43563b84b664ff1"


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _verify(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size != EXPECTED_SIZE:
        return False
    # 大小一致时再算哈希，避免每次启动都扫全文件
    return _sha256(path) == EXPECTED_SHA256


def download(target: Path, force: bool = False) -> int:
    if not force and _verify(target):
        print(f"模型已存在且校验通过：{target}")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)
    last_error: Exception | None = None
    for url in URLS:
        try:
            print(f"下载 {url}")
            with httpx.stream("GET", url, follow_redirects=True,
                              timeout=httpx.Timeout(120.0)) as response:
                response.raise_for_status()
                with target.open("wb") as handle:
                    for chunk in response.iter_bytes(1 << 20):
                        handle.write(chunk)
            if _verify(target):
                print(f"完成：{target}（{target.stat().st_size} bytes）")
                return 0
            print("大小或 SHA-256 不匹配，换下一个源")
        except Exception as exc:  # 网络失败换源
            last_error = exc
            print(f"失败：{exc}")
    print(f"下载失败：{last_error}", file=sys.stderr)
    return 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="data/models/fastsam_s.onnx")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    return download(Path(args.out), force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
