"""端到端验收：上传 → 抽取 → 元素 → 人工复核 → CSV → 批量 → 批量 CSV。

默认全程离线（本地图库；SerpAPI 只回放、官方站自动复核关闭、元素补搜人工），
用真实的 30 张公开品牌留出集图片跑 1 张单图 + 3 张批量。不会消耗外部额度。

用法：
    .venv/Scripts/python.exe scripts/acceptance_check.py
    .venv/Scripts/python.exe scripts/acceptance_check.py --images 5 --keep
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
IMAGES_DIR = ROOT / "fixtures" / "eval_blind" / "holdout_public_ads" / "images"
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
OFFLINE_ENV = {
    "DEMO_MODE": "true",
    "TOOLS_MODE": "live",
    "IMAGE_SEARCH_PROVIDER": "local_library",
    "SERPAPI_CACHE_ONLY": "true",
    "OFFICIAL_SITE_AUTO_CHECK": "false",
    "OFFICIAL_SITE_ALLOW_LIVE": "false",
    "ELEMENT_SEARCH_STRATEGY": "manual",
    "ELEMENT_VLM_MODE": "off",
    "ELEMENT_FASTSAM_MODE": "off",
    "LOGO_CLIP_MODE": "off",
    "ELEMENT_MATTER_MODE": "off",
    "ELEMENT_PRODUCT_REFINE": "false",
    "ORB_VERIFY": "false",
    "ASR_ENABLED": "false",
    "FEISHU_ENABLED": "false",
    "WORKER_IN_APP": "true",
    "WORKER_CONCURRENCY": "2",
    "OCR_CONCURRENCY": "2",
}


class Report:
    def __init__(self) -> None:
        self.rows: list[tuple[str, bool, str]] = []

    def add(self, name: str, ok: bool, detail: str = "") -> bool:
        self.rows.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"  [{mark}] {name}" + (f" · {detail}" if detail else ""), flush=True)
        return ok

    def finish(self) -> int:
        failed = [row for row in self.rows if not row[1]]
        print("\n" + "=" * 64)
        print(f"验收结果：{len(self.rows) - len(failed)}/{len(self.rows)} 项通过")
        if failed:
            print("失败项：")
            for name, _, detail in failed:
                print(f"  - {name} {detail}")
            return 1
        print("全部通过，可以验收。")
        return 0


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_health(client: httpx.Client, timeout: float = 120.0) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            response = client.get("/api/health")
            if response.status_code == 200:
                return
            last_error = f"HTTP {response.status_code}"
        except Exception as exc:  # 服务还没起来
            last_error = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"服务未就绪：{last_error}")


def pick_images(count: int) -> list[Path]:
    images = sorted(
        path for path in IMAGES_DIR.iterdir()
        if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
    )
    if len(images) < count:
        raise SystemExit(
            f"留出集图片不足：需要 {count} 张，实际 {len(images)} 张。"
            f"请把公开品牌广告图放到 {IMAGES_DIR}（仓库不入库）。"
        )
    return images[:count]


def poll_job(client: httpx.Client, job_id: int, timeout: float = 240.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get(f"/api/jobs/{job_id}").json()
        status = (payload.get("job") or {}).get("status")
        if status in {"done", "failed"}:
            return payload
        time.sleep(0.5)
    raise TimeoutError(f"任务 #{job_id} 超时")


def poll_batch(client: httpx.Client, batch_id: int, timeout: float = 300.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        payload = client.get(f"/api/batch/{batch_id}").json()
        progress = payload.get("progress") or {}
        if progress.get("finished") == progress.get("total"):
            return payload
        time.sleep(0.7)
    raise TimeoutError(f"批次 #{batch_id} 超时")


def upload(client: httpx.Client, path: Path, endpoint: str = "/api/upload", field: str = "file"):
    with path.open("rb") as handle:
        files = {field: (path.name, handle, "application/octet-stream")}
        return client.post(endpoint, files=files)


def main() -> int:
    parser = argparse.ArgumentParser(description="AdSentry 端到端验收")
    parser.add_argument("--images", type=int, default=3, help="批量验收使用的图片数（默认 3）")
    parser.add_argument("--keep", action="store_true", help="保留临时数据库与服务器日志")
    args = parser.parse_args()

    report = Report()
    tmp = Path(tempfile.mkdtemp(prefix="adsentry-accept-"))
    data_dir = tmp / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    log_path = tmp / "server.log"
    log_handle = log_path.open("w", encoding="utf-8")

    env = os.environ.copy()
    env.update(OFFLINE_ENV)
    env.update(
        {
            "DATABASE_URL": f"sqlite:///{(tmp / 'acceptance.db').as_posix()}",
            "DATA_DIR": str(data_dir),
            "IMAGE_SEARCH_SETTINGS_FILE": str(tmp / "image_search_settings.json"),
            "PUBLIC_BASE_URL": base_url,
        }
    )

    print(f"临时数据目录：{tmp}")
    print(f"启动服务：{base_url}（离线模式）")
    process = subprocess.Popen(
        [
            sys.executable, "-m", "uvicorn", "app.main:app",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        cwd=str(ROOT),
        env=env,
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )

    client = httpx.Client(base_url=base_url, timeout=httpx.Timeout(300.0, connect=15.0))
    exit_code = 1
    try:
        wait_health(client)
        report.add("服务启动", True, "健康检查通过")
        images = pick_images(max(1, args.images))
        report.add("真实图集", True, f"{len(images)} 张：{', '.join(p.name for p in images)}")

        print("\n[单张全流程]", flush=True)
        started = time.time()
        response = upload(client, images[0])
        ok = response.status_code == 200
        report.add("单张上传", ok, f"HTTP {response.status_code}")
        if not ok:
            return report.finish()
        upload_data = response.json()
        asset_id = upload_data["asset_id"]
        job_id = upload_data["job_id"]

        payload = poll_job(client, job_id)
        job = payload["job"]
        report.add(
            "单张检测完成",
            job["status"] == "done",
            f"{job['status']} · {time.time() - started:.1f}s",
        )
        if job["status"] != "done":
            report.add("单张失败原因", False, job.get("error") or "未知")
            return report.finish()

        extraction = client.get(f"/api/jobs/{job_id}/extraction")
        report.add(
            "抽取层产物",
            extraction.status_code == 200,
            f"HTTP {extraction.status_code}",
        )
        findings = payload.get("findings") or []

        page = client.get(f"/assets/{asset_id}/elements")
        report.add(
            "元素页渲染",
            page.status_code == 200 and "元素拆分" in page.text and "人工复核" in page.text,
            f"HTTP {page.status_code} · {len(page.text)} 字节",
        )

        elements_response = client.get(f"/api/assets/{asset_id}/elements")
        elements_payload = elements_response.json() if elements_response.status_code == 200 else {}
        element_count = len(elements_payload.get("elements") or [])
        summary_label = (elements_payload.get("risk_summary") or {}).get("label", "—")
        report.add(
            "元素接口",
            elements_response.status_code == 200,
            f"{element_count} 个元素 · 结论 {summary_label}",
        )

        asset_csv = client.get(f"/api/assets/{asset_id}/export.csv")
        report.add(
            "元素 CSV",
            asset_csv.status_code == 200 and "文件名" in asset_csv.text[:200],
            f"HTTP {asset_csv.status_code} · {len(asset_csv.text.splitlines())} 行",
        )

        review_body = {
            "decision": "low",
            "reviewer": "验收脚本",
            "note": "全流程验收：已人工核对确认清单，按低风险评估留档。",
        }
        review_response = client.put(f"/api/assets/{asset_id}/review", json=review_body)
        report.add(
            "人工复核写入",
            review_response.status_code == 200,
            f"HTTP {review_response.status_code}",
        )
        review_read = client.get(f"/api/assets/{asset_id}/review")
        review_data = review_read.json() if review_read.status_code == 200 else {}
        report.add(
            "人工复核回读",
            review_data.get("decision") == "low" and review_data.get("reviewer") == "验收脚本",
            f"{review_data.get('decision')} · {review_data.get('reviewer')}",
        )

        if findings:
            review_url = findings[0].get("review_url")
            signed = client.get(review_url) if review_url else None
            report.add(
                "单条证据链复核页",
                bool(signed and signed.status_code == 200 and "确认风险" in signed.text),
                f"finding #{findings[0].get('id')}",
            )
        else:
            report.add("单条证据链复核页", True, "本图未产出 Finding，跳过（非失败）")

        print("\n[批量全流程]", flush=True)
        batch_started = time.time()
        with httpx.Client(
            base_url=base_url, timeout=httpx.Timeout(300.0, connect=15.0)
        ) as batch_client:
            files = [
                ("files", (path.name, path.read_bytes(), "application/octet-stream"))
                for path in images[: max(1, args.images)]
            ]
            batch_response = batch_client.post("/api/upload/batch", files=files)
        report.add(
            "批量上传",
            batch_response.status_code == 200,
            f"HTTP {batch_response.status_code} · {len(images)} 张",
        )
        if batch_response.status_code != 200:
            return report.finish()
        batch_id = batch_response.json()["batch_id"]

        batch_payload = poll_batch(client, batch_id)
        progress = batch_payload.get("progress") or {}
        finished = progress.get("finished")
        total = progress.get("total")
        statuses = [row.get("status") for row in batch_payload.get("items") or []]
        report.add(
            "批量检测完成",
            finished == total and all(status == "done" for status in statuses),
            f"{finished}/{total} · {time.time() - batch_started:.1f}s",
        )

        batch_page = client.get(f"/batch/{batch_id}")
        batch_page_ok = (
            batch_page.status_code == 200
            and "待复核队列" in batch_page.text
            and "导出批量 CSV" in batch_page.text
        )
        report.add(
            "批次页渲染",
            batch_page_ok,
            f"HTTP {batch_page.status_code}",
        )

        batch_csv = client.get(f"/api/batch/{batch_id}/export.csv")
        report.add(
            "批量 CSV",
            batch_csv.status_code == 200 and "文件名" in batch_csv.text[:200],
            f"HTTP {batch_csv.status_code} · {len(batch_csv.text.splitlines())} 行",
        )

        print("\n[演示与首页]", flush=True)
        home = client.get("/")
        report.add(
            "首页渲染",
            home.status_code == 200 and "检测范围" in home.text and "进入演示回放" in home.text,
            f"HTTP {home.status_code}",
        )
        demo = client.get("/demo")
        report.add(
            "演示页渲染",
            demo.status_code == 200 and "五个场景" in demo.text and "打开 30 张回放" in demo.text,
            f"HTTP {demo.status_code}",
        )
        holdout = client.get("/demo/holdout")
        holdout_ok = (
            holdout.status_code == 200
            and holdout.text.count("holdout-card") >= 30
            and "一次看完 30 张素材的检测结果" in holdout.text
        )
        report.add(
            "30 张留出集回放页",
            holdout_ok,
            f"HTTP {holdout.status_code}",
        )
        thumb = client.get("/demo/holdout/thumb/0")
        report.add(
            "30 张回放缩略图",
            thumb.status_code == 200 and thumb.headers.get("content-type", "").startswith("image/"),
            f"HTTP {thumb.status_code} · {len(thumb.content)} 字节",
        )
        replay30 = client.get("/demo/replay30")
        replay_ok = (
            replay30.status_code == 200
            and "开始批量检测" in replay30.text
            and "/api/upload/batch" in replay30.text
        )
        report.add("30 张真实检测入口", replay_ok, f"HTTP {replay30.status_code}")

        exit_code = report.finish()
    except Exception as exc:
        print(f"\n验收中断：{type(exc).__name__}: {exc}", file=sys.stderr)
        print(f"服务器日志：{log_path}")
        exit_code = 1
    finally:
        client.close()
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
        log_handle.close()
        if exit_code == 0 and not args.keep:
            import shutil

            shutil.rmtree(tmp, ignore_errors=True)
        else:
            print(f"\n保留现场：{tmp}")
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-20:]
            if tail:
                print("服务器日志末尾：")
                for line in tail:
                    print("  " + line)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
