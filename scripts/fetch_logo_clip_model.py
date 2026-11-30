"""下载可选的 CLIP 视觉复核模型（logo 候选分类用）。

默认下载 int8 量化视觉编码器（约 89MB，实测配 int8 prompt 嵌入误报更少）；
``--fp32`` 下载约 351MB 的 fp32 版本（精度未更好，实测误报明显增多，一般不需要）。
源码/权重：Xenova/clip-vit-base-patch32（HF，MIT），国内优先 hf-mirror。
固定 prompt 嵌入已随仓库（app/resources/clip_logo_prompts.json），运行时不需要文本编码器。

用法：
    python scripts/fetch_logo_clip_model.py           # 默认 int8（推荐）
    python scripts/fetch_logo_clip_model.py --fp32    # fp32 可选
    python scripts/fetch_logo_clip_model.py --force
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

import httpx

VARIANTS = {
    "int8": {
        "urls": [
            "https://hf-mirror.com/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model_quantized.onnx",
            "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model_quantized.onnx",
        ],
        "out": Path("data") / "models" / "clip_vit_b32_vision_quantized.onnx",
        "size": 89_117_001,
        "sha256": "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299",
    },
    "fp32": {
        "urls": [
            "https://hf-mirror.com/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model.onnx",
            "https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/main/onnx/vision_model.onnx",
        ],
        "out": Path("data") / "models" / "clip_vit_b32_vision.onnx",
        "size": 351_685_709,
        "sha256": "fd6e1402a588279d1723c7534d4bcba5bc0b14b47dfab0e46f8c47b8270d7d40",
    },
}


def _sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _verify(path: Path, size: int, sha256: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    digest = _sha256(path)
    if digest != sha256:
        print(f"校验失败：SHA-256 {digest} != {sha256}")
        return False
    return True


def _download(url: str, target: Path, size: int) -> None:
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
            next_report = 64 << 20
            for chunk in response.iter_bytes(1 << 20):
                handle.write(chunk)
                written += len(chunk)
                if written >= next_report:
                    print(f"  {written / 1e6:.0f} / {size / 1e6:.0f} MB")
                    next_report += 64 << 20
    if part.stat().st_size != size:
        raise RuntimeError(f"大小不符：{part.stat().st_size} != {size}")
    part.replace(target)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="下载 CLIP 视觉复核模型")
    parser.add_argument("--fp32", action="store_true", help="下载 fp32 版（约 351MB，一般不需要）")
    parser.add_argument("--out", type=Path, default=None, help="目标路径（默认按变体）")
    parser.add_argument("--force", action="store_true", help="已存在也重新下载")
    args = parser.parse_args()

    variant = VARIANTS["fp32" if args.fp32 else "int8"]
    target: Path = args.out or variant["out"]
    if not args.force and _verify(target, variant["size"], variant["sha256"]):
        print(f"模型已存在且校验通过：{target}")
        return 0
    target.parent.mkdir(parents=True, exist_ok=True)

    last_error: Exception | None = None
    for url in variant["urls"]:
        try:
            _download(url, target, variant["size"])
            if _verify(target, variant["size"], variant["sha256"]):
                print(
                    f"完成：{target}（{target.stat().st_size / 1e6:.0f} MB，SHA-256 校验通过）"
                )
                if args.fp32:
                    print("fp32 版需设置 LOGO_CLIP_MODEL 指向该文件；推荐默认 int8。")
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
