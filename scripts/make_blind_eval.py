"""生成元素拆分盲测集：合成广告图 + 真值 manifest。

这些图只用于 `make eval-blind`，不参与任何 mock 缓存。素材来自仓库内已有的
`fixtures/library/images/lib_001.jpg`（演示图库海报）和 `fixtures/media/clean_ai.png`
（用户提供的 AI 生成人像），全部标记为 internal-demo。

生成集是「可复现的合成种子集」，不是真实客户广告；它的作用是先把指标、真值格式和
流水线跑通。拿到 10–20 张真实合成广告后，按 `fixtures/eval_blind/README.md` 的格式
追加 manifest 即可，脚本不会覆盖手动追加的条目（会先备份）。
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "fixtures" / "eval_blind"
IMAGE_DIR = OUT_DIR / "images"
MANIFEST = OUT_DIR / "manifest.jsonl"
PRODUCT_SOURCE = ROOT / "fixtures" / "library" / "images" / "lib_001.jpg"
PERSON_SOURCE = ROOT / "fixtures" / "media" / "clean_ai.png"

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)
WIDTH, HEIGHT = 960, 640


def _font(size: int):
    from PIL import ImageFont

    for candidate in FONT_CANDIDATES:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _gradient(top: tuple[int, int, int], bottom: tuple[int, int, int]):
    from PIL import Image

    image = Image.new("RGB", (WIDTH, HEIGHT), top)
    draw_image = image.load()
    for y in range(HEIGHT):
        ratio = y / max(1, HEIGHT - 1)
        color = tuple(
            int(top[index] * (1 - ratio) + bottom[index] * ratio) for index in range(3)
        )
        for x in range(WIDTH):
            draw_image[x, y] = color
    return image


def _paste(
    source: Path,
    canvas,
    box: tuple[int, int, int, int],
    crop=None,
    *,
    cover: bool = False,
):
    from PIL import Image

    image = Image.open(source).convert("RGB")
    if crop is not None:
        left, top, right, bottom = crop
        image = image.crop(
            (
                int(image.width * left),
                int(image.height * top),
                int(image.width * right),
                int(image.height * bottom),
            )
        )
    left, top, right, bottom = box
    width, height = max(1, right - left), max(1, bottom - top)
    if cover:
        scale = max(width / image.width, height / image.height)
        resized = image.resize(
            (max(width, int(image.width * scale)), max(height, int(image.height * scale))),
            Image.Resampling.LANCZOS,
        )
        offset_x = max(0, (resized.width - width) // 2)
        offset_y = max(0, (resized.height - height) // 2)
        resized = resized.crop(
            (offset_x, offset_y, offset_x + width, offset_y + height)
        )
        canvas.paste(resized, (left, top))
        return _norm(box)
    scale = min(width / image.width, height / image.height)
    resized = image.resize(
        (max(1, int(image.width * scale)), max(1, int(image.height * scale))),
        Image.Resampling.LANCZOS,
    )
    x = left + (width - resized.width) // 2
    y = top + (height - resized.height) // 2
    canvas.paste(resized, (x, y))
    return _norm((x, y, x + resized.width, y + resized.height))


def _norm(box: tuple[int, int, int, int]) -> list[float]:
    left, top, right, bottom = box
    return [
        round(max(0.0, left / WIDTH), 4),
        round(max(0.0, top / HEIGHT), 4),
        round(min(1.0, right / WIDTH), 4),
        round(min(1.0, bottom / HEIGHT), 4),
    ]


def _inner(box: list[float], x_pad: float = 0.18, y_pad: float = 0.05) -> list[float]:
    """把人物框收紧到人物主体，而不是整块粘贴图（含办公室背景）。"""
    left, top, right, bottom = box
    width, height = right - left, bottom - top
    return [
        round(left + width * x_pad, 4),
        round(top + height * y_pad, 4),
        round(right - width * x_pad, 4),
        round(bottom - height * y_pad, 4),
    ]


def _text(canvas, text: str, xy: tuple[int, int], size: int, fill):
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    font = _font(size)
    draw.text(xy, text, font=font, fill=fill)
    left, top, right, bottom = draw.textbbox(xy, text, font=font)
    return _norm((left - 4, top - 4, right + 4, bottom + 4))


def _logo(canvas, text: str, xy: tuple[int, int], size: int = 54):
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    font = _font(size)
    left, top, right, bottom = draw.textbbox(xy, text, font=font)
    pad = 14
    draw.rounded_rectangle(
        (left - pad, top - pad, right + pad, bottom + pad),
        radius=6,
        outline=(22, 28, 36),
        width=3,
    )
    draw.text(xy, text, font=font, fill=(22, 28, 36))
    return _norm((left - pad, top - pad, right + pad, bottom + pad))


def _shape(canvas, box: tuple[int, int, int, int], fill, ellipse: bool = False):
    from PIL import ImageDraw

    draw = ImageDraw.Draw(canvas)
    if ellipse:
        draw.ellipse(box, fill=fill)
    else:
        draw.rectangle(box, fill=fill)
    return _norm(box)


def _save(canvas, name: str) -> str:
    IMAGE_DIR.mkdir(parents=True, exist_ok=True)
    path = IMAGE_DIR / name
    canvas.save(path, quality=92)
    return path.relative_to(ROOT).as_posix()


def _entry(case_id: str, path: str, elements: list[dict], *, clean: bool = False) -> dict:
    return {
        "id": case_id,
        "path": path,
        "source": "synthetic:lib_001+clean_ai",
        "license": "internal-demo",
        "truth_source": "generated",
        "clean": clean,
        "elements": elements,
    }


def _base(bg=((226, 234, 244), (196, 210, 226))):
    return _gradient(*bg)


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    if MANIFEST.exists():
        backup = MANIFEST.with_suffix(".jsonl.bak")
        shutil.copy2(MANIFEST, backup)

    entries: list[dict] = []
    background = {"kind": "background", "bbox": [0.0, 0.0, 1.0, 1.0], "label": "背景"}

    # 1. 单产品 + 文案 + 水印
    canvas = _base()
    product = _paste(PRODUCT_SOURCE, canvas, (120, 110, 520, 590), (0.18, 0.32, 0.82, 0.95))
    text = _text(canvas, "NEW SERUM", (600, 180), 58, (24, 30, 40))
    watermark = _text(canvas, "© DEMO STOCK", (40, 590), 30, (70, 70, 70))
    entries.append(
        _entry(
            "blind_01_single_product",
            _save(canvas, "blind_01_single_product.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "产品"},
                {"kind": "text", "bbox": text, "label": "NEW SERUM"},
                {"kind": "watermark", "bbox": watermark, "label": "© DEMO STOCK"},
                background,
            ],
        )
    )

    # 2. 双产品（测试产品上限）
    canvas = _base(((240, 238, 230), (210, 205, 195)))
    first = _paste(PRODUCT_SOURCE, canvas, (60, 160, 360, 600), (0.18, 0.32, 0.82, 0.95))
    second = _paste(PRODUCT_SOURCE, canvas, (600, 120, 900, 560), (0.18, 0.32, 0.82, 0.95))
    text = _text(canvas, "TWO PRODUCTS", (330, 40), 46, (30, 30, 30))
    entries.append(
        _entry(
            "blind_02_two_products",
            _save(canvas, "blind_02_two_products.jpg"),
            [
                {"kind": "product", "bbox": first, "label": "产品 A"},
                {"kind": "product", "bbox": second, "label": "产品 B"},
                {"kind": "text", "bbox": text, "label": "TWO PRODUCTS"},
                background,
            ],
        )
    )

    # 3. 产品 + 人物
    canvas = _base(((232, 238, 246), (206, 216, 230)))
    product = _paste(PRODUCT_SOURCE, canvas, (80, 180, 400, 620), (0.18, 0.32, 0.82, 0.95))
    person = _paste(PERSON_SOURCE, canvas, (540, 60, 900, 620), (0.05, 0.0, 0.95, 0.86))
    person_truth = _inner(person)
    text = _text(canvas, "AURA MODEL", (420, 40), 40, (30, 30, 30))
    entries.append(
        _entry(
            "blind_03_product_person",
            _save(canvas, "blind_03_product_person.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "产品"},
                {"kind": "person", "bbox": person_truth, "label": "人物"},
                {"kind": "text", "bbox": text, "label": "AURA MODEL"},
                background,
            ],
        )
    )

    # 4. 品牌 logo（Nike，触发商标词表）
    canvas = _base(((246, 244, 238), (222, 218, 210)))
    product = _paste(PRODUCT_SOURCE, canvas, (300, 180, 700, 620), (0.18, 0.32, 0.82, 0.95))
    logo = _logo(canvas, "NIKE", (60, 50), 64)
    text = _text(canvas, "JUST DO IT", (420, 80), 44, (30, 30, 30))
    entries.append(
        _entry(
            "blind_04_logo_poster",
            _save(canvas, "blind_04_logo_poster.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "产品"},
                {"kind": "logo", "bbox": logo, "label": "NIKE"},
                {"kind": "text", "bbox": text, "label": "JUST DO IT"},
                background,
            ],
        )
    )

    # 5. 满版产品（测试居中假设/满版构图）
    canvas = _base(((250, 250, 248), (225, 224, 220)))
    product = _paste(
        PRODUCT_SOURCE,
        canvas,
        (0, 0, WIDTH, HEIGHT),
        (0.18, 0.32, 0.82, 0.95),
        cover=True,
    )
    text = _text(canvas, "FULL BLEED", (300, 40), 44, (30, 30, 30))
    entries.append(
        _entry(
            "blind_05_full_bleed",
            _save(canvas, "blind_05_full_bleed.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "满版产品"},
                {"kind": "text", "bbox": text, "label": "FULL BLEED"},
                background,
            ],
        )
    )

    # 6. 角落产品 + 大字
    canvas = _base(((238, 236, 230), (214, 210, 202)))
    product = _paste(PRODUCT_SOURCE, canvas, (690, 330, 930, 620), (0.18, 0.32, 0.82, 0.95))
    text = _text(canvas, "LIMITED", (40, 90), 92, (26, 32, 42))
    entries.append(
        _entry(
            "blind_06_corner_product",
            _save(canvas, "blind_06_corner_product.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "角落产品"},
                {"kind": "text", "bbox": text, "label": "LIMITED"},
                background,
            ],
        )
    )

    # 7. 纯图形（无产品，测试误报）
    canvas = _base(((248, 246, 242), (224, 222, 216)))
    shape_a = _shape(canvas, (90, 120, 340, 420), (200, 40, 40))
    shape_b = _shape(canvas, (560, 260, 860, 560), (30, 80, 200), ellipse=True)
    text = _text(canvas, "GRAPHIC SALE", (300, 520), 44, (30, 30, 30))
    entries.append(
        _entry(
            "blind_07_flat_shapes",
            _save(canvas, "blind_07_flat_shapes.jpg"),
            [
                {"kind": "decoration", "bbox": shape_a, "label": "红色矩形"},
                {"kind": "decoration", "bbox": shape_b, "label": "蓝色椭圆"},
                {"kind": "text", "bbox": text, "label": "GRAPHIC SALE"},
                background,
            ],
        )
    )

    # 8. 产品 + 中央水印
    canvas = _base(((240, 240, 236), (214, 214, 208)))
    product = _paste(PRODUCT_SOURCE, canvas, (120, 100, 520, 620), (0.18, 0.32, 0.82, 0.95))
    watermark = _text(canvas, "DEMO STOCK WATERMARK", (500, 300), 36, (80, 80, 80))
    text = _text(canvas, "NEW ARRIVAL", (540, 80), 46, (30, 30, 30))
    entries.append(
        _entry(
            "blind_08_watermark_overlay",
            _save(canvas, "blind_08_watermark_overlay.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "产品"},
                {"kind": "watermark", "bbox": watermark, "label": "DEMO STOCK WATERMARK"},
                {"kind": "text", "bbox": text, "label": "NEW ARRIVAL"},
                background,
            ],
        )
    )

    # 9. 多装饰元素（测试装饰上限）
    canvas = _base(((244, 242, 236), (218, 216, 210)))
    product = _paste(PRODUCT_SOURCE, canvas, (360, 160, 660, 620), (0.18, 0.32, 0.82, 0.95))
    shapes = [
        _shape(canvas, (60, 80, 160, 180), (200, 100, 40)),
        _shape(canvas, (780, 100, 900, 220), (40, 140, 120), ellipse=True),
        _shape(canvas, (80, 460, 200, 580), (120, 60, 180), ellipse=True),
    ]
    entries.append(
        _entry(
            "blind_09_multi_decoration",
            _save(canvas, "blind_09_multi_decoration.jpg"),
            [
                {"kind": "product", "bbox": product, "label": "产品"},
                *[
                    {"kind": "decoration", "bbox": shape, "label": f"装饰 {index}"}
                    for index, shape in enumerate(shapes, start=1)
                ],
                background,
            ],
        )
    )

    # 10. 人物 + 产品 + 水印
    canvas = _base(((236, 240, 246), (210, 218, 228)))
    person = _paste(PERSON_SOURCE, canvas, (60, 60, 420, 620), (0.05, 0.0, 0.95, 0.86))
    person_truth = _inner(person)
    product = _paste(PRODUCT_SOURCE, canvas, (600, 200, 920, 620), (0.18, 0.32, 0.82, 0.95))
    watermark = _text(canvas, "© DEMO", (60, 590), 30, (70, 70, 70))
    entries.append(
        _entry(
            "blind_10_person_product",
            _save(canvas, "blind_10_person_product.jpg"),
            [
                {"kind": "person", "bbox": person_truth, "label": "人物"},
                {"kind": "product", "bbox": product, "label": "产品"},
                {"kind": "watermark", "bbox": watermark, "label": "© DEMO"},
                background,
            ],
        )
    )

    # 11. 干净文字卡（不应出现产品）
    canvas = _base(((20, 24, 30), (36, 42, 52)))
    text = _text(canvas, "SALE 50%", (240, 220), 96, (244, 246, 250))
    entries.append(
        _entry(
            "blind_11_clean_text",
            _save(canvas, "blind_11_clean_text.jpg"),
            [{"kind": "text", "bbox": text, "label": "SALE 50%"}, background],
            clean=True,
        )
    )

    # 12. 干净图形（只有装饰，不应出现产品）
    canvas = _base(((246, 244, 238), (222, 220, 214)))
    shape = _shape(canvas, (380, 220, 580, 420), (60, 140, 120), ellipse=True)
    entries.append(
        _entry(
            "blind_12_clean_shape",
            _save(canvas, "blind_12_clean_shape.jpg"),
            [{"kind": "decoration", "bbox": shape, "label": "装饰"}, background],
            clean=True,
        )
    )

    with MANIFEST.open("w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(f"written {len(entries)} cases -> {MANIFEST.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
