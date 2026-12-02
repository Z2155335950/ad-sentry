"""SQLite 锁冲突：有限次自动重排队，其他异常直接失败。"""

from __future__ import annotations

from app.models import Asset, Job, JobStatus
from app.workers import queue
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, SQLModel, create_engine


def _engine():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return engine


def _seed(engine) -> int:
    with Session(engine) as session:
        asset = Asset(sha256="x", media_type="image", path="x")
        session.add(asset)
        session.commit()
        session.refresh(asset)
        job = Job(asset_id=asset.id, status=JobStatus.running.value)
        session.add(job)
        session.commit()
        session.refresh(job)
        return int(job.id)


def _status(engine, job_id: int) -> tuple[str, str]:
    with Session(engine) as session:
        job = session.get(Job, job_id)
        assert job is not None
        return job.status, job.error or ""


def test_lock_conflict_requeues_then_fails(monkeypatch):
    engine = _engine()
    monkeypatch.setattr(queue, "engine", engine)
    queue._LOCK_RETRIES.clear()
    job_id = _seed(engine)
    exc = OperationalError("INSERT", {}, Exception("database is locked"))

    for _ in range(queue.MAX_LOCK_RETRIES):
        queue._handle_job_failure(job_id, exc)
        status, _error = _status(engine, job_id)
        assert status == JobStatus.queued.value
        # 模拟 worker 再次认领
        with Session(engine) as session:
            job = session.get(Job, job_id)
            job.status = JobStatus.running.value
            session.add(job)
            session.commit()

    queue._handle_job_failure(job_id, exc)
    status, error = _status(engine, job_id)
    assert status == JobStatus.failed.value
    assert "database is locked" in error


def test_other_failure_marks_failed_immediately(monkeypatch):
    engine = _engine()
    monkeypatch.setattr(queue, "engine", engine)
    queue._LOCK_RETRIES.clear()
    job_id = _seed(engine)

    queue._handle_job_failure(job_id, RuntimeError("boom"))
    status, error = _status(engine, job_id)
    assert status == JobStatus.failed.value
    assert "boom" in error
