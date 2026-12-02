"""素材级人工复核 API：审核员的确认清单与最终定级。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session

from app.db import get_session
from app.models import Asset
from app.pipeline import asset_review, asset_risk

router = APIRouter()


def _asset_or_404(session: Session, asset_id: int) -> Asset:
    asset = session.get(Asset, asset_id)
    if asset is None:
        raise HTTPException(status_code=404, detail="素材不存在")
    return asset


class ReviewItemIn(BaseModel):
    key: str
    label: str = ""
    state: str = "open"


class AssetReviewIn(BaseModel):
    decision: str
    reviewer: str = ""
    # None（不传）沿用已保存备注；传空串表示主动清空
    note: str | None = None
    # 不传时沿用已保存的清单状态；传了以提交内容为准
    items: list[ReviewItemIn] | None = None


@router.get("/api/assets/{asset_id}/review")
def get_asset_review(
    asset_id: int,
    session: Session = Depends(get_session),
):
    _asset_or_404(session, asset_id)
    summary = asset_risk.assess_summary(session, asset_id)
    review = asset_review.get_review(session, asset_id)
    return {"asset_id": asset_id, **asset_review.payload(review, summary)}


@router.put("/api/assets/{asset_id}/review")
def put_asset_review(
    asset_id: int,
    payload: AssetReviewIn,
    session: Session = Depends(get_session),
):
    _asset_or_404(session, asset_id)
    summary = asset_risk.assess_summary(session, asset_id)
    current = asset_review.get_review(session, asset_id)
    if payload.items is None:
        items = asset_review.merge_items(
            summary, current.items if current else None
        )
    else:
        items = asset_review.normalize_items(
            [item.model_dump() for item in payload.items]
        )
    reviewer = (payload.reviewer or "").strip()[: asset_review.MAX_REVIEWER]
    raw_note = (
        payload.note if payload.note is not None else (current.note if current else "")
    )
    note = (raw_note or "").strip()[: asset_review.MAX_NOTE]
    try:
        asset_review.validate(
            decision=payload.decision,
            reviewer=reviewer,
            note=note,
            items=items,
            summary_level=summary.get("level") or "low",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    review = asset_review.save_review(
        session,
        asset_id,
        decision=payload.decision,
        reviewer=reviewer,
        note=note,
        items=items,
        system_level=summary.get("level") or "",
    )
    return {"asset_id": asset_id, **asset_review.payload(review, summary)}


@router.delete("/api/assets/{asset_id}/review")
def delete_asset_review(
    asset_id: int,
    session: Session = Depends(get_session),
):
    _asset_or_404(session, asset_id)
    removed = asset_review.delete_review(session, asset_id)
    return {"ok": True, "removed": removed}
