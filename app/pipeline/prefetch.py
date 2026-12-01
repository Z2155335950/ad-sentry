"""整图反查预取：在抽取（OCR / 拆帧）同时把整图图搜跑掉。

图片的整图反查只依赖上传原图，与 OCR/拆分没有数据依赖。worker 在抽取前提交
一个后台任务，抽取结束后再 join；检测阶段用同一个 input_hash 直接命中
ToolCache（SerpAPI 还会写样例缓存），不再重复上传/搜索。

只在「图片 + 生效模式为 live + 抽取开启」时启用；local/mock/视频都跳过。
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from sqlmodel import Session

from app.config import settings
from app.db import engine
from app.models import Asset
from app.tools import base, websearch
from app.tools.base import ToolRuntime

logger = logging.getLogger(__name__)

_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="adsentry-prefetch")


def should_prefetch(asset: Asset) -> bool:
    if not settings.prefetch_image_search:
        return False
    if not settings.tools_enabled or not settings.extract_enabled:
        return False
    if (asset.media_type or "").lower() != "image":
        return False
    return base.resolve_mode("image_search") == "live"


def warm(asset_id: int, job_id: int | None) -> None:
    started = time.perf_counter()
    with Session(engine) as session:
        asset = session.get(Asset, asset_id)
        if asset is None:
            return
        runtime = ToolRuntime(session, job_id)
        try:
            result = websearch.search_image(
                runtime,
                Path(asset.path),
                asset_sha256=asset.sha256,
                scene_index=0,
                timestamp=0.0,
            )
            logger.info(
                "整图反查预取 asset=%s：%s（%.2fs）",
                asset_id,
                result.status,
                time.perf_counter() - started,
            )
        except Exception:  # noqa: BLE001 - 预取失败不能影响主流程
            logger.warning("整图反查预取失败 asset=%s", asset_id, exc_info=True)


def submit(asset: Asset, job_id: int | None) -> Future | None:
    if asset.id is None or not should_prefetch(asset):
        return None
    return _EXECUTOR.submit(warm, asset.id, job_id)


def wait(future: Future | None, *, timeout: float | None = None) -> None:
    if future is None:
        return
    try:
        future.result(timeout=timeout)
    except Exception:  # noqa: BLE001 - 超时/失败都只记录，检测阶段会再兜底
        logger.warning("整图反查预取未在 %.1fs 内完成", timeout or 0.0)
