"""元素风险评级：图搜、Finding、水印与授权多链路合成。"""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from app.db import engine, init_db
from app.main import app
from app.models import (
    Asset,
    AssetLicense,
    Element,
    ElementMatch,
    Evidence,
    Finding,
    LicenseRecord,
)
from app.pipeline import element_risk
from fastapi.testclient import TestClient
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
    session: Session, asset: Asset, *, kind: str = "product", label: str = "元素"
) -> Element:
    element = Element(
        asset_id=asset.id,
        kind=kind,
        label=label,
        bbox="0.10,0.10,0.90,0.90",
        crop_path=str(SAMPLE_IMAGE),
        frame_path=str(SAMPLE_IMAGE),
        source="auto:test",
        search_status="empty",
    )
    session.add(element)
    session.commit()
    session.refresh(element)
    return element


def _match(
    session: Session,
    element: Element,
    *,
    domain: str = "stock",
    match_type: str = "full",
    similarity: float = 0.95,
    url: str = "https://www.shutterstock.com/image-photo/demo",
) -> ElementMatch:
    row = ElementMatch(
        element_id=element.id,
        provider="test",
        url=url,
        title="Demo Stock",
        domain_kind=domain,
        match_type=match_type,
        similarity=similarity,
    )
    session.add(row)
    session.commit()
    return row


def test_stock_full_match_is_high_and_has_source():
    with Session(engine) as session:
        asset = _asset(session, "1" * 64)
        element = _element(session, asset)
        _match(session, element, domain="stock", match_type="full", similarity=0.96)

        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "high"
        assert risk["label"] == "高"
        assert any(source["url"] for source in risk["sources"])
        assert any("版权图库" in reason for reason in risk["reasons"])
        assert {chain["name"] for chain in risk["chains"]} >= {"image_search"}


def test_free_stock_full_match_is_medium_with_license_note():
    with Session(engine) as session:
        asset = _asset(session, "e1" * 32)
        element = _element(session, asset, label="产品")
        _match(
            session,
            element,
            domain="free_stock",
            match_type="full",
            similarity=0.95,
            url="https://www.pexels.com/photo/demo-123/",
        )
        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "medium"
        assert risk["label"] == "中"
        joined = " ".join(risk["reasons"])
        assert "免费图库" in joined
        assert "许可" in joined


def test_stock_page_match_is_medium_and_no_match_is_low():
    with Session(engine) as session:
        asset = _asset(session, "2" * 64)
        medium = _element(session, asset, label="背景")
        _match(
            session,
            medium,
            domain="stock",
            match_type="page",
            similarity=0.70,
            url="https://www.gettyimages.com/detail/photo/demo",
        )
        medium_risk = element_risk.assess_element(session, medium)
        assert medium_risk["level"] == "medium"

        low = _element(session, asset, label="文字")
        low_risk = element_risk.assess_element(session, low)
        assert low_risk["level"] == "low"
        assert "未命中公开来源" in " ".join(low_risk["reasons"])


@pytest.mark.parametrize(
    "domain", ["news", "ecommerce", "social", "unknown", "blog"]
)
def test_public_network_strong_match_is_medium_not_high(domain):
    with Session(engine) as session:
        asset = _asset(session, "3" * 64)
        element = _element(session, asset)
        _match(
            session,
            element,
            domain=domain,
            match_type="full",
            similarity=0.95,
            url="https://example.com/story/photo",
        )
        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "medium"
        assert any("公开网络同图" in reason for reason in risk["reasons"])


def test_expired_license_upgrades_medium_to_high():
    with Session(engine) as session:
        asset = _asset(session, "4" * 64)
        element = _element(session, asset)
        _match(
            session,
            element,
            domain="stock",
            match_type="page",
            similarity=0.70,
            url="https://www.gettyimages.com/detail/photo/demo",
        )
        record = LicenseRecord(
            licensor="Demo Licensor",
            licensee="Demo Licensee",
            scope_type="image",
            territory=["global"],
            media=["tiktok"],
            start=date.today() - timedelta(days=400),
            end=date.today() - timedelta(days=30),
            field_confidence={
                "scope_type": 0.95,
                "territory": 0.95,
                "start": 0.95,
                "end": 0.95,
            },
        )
        session.add(record)
        session.flush()
        session.add(AssetLicense(asset_id=asset.id, license_id=record.id))
        session.commit()

        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "high"
        assert any("授权" in reason and "过期" in reason for reason in risk["reasons"])


def test_logo_finding_adds_registry_source_and_high_risk():
    with Session(engine) as session:
        asset = _asset(session, "5" * 64)
        element = _element(session, asset, kind="logo", label="Nike")
        finding = Finding(
            asset_id=asset.id,
            category="logo",
            level="P0",
            confidence=0.93,
            suggestion="检测到疑似 Nike 品牌标识",
            dedupe_key="logo:Nike",
        )
        session.add(finding)
        session.flush()
        session.add(
            Evidence(
                finding_id=finding.id,
                kind="reference",
                ref_url="https://tsdr.uspto.gov/#caseNumber=6124779",
                ref_record_id="trademark:USPTO:6124779",
                bbox=element.bbox,
            )
        )
        session.commit()

        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "high"
        assert {chain["name"] for chain in risk["chains"]} >= {"logo"}
        assert any("tsdr.uspto.gov" in str(source.get("url")) for source in risk["sources"])

        product = _element(session, asset, kind="product", label="产品")
        product_risk = element_risk.assess_element(session, product)
        assert product_risk["level"] == "low", "logo Finding 不应扩散到产品元素"


def test_logo_label_hits_catalog_without_finding_is_review():
    with Session(engine) as session:
        asset = _asset(session, "8" * 64)
        element = _element(session, asset, kind="logo", label="瑞虎8")
        risk = element_risk.assess_element(session, element)
        trademark = next(right for right in risk["rights"] if right["right"] == "trademark")
        assert trademark["state"] == "evidence"
        assert trademark["level"] == "review"
        assert "命中品牌词" in trademark["detail"]
        assert any("chery.cn" in str(source.get("url")) for source in trademark["sources"])


def test_own_brand_trademark_finding_stays_review():
    with Session(engine) as session:
        asset = _asset(session, "6" * 64)
        element = _element(session, asset, kind="logo", label="瑞虎8")
        finding = Finding(
            asset_id=asset.id,
            category="trademark_text",
            level="P3",
            confidence=0.72,
            suggestion=(
                "命中品牌词「瑞虎8」（瑞虎，中文匹配）；画面仅出现该品牌词，"
                "疑似广告主自有品牌，需确认投放主体后按自有品牌处理。"
            ),
            dedupe_key="trademark_text:瑞虎",
        )
        session.add(finding)
        session.flush()
        session.add(
            Evidence(
                finding_id=finding.id,
                kind="metadata",
                note="自有品牌候选：画面仅出现该品牌词，需广告主/投放主体确认。",
                bbox=element.bbox,
            )
        )
        session.commit()

        risk = element_risk.assess_element(session, element)
        trademark = next(right for right in risk["rights"] if right["right"] == "trademark")
        assert trademark["state"] == "evidence"
        assert trademark["level"] == "review"
        assert "自有品牌" in trademark["detail"]


def test_stock_watermark_without_source_is_review():
    with Session(engine) as session:
        asset = _asset(session, "6" * 64)
        element = _element(session, asset, kind="watermark", label="Shutterstock")
        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "review"
        assert risk["label"] == "待确认"
        assert any("水印" in reason for reason in risk["reasons"])


def test_asset_summary_counts_and_dedupes_sources():
    with Session(engine) as session:
        asset = _asset(session, "7" * 64)
        high = _element(session, asset, label="产品")
        _match(
            session,
            high,
            domain="stock",
            match_type="full",
            similarity=0.96,
            url="https://www.shutterstock.com/image-photo/demo",
        )
        medium = _element(session, asset, label="背景")
        _match(
            session,
            medium,
            domain="stock",
            match_type="page",
            similarity=0.70,
            url="https://www.gettyimages.com/detail/photo/demo",
        )
        _element(session, asset, label="文字")

        summary = element_risk.assess_asset(session, asset.id)
        assert summary["level"] == "high"
        assert summary["counts"] == {
            "high": 1,
            "medium": 1,
            "review": 0,
            "low": 1,
            "unchecked": 0,
        }
        assert summary["unique_sources"] == 2
        assert summary["with_source"] == 2
        assert summary["top"][0]["risk_label"] == "高"


def test_element_csv_export_contains_risk_columns():
    with Session(engine) as session:
        asset = _asset(session, "8" * 64)
        element = _element(session, asset, label="产品")
        _match(session, element, domain="stock", match_type="full", similarity=0.96)
        asset_id = asset.id

    with TestClient(app) as client:
        response = client.get(f"/api/assets/{asset_id}/export.csv")
        assert response.status_code == 200
        text = response.content.decode("utf-8-sig")
        assert "风险等级" in text
        assert "可疑元素" in text
        assert "来源链接" in text
        assert "Shutterstock" in text or "shutterstock" in text
        assert "高" in text


def test_match_chain_official_only_is_review_not_medium():
    match = ElementMatch(
        element_id=1,
        provider="official_site",
        url="https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
        title="霸王茶姬官网-关于产品",
        domain_kind="official",
        match_type="full",
        similarity=0.90,
        note="官网复核：ORB 内点 600/600",
    )
    chain = element_risk._match_chain([match])
    assert chain is not None
    assert chain["level"] == "review"
    assert "品牌官网" in chain["detail"]
    assert "确认是否为本品牌授权素材" in chain["detail"]


def test_match_chain_official_plus_third_party_stays_medium():
    official = ElementMatch(
        element_id=1,
        provider="official_site",
        url="https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
        title="霸王茶姬官网-关于产品",
        domain_kind="official",
        match_type="full",
        similarity=0.90,
    )
    third_party = ElementMatch(
        element_id=1,
        provider="serpapi_google_lens",
        url="https://shop.example.com/item/123",
        title="第三方店铺",
        domain_kind="ecommerce",
        match_type="partial",
        similarity=0.80,
    )
    chain = element_risk._match_chain([official, third_party])
    assert chain is not None
    assert chain["level"] == "medium"


def test_visual_similar_match_is_review_not_low():
    with Session(engine) as session:
        asset = _asset(session, "9" * 64)
        element = _element(session, asset)
        _match(
            session,
            element,
            domain="ecommerce",
            match_type="similar",
            similarity=0.50,
            url="https://www.ebay.com/itm/406337819195",
        )
        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "review"
        assert risk["label"] == "待确认"
        assert any("仅视觉相似" in reason for reason in risk["reasons"])
        assert any(source["url"] for source in risk["sources"])


def test_stock_visual_similar_is_review_not_high():
    with Session(engine) as session:
        asset = _asset(session, "a" * 64)
        element = _element(session, asset)
        _match(
            session,
            element,
            domain="stock",
            match_type="similar",
            similarity=0.50,
            url="https://www.shutterstock.com/image-photo/demo",
        )
        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "review"


def test_official_visual_similar_is_review_with_note():
    match = ElementMatch(
        element_id=1,
        provider="serpapi_google_lens",
        url="https://www.chagee.com.sg/zh-sg/product/fresh-milk-tea-series",
        title="霸王茶姬官网-关于产品",
        domain_kind="official",
        match_type="similar",
        similarity=0.50,
    )
    chain = element_risk._match_chain([match])
    assert chain is not None
    assert chain["level"] == "review"
    assert "品牌官网" in chain["detail"]
    assert "仅视觉相似" in chain["detail"]


def test_nonstock_partial_below_high_threshold_is_medium():
    # ORB 升级后的 partial 通常是 0.80，低于非图库高风险线 0.85，应落中风险。
    match = ElementMatch(
        element_id=1,
        provider="orb",
        url="https://news.example.com/story/photo",
        title="News",
        domain_kind="news",
        match_type="partial",
        similarity=0.80,
    )
    chain = element_risk._match_chain([match])
    assert chain is not None
    assert chain["level"] == "medium"


def _copyright_finding(
    session: Session,
    asset: Asset,
    *,
    level: str,
    dedupe_key: str = "copyright_image:https://example.com/a",
) -> None:
    finding = Finding(
        asset_id=asset.id,
        category="copyright_image",
        level=level,
        suggestion="画面与公开图像存在视觉相似，建议补充素材来源说明。",
        dedupe_key=dedupe_key,
    )
    session.add(finding)
    session.commit()
    session.refresh(finding)
    session.add(
        Evidence(
            finding_id=finding.id,
            kind="reference",
            ref_url="https://example.com/a",
            t_start=0.0,
        )
    )
    session.commit()


def test_weak_visual_p3_copyright_image_is_asset_level_review():
    """没有 bbox 的整图线索不再挂到每个元素，由汇总层按「待确认」处理。"""
    from app.pipeline import asset_risk

    with Session(engine) as session:
        asset = _asset(session, "4" * 64)
        element = _element(session, asset)
        _copyright_finding(session, asset, level="P3")

        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "low", "资产级 Finding 不应改变元素级结论"
        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "review"


def test_p2_copyright_image_untouched_by_element_but_medium_in_summary():
    # 元信息等非弱视觉的 P2 属于资产级证据，汇总层仍按中风险处理。
    from app.pipeline import asset_risk

    with Session(engine) as session:
        asset = _asset(session, "5" * 64)
        element = _element(session, asset)
        _copyright_finding(
            session, asset, level="P2", dedupe_key="metadata:copyright"
        )

        risk = element_risk.assess_element(session, element)
        assert risk["level"] == "low"
        summary = asset_risk.assess_summary(session, asset.id)
        assert summary["level"] == "medium"
