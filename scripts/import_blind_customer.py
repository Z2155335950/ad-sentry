"""导入客户广告图，生成盲测 manifest 和预标注。

用法：
1. 把 10–20 张客户广告图放进 `fixtures/eval_blind/customer/images/`；
2. 运行 `make customer-import`；
3. 打开 `fixtures/eval_blind/customer_annotation.md`，按预标注修正
   `customer_manifest.jsonl` 里每条 `elements`（真值必须人工确认）；
4. 运行 `make eval-blind-customer`。

注意：预标注只是 `split_frame` 的预测，**不是真值**；manifest 里 `elements`
保持为空，等人工填写后再跑，避免用预测当真值自评。
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from app.pipeline import elements, ocr

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IMAGES = ROOT / "fixtures" / "eval_blind" / "customer" / "images"
DEFAULT_MANIFEST = ROOT / "fixtures" / "eval_blind" / "customer_manifest.jsonl"
DEFAULT_PREANNOTATION = ROOT / "fixtures" / "eval_blind" / "customer_preannotation.json"
DEFAULT_SHEET = ROOT / "fixtures" / "eval_blind" / "customer_annotation.md"
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def _safe_id(stem: str, index: int, prefix: str = "customer") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", stem).strip("_")[:32] or "image"
    if slug.startswith(f"{prefix}_"):
        return slug
    return f"{prefix}_{index:02d}_{slug}"


def _image_files(images_dir: Path) -> list[Path]:
    return sorted(
        path
        for path in images_dir.rglob("*")
        if path.is_file() and path.suffix.lower() in EXTENSIONS
    )


def _load_existing(manifest: Path) -> dict[str, dict]:
    if not manifest.exists():
        return {}
    result: dict[str, dict] = {}
    with manifest.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("path"):
                result[str(entry["path"])] = entry
    return result


def _entry(
    path: Path,
    index: int,
    existing: dict[str, dict],
    *,
    id_prefix: str = "customer",
    source: str = "customer-provided",
    license: str = "customer-authorized",
) -> dict:
    relative = path.resolve().relative_to(ROOT).as_posix()
    if relative in existing:
        return existing[relative]
    return {
        "id": _safe_id(path.stem, index, id_prefix),
        "path": relative,
        "source": source,
        "license": license,
        "truth_source": "human",
        "clean": False,
        "elements": [],
    }


def preannotate(path: Path) -> dict:
    from PIL import Image

    with Image.open(path) as image:
        width, height = image.size
    result = ocr.ocr_image(path)
    lines = [line.to_dict() for line in result.lines]
    candidates = elements.split_frame(
        path,
        ocr_lines=lines,
        signals=[],
        frame_meta={"index": 0, "timestamp": 0.0},
    )
    return {
        "size": [width, height],
        "ocr_status": result.status,
        "ocr_lines": len(lines),
        "predicted": [
            {
                "kind": candidate.kind,
                "bbox": [round(value, 4) for value in candidate.bbox],
                "label": candidate.label,
                "source": candidate.source,
            }
            for candidate in candidates
        ],
    }


def _annotation_sheet(
    manifest: Path, preannotations: dict[str, dict], *, title: str = "客户图标注表"
) -> str:
    lines = [
        f"# {title}",
        "",
        "> 预标注只是 `split_frame` 的预测，不是真值。请在 manifest 里人工确认 `elements`。",
        "",
        f"- 生成时间：{datetime.now().isoformat(timespec='seconds')}",
        f"- manifest：`{manifest.resolve().relative_to(ROOT).as_posix()}`",
        "",
    ]
    with manifest.open("r", encoding="utf-8") as handle:
        entries = [json.loads(line) for line in handle if line.strip()]
    for entry in entries:
        lines += [
            f"## {entry['id']}",
            "",
            f"- 图片：`{entry['path']}`",
            f"- 真值元素：{len(entry.get('elements') or [])} 条（待人工填写）",
            "",
        ]
        predicted = (preannotations.get(entry["path"]) or {}).get("predicted") or []
        if predicted:
            lines.append("预标注（仅供起点）：")
            lines.append("")
            for item in predicted:
                lines.append(
                    f"- `{item['kind']}` bbox `{item['bbox']}` · {item['label']}"
                )
            lines.append("")
    return "\n".join(lines) + "\n"


def build(
    images_dir: Path,
    manifest: Path,
    preannotation_path: Path,
    sheet_path: Path,
    *,
    dry_run: bool = False,
    id_prefix: str = "customer",
    source: str = "customer-provided",
    license: str = "customer-authorized",
    sheet_title: str = "客户图标注表",
) -> dict:
    images = _image_files(images_dir)
    existing = _load_existing(manifest)
    entries = [
        _entry(
            path,
            index,
            existing,
            id_prefix=id_prefix,
            source=source,
            license=license,
        )
        for index, path in enumerate(images, start=1)
    ]

    if not dry_run:
        manifest.parent.mkdir(parents=True, exist_ok=True)
        if manifest.exists():
            shutil.copy2(manifest, manifest.with_suffix(".jsonl.bak"))
        with manifest.open("w", encoding="utf-8") as handle:
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    preannotations: dict[str, dict] = {}
    if entries and not dry_run:
        for entry in entries:
            path = ROOT / entry["path"]
            try:
                preannotations[entry["path"]] = preannotate(path)
            except Exception as exc:  # 预标注失败不阻塞导入
                preannotations[entry["path"]] = {"error": str(exc)[:300]}
        preannotation_path.write_text(
            json.dumps(
                {
                    "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "note": "split_frame predictions, not ground truth",
                    "images": preannotations,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        sheet_path.write_text(
            _annotation_sheet(manifest, preannotations, title=sheet_title),
            encoding="utf-8",
        )

    return {
        "images": len(images),
        "manifest": manifest,
        "preannotation": preannotation_path,
        "sheet": sheet_path,
        "preannotations": preannotations,
    }


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="导入客户广告图并生成盲测 manifest")
    parser.add_argument("--images-dir", default=str(DEFAULT_IMAGES))
    parser.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    parser.add_argument("--preannotation", default=str(DEFAULT_PREANNOTATION))
    parser.add_argument("--sheet", default=str(DEFAULT_SHEET))
    parser.add_argument("--id-prefix", default="customer")
    parser.add_argument("--source", default="customer-provided")
    parser.add_argument("--license", default="customer-authorized")
    parser.add_argument("--sheet-title", default="客户图标注表")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    images_dir = Path(args.images_dir)
    if not images_dir.is_dir():
        print(f"找不到图片目录：{images_dir}")
        print("请先把客户广告图放进该目录，再重新运行。")
        return 1
    result = build(
        images_dir,
        Path(args.manifest),
        Path(args.preannotation),
        Path(args.sheet),
        dry_run=args.dry_run,
        id_prefix=args.id_prefix,
        source=args.source,
        license=args.license,
        sheet_title=args.sheet_title,
    )
    print(f"导入 {result['images']} 张图 -> {result['manifest']}")
    if result["images"]:
        print(f"预标注：{result['preannotation']}")
        print(f"标注表：{result['sheet']}")
        print("请人工确认 manifest 里的 elements，再运行 make eval-blind-customer。")
    else:
        print("目录里还没有图片；放入 jpg/png/webp 后重跑。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
