"""FastAPI 装配：启动时建表并拉起 worker 循环。"""

from __future__ import annotations

import asyncio
import contextlib
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.api import (
    admin_ledger,
    asset_review,
    batch,
    demo,
    elements,
    feishu,
    image_search_settings,
    review,
    upload,
)
from app.config import settings
from app.db import init_db
from app.workers.cleanup import cleanup_loop
from app.workers.queue import run_workers


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    stop = asyncio.Event()
    tasks: list[asyncio.Task] = []
    if settings.worker_in_app:
        tasks.append(asyncio.create_task(run_workers(stop), name="adsentry-worker"))
        tasks.append(asyncio.create_task(cleanup_loop(stop), name="adsentry-cleanup"))
    if (
        settings.feishu_enabled
        and settings.feishu_long_connection
        and (settings.feishu_mode or "").lower() != "mock"
    ):
        from app.feishu import longconn

        longconn.start_in_background()
    try:
        yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="素材哨兵 AdSentry", lifespan=lifespan)

# 演示 / mock 证据快照：fixtures/evidence/ 下是显式标注「演示数据」的本地页面，
# 让 mock 链路产生的 ref_url 不会指向不存在的示例域名。真实工具不会生成这类链接。
_evidence_dir = Path(settings.fixtures_dir) / "evidence"
if _evidence_dir.is_dir():
    app.mount("/evidence", StaticFiles(directory=_evidence_dir, html=True), name="evidence")

app.include_router(upload.router)
app.include_router(batch.router)
app.include_router(review.router)
app.include_router(asset_review.router)
app.include_router(elements.router)
app.include_router(admin_ledger.router)
app.include_router(feishu.router)
app.include_router(image_search_settings.router)
app.include_router(demo.router)
