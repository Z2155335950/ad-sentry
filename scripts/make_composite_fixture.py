"""生成元素拆分演示图：本地图库海报 + 背景 + 水印文字。

用途：`make local-demo` / 元素拆分页面离线演示产品主体命中本地图库。
海报来自 `fixtures/library/images/lib_001.jpg`，本身就是本地图库条目，
因此产品主体裁剪后 pHash 距离为 0；背景和水印元素另行拆分，不命中来源。
"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
POSTER = ROOT / "fixtures" / "library" / "images" / "lib_001.jpg"
OUTPUT = ROOT / "fixtures" / "media" / "composite_ad.jpg"


def main() -> None:
    if not POSTER.exists():
        raise SystemExit(f"缺少本地图库海报：{POSTER}")
    library = Image.open(POSTER).convert("RGB")
    canvas = Image.new("RGB", (960, 640), (226, 234, 244))
    poster_height = 520
    poster_width = int(library.width * poster_height / library.height)
    poster = library.resize((poster_width, poster_height), Image.Resampling.LANCZOS)
    left = (canvas.width - poster_width) // 2
    top = 60
    canvas.paste(poster, (left, top))
    draw = ImageDraw.Draw(canvas)
    draw.text((24, 604), "DEMO STOCK WATERMARK", fill=(30, 30, 30))
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(OUTPUT, quality=92)
    print(f"written {OUTPUT.relative_to(ROOT)} ({canvas.width}x{canvas.height})")


if __name__ == "__main__":
    main()
