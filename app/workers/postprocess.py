"""Job 完成后的后台元素级来源：整图归属 + 关键元素补搜。

快速模式下 job 同步链路只拆分并标 pending；本模块在卡片可用后异步补齐
元素来源，元素页轮询 ``search_status`` 并在完成时刷新。
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from sqlmodel import Session, select

from app.config import settings
from app.db import engine
from app.models import Asset, Element
from app.pipeline import asset_risk, elements
from app.tools.base import ToolRuntime

logger = logging.getLogger(__name__)

_EXECUTOR = ThreadPoolExecutor(
    max_workers=max(1, int(settings.postprocess_workers or 1)),
    thread_name_prefix="adsentry-postprocess",
)
_LOCK = threading.Lock()
_INFLIGHT = 0
_ACTIVE: set[int] = set()


def _fail_pending(asset_id: int) -> None:
    try:
        with Session(engine) as session:
            rows = session.exec(
                select(Element).where(
                    Element.asset_id == asset_id,
                    Element.search_status == "pending",
                )
            ).all()
            for element in rows:
                element.search_status = "error"
                element.search_note = "后台元素来源失败，可点「重新检索」重试"
                session.add(element)
            session.commit()
    except Exception:  # noqa: BLE001 - 兜底失败时保留 pending
        logger.warning("后台元素来源失败状态回写失败 asset=%s", asset_id, exc_info=True)


def run(asset_id: int, job_id: int | None = None) -> None:
    """同步执行一次后台元素来源（测试/脚本直接调用）。"""
    try:
        with Session(engine) as session:
            asset = session.get(Asset, asset_id)
            if asset is None:
                return
            pending = [
                element
                for element in elements.list_elements(session, asset.id)
                if element.search_status == "pending"
            ]
            if not pending:
                return
            runtime = ToolRuntime(session, job_id)
            elements.run_fast_element_search(
                session, pending, runtime, asset=asset
            )
            # 元素来源补齐后重算汇总结论，卡片/批次读到的是最新版本
            try:
                summary = asset_risk.assess_summary(session, asset.id)
                asset_risk.store_summary(session, asset, job_id, summary)
            except Exception:  # 汇总失败不影响元素结果
                logger.warning(
                    "后台元素来源完成后汇总失败 asset=%s", asset_id, exc_info=True
                )
            logger.info(
                "后台元素来源完成 asset=%s pending=%d", asset_id, len(pending)
            )
    except Exception:  # noqa: BLE001 - 单资产失败不回写 pending
        logger.warning("后台元素来源失败 asset=%s", asset_id, exc_info=True)
        _fail_pending(asset_id)


def _wrapped(asset_id: int, job_id: int | None) -> None:
    global _INFLIGHT
    try:
        run(asset_id, job_id)
    finally:
        with _LOCK:
            _ACTIVE.discard(asset_id)
            _INFLIGHT -= 1


def schedule(asset_id: int, job_id: int | None = None) -> None:
    """把 asset 的 pending 元素来源提交到后台；同一 asset 去重。"""
    if not settings.element_search_enabled:
        return
    global _INFLIGHT
    with _LOCK:
        if asset_id in _ACTIVE:
            return
        _ACTIVE.add(asset_id)
        _INFLIGHT += 1
    _EXECUTOR.submit(_wrapped, asset_id, job_id)


def wait_idle(timeout: float = 120.0) -> bool:
    """等待所有后台任务完成（彩排脚本/测试用）。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while time.monotonic() < deadline:
        with _LOCK:
            if _INFLIGHT == 0:
                return True
        time.sleep(0.1)
    return False
