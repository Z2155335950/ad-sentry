"""批量上传：批次、状态、重试、CSV 与认领并发。"""

from __future__ import annotations

import io
import time
from pathlib import Path

from app.db import engine
from app.main import app
from app.models import Asset, BatchItem, Job, JobStatus
from app.workers import queue
from fastapi.testclient import TestClient
from PIL import Image
from sqlmodel import Session, select

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "fixtures" / "media" / "sample_image.png"


def _png_bytes(color: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (48, 36), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _wait_batch(client: TestClient, batch_id: int, timeout: float = 20.0) -> dict:
    deadline = time.time() + timeout
    data: dict = {}
    while time.time() < deadline:
        response = client.get(f"/api/batch/{batch_id}")
        assert response.status_code == 200
        data = response.json()
        progress = data["progress"]
        if progress["finished"] >= progress["total"]:
            return data
        time.sleep(0.1)
    return data


def test_batch_upload_creates_items_and_finishes():
    with TestClient(app) as client:
        response = client.post(
            "/api/upload/batch",
            files=[
                ("files", ("red.png", _png_bytes("red"), "image/png")),
                ("files", ("blue.png", _png_bytes("blue"), "image/png")),
            ],
        )
        assert response.status_code == 200
        payload = response.json()
        batch_id = payload["batch_id"]
        assert payload["total"] == 2
        assert [item["filename"] for item in payload["items"]] == ["red.png", "blue.png"]
        assert all(item["job_id"] for item in payload["items"])

        data = _wait_batch(client, batch_id)
        assert data["progress"]["total"] == 2
        assert data["progress"]["finished"] == 2
        assert data["items"][0]["filename"] == "red.png"
        # 单测环境 TOOLS_ENABLED=false 走 fixture，素材应产出信号
        assert data["items"][0]["finding_count"] >= 1


def test_batch_upload_keeps_valid_items_when_one_file_is_unsupported():
    with TestClient(app) as client:
        response = client.post(
            "/api/upload/batch",
            files=[
                ("files", ("ok.png", _png_bytes("green"), "image/png")),
                ("files", ("notes.txt", b"not an image", "text/plain")),
            ],
        )
        assert response.status_code == 200
        payload = response.json()
        assert payload["total"] == 2
        bad = payload["items"][1]
        assert bad["job_id"] is None
        assert "不支持的媒体类型" in bad["error"]

        data = _wait_batch(client, payload["batch_id"])
        assert data["progress"]["total"] == 2
        failed = [item for item in data["items"] if item["status"] == "failed"]
        assert failed and failed[0]["filename"] == "notes.txt"


def test_batch_csv_exports_rows_and_header():
    with TestClient(app) as client:
        response = client.post(
            "/api/upload/batch",
            files=[("files", ("csv-sample.png", _png_bytes("purple"), "image/png"))],
        )
        batch_id = response.json()["batch_id"]
        _wait_batch(client, batch_id)

        exported = client.get(f"/api/batch/{batch_id}/export.csv")
        assert exported.status_code == 200
        text = exported.text
        assert text.startswith("﻿文件名,风险等级")
        assert "csv-sample.png," in text
        # 表头 + 至少一行数据；单测环境走 fixture Findings，无元素时导出 Finding 摘要
        assert len(text.strip().splitlines()) >= 2
        assert any(label in text for label in ("高", "中", "低", "通过", "失败"))


def test_batch_thumb_returns_small_jpeg():
    with TestClient(app) as client:
        uploaded = client.post(
            "/api/upload",
            files={"file": ("thumb.png", _png_bytes("teal"), "image/png")},
        )
        assert uploaded.status_code == 200
        asset_id = uploaded.json()["asset_id"]

        thumb = client.get(f"/api/assets/{asset_id}/thumb")
        assert thumb.status_code == 200
        assert thumb.headers["content-type"].startswith("image/jpeg")
        assert len(thumb.content) > 100
        with Image.open(io.BytesIO(thumb.content)) as image:
            assert image.width <= 160 and image.height <= 160


def test_batch_retry_requeues_failed_job():
    with TestClient(app) as client:
        response = client.post(
            "/api/upload/batch",
            files=[("files", ("retry.png", _png_bytes("orange"), "image/png"))],
        )
        batch_id = response.json()["batch_id"]
        job_id = response.json()["items"][0]["job_id"]
        _wait_batch(client, batch_id)

        # 把任务人为改回失败，再走重试接口
        with Session(engine) as session:
            job = session.get(Job, job_id)
            job.status = JobStatus.failed.value
            job.error = "模拟失败"
            session.add(job)
            session.commit()

        retried = client.post(f"/api/batch/{batch_id}/retry")
        assert retried.status_code == 200
        assert retried.json()["requeued"] == 1
        with Session(engine) as session:
            job = session.get(Job, job_id)
            assert job.status in {JobStatus.queued.value, JobStatus.running.value}


def test_batch_retry_skips_missing_asset_file():
    with TestClient(app) as client:
        response = client.post(
            "/api/upload/batch",
            files=[("files", ("missing.png", _png_bytes("black"), "image/png"))],
        )
        batch_id = response.json()["batch_id"]
        job_id = response.json()["items"][0]["job_id"]
        _wait_batch(client, batch_id)

        with Session(engine) as session:
            job = session.get(Job, job_id)
            job.status = JobStatus.failed.value
            session.add(job)
            asset = session.exec(select(Asset).where(Asset.id == job.asset_id)).first()
            asset.path = str(Path(asset.path).with_name("missing-file.png"))
            session.add(asset)
            session.commit()

        retried = client.post(f"/api/batch/{batch_id}/retry")
        assert retried.status_code == 200
        assert retried.json()["skipped"] == 1
        with Session(engine) as session:
            item = session.exec(select(BatchItem).where(BatchItem.batch_id == batch_id)).one()
            assert "无法重试" in item.error


def test_claim_next_job_does_not_hand_same_job_to_two_workers():
    with Session(engine) as session:
        # 清掉可能残留的排队任务，保证本轮只认领下面两条
        for stale in session.exec(
            select(Job).where(Job.status == JobStatus.queued.value)
        ).all():
            stale.status = JobStatus.failed.value
            session.add(stale)
        asset = Asset(sha256="claim-test", media_type="image", path="unused.png")
        session.add(asset)
        session.flush()
        first = Job(asset_id=asset.id)
        second = Job(asset_id=asset.id)
        session.add(first)
        session.add(second)
        session.commit()
        first_id, second_id = first.id, second.id

    try:
        claimed_one = queue.claim_next_job()
        claimed_two = queue.claim_next_job()
        assert {claimed_one, claimed_two} == {first_id, second_id}
        with Session(engine) as session:
            assert session.get(Job, first_id).status == JobStatus.running.value
            assert session.get(Job, second_id).status == JobStatus.running.value
    finally:
        with Session(engine) as session:
            for job_id in (first_id, second_id):
                job = session.get(Job, job_id)
                if job is not None:
                    session.delete(job)
            asset = session.exec(select(Asset).where(Asset.sha256 == "claim-test")).first()
            if asset is not None:
                session.delete(asset)
            session.commit()
