"""元素拆分盲测的匹配、汇总与种子集完整性。"""

from __future__ import annotations

from pathlib import Path

from app.eval import blind

ROOT = Path(__file__).resolve().parents[1]
KINDS = {
    "product",
    "background",
    "person",
    "logo",
    "watermark",
    "text",
    "decoration",
    "other",
}


def test_match_elements_prefers_same_kind_and_iou():
    truth = [
        {"kind": "product", "bbox": [0.0, 0.0, 0.5, 0.5]},
        {"kind": "text", "bbox": [0.6, 0.6, 0.9, 0.9]},
    ]
    preds = [
        {"kind": "product", "bbox": [0.02, 0.02, 0.48, 0.48]},
        {"kind": "decoration", "bbox": [0.7, 0.1, 0.9, 0.3]},
    ]
    matched = blind.match_elements(truth, preds)
    assert len(matched["pairs"]) == 1
    assert matched["pairs"][0]["truth"]["kind"] == "product"
    assert matched["missed"][0]["kind"] == "text"
    assert matched["extra"][0]["kind"] == "decoration"


def test_summarize_counts_foreground_and_clean_false_elements():
    cases = [
        {"id": "case_a", "clean": False},
        {"id": "case_b", "clean": True},
    ]
    results = [
        blind.CaseResult(
            case_id="case_a",
            truth=[
                {"kind": "product", "bbox": [0.0, 0.0, 0.5, 0.5]},
                {"kind": "text", "bbox": [0.6, 0.6, 0.9, 0.9]},
                {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
            ],
            preds=[
                {"kind": "product", "bbox": [0.0, 0.0, 0.5, 0.5]},
                {"kind": "text", "bbox": [0.6, 0.6, 0.9, 0.9]},
                {"kind": "decoration", "bbox": [0.7, 0.1, 0.9, 0.3]},
                {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
            ],
            pairs=[
                {
                    "truth": {"kind": "product", "bbox": [0.0, 0.0, 0.5, 0.5]},
                    "pred": {"kind": "product", "bbox": [0.0, 0.0, 0.5, 0.5]},
                    "iou": 1.0,
                },
                {
                    "truth": {"kind": "text", "bbox": [0.6, 0.6, 0.9, 0.9]},
                    "pred": {"kind": "text", "bbox": [0.6, 0.6, 0.9, 0.9]},
                    "iou": 1.0,
                },
                {
                    "truth": {
                        "kind": "background",
                        "bbox": [0.0, 0.0, 1.0, 1.0],
                    },
                    "pred": {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
                    "iou": 1.0,
                },
            ],
            extra=[{"kind": "decoration", "bbox": [0.7, 0.1, 0.9, 0.3]}],
        ),
        blind.CaseResult(
            case_id="case_b",
            truth=[
                {"kind": "text", "bbox": [0.2, 0.2, 0.8, 0.4]},
                {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
            ],
            preds=[
                {"kind": "text", "bbox": [0.2, 0.2, 0.8, 0.4]},
                {"kind": "product", "bbox": [0.3, 0.3, 0.5, 0.5]},
                {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
            ],
            pairs=[
                {
                    "truth": {"kind": "text", "bbox": [0.2, 0.2, 0.8, 0.4]},
                    "pred": {"kind": "text", "bbox": [0.2, 0.2, 0.8, 0.4]},
                    "iou": 1.0,
                },
                {
                    "truth": {
                        "kind": "background",
                        "bbox": [0.0, 0.0, 1.0, 1.0],
                    },
                    "pred": {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0]},
                    "iou": 1.0,
                },
            ],
            extra=[{"kind": "product", "bbox": [0.3, 0.3, 0.5, 0.5]}],
        ),
    ]
    summary = blind.summarize(results, cases)
    assert summary["foreground_truth"] == 3
    assert summary["foreground_predicted"] == 5
    assert summary["foreground_matched"] == 3
    assert summary["foreground_recall"] == 1.0
    assert summary["foreground_precision"] == 0.6
    assert summary["clean_false_elements"] == 1
    assert summary["nontext_truth"] == 1
    assert summary["nontext_predicted"] == 3
    assert summary["nontext_matched"] == 1
    assert summary["nontext_precision"] == 0.3333
    assert summary["background_hit"] == 2


def test_blind_manifest_has_cases_and_valid_elements():
    cases = blind.load_manifest()
    assert len(cases) >= 12
    assert any(case.get("clean") for case in cases)
    for case in cases:
        assert (ROOT / case["path"]).is_file()
        assert case["elements"]
        for item in case["elements"]:
            assert item["kind"] in KINDS
            assert len(item["bbox"]) == 4
            assert all(0.0 <= value <= 1.0 for value in item["bbox"])

    clean = [case for case in cases if case.get("clean")]
    assert len(clean) >= 2


def test_real_photo_manifest_has_cases_and_valid_elements():
    path = ROOT / "fixtures" / "eval_blind" / "real_manifest.jsonl"
    cases = blind.load_manifest(path)
    assert len(cases) >= 8
    for case in cases:
        assert (ROOT / case["path"]).is_file()
        assert case["elements"]
        for item in case["elements"]:
            assert item["kind"] in KINDS
            assert len(item["bbox"]) == 4
            assert all(0.0 <= value <= 1.0 for value in item["bbox"])
