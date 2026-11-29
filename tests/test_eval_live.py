"""live 评测：manifest 校验 + 缺凭证时 BLOCKED，不伪造任何指标。"""

from __future__ import annotations

import json

import pytest
from app.eval import live


def test_live_manifest_is_valid():
    cases = live.load_cases()
    live.validate_cases(cases)

    assert len(cases) >= 8
    assert {case.split for case in cases} == {"dev", "test"}
    assert any(case.truth_source == "fixture" for case in cases)
    assert all(case.source and case.license for case in cases)


def test_live_blocks_without_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(live.settings, "celebrity_provider", "aws")
    monkeypatch.setattr(live.settings, "image_search_provider", "google")
    monkeypatch.setattr(live.base, "credentials_available", lambda _tool: False)

    result = live.run(output_dir=tmp_path, split="test")

    assert result["status"] == "blocked"
    assert result["summary"] is None

    report = (tmp_path / "eval_live_report.md").read_text(encoding="utf-8")
    assert "BLOCKED" in report
    assert "召回" not in report

    payload = json.loads((tmp_path / "eval_live_report.json").read_text(encoding="utf-8"))
    assert payload["status"] == "blocked"
    assert payload["summary"] is None


def test_live_manifest_rejects_missing_source(tmp_path):
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "id": "bad",
                "path": "fixtures/media/sample_image.png",
                "split": "test",
                "clean": True,
                "truth": [],
                "required_tools": [],
                "source": "",
                "license": "internal-demo",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    cases = live.load_cases(manifest)
    with pytest.raises(SystemExit):
        live.validate_cases(cases)


def test_offline_selection_excludes_external_cases():
    cases = live.load_cases()
    offline = live.select_cases(cases, offline_only=True)

    assert {case.case_id for case in offline} == {
        "live_clean_ai",
        "live_clean_bike",
        "live_blank",
        "live_sample_image",
        "live_local_library_exact",
        "live_local_library_resized",
        "live_local_library_negative",
        "live_local_face_present",
        "live_local_face_negative",
        "live_nike_text",
        "live_ai_label",
        "live_sample_15s",
    }


def test_live_report_shows_external_tools_and_case_hits():
    case = live.LiveCase(
        case_id="case-1",
        path="fixtures/media/sample_image.png",
        split="test",
        clean=False,
        truth=[{"category": "logo", "level": "P1", "ref": "trademark"}],
        required_tools=["image_search", "logo"],
        source="synthetic",
        license="internal-demo",
        truth_source="human",
        note="demo",
    )
    findings = [
        {
            "category": "logo",
            "level": "P1",
            "confidence": 0.9,
            "evidence": [{"kind": "reference", "ref_record_id": "trademark:1"}],
            "suggestion": "x",
        }
    ]
    results = [
        {
            "case": case,
            "findings": findings,
            "latency_s": 0.2,
            "calls": 2,
            "cost_usd": 0.01,
            "verifier": None,
        }
    ]

    report = live.build_report(
        results,
        [],
        {tool: False for tool in live.EXTERNAL_TOOLS},
        split="test",
    )

    assert "| case-1 | test | human | logo |" in report
    assert "100%（" in report
    assert "–100%）" in report


def test_live_report_counts_p2_truths_separately():
    case = live.LiveCase(
        case_id="face-1",
        path="fixtures/media/clean_ai.png",
        split="test",
        clean=True,
        truth=[{"category": "celebrity", "level": "P2"}],
        required_tools=["celebrity"],
        source="synthetic",
        license="internal-demo",
        truth_source="human",
        note="face",
    )
    results = [
        {
            "case": case,
            "findings": [{"category": "celebrity", "level": "P2", "evidence": []}],
            "latency_s": 0.1,
            "calls": 0,
            "cost_usd": 0.0,
            "verifier": None,
        }
    ]

    report = live.build_report(
        results,
        [],
        {tool: False for tool in live.EXTERNAL_TOOLS},
        split="test",
    )

    assert "P2 提示观察" in report
    assert "真值 1 条，命中 1 条" in report
    assert "| face-1 | 1 | 1 | face |" in report

