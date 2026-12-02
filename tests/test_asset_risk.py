"""素材级汇总结论与按权利评级的元素证据。"""

from __future__ import annotations

from pathlib import Path

from app.config import settings
from app.db import engine, init_db
from app.models import Asset, Element, ElementMatch, Evidence, Finding
from app.pipeline import asset_risk, element_risk
from sqlmodel import Session

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_IMAGE = ROOT / "fixtures" / "media" / "sample_image.png"

init_db()


def _asset(session: Session, sha: str) -> Asset:
    asset = Asset(
        sha256=sha,
        media_type="image",
        path=str(SAMPLE_IMAGE),
        width=640,
        height=360,
    )
    session.add(asset)
    session.commit()
    session.refresh(asset)
    return asset


def _element(
    session: Session,
    asset: Asset,
    *,
    kind: str = "product",
    label: str = "元素",
    bbox: str = "0.10,0.10,0.90,0.90",
    source: str = "auto:test",
    search_status: str = "empty",
) -> Element:
    element = Element(
        asset_id=asset.id,
        kind=kind,
        label=label,
        bbox=bbox,
        crop_path=str(SAMPLE_IMAGE),
        frame_path=str(SAMPLE_IMAGE),
        source=source,
        search_status=search_status,
    )
    session.add(element)
    session.commit()
    session.refresh(element)
    return element


def _finding(
    session: Session,
    asset: Asset,
    *,
    category: str,
    level: str,
    bbox: str | None,
    suggestion: str = "测试信号",
    dedupe_key: str | None = None,
) -> Finding:
    finding = Finding(
        asset_id=asset.id,
        category=category,
        level=level,
        suggestion=suggestion,
        dedupe_key=dedupe_key or f"{category}:{level}:{bbox}",
    )
    session.add(finding)
    session.flush()
    session.add(
        Evidence(
            finding_id=finding.id,
            kind="bbox" if bbox else "metadata",
            bbox=bbox,
            note="测试证据",
        )
    )
    session.commit()
    session.refresh(finding)
    return finding


def _stock_match(
    session: Session,
    element: Element,
    *,
    url: str = "https://www.shutterstock.com/image-photo/demo",
) -> None:
    session.add(
        ElementMatch(
            element_id=element.id,
            provider="test",
            url=url,
            title="Demo Stock",
            domain_kind="stock",
            match_type="full",
            similarity=0.96,
        )
    )
    session.commit()


def test_face_in_product_element_adds_portrait_right():
    with Session(engine) as session:
        asset = _asset(session, "b" * 64)
        product = _element(session, asset, kind="product")
        _finding(
            session,
            asset,
            category="celebrity",
            level="P2",
            bbox="0.40,0.40,0.50,0.50",
        )

        risk = element_risk.assess_element(session, product)
        assert risk["level"] == "medium"
        portrait = next(r for r in risk["rights"] if r["right"] == "portrait")
        assert portrait["state"] == "evidence"
        assert portrait["level"] == "medium"


def test_face_does_not_attach_to_unrelated_element():
    with Session(engine) as session:
        asset = _asset(session, "c" * 64)
        far = _element(
            session, asset, kind="product", bbox="0.00,0.00,0.10,0.10"
        )
        _finding(
            session,
            asset,
            category="celebrity",
            level="P2",
            bbox="0.40,0.40,0.50,0.50",
        )

        risk = element_risk.assess_element(session, far)
        portrait = next(r for r in risk["rights"] if r["right"] == "portrait")
        assert portrait["state"] == "not_applicable"
        assert risk["level"] == "low"


def test_ad_claim_attaches_to_text_element():
    with Session(engine) as session:
        asset = _asset(session, "d" * 64)
        text = _element(
            session,
            asset,
            kind="text",
            label="全网最低",
            bbox="0.10,0.10,0.90,0.90",
            source="auto:ocr",
        )
        _finding(
            session,
            asset,
            category="ad_claim",
            level="P2",
            bbox="0.10,0.10,0.90,0.90",
            suggestion="文案出现禁用表述「全网最低」",
        )

        risk = element_risk.assess_element(session, text)
        compliance = next(r for r in risk["rights"] if r["right"] == "ad_compliance")
        assert compliance["level"] == "medium"
        assert risk["level"] == "medium"


def test_unrecognized_logo_is_review_not_low():
    with Session(engine) as session:
        asset = _asset(session, "e" * 64)
        logo = _element(
            session, asset, kind="logo", label="", source="auto:clip"
        )

        risk = element_risk.assess_element(session, logo)
        trademark = next(r for r in risk["rights"] if r["right"] == "trademark")
        assert trademark["level"] == "review"
        assert "未识别" in trademark["detail"]
        assert risk["level"] == "review"


def test_summary_dedupes_same_source_across_elements():
    with Session(engine) as session:
        asset = _asset(session, "f" * 64)
        first = _element(session, asset, kind="product", label="产品 A")
        second = _element(
            session, asset, kind="background", label="背景", bbox="0,0,1,1"
        )
        _stock_match(session, first)
        _stock_match(session, second)

        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "high"
        assert summary["unique_sources"] == 1
        assert summary["sources"] == ["https://www.shutterstock.com/image-photo/demo"]
        assert len(summary["reason_items"]) == 1
        item = summary["reason_items"][0]
        assert item["sources"][0]["domain"] == "shutterstock.com"
        assert summary["source_links"][0]["domain"] == "shutterstock.com"


def test_reason_items_merge_same_text_and_keep_all_sources():
    evidence = [
        {
            "detail": "同一段依据",
            "level": "medium",
            "right": "copyright",
            "sources": [{"url": "https://a.example.com/x"}],
        },
        {
            "detail": "同一段依据",
            "level": "high",
            "right": "copyright",
            "sources": [{"url": "https://b.example.com/y"}],
        },
        {
            "detail": "另一段依据",
            "level": "review",
            "right": "portrait",
            "sources": [],
        },
    ]
    items = asset_risk._reason_items(evidence)
    assert len(items) == 2
    merged = next(item for item in items if item["detail"] == "同一段依据")
    assert merged["level"] == "high"
    assert [source["domain"] for source in merged["sources"]] == [
        "a.example.com",
        "b.example.com",
    ]
    assert items[0]["detail"] == "同一段依据"


def test_summary_floors_unchecked_coverage_to_review(monkeypatch):
    with Session(engine) as session:
        asset = _asset(session, "1" * 64)
        _element(session, asset, kind="product")
        monkeypatch.setattr(settings, "tools_enabled", True)

        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "review"
        assert summary["complete"] is False
        assert any("未检查" in item for item in summary["unchecked"])


def test_summary_clean_low_when_coverage_complete(monkeypatch):
    with Session(engine) as session:
        asset = _asset(session, "2" * 64)
        _element(session, asset, kind="product")
        monkeypatch.setattr(
            asset_risk,
            "_coverage",
            lambda *_args, **_kwargs: {
                key: {"checked": True, "note": "已检查"}
                for key in ("copyright", "portrait", "trademark", "ad_compliance")
            },
        )

        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "low"
        assert summary["complete"] is True
        assert "未发现" in summary["verdict"]


def test_summary_includes_bgm_as_music_right(monkeypatch):
    from app.models import Finding

    with Session(engine) as session:
        asset = _asset(session, "4" * 64)
        session.add(
            Finding(
                asset_id=asset.id,
                category="bgm",
                level="P2",
                suggestion="识别到背景音乐《Demo》，请核对授权。",
                dedupe_key="bgm:demo",
            )
        )
        session.commit()
        monkeypatch.setattr(
            asset_risk,
            "_coverage",
            lambda *_args, **_kwargs: {
                key: {"checked": True, "note": "已检查"}
                for key in ("copyright", "portrait", "trademark", "ad_compliance")
            },
        )

        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "medium"
        music = next(r for r in summary["rights"] if r["right"] == "music")
        assert music["label"] == "背景音乐"
        assert music["level"] == "medium"


def test_summary_unrecognized_logo_floors_to_review(monkeypatch):
    with Session(engine) as session:
        asset = _asset(session, "3" * 64)
        _element(session, asset, kind="logo", label="", source="auto:clip")
        monkeypatch.setattr(
            asset_risk,
            "_coverage",
            lambda *_args, **_kwargs: {
                key: {"checked": True, "note": "已检查"}
                for key in ("copyright", "portrait", "trademark", "ad_compliance")
            },
        )

        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "review"
        assert any("logo" in item for item in summary["unchecked"])
