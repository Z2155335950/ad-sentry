"""生成 live 评测集的合成素材与 manifest。

这些素材不参与任何 mock 缓存生成：它们只用于 `make eval-live`，让真实 OCR / 商标 /
政策 / 本地图库 / 本地人脸在「没被 mock 喂过」的素材上跑一遍。

真实图库图、公众人物照和 BGM 片段涉及版权，脚本不生成也不下载；需要时按
`fixtures/eval/live_manifest.jsonl` 的字段手动追加，并写明 source / license。
本地图库的缩放副本由已登记的 `lib_001.jpg` 派生，只用于验证 pHash 近邻匹配。
注意：重新运行本脚本会覆盖 manifest，手动追加的用例请先备份。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "fixtures" / "eval" / "live"
MANIFEST = ROOT / "fixtures" / "eval" / "live_manifest.jsonl"

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)


def _font(size: int):
    from PIL import ImageFont

    for candidate in FONT_CANDIDATES:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _text_card(path: Path, lines: list[tuple[str, int]]) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (16, 20, 26))
    draw = ImageDraw.Draw(image)
    total = sum(size + 28 for _text, size in lines)
    y = (360 - total) // 2
    for text, size in lines:
        font = _font(size)
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(((640 - (box[2] - box[0])) // 2, y), text, font=font, fill=(244, 246, 250))
        y += size + 28
    image.save(path)


def _resized_copy(source: Path, target: Path, *, scale: float = 0.5, quality: int = 75) -> None:
    from PIL import Image

    with Image.open(source) as image:
        width = max(1, int(image.width * scale))
        height = max(1, int(image.height * scale))
        image.convert("RGB").resize((width, height)).save(target, quality=quality)


def _entry(**kwargs) -> dict:
    return kwargs


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    nike = OUT_DIR / "live_nike_text.png"
    _text_card(nike, [("NIKE", 132), ("JUST DO IT", 38)])

    ai_label = OUT_DIR / "live_ai_label.png"
    _text_card(ai_label, [("AI GENERATED", 72), ("SYNTHETIC CONTENT", 34)])

    library_source = ROOT / "fixtures" / "library" / "images" / "lib_001.jpg"
    if not library_source.exists():
        raise SystemExit(f"缺少本地图库源图: {library_source}")
    resized = OUT_DIR / "live_lib_resized.jpg"
    _resized_copy(library_source, resized)

    cases = [
        _entry(
            id="live_clean_ai",
            path="fixtures/media/clean_ai.png",
            split="dev",
            clean=True,
            truth=[],
            required_tools=["image_search", "celebrity", "policy"],
            source="用户提供 AI 生成人像（豆包），仅本地负例",
            license="internal-demo",
            truth_source="human",
            note="AI 生成人像，不应出现 P0/P1",
        ),
        _entry(
            id="live_clean_bike",
            path="fixtures/eval/clean_bike.png",
            split="dev",
            clean=True,
            truth=[],
            required_tools=["image_search", "trademark_text", "policy"],
            source="合成文字图（BIKE CITY TOUR），对抗 bike/Nike 误报",
            license="internal-demo",
            truth_source="human",
            note="短词精确匹配负例",
        ),
        _entry(
            id="live_blank",
            path="fixtures/eval/clean_blank.png",
            split="dev",
            clean=True,
            truth=[],
            required_tools=["image_search"],
            source="合成空白图",
            license="internal-demo",
            truth_source="human",
            note="空画面负例",
        ),
        _entry(
            id="live_sample_image",
            path="fixtures/media/sample_image.png",
            split="dev",
            clean=True,
            truth=[],
            required_tools=["image_search", "celebrity"],
            source="合成样例图",
            license="internal-demo",
            truth_source="human",
            note="通用文案负例",
        ),
        _entry(
            id="live_local_library_exact",
            path="fixtures/library/images/lib_001.jpg",
            split="test",
            clean=False,
            truth=[{"category": "copyright_image", "level": "P0", "ref": "library:lib_001"}],
            required_tools=["image_search"],
            source="本地演示图库 lib_001（自建 pHash 索引）",
            license="demo",
            truth_source="human",
            note="精确命中本地图库；不联网、无外部凭证",
        ),
        _entry(
            id="live_local_library_resized",
            path="fixtures/eval/live/live_lib_resized.jpg",
            split="test",
            clean=False,
            truth=[{"category": "copyright_image", "level": "P0", "ref": "library:lib_001"}],
            required_tools=["image_search"],
            source="lib_001 的 1/2 缩放 JPEG（quality=75）",
            license="demo",
            truth_source="human",
            note="缩放 + 压缩副本，验证 pHash 近邻匹配",
        ),
        _entry(
            id="live_local_library_negative",
            path="fixtures/media/clean_ai.png",
            split="test",
            clean=True,
            truth=[],
            required_tools=["image_search"],
            source="用户提供 AI 生成人像（豆包），不在本地图库",
            license="internal-demo",
            truth_source="human",
            note="真实人像不在图库，不应产生 P0/P1",
        ),
        _entry(
            id="live_local_face_present",
            path="fixtures/media/clean_ai.png",
            split="test",
            clean=True,
            truth=[{"category": "celebrity", "level": "P2"}],
            required_tools=["celebrity"],
            source="用户提供 AI 生成人像（豆包）",
            license="internal-demo",
            truth_source="human",
            note="本地人脸应产出 P2 肖像提示，不识别身份",
        ),
        _entry(
            id="live_local_face_negative",
            path="fixtures/media/v1.jpg",
            split="test",
            clean=True,
            truth=[],
            required_tools=["celebrity"],
            source="用户提供干净占位海报（AURA）",
            license="internal-demo",
            truth_source="human",
            note="真实海报无脸，本地人脸不应产出信号",
        ),
        _entry(
            id="live_nike_text",
            path="fixtures/eval/live/live_nike_text.png",
            split="test",
            clean=False,
            truth=[{"category": "trademark_text", "level": "P1", "ref": "6124779"}],
            required_tools=["trademark_text", "policy"],
            source="合成文字卡（NIKE / JUST DO IT）",
            license="internal-demo",
            truth_source="human",
            note="验证商标词路径；不依赖 mock",
        ),
        _entry(
            id="live_ai_label",
            path="fixtures/eval/live/live_ai_label.png",
            split="test",
            clean=False,
            truth=[{"category": "policy", "level": "P3", "ref": "ai-disclosure"}],
            required_tools=["policy"],
            source="合成 AI 标注卡（AI GENERATED / SYNTHETIC CONTENT）",
            license="internal-demo",
            truth_source="human",
            note="验证政策 RAG；P3 不计入 P0/P1 指标",
        ),
        _entry(
            id="live_sample_15s",
            path="fixtures/media/sample_15s.mp4",
            split="test",
            clean=False,
            truth=[{"category": "trademark_text", "level": "P1", "ref": "6124779"}],
            required_tools=["trademark_text", "policy"],
            source="合成 15s 视频（含 NIKE 文字）",
            license="internal-demo",
            truth_source="fixture",
            note="live 下 logo 依赖 Vision，合成 swoosh 可能不命中，故只标商标词真值",
        ),
        _entry(
            id="live_risk_ad",
            path="fixtures/media/risk_ad_10s.mp4",
            split="test",
            clean=False,
            truth=[
                {"category": "copyright_image", "level": "P0", "ref": "web:"},
                {"category": "celebrity", "level": "P2"},
                {"category": "bgm", "level": "P2", "ref": "acrcloud"},
            ],
            required_tools=["image_search", "celebrity", "music"],
            source="合成 10s 视频（图库图 / 合成人像 / 合成旋律）",
            license="internal-demo",
            truth_source="fixture",
            note="真值来自 mock 场景；本地人脸只出 P2，不再点名",
        ),
        _entry(
            id="live_bgm_unknown",
            path="fixtures/media/risk_ad_10s.mp4",
            split="test",
            clean=False,
            truth=[{"category": "bgm", "level": "P2"}],
            required_tools=["music"],
            source="合成 10s 视频（合成旋律）",
            license="internal-demo",
            truth_source="human",
            note="验证 ACRCloud live 路径；合成旋律预期 no_match，仍应产出 P2 未知音乐提示",
        ),
    ]

    MANIFEST.write_text(
        "\n".join(json.dumps(case, ensure_ascii=False) for case in cases) + "\n",
        encoding="utf-8",
    )
    print(f"live 评测素材: {OUT_DIR.relative_to(ROOT)}")
    print(f"live manifest: {MANIFEST.relative_to(ROOT)}（{len(cases)} 条）")


if __name__ == "__main__":
    main()
