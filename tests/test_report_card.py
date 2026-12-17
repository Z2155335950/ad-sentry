"""风险卡片按钮：证据链接与进网站复核入口。"""

from app.pipeline.report import build_card


def _finding(fid: int = 7) -> dict:
    return {
        "id": fid,
        "category": "copyright",
        "level": "P1",
        "confidence": 0.9,
        "suggestion": "核对素材授权",
        "evidence": [],
    }


def _summary() -> dict:
    return {
        "level": "high",
        "verdict": "疑似图库素材",
        "reasons": ["整图命中图库"],
        "unchecked": [],
        "sources": ["example.com"],
        "evidence_count": 1,
    }


def _actions(card: dict) -> list[dict]:
    block = next(el for el in card["elements"] if el.get("tag") == "action")
    return block["actions"]


def test_card_has_review_and_elements_buttons():
    card = build_card(
        [_finding()],
        {7: "http://127.0.0.1:8000/review/7?token=t"},
        summary=_summary(),
        elements_url="http://127.0.0.1:8000/assets/3/elements",
    )
    actions = _actions(card)
    assert [a["text"]["content"] for a in actions] == ["查看证据链", "进网站复核"]
    assert actions[1]["url"].endswith("/assets/3/elements")


def test_card_without_elements_url_keeps_single_button():
    card = build_card([_finding()], {7: "http://x/review/7?token=t"}, summary=_summary())
    assert len(_actions(card)) == 1


def test_card_does_not_duplicate_elements_fallback():
    url = "http://127.0.0.1:8000/assets/3/elements"
    card = build_card([], {}, summary=_summary(), fallback_url=url, elements_url=url)
    actions = _actions(card)
    assert len(actions) == 1
    assert actions[0]["url"] == url
