"""把 30 张留出集打包成可直接拖进真实检测的压缩包。

产物（都在 data/deliverables/，data/ 已被 gitignore）：
  adsentry_holdout_30.zip   30 张图 + _说明/清单.csv + _说明/录屏说明.md
  real30_guide.md           录屏说明的独立副本，解压前也能看

用法：.venv/Scripts/python.exe scripts/package_holdout_zip.py
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "fixtures" / "demo" / "holdout_30.json"
OUT_DIR = ROOT / "data" / "deliverables"
ZIP_PATH = OUT_DIR / "adsentry_holdout_30.zip"
GUIDE_PATH = OUT_DIR / "real30_guide.md"
LEVEL_LABELS = {
    "high": "高风险",
    "medium": "中风险",
    "review": "待确认",
    "low": "低风险",
    "unchecked": "未检查",
}


def csv_bytes(header: list[str], rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def build_guide() -> str:
    lines = [
        "# 30 张真实检测 · 自己录演示视频",
        "",
        "## 0. 这版不是预录回放",
        "",
        "这 30 张会真实走完整链路：上传 → 抽取 → 五类信号 → 元素拆分 → 素材级结论。",
        "结果写入本地数据库；批次页每行的「元素 N ↗」可以打开元素卡（bbox、抠图、来源、风险）。",
        "",
        "## 1. 启动（离线真实 profile）",
        "",
        "在仓库根目录运行：",
        "",
        "```bash",
        "make demo-real",
        "```",
        "",
        "没有 make 时等价于：",
        "",
        "```bash",
        ".venv/Scripts/python.exe -m uvicorn app.main:app --reload --port 8000 "
        "--env-file .env.offline-real",
        "```",
        "",
        "这个 profile 是 `TOOLS_MODE=live`（真实 OCR/元素拆分）+ 本地图库 + SerpAPI 缓存回放，",
        "元素补搜人工确认，VLM / FastSAM 关闭；不联网、不消耗额度。",
        "",
        "注意：只设 `DEMO_MODE=true` 的启动方式会沿用你 `.env` 里的设置"
        "（可能是 mock 或联网 VLM）；",
        "录之前确认终端里没有外部请求、也没有额度消耗。",
        "",
        "## 2. 放入素材",
        "",
        "浏览器打开 <http://127.0.0.1:8000/demo/replay30>（就是批量上传页）。",
        "解压 `adsentry_holdout_30.zip`，把根目录下的 30 张图一次拖进检测区"
        "（`_说明/` 目录不用拖），点「开始批量检测」。",
        "",
        "## 3. 看结果、点元素卡",
        "",
        "- 上传后进入批次页：完成一张出现一张，汇总结论、依据与元素数实时更新。",
        "- 每行右侧「元素 N ↗」→ 元素页，元素卡可逐个展开（bbox、抠图、来源、风险）。",
        "- 「去复核 →」进入人工复核；批次页可导出批量 CSV。",
        "",
        "## 4. 时间预期（本机实测，仅供参考）",
        "",
        "- 30 张、4 worker + 4 槽 OCR、缓存回放：整批约 90 秒；首条约 10–40 秒。",
        "- 机器较慢或并发降低时会到 2–4 分钟；录屏可以剪掉等待段，或在结果页补特写。",
        "- 处理时间是真实现算，不是固定节奏。",
        "",
        "## 5. 清单",
        "",
        "`_说明/清单.csv` 是同一批图在相同设置下的历史结果，用作对照；",
        "真实运行可能因缓存版本或并发略有差异，以页面结果为准。",
        "",
        "## 说明",
        "",
        "- 图片只在本机处理，不上传第三方；本 profile 不调用外部图搜 / LLM。",
        "- 来源页见 `清单.csv`；口径与 `sources.json` 一致（公开品牌官网素材）。",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    items = dataset["items"]
    if len(items) != 30:
        raise SystemExit(f"留出集应为 30 张，实际 {len(items)}")

    missing = [item["image"] for item in items if not (ROOT / item["image"]).is_file()]
    if missing:
        raise SystemExit("缺少图片：" + ", ".join(missing))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    guide = build_guide()
    GUIDE_PATH.write_text(guide, encoding="utf-8")

    checklist = [
        [
            str(index),
            item["filename"],
            item.get("brand") or "",
            item.get("title") or "",
            LEVEL_LABELS.get(item.get("level"), item.get("level") or ""),
            str(len(item.get("findings") or [])),
            str(item.get("element_total") or 0),
            item.get("source_page") or "",
        ]
        for index, item in enumerate(items, 1)
    ]
    checklist_bytes = csv_bytes(
        ["序号", "文件名", "品牌", "标题", "结论", "信号数", "元素数", "来源页"],
        checklist,
    )

    with zipfile.ZipFile(ZIP_PATH, "w") as archive:
        for item in items:
            source = ROOT / item["image"]
            archive.write(source, arcname=source.name, compress_type=zipfile.ZIP_STORED)
        archive.writestr("_说明/清单.csv", checklist_bytes, compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr(
            "_说明/录屏说明.md",
            guide.encode("utf-8"),
            compress_type=zipfile.ZIP_DEFLATED,
        )

    digest = hashlib.sha256(ZIP_PATH.read_bytes()).hexdigest()
    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"完成：{ZIP_PATH}")
    print(f"大小：{size_mb:.1f} MB · 30 张图 + 2 个说明文件")
    print(f"sha256：{digest}")
    print(f"说明副本：{GUIDE_PATH}")


if __name__ == "__main__":
    main()
