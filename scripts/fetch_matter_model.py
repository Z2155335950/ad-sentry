"""下载可选的 BiRefNet-lite 抠图模型（元素拆分用）。

模型约 224MB，不进仓库；默认放到 data/models/birefnet_lite.onnx（DATA_DIR 下）。
源：onnx-community/BiRefNet_lite-ONNX（HF），底层权重来自 ZhengPeng7/BiRefNet（MIT）。
国内网络优先走 hf-mirror；失败自动换 huggingface.co。支持断点续传与 SHA-256 校验。

用法：
    python scripts/fetch_matter_model.py            # 下载到默认位置
    python scripts/fetch_matter_model.py --out X    # 指定路径
    python scripts/fetch_matter_model.py --force    # 已存在也重新下载
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import httpx

URLS = [
    "https://hf-mirror.com/onnx-community/BiRefNet_lite-ONNX/resolve/main/onnx/model.onnx",
    "https://huggingface.co/onnx-community/BiRefNet_lite-ONNX/resolve/main/onnx/model.onnx",
]
EXPECTED_SIZE = 224_005_088
EXPECTED_SHA256 = "5600024376f572a557870a5eb0afb1e5961636bef4e1e22132025467d0f03333"


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _verify(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size != EXPECTED_SIZE:
        return False
    digest = _sha256(path)
    if digest != EXPECTED_SHA256:
        print(f"校验失败：SHA-256 {digest} != {EXPECTED_SHA256}")
        return False
    return True


def _download(url: str, target: Path) -> None:
    part = target.with_suffix(target.suffix + ".part")
    start = part.stat().st_size if part.exists() else 0
    headers = {"Range": f"bytes={start}-"} if start else {}
    print(f"下载 {url}（已有 {start / 1e6:.1f} MB，断点续传）")
    with httpx.stream(
        "GET", url, headers=headers, follow_redirects=True, timeout=httpx.Timeout(120.0)
    ) as response:
        if start and response.status_code == 200:
            print("服务器不支持断点续传，重新下载")
            start = 0
            part.unlink(missing_ok=True)
        response.raise_for_status()
        written = start
        with part.open("ab" if start else "wb") as handle:
            next_report = 32 << 20
            for chunk in response.iter_bytes(1 << 20):
                handle.write(chunk)
                written += len(chunk)
                if written >= next_report:
                    print(f"  {written / 1e6:.0f} / {EXPECTED_SIZE / 1e6:.0f} MB")
                    next_report += 32 << 20
    if part.stat().st_size != EXPECTED_SIZE:
        raise RuntimeError(f"大小不符：{part.stat().st_size} != {EXPECTED_SIZE}")
    part.replace(target)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="下载 BiRefNet-lite ONNX 抠图模型")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("data") / "models" / "birefnet_lite.onnx",
        help="目标路径（默认 data/models/birefnet_lite.onnx）",
    )
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    args = parser.parse_args()

    target: Path = args.out
    if not args.force and _verify(target):
        print(f"模型已存在且校验通过：{target}")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)

    last_error: Exception | None = None
    for url in URLS:
        try:
            _download(url, target)
            if _verify(target):
                print(f"完成：{target}（{target.stat().st_size / 1e6:.0f} MB，SHA-256 校验通过）")
                return 0
            last_error = RuntimeError("下载完成但校验失败")
        except Exception as exc:  # 换下一个镜像
            last_error = exc
            print(f"失败（{url}）：{exc}")
            continue
    print(f"全部源下载失败：{last_error}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
