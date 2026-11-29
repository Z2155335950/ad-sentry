"""本地平替 demo：不使用 Google Vision / AWS Rekognition。

启动真实服务（TestClient），用本地 pHash 图库和 OpenCV 人脸检测上传两张图：
- `fixtures/library/images/lib_001.jpg`：命中本地图库 → 版权图像 P0；
- `fixtures/media/clean_ai.png`：检测到人脸 → P2「出现真实人脸」，且无 P0/P1。

运行：python scripts/local_demo_check.py
"""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data" / "local_demo"
DB_PATH = DATA_DIR / "local_demo.db"

os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH.as_posix()}"
os.environ["DATA_DIR"] = str(DATA_DIR)
os.environ["FIXTURES_DIR"] = str(ROOT / "fixtures")
os.environ["WATCHLISTS_DIR"] = str(ROOT / "data" / "watchlists")
os.environ["APP_HMAC_SECRET"] = "local-demo"
os.environ["EXTRACT_ENABLED"] = "true"
os.environ["TOOLS_ENABLED"] = "true"
os.environ["TOOLS_MODE"] = "live"
os.environ["DEMO_MODE"] = "false"
os.environ["CELEBRITY_PROVIDER"] = "local"
os.environ["IMAGE_SEARCH_PROVIDER"] = "local_library"
os.environ["ASR_ENABLED"] = "false"
os.environ["FEISHU_ENABLED"] = "false"
os.environ["WORKER_IN_APP"] = "true"


def fail(message: str) -> None:
    print(f"[FAIL] {message}")
    sys.exit(1)


def wait_done(client, job_id: int, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        data = client.get(f"/api/jobs/{job_id}").json()
        if data["job"]["status"] in ("done", "failed"):
            return data
        time.sleep(0.2)
    fail(f"任务 {job_id} 超时: {data.get('job')}")


def upload(client, path: Path, content_type: str) -> dict:
    response = client.post(
        "/api/upload", files={"file": (path.name, path.read_bytes(), content_type)}
    )
    if response.status_code != 200:
        fail(f"上传失败 {path.name}: {response.status_code} {response.text[:200]}")
    return wait_done(client, response.json()["job_id"])


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    from app.main import app
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        lib = upload(client, ROOT / "fixtures" / "library" / "images" / "lib_001.jpg", "image/jpeg")
        lib_findings = [f for f in lib["findings"] if f["category"] == "copyright_image"]
        if not lib_findings or lib_findings[0]["level"] != "P0":
            fail(f"lib_001 应命中本地图库 P0，实际 {lib_findings}")
        refs = [
            ev.get("ref_url")
            for f in lib_findings
            for ev in f["evidence"]
            if ev.get("ref_url")
        ]
        if "/evidence/demo-stock-page.html" not in refs:
            fail(f"lib_001 缺少本地快照证据: {refs}")
        print("[OK] lib_001.jpg → 版权图像 P0（本地图库命中，证据指向 /evidence 快照）")

        face = upload(client, ROOT / "fixtures" / "media" / "clean_ai.png", "image/png")
        risky = [f for f in face["findings"] if f["level"] in {"P0", "P1"}]
        if risky:
            fail(f"clean_ai 不应出现 P0/P1: {risky}")
        face_findings = [f for f in face["findings"] if f["category"] == "celebrity"]
        if not face_findings or face_findings[0]["level"] != "P2":
            fail(f"clean_ai 应有 P2 人脸提示，实际 {face_findings}")
        kinds = {ev["kind"] for ev in face_findings[0]["evidence"]}
        if "bbox" not in kinds or "metadata" not in kinds:
            fail(f"人脸提示缺少 bbox/metadata 证据: {kinds}")
        print("[OK] clean_ai.png → 人脸提示 P2（不识别身份，无 P0/P1）")

        print(f"\n本地 demo 通过：{len(lib['findings'])} 条 + {len(face['findings'])} 条信号")
        review_url = lib_findings[0].get("review_url")
        if review_url:
            print(f"复核页示例：{review_url}")


if __name__ == "__main__":
    main()
