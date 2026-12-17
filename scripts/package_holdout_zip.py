"""打包演示素材：30 张留出集 + 3 张高风险示例，可直接拖进真实检测。

产物（都在 data/deliverables/，data/ 已被 gitignore）：
  adsentry_demo_33.zip   33 张图 + _说明/清单.csv + _说明/录屏说明.md
  demo33_guide.md        录屏说明的独立副本，解压前也能看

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
ZIP_PATH = OUT_DIR / "adsentry_demo_33.zip"
GUIDE_PATH = OUT_DIR / "demo33_guide.md"
STALE = [
    OUT_DIR / "adsentry_holdout_30.zip",
    OUT_DIR / "real30_guide.md",
]
LEVEL_LABELS = {
    "high": "高风险",
    "medium": "中风险",
    "review": "待确认",
    "low": "低风险",
    "unchecked": "未检查",
}

# 真实素材：Alamy 图库预览图 + 2 张 Pexels 实拍照片。
# 三张都已登记在 fixtures/library/index.json（真实来源页），上传后本地图库全图命中 → 高风险。
HIGH_RISK = [
    {
        "arcname": "demo_high_01_alamy_stock.jpg",
        "source": "fixtures/media/alamy_stock.jpg",
        "page": "https://www.alamy.com/stock-photo/racing-bicycle-woman.html?page=3",
        "title": "真实图库预览图（Alamy，骑车女性）",
        "signals": 3,
        "elements": 4,
    },
    {
        "arcname": "demo_high_02_pexels_portrait.jpg",
        "source": "fixtures/library/images/lib_002_pexels_3769021.jpg",
        "page": "https://www.pexels.com/photo/3769021/",
        "title": "真实摄影素材（Pexels 3769021，商务人像）",
        "signals": 2,
        "elements": 3,
    },
    {
        "arcname": "demo_high_03_pexels_workspace.jpg",
        "source": "fixtures/library/images/lib_003_pexels_590016.jpg",
        "page": "https://www.pexels.com/photo/590016/",
        "title": "真实摄影素材（Pexels 590016，数据桌面）",
        "signals": 2,
        "elements": 5,
    },
]


def csv_bytes(header: list[str], rows: list[list[str]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def build_guide() -> str:
    lines = [
        "# 33 张真实检测 · 30 留出集 + 3 张真实高风险素材",
        "",
        "## 0. 这版不是预录回放",
        "",
        "30 张公开品牌留出集 + 3 张真实高风险素材"
        "（1 张 Alamy 图库预览图 + 2 张 Pexels 实拍照片），",
        "会真实走完整链路：上传 → 抽取 → 五类信号 → 元素拆分 → 素材级结论。",
        "结果写入本地数据库；批次页每行的「元素 N ↗」可以打开元素卡（bbox、抠图、来源、风险）。",
        "",
        "3 张高风险素材已登记在本地演示图库（`fixtures/library/index.json`，来源页真实），",
        "上传时会全图命中本地图库 → 高风险；这是本地图库通道，不是全网比对。",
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
        "解压 `adsentry_demo_33.zip`，把根目录下的 **33 张图一次拖进检测区**"
        "（`_说明/` 目录不用拖），点「开始批量检测」。",
        "",
        "文件名以 `demo_high_` 开头的 3 张是真实高风险素材，预期批次里出现「高风险」。",
        "",
        "## 3. 看结果、点元素卡",
        "",
        "- 上传后进入批次页：完成一张出现一张，汇总结论、依据与元素数实时更新。",
        "- 每行右侧「元素 N ↗」→ 元素页，元素卡可逐个展开（bbox、抠图、来源、风险）。",
        "- 「去复核 →」进入人工复核；批次页可导出批量 CSV。",
        "",
        "## 4. 时间预期（本机实测，仅供参考）",
        "",
        "- 33 张、4 worker + 4 槽 OCR、缓存回放：整批约 100–120 秒；首条约 10–40 秒。",
        "- 机器较慢或并发降低时会到 2–4 分钟；录屏可以剪掉等待段，或在结果页补特写。",
        "- 处理时间是真实现算，不是固定节奏。",
        "",
        "## 5. 高风险素材与清单",
        "",
        "3 张 `demo_high_*` 是**真实素材**，不是合成图：",
        "Alamy 图库预览图（真实图库页）、Pexels 3769021（商务人像）、Pexels 590016（数据桌面）。",
        "它们已登记在本地演示图库 `fixtures/library/index.json`，来源页真实；",
        "上传时全图命中本地图库 → 高风险。注意这是**本地图库通道**，不是全网比对。",
        "",
        "`_说明/清单.csv` 是同一批图在相同设置下的历史结果，用作对照；",
        "真实运行可能因缓存版本或并发略有差异，以页面结果为准。",
        "",
        "## 说明",
        "",
        "- 图片只在本机处理，不上传第三方；本 profile 不调用外部图搜 / LLM。",
        "- 30 张留出集来源页见 `清单.csv`；口径与 `sources.json` 一致（公开品牌官网素材）。",
        "- 高风险素材为真实图库/摄影素材，仅用于本地演示；是否侵权仍需结合授权文件判断。",
        "",
    ]
    return "\n".join(lines)


def main() -> None:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    items = dataset["items"]
    if len(items) != 30:
        raise SystemExit(f"留出集应为 30 张，实际 {len(items)}")

    required = [item["image"] for item in items]
    required += [item["source"] for item in HIGH_RISK]
    missing = [path for path in required if not (ROOT / path).is_file()]
    if missing:
        raise SystemExit("缺少图片：" + ", ".join(missing))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    guide = build_guide()
    GUIDE_PATH.write_text(guide, encoding="utf-8")

    checklist = [
        [
            str(index),
            "留出集",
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
    for offset, extra in enumerate(HIGH_RISK, len(items) + 1):
        checklist.append(
            [
                str(offset),
                "真实高风险素材",
                extra["arcname"],
                "真实素材",
                extra["title"],
                "高风险",
                str(extra["signals"]),
                str(extra["elements"]),
                extra["page"],
            ]
        )
    checklist_bytes = csv_bytes(
        ["序号", "类型", "文件名", "品牌", "标题", "结论", "信号数", "元素数", "来源页"],
        checklist,
    )

    with zipfile.ZipFile(ZIP_PATH, "w") as archive:
        for item in items:
            source = ROOT / item["image"]
            archive.write(source, arcname=source.name, compress_type=zipfile.ZIP_STORED)
        for extra in HIGH_RISK:
            source = ROOT / extra["source"]
            archive.write(
                source, arcname=extra["arcname"], compress_type=zipfile.ZIP_STORED
            )
        archive.writestr("_说明/清单.csv", checklist_bytes, compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr(
            "_说明/录屏说明.md",
            guide.encode("utf-8"),
            compress_type=zipfile.ZIP_DEFLATED,
        )

    for stale in STALE:
        stale.unlink(missing_ok=True)

    digest = hashlib.sha256(ZIP_PATH.read_bytes()).hexdigest()
    size_mb = ZIP_PATH.stat().st_size / 1024 / 1024
    print(f"完成：{ZIP_PATH}")
    print(f"大小：{size_mb:.1f} MB · 33 张图（30 留出集 + 3 高风险）+ 2 个说明文件")
    print(f"sha256：{digest}")
    print(f"说明副本：{GUIDE_PATH}")


if __name__ == "__main__":
    main()
