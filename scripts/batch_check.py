"""批量 50 张压测（等价于 `make batch-check`）。

启动临时 uvicorn（独立 SQLite / DATA_DIR），一次性提交 50 张互不相同的图片，
轮询批次状态直到全部结束，输出总时长、逐项 p50/p90 与批量 CSV 行数。

验收线：50 张总时长 ≤ 180s（赛题「批量 50 张 ≤ 3 分钟」）。超时退出码 1，
可用 ``--no-strict`` 只报告不判失败。

并发模式：
- ``--mode inapp``（默认）：WORKER_IN_APP=true + WORKER_CONCURRENCY=2，
  就是本机 `make run` 的实际链路；
- ``--mode process``：WORKER_IN_APP=false，另起 N 个 `python -m app.workers.run`
  子进程，对应 docker-compose 的多 worker 部署。

图片来源：优先用仓库内真实素材（fixtures/media、fixtures/library、fixtures/eval_blind），
不足 50 张时循环复用并给每张画一个不同颜色的小方块，保证 sha256 互不相同。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "batch_check_data"
DB_PATH = DATA_DIR / "batch_check.db"
REPORT_MD = ROOT / "batch_report.md"
REPORT_JSON = ROOT / "batch_report.json"
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
MAX_SIDE = 1280


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] * (high - position) + ordered[high] * (position - low)


def _collect_sources() -> list[Path]:
    roots = [
        ROOT / "fixtures" / "media",
        ROOT / "fixtures" / "library" / "images",
        ROOT / "fixtures" / "eval_blind",
    ]
    seen: list[Path] = []
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*")):
            if path.suffix.lower() in IMAGE_EXTS and path.is_file():
                seen.append(path)
    return seen


def prepare_images(count: int) -> list[Path]:
    sources = _collect_sources()
    if not sources:
        raise RuntimeError("fixtures 下找不到可用图片，无法生成压测集")
    out_dir = DATA_DIR / "inputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    images: list[Path] = []
    index = 0
    while len(images) < count and index < count * 4:
        source = sources[index % len(sources)]
        try:
            with Image.open(source) as raw:
                image = raw.convert("RGB")
        except Exception:  # 损坏/不支持的文件跳过
            index += 1
            continue
        longest = max(image.size)
        if longest > MAX_SIDE:
            scale = MAX_SIDE / longest
            image = image.resize(
                (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
                Image.Resampling.LANCZOS,
            )
        draw = ImageDraw.Draw(image)
        # 每张画一个不同位置/颜色的色块，保证内容与 sha256 都不重复
        size = max(8, min(image.size) // 24)
        x = (index * 37) % max(1, image.width - size)
        y = (index * 53) % max(1, image.height - size)
        color = ((index * 47) % 230 + 20, (index * 91) % 230 + 20, (index * 13) % 230 + 20)
        draw.rectangle((x, y, x + size, y + size), fill=color)
        target = out_dir / f"batch_{len(images):03d}.jpg"
        image.save(target, format="JPEG", quality=88)
        images.append(target)
        index += 1
    if len(images) < count:
        raise RuntimeError(f"只生成了 {len(images)} 张，目标 {count} 张")
    return images


def wait_ready(base_url: str, process: subprocess.Popen, timeout: float = 60.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process.poll() is not None:
            raise RuntimeError("服务进程提前退出，检查依赖或端口")
        try:
            if httpx.get(f"{base_url}/api/health", timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise RuntimeError("服务启动超时")


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def _start_workers(base_url: str, env: dict, count: int) -> list[subprocess.Popen]:
    workers = []
    for _ in range(count):
        workers.append(
            subprocess.Popen(
                [sys.executable, "-m", "app.workers.run"],
                cwd=ROOT,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
    return workers


def run(count: int, target: float, mode: str, workers: int, strict: bool) -> int:
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    images = prepare_images(count)

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = os.environ.copy()
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{DB_PATH.as_posix()}",
            "DATA_DIR": str(DATA_DIR),
            "APP_HMAC_SECRET": "batch-check-secret",
            "FIXTURES_DIR": str(ROOT / "fixtures"),
            "WATCHLISTS_DIR": str(ROOT / "data" / "watchlists"),
            "EXTRACT_ENABLED": "true",
            "ASR_ENABLED": "false",
            "TOOLS_ENABLED": "true",
            "TOOLS_MODE": "mock",
            "IMAGE_SEARCH_PROVIDER": "local_library",
            "ELEMENT_MATTER_MODE": "off",
            "LOGO_CLIP_MODE": "off",
            "ELEMENT_CLIP_KIND_MODE": "off",
            "ELEMENT_VLM_MODE": "off",
            "DEMO_MODE": "false",
            "FEISHU_ENABLED": "false",
            "WORKER_IN_APP": "true" if mode == "inapp" else "false",
            "WORKER_CONCURRENCY": str(max(1, workers)),
        }
    )

    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--log-level",
            "warning",
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    worker_processes: list[subprocess.Popen] = []
    try:
        wait_ready(base_url, server)
        if mode == "process":
            worker_processes = _start_workers(base_url, env, max(1, workers))

        started = time.perf_counter()
        files = [
            ("files", (path.name, path.read_bytes(), "image/jpeg")) for path in images
        ]
        response = httpx.post(
            f"{base_url}/api/upload/batch", files=files, timeout=300.0
        )
        response.raise_for_status()
        payload = response.json()
        batch_id = payload["batch_id"]

        status_data: dict = {}
        deadline = time.time() + 360
        while time.time() < deadline:
            status_data = httpx.get(f"{base_url}/api/batch/{batch_id}", timeout=30.0).json()
            progress = status_data.get("progress") or {}
            if progress.get("finished", 0) >= progress.get("total", 0):
                break
            time.sleep(0.5)
        elapsed = time.perf_counter() - started

        csv_response = httpx.get(
            f"{base_url}/api/batch/{batch_id}/export.csv", timeout=60.0
        )
        csv_rows = max(0, len(csv_response.text.strip().splitlines()) - 1)

        items = status_data.get("items") or []
        durations: list[float] = []
        for item in items:
            begin = _parse_ts(item.get("started_at"))
            end = _parse_ts(item.get("finished_at"))
            if begin and end and end >= begin:
                durations.append((end - begin).total_seconds())
        progress = status_data.get("progress") or {}
        failures = [
            item for item in items if item.get("status") == "failed"
        ]

        report = {
            "date": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(images),
            "mode": mode,
            "workers": workers,
            "total_seconds": round(elapsed, 2),
            "target_seconds": target,
            "p50_seconds": round(percentile(durations, 0.5), 2),
            "p90_seconds": round(percentile(durations, 0.9), 2),
            "max_seconds": round(max(durations), 2) if durations else 0.0,
            "done": progress.get("done", 0),
            "failed": progress.get("failed", 0),
            "csv_rows": csv_rows,
            "failure_samples": [
                {"filename": item.get("filename"), "error": item.get("error")}
                for item in failures[:5]
            ],
        }

        REPORT_MD.write_text(render_markdown(report), encoding="utf-8")
        REPORT_JSON.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(render_markdown(report))

        if failures:
            return 1
        if elapsed > target and strict:
            return 1
        return 0
    finally:
        for worker in worker_processes:
            worker.terminate()
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
        for worker in worker_processes:
            try:
                worker.wait(timeout=5)
            except subprocess.TimeoutExpired:
                worker.kill()


def render_markdown(report: dict) -> str:
    status = "通过" if report["total_seconds"] <= report["target_seconds"] else "未达标"
    lines = [
        "# 批量压测报告",
        "",
        f"- 日期：{report['date']}",
        f"- 图片数：{report['count']}",
        f"- 模式：{report['mode']}，并发 worker：{report['workers']}",
        f"- 总时长：**{report['total_seconds']}s**（目标 ≤{report['target_seconds']}s，{status}）",
        f"- 单张耗时 p50 / p90 / max：{report['p50_seconds']}s / "
        f"{report['p90_seconds']}s / {report['max_seconds']}s",
        f"- 完成 / 失败：{report['done']} / {report['failed']}",
        f"- 批量 CSV 数据行：{report['csv_rows']}",
        "",
        "> 环境：临时 SQLite + 真实 OCR/元素拆分，工具层 mock（不联网、不耗外部额度）。"
        "单测与压测的素材来自仓库 fixtures，非客户广告。",
    ]
    if report["failure_samples"]:
        lines.append("")
        lines.append("## 失败样例")
        for item in report["failure_samples"]:
            lines.append(f"- {item['filename']}：{item['error']}")
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="批量 50 张压测")
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--target", type=float, default=180.0)
    parser.add_argument("--mode", choices=["inapp", "process"], default="inapp")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument(
        "--no-strict", action="store_true", help="超时也返回 0，只写报告"
    )
    args = parser.parse_args()
    code = run(args.count, args.target, args.mode, args.workers, not args.no_strict)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
