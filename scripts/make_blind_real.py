"""生成 real-photo 盲测集：真实照片素材合成的广告布局 + 真值 manifest。

素材全部来自仓库内已有图片，不联网、不下载：
- `fixtures/library/images/干扰1.png`：运动鞋产品照（豆包 AI 生成，用户提供）
- `fixtures/media/v1.jpg` / `v2.jpg` / `v3.jpg`：精华产品海报
- `fixtures/media/clean_ai.png`：AI 生成人像（用户提供）
- `fixtures/library/images/lib_001.jpg`：演示图库产品海报

这些是「真实照片内容 + 合成广告布局」，比纯色图形更接近真实素材，但仍不是客户广告。
真实客户广告请放进 `fixtures/eval_blind/real/images/`，按 README 追加 manifest。
"""

from __future__ import annotations

import json
import shutil
import sys

from make_blind_eval import (  # 同目录脚本复用绘图工具
    HEIGHT,
    ROOT,
    WIDTH,
    _gradient,
    _inner,
    _logo,
    _paste,
    _text,
)

OUT_DIR = ROOT / "fixtures" / "eval_blind" / "real"
IMAGE_DIR = OUT_DIR / "images"
MANIFEST = ROOT / "fixtures" / "eval_blind" / "real_manifest.jsonl"
SHOES = ROOT / "fixtures" / "library" / "images" / "干扰1.png"
SERUM = ROOT / "fixtures" / "media" / "v1.jpg"
SERUM_ALT = ROOT / "fixtures" / "media" / "v2.jpg"
PERSON = ROOT / "fixtures" / "media" / "clean_ai.png"
POSTER = ROOT / "fixtures" / "library" / "images" / "lib_001.jpg"


def _save(canvas, name: str) -> str:
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = IMAGE_DIR / name
    canvas.save(path, quality=92)
    return path.relative_to(ROOT).as_posix()


def _entry(case_id: str, path: str, elements: list[dict], *, clean: bool = False) -> dict:
    return {
        "id": case_id,
        "path": path,
        "source": "real-photo:shoes/serum/person/poster",
        "license": "internal-demo",
        "truth_source": "generated",
        "clean": clean,
        "elements": elements,
    }


def _base(top=(232, 236, 242), bottom=(204, 212, 224)):
    return _gradient(top, bottom)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if MANIFEST.exists():
        shutil.copy2(MANIFEST, MANIFEST.with_suffix(".jsonl.bak"))

    background = {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0], "label": "背景"}
    entries: list[dict] = []

    # 1. 运动鞋产品 + 文案 + 水印
    canvas = _base((236, 238, 242), (206, 210, 218))
    shoes = _paste(SHOES, canvas, (90, 90, 610, 610), (0.0, 0.0, 0.9, 0.92))
    text = _text(canvas, "AIR MOTION", (640, 170), 62, (24, 28, 36))
    watermark = _text(canvas, "© DEMO STOCK", (40, 590), 30, (70, 70, 70))
    entries.append(
        _entry(
            "real_01_shoes",
            _save(canvas, "real_01_shoes.jpg"),
            [
                {"kind": "product", "bbox": shoes, "label": "运动鞋"},
                {"kind": "text", "bbox": text, "label": "AIR MOTION"},
                {"kind": "watermark", "bbox": watermark, "label": "© DEMO STOCK"},
                background,
            ],
        )
    )

    # 2. 精华产品 + 人像
    canvas = _base((234, 238, 246), (208, 216, 228))
    serum = _paste(SERUM, canvas, (80, 100, 430, 620), (0.0, 0.0, 1.0, 0.95))
    person = _paste(PERSON, canvas, (540, 60, 920, 620), (0.05, 0.0, 0.95, 0.86))
    text = _text(canvas, "AURA X MODEL", (420, 30), 40, (28, 32, 40))
    entries.append(
        _entry(
            "real_02_serum_person",
            _save(canvas, "real_02_serum_person.jpg"),
            [
                {"kind": "product", "bbox": serum, "label": "精华"},
                {"kind": "person", "bbox": _inner(person), "label": "人物"},
                {"kind": "text", "bbox": text, "label": "AURA X MODEL"},
                background,
            ],
        )
    )

    # 3. 双产品：运动鞋 + 精华
    canvas = _base((240, 238, 232), (212, 208, 200))
    first = _paste(SHOES, canvas, (40, 140, 440, 600), (0.0, 0.0, 0.9, 0.92))
    second = _paste(SERUM_ALT, canvas, (600, 100, 930, 620), (0.0, 0.0, 1.0, 0.95))
    text = _text(canvas, "TWO STYLES", (330, 40), 44, (30, 30, 30))
    entries.append(
        _entry(
            "real_03_two_products",
            _save(canvas, "real_03_two_products.jpg"),
            [
                {"kind": "product", "bbox": first, "label": "运动鞋"},
                {"kind": "product", "bbox": second, "label": "精华"},
                {"kind": "text", "bbox": text, "label": "TWO STYLES"},
                background,
            ],
        )
    )

    # 4. 满版运动鞋（真实照片铺满）
    canvas = _base((236, 238, 242), (216, 218, 224))
    shoes = _paste(
        SHOES,
        canvas,
        (0, 0, WIDTH, HEIGHT),
        (0.0, 0.0, 0.9, 0.92),
        cover=True,
    )
    text = _text(canvas, "FULL PHOTO", (300, 40), 48, (24, 28, 36))
    entries.append(
        _entry(
            "real_04_full_bleed_shoes",
            _save(canvas, "real_04_full_bleed_shoes.jpg"),
            [
                {"kind": "product", "bbox": shoes, "label": "满版运动鞋"},
                {"kind": "text", "bbox": text, "label": "FULL PHOTO"},
                background,
            ],
        )
    )

    # 5. 角落运动鞋 + 大字
    canvas = _base((240, 240, 236), (214, 214, 208))
    shoes = _paste(SHOES, canvas, (690, 320, 940, 620), (0.0, 0.0, 0.9, 0.92))
    text = _text(canvas, "RUN", (60, 100), 110, (26, 32, 42))
    entries.append(
        _entry(
            "real_05_corner_shoes",
            _save(canvas, "real_05_corner_shoes.jpg"),
            [
                {"kind": "product", "bbox": shoes, "label": "角落运动鞋"},
                {"kind": "text", "bbox": text, "label": "RUN"},
                background,
            ],
        )
    )

    # 6. 人物 + 精华 + 品牌 logo
    canvas = _base((236, 240, 246), (210, 218, 228))
    person = _paste(PERSON, canvas, (50, 60, 430, 620), (0.05, 0.0, 0.95, 0.86))
    serum = _paste(SERUM, canvas, (620, 180, 930, 620), (0.0, 0.0, 1.0, 0.95))
    logo = _logo(canvas, "NIKE", (60, 40), 54)
    entries.append(
        _entry(
            "real_06_person_serum_logo",
            _save(canvas, "real_06_person_serum_logo.jpg"),
            [
                {"kind": "person", "bbox": _inner(person), "label": "人物"},
                {"kind": "product", "bbox": serum, "label": "精华"},
                {"kind": "logo", "bbox": logo, "label": "NIKE"},
                background,
            ],
        )
    )

    # 7. 人像主体 + 文案（真实人像）
    canvas = _base((238, 240, 244), (212, 216, 224))
    person = _paste(PERSON, canvas, (280, 40, 680, 620), (0.05, 0.0, 0.95, 0.86))
    text = _text(canvas, "TEAM AURA", (40, 500), 46, (26, 32, 42))
    entries.append(
        _entry(
            "real_07_portrait",
            _save(canvas, "real_07_portrait.jpg"),
            [
                {"kind": "person", "bbox": _inner(person), "label": "人像"},
                {"kind": "text", "bbox": text, "label": "TEAM AURA"},
                background,
            ],
        )
    )

    # 8. 产品海报特写（真实海报）
    canvas = _base((244, 242, 236), (220, 216, 208))
    poster = _paste(POSTER, canvas, (250, 20, 710, 630), (0.0, 0.0, 1.0, 1.0))
    text = _text(canvas, "NEW SERUM", (40, 40), 38, (30, 30, 30))
    entries.append(
        _entry(
            "real_08_poster",
            _save(canvas, "real_08_poster.jpg"),
            [
                {"kind": "product", "bbox": poster, "label": "产品海报"},
                {"kind": "text", "bbox": text, "label": "NEW SERUM"},
                background,
            ],
        )
    )

    with MANIFEST.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"written {len(entries)} real-photo cases -> {MANIFEST.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
