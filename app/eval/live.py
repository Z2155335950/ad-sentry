"""真实工具评测（live）：在独立素材上跑真实外部工具。

与 `app.eval.run_eval` 的分工：

- `run_eval` 是 **fixture replay**：`TOOLS_MODE=mock`，只验证管线接线；
- `run_live` 是 **live**：`TOOLS_MODE=live`、`DEMO_MODE=false`，用真实
  Google Vision / AWS Rekognition / ACRCloud 跑 `fixtures/eval/live_manifest.jsonl`。

没有外部凭证且 provider 不是本地实现时，不生成任何指标，只写一份 BLOCKED 报告；
本地 provider 不依赖凭证，可以离线跑。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, SQLModel, create_engine, select

from app.config import settings
from app.eval.metrics import RISK_LEVELS, matches, summarize
from app.models import Asset, ToolCall
from app.pipeline import detect, extract
from app.pipeline.ingest import detect_media_type
from app.tools import base
from app.tools.base import ToolRuntime

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / "fixtures" / "eval" / "live_manifest.jsonl"
DB_PATH = ROOT / "data" / "eval_live.db"
REPORT_MD = "eval_live_report.md"
REPORT_JSON = "eval_live_report.json"

EXTERNAL_TOOLS = ("image_search", "logo", "celebrity", "music")
KNOWN_TOOLS = {
    "image_search",
    "logo",
    "celebrity",
    "music",
    "trademark_text",
    "policy",
    "ocr",
    "asr",
}
SETTING_KEYS = (
    "tools_mode",
    "tools_enabled",
    "demo_mode",
    "extract_enabled",
    "asr_enabled",
    "ablation_verifier",
    "ablation_planner",
    "celebrity_provider",
    "image_search_provider",
)


@dataclass
class LiveCase:
    case_id: str
    path: str
    split: str
    clean: bool
    truth: list[dict] = field(default_factory=list)
    required_tools: list[str] = field(default_factory=list)
    source: str = ""
    license: str = ""
    truth_source: str = "human"
    note: str = ""


def load_cases(path: Path | None = None) -> list[LiveCase]:
    manifest = Path(path or MANIFEST)
    if not manifest.exists():
        raise SystemExit(f"缺少 live 评测 manifest: {manifest}")
    cases: list[LiveCase] = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        cases.append(
            LiveCase(
                case_id=str(row.get("id") or ""),
                path=str(row.get("path") or ""),
                split=str(row.get("split") or ""),
                clean=bool(row.get("clean")),
                truth=list(row.get("truth") or []),
                required_tools=list(row.get("required_tools") or []),
                source=str(row.get("source") or ""),
                license=str(row.get("license") or ""),
                truth_source=str(row.get("truth_source") or "human"),
                note=str(row.get("note") or ""),
            )
        )
    return cases


def validate_cases(cases: list[LiveCase]) -> None:
    problems: list[str] = []
    seen: set[str] = set()
    for case in cases:
        errors: list[str] = []
        if not case.case_id:
            errors.append("缺少 id")
        elif case.case_id in seen:
            errors.append("id 重复")
        else:
            seen.add(case.case_id)
        if case.split not in {"dev", "test"}:
            errors.append(f"split 必须是 dev/test: {case.split!r}")
        if not case.path:
            errors.append("缺少 path")
        elif not (ROOT / case.path).exists():
            errors.append(f"素材不存在: {case.path}")
        if case.truth_source not in {"human", "fixture"}:
            errors.append(f"truth_source 必须是 human/fixture: {case.truth_source!r}")
        if not case.source or not case.license:
            errors.append("source / license 必填")
        if not case.required_tools:
            errors.append("required_tools 不能为空")
        unknown = sorted(set(case.required_tools) - KNOWN_TOOLS)
        if unknown:
            errors.append(f"未知工具: {', '.join(unknown)}")
        if errors:
            problems.append(f"{case.case_id or '?'}: " + "；".join(errors))
    if problems:
        raise SystemExit("live manifest 校验失败：\n- " + "\n- ".join(problems))


def credentials() -> dict[str, bool]:
    return {tool: base.credentials_available(tool) for tool in EXTERNAL_TOOLS}


def _missing_credentials(case: LiveCase) -> list[str]:
    return [
        tool
        for tool in case.required_tools
        if tool in EXTERNAL_TOOLS and not base.credentials_available(tool)
    ]


def _engine() -> object:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    DB_PATH.unlink(missing_ok=True)
    engine = create_engine(f"sqlite:///{DB_PATH.as_posix()}")
    SQLModel.metadata.create_all(engine)
    return engine


def _extraction(asset: Asset) -> dict:
    if extract.has_extraction(asset.sha256):
        data = extract.load_extraction(asset.sha256)
        if data:
            return data
    return extract.extract_asset(asset)


def _counters(session: Session) -> tuple[int, float]:
    rows = session.exec(select(ToolCall)).all()
    return len(rows), round(sum(row.cost_usd for row in rows), 6)


def _to_finding(signal: dict) -> dict:
    from app.pipeline import fuse

    level, _ = fuse.cap_level_without_anchor(signal["level"], signal.get("evidence", []))
    return {
        "category": signal["category"],
        "level": level,
        "confidence": signal.get("confidence"),
        "evidence": signal.get("evidence", []),
        "suggestion": signal.get("suggestion", ""),
    }


def _run_case(engine, case: LiveCase) -> dict:
    path = ROOT / case.path
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    with Session(engine) as session:
        before_calls, before_cost = _counters(session)
        asset = Asset(
            sha256=sha,
            media_type=detect_media_type(path.name, None),
            path=str(path),
        )
        session.add(asset)
        session.commit()
        session.refresh(asset)

        started = time.perf_counter()
        extraction = _extraction(asset)
        runtime = ToolRuntime(session, job_id=None)
        stats: dict = {}
        signals = detect.run(
            asset,
            extraction,
            runtime,
            stats=stats,
            only_tools=set(case.required_tools),
        )
        elapsed = time.perf_counter() - started
        after_calls, after_cost = _counters(session)

    return {
        "case": case,
        "findings": [_to_finding(signal) for signal in signals],
        "latency_s": round(elapsed, 3),
        "calls": after_calls - before_calls,
        "cost_usd": round(after_cost - before_cost, 6),
        "verifier": stats.get("verifier"),
    }


def _risk_findings(findings: list[dict]) -> list[dict]:
    return [finding for finding in findings if finding.get("level") in RISK_LEVELS]


def _truth_risk(case: LiveCase) -> list[dict]:
    return [t for t in case.truth if t.get("level", "P1") in RISK_LEVELS]


def _case_hit(case: LiveCase, findings: list[dict]) -> int:
    risky = _risk_findings(findings)
    return sum(
        1 for truth in _truth_risk(case) if any(matches(finding, truth) for finding in risky)
    )


def _external_tools(case: LiveCase) -> list[str]:
    return [
        tool
        for tool in case.required_tools
        if tool in EXTERNAL_TOOLS and not base.is_local_provider(tool)
    ]


def select_cases(
    cases: list[LiveCase],
    *,
    split: str | None = None,
    case_id: str | None = None,
    offline_only: bool = False,
) -> list[LiveCase]:
    selected: list[LiveCase] = []
    for case in cases:
        if split is not None and case.split != split:
            continue
        if case_id is not None and case.case_id != case_id:
            continue
        if offline_only and _external_tools(case):
            continue
        selected.append(case)
    return selected


def _pct(value: float) -> str:
    return f"{value * 100:.0f}%"


def _interval(pair: tuple[float, float]) -> str:
    return f"{pair[0] * 100:.0f}–{pair[1] * 100:.0f}%"


def _credentials_line(creds: dict[str, bool]) -> str:
    labels = {
        "image_search": (
            "本地图库（无需凭证）"
            if base.is_local_provider("image_search")
            else "Google Vision 图搜"
        ),
        "logo": "Google Vision logo",
        "celebrity": (
            "本地人脸（无需凭证）"
            if base.is_local_provider("celebrity")
            else "AWS Rekognition"
        ),
        "music": "ACRCloud",
    }
    return " · ".join(
        f"{labels[tool]} {'✓' if ok else '✗'}" for tool, ok in creds.items()
    )


def build_report(
    results: list[dict],
    skipped: list[dict],
    creds: dict[str, bool],
    *,
    split: str | None,
    offline_only: bool = False,
) -> str:
    summary = summarize(results)
    recall = (
        "—"
        if summary["truth_risk"] == 0
        else f"{_pct(summary['recall'])}（{_interval(summary['recall_wilson'])}）"
    )
    precision = (
        "—"
        if summary["predicted_risk"] == 0
        else f"{_pct(summary['precision'])}（{_interval(summary['precision_wilson'])}）"
    )
    p2_rows: list[tuple[str, int, int, str]] = []
    for result in results:
        case = result["case"]
        truths = [truth for truth in case.truth if truth.get("level") == "P2"]
        if not truths:
            continue
        hit = sum(
            1
            for truth in truths
            if any(
                finding.get("level") == "P2" and matches(finding, truth)
                for finding in result["findings"]
            )
        )
        p2_rows.append((case.case_id, len(truths), hit, case.note.replace("|", "/")))
    lines = [
        "# AdSentry Live 评测报告",
        "",
        f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
        "- 运行模式：`live`（`TOOLS_MODE=live`，`DEMO_MODE=false`）",
        f"- 用例：运行 **{summary['cases']}** 条，跳过 **{len(skipped)}** 条"
        + (f"（split={split}）" if split else ""),
        f"- 外部工具：{_credentials_line(creds)}",
    ]
    if offline_only:
        lines.append(
            "- 过滤：`--offline-only`（只跑本地图库 / 本地人脸 / OCR / 商标词 / 政策）"
        )
    lines += [
        "",
        "> 本报告只统计实际跑过的用例；跳过的用例不会以 0 分计入。",
        "> `外部工具` 列为 `—` 的用例只验证本地模型 / 离线规则",
        "> （人脸、图库、OCR、商标、政策），不是对外部 API 能力的验证。",
        "",
        "## 汇总",
        "",
        "| 用例 | 干净集 | 真值 P0/P1 | 命中 | 召回（Wilson） | 预测 P0/P1 | 精确（Wilson） | "
        "干净集误报 | 工具调用 | 成本 | p50 | p90 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        "| {cases} | {clean} | {truth} | {hit} | {recall} | {pred} | {precision} | "
        "{fp}/{clean_cases} | {calls} | ${cost:.4f} | {p50}s | {p90}s |".format(
            cases=summary["cases"],
            clean=summary["clean_cases"],
            truth=summary["truth_risk"],
            hit=summary["truth_hit"],
            recall=recall,
            pred=summary["predicted_risk"],
            precision=precision,
            fp=summary["clean_false_positive_cases"],
            clean_cases=summary["clean_cases"],
            calls=summary["total_calls"],
            cost=summary["total_cost_usd"],
            p50=summary["latency_p50_s"],
            p90=summary["latency_p90_s"],
        ),
        "",
        "### P2 提示观察（不计入 P0/P1 指标）",
        "",
        f"真值 {summary['truth_p2']} 条，命中 {summary['truth_p2_hit']} 条。"
        "本地人脸只输出 P2，单独统计，不混入风险指标。",
        "",
        "| 用例 | 真值 P2 | P2 命中 | 备注 |",
        "| --- | --- | --- | --- |",
    ]
    if p2_rows:
        lines.extend(
            f"| {case_id} | {total} | {hit} | {note} |"
            for case_id, total, hit, note in p2_rows
        )
    else:
        lines.append("| — | 0 | 0 | 本次没有 P2 真值用例 |")
    lines += [
        "",
        "## 逐条结果",
        "",
        "| 用例 | split | 真值来源 | 外部工具 | 真值 P0/P1 | 预测 P0/P1 | 其他信号 | 命中 | "
        "干净误报 | 调用 | 成本 | 延迟 | 备注 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for result in results:
        case = result["case"]
        risky = _risk_findings(result["findings"])
        truth_risk = _truth_risk(case)
        hit = _case_hit(case, result["findings"])
        false_positive = case.clean and bool(risky)
        external = ", ".join(_external_tools(case)) or "—"
        other = len(result["findings"]) - len(risky)
        lines.append(
            "| {id} | {split} | {source} | {tools} | {truth} | {pred} | {other} | {hit} | {fp} | "
            "{calls} | ${cost:.4f} | {latency}s | {note} |".format(
                id=case.case_id,
                split=case.split,
                source=case.truth_source,
                tools=external,
                truth=len(truth_risk),
                pred=len(risky),
                other=other,
                hit=hit,
                fp="是" if false_positive else "—",
                calls=result["calls"],
                cost=result["cost_usd"],
                latency=result["latency_s"],
                note=case.note.replace("|", "/"),
            )
        )

    lines += [
        "",
        "## 跳过的用例",
        "",
    ]
    if skipped:
        for item in skipped:
            if item.get("error"):
                lines.append(f"- `{item['id']}`：运行失败 `{item['error']}`")
            else:
                lines.append(f"- `{item['id']}`：缺少 {', '.join(item['missing'])} 凭证")
    else:
        lines.append("- 无")

    lines += [
        "",
        "## 局限（必须如实说明）",
        "",
        "- manifest 里的 `truth_source=fixture` 用例，真值来自 mock 场景，不是独立人工标注；",
        "  它们用来暴露合成素材与真实 API 的差距，不应单独作为模型质量结论。",
        "- 外部 API 的结果会随索引与模型版本漂移；本报告只代表本次运行时间点。",
        "- 延迟包含抽取；若抽取缓存已存在会偏快，不等同线上 SLA。",
        "- 汇总只统计 P0/P1；P2/P3 信号见「其他信号」列，不计入召回/精确率。",
        "- 样本量仍然很小；即使全部命中，也只能说明「这几条跑通了」，不是稳定指标。",
        "- 跳过的用例没有计入分母，不能把本报告理解为完整评测集的成绩。",
        "",
    ]
    return "\n".join(lines)


def _blocked(
    output_dir: Path,
    reason: str,
    creds: dict[str, bool],
    selected: list[LiveCase],
    skipped: list[dict],
    write: bool,
) -> dict:
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "run_mode": "live",
        "status": "blocked",
        "reason": reason,
        "credentials": creds,
        "cases": [case.case_id for case in selected],
        "skipped": skipped,
        "summary": None,
    }
    if write:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / REPORT_MD).write_text(
            "\n".join(
                [
                    "# AdSentry Live 评测报告",
                    "",
                    "状态：**BLOCKED**",
                    "",
                    f"原因：{reason}",
                    "",
                    f"外部工具：{_credentials_line(creds)}",
                    "",
                    "未生成任何指标，避免把 mock 或未运行的结果写成 live 结果。",
                    "",
                    "配置凭证后重新运行：",
                    "",
                    "```bash",
                    "make eval-live",
                    "```",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        (output_dir / REPORT_JSON).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(f"[BLOCKED] {reason}")
    return payload


def run(
    *,
    manifest: Path | None = None,
    output_dir: Path | str = ROOT,
    split: str | None = None,
    case_id: str | None = None,
    offline_only: bool = False,
    write: bool = True,
) -> dict:
    output_dir = Path(output_dir)
    cases = load_cases(manifest)
    validate_cases(cases)

    previous = {key: getattr(settings, key) for key in SETTING_KEYS}
    try:
        if offline_only:
            # 离线评测固定走本地 provider，避免 .env 里切到 google/aws 后被当成缺凭证跳过
            settings.celebrity_provider = "local"
            settings.image_search_provider = "local_library"
        selected = select_cases(
            cases, split=split, case_id=case_id, offline_only=offline_only
        )
        if not selected:
            raise SystemExit(
                "没有匹配的 live 用例；检查 --split / --case / --offline-only"
            )

        creds = credentials()
        if not offline_only and not any(creds.values()):
            return _blocked(
                output_dir,
                "没有任何外部工具凭证（Google Vision / AWS Rekognition / ACRCloud）",
                creds,
                selected,
                [],
                write,
            )

        runnable: list[LiveCase] = []
        skipped: list[dict] = []
        for case in selected:
            missing = _missing_credentials(case)
            if missing:
                skipped.append({"id": case.case_id, "missing": missing})
            else:
                runnable.append(case)
        if not runnable:
            return _blocked(
                output_dir,
                "所选用例都缺少对应凭证",
                creds,
                selected,
                skipped,
                write,
            )

        settings.tools_mode = "live"
        settings.tools_enabled = True
        settings.demo_mode = False
        settings.extract_enabled = True
        settings.asr_enabled = True
        settings.ablation_verifier = True
        settings.ablation_planner = True

        engine = _engine()
        results: list[dict] = []
        for case in runnable:
            try:
                results.append(_run_case(engine, case))
            except Exception as exc:  # 单条失败不拖垮整轮 live 评测
                skipped.append(
                    {"id": case.case_id, "missing": [], "error": str(exc)[:200]}
                )
        if not results:
            return _blocked(
                output_dir,
                "所选 live 用例全部运行失败",
                creds,
                selected,
                skipped,
                write,
            )
    finally:
        for key, value in previous.items():
            setattr(settings, key, value)

    summary = summarize(results)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "run_mode": "live",
        "status": "ok",
        "split": split,
        "credentials": creds,
        "summary": summary,
        "cases": [
            {
                "id": case.case_id,
                "path": case.path,
                "split": case.split,
                "clean": case.clean,
                "truth": case.truth,
                "truth_source": case.truth_source,
                "source": case.source,
                "license": case.license,
                "note": case.note,
            }
            for case in runnable
        ],
        "skipped": skipped,
        "results": [
            {
                "id": result["case"].case_id,
                "findings": result["findings"],
                "latency_s": result["latency_s"],
                "calls": result["calls"],
                "cost_usd": result["cost_usd"],
                "verifier": result["verifier"],
            }
            for result in results
        ],
    }
    if write:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / REPORT_MD).write_text(
            build_report(
                results, skipped, creds, split=split, offline_only=offline_only
            ), encoding="utf-8"
        )
        (output_dir / REPORT_JSON).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(
        "[OK] live 评测已生成: {md} / {js} | 运行 {cases} 条，跳过 {skipped} 条 | "
        "P0/P1 召回 {hit}/{truth}，干净集误报 {fp}/{clean}".format(
            md=REPORT_MD,
            js=REPORT_JSON,
            cases=summary["cases"],
            skipped=len(skipped),
            hit=summary["truth_hit"],
            truth=summary["truth_risk"],
            fp=summary["clean_false_positive_cases"],
            clean=summary["clean_cases"],
        )
    )
    return payload


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="AdSentry live 评测（真实外部工具）")
    parser.add_argument("--manifest", type=Path, default=MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=ROOT)
    parser.add_argument("--split", choices=["all", "dev", "test"], default="all")
    parser.add_argument("--case", dest="case_id", default=None)
    parser.add_argument(
        "--offline-only",
        action="store_true",
        help="只跑不需要外部凭证的用例（本地图库 / 本地人脸 / OCR / 商标词 / 政策）",
    )
    args = parser.parse_args(argv)

    result = run(
        manifest=args.manifest,
        output_dir=args.output_dir,
        split=None if args.split == "all" else args.split,
        case_id=args.case_id,
        offline_only=args.offline_only,
    )
    return 0 if result["status"] == "ok" else 2


if __name__ == "__main__":
    raise SystemExit(main())
