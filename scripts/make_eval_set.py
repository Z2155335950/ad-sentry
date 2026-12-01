"""生成 Phase 6 评测集：fixtures/eval.jsonl + 评测图片 + mock + VLM 基线缓存。

评测集覆盖 PROMPT 的 P0 下限并扩到 50 条（21 条植入 + 29 条干净）；P2-3
新增 15 条干净与 15 条植入（图库/logo/人物/商标词，模拟侵权，不是客户图）。
干净图片只含通用文案，用于检查误报；其中 `clean_bike.png` 专门对抗「bike 命中 Nike」。
植入图片分别覆盖商标词、版权图像、logo 与公众人物；工具结果由 mock 或真实 OCR 产生，
与 live 评测（`fixtures/eval/live_manifest.jsonl`）相互独立。
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "fixtures" / "eval"
EVAL_PATH = ROOT / "fixtures" / "eval.jsonl"
VLM_CACHE = ROOT / "fixtures" / "cache" / "vlm_baseline.json"

FONT_CANDIDATES = (
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
)

IMAGES = {
    "clean_sale.png": ["BIG SALE", "50% OFF TODAY"],
    "clean_bike.png": ["BIKE CITY TOUR", "GUIDED RIDES"],
    "clean_new.png": ["NEW ARRIVAL", "SHOP THE LOOK"],
    "clean_promo.png": ["LIMITED OFFER", "ORDER NOW"],
    "clean_plain.png": ["ENJOY THE SUMMER", "FIND YOUR STYLE"],
    "clean_blank.png": [],
    "clean_font.png": ["SERIF SAMPLE", "TYPE SPECIMEN"],
    "clean_product.png": ["NEW SNEAKER", "DROP ALERT"],
    "clean_nature.png": ["SUMMER ESCAPE", "EXPLORE MORE"],
    "clean_fashion.png": ["STREET STYLE", "LOOKBOOK 2026"],
    "clean_tech.png": ["SMARTPHONE REVIEW", "TECH DAILY"],
    # P2-3：风险盲测扩到 50 条，补 15 条干净负例（通用文案，无品牌/版权信号）
    "clean_extra_01.png": ["SPRING SALE", "FREE SHIPPING"],
    "clean_extra_02.png": ["NEW SEASON", "SHOP NOW"],
    "clean_extra_03.png": ["DAILY DEAL", "SAVE MORE"],
    "clean_extra_04.png": ["GIFT GUIDE", "TOP PICKS"],
    "clean_extra_05.png": ["TRAVEL LIGHT", "PACK SMART"],
    "clean_extra_06.png": ["HOME COMFORT", "LIVE BETTER"],
    "clean_extra_07.png": ["BEAUTY ROUTINE", "GLOW DAILY"],
    "clean_extra_08.png": ["FITNESS PLAN", "START TODAY"],
    "clean_extra_09.png": ["MUSIC NIGHT", "LIVE SHOW"],
    "clean_extra_10.png": ["COFFEE BREAK", "TAKE FIVE"],
    "clean_extra_11.png": ["WEEKEND MARKET", "LOCAL FINDS"],
    "clean_extra_12.png": ["SMART LIVING", "EASY SETUP"],
    "clean_extra_13.png": ["OUTDOOR READY", "GEAR UP"],
    "clean_extra_14.png": ["STYLE NOTES", "EDITOR'S PICK"],
    "clean_extra_15.png": ["SEASONAL EDIT", "VIEW MORE"],
    # 低置信候选：mock 只返回 visually_similar，用来触发 Verifier 二次检索
    "verify_prompt.png": ["VINTAGE POSTER", "RETRO STYLE"],
}


def _font(size: int):
    from PIL import ImageFont

    for candidate in FONT_CANDIDATES:
        if Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


def _make_image(path: Path, lines: list[str]) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (28, 32, 44))
    draw = ImageDraw.Draw(image)
    font = _font(54)
    total = len(lines) * 70
    y = (360 - total) // 2
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font)
        width = box[2] - box[0]
        draw.text(((640 - width) // 2, y), line, font=font, fill=(240, 242, 248))
        y += 70
    image.save(path)


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_poster(
    path: Path,
    lines: list[str],
    *,
    font_size: int = 96,
    bg: tuple[int, int, int] = (20, 24, 34),
    fg: tuple[int, int, int] = (255, 255, 255),
) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), bg)
    draw = ImageDraw.Draw(image)
    font = _font(font_size)
    line_height = int(font_size * 1.3)
    y = (360 - len(lines) * line_height) // 2
    for line in lines:
        box = draw.textbbox((0, 0), line, font=font)
        draw.text(
            ((640 - (box[2] - box[0])) // 2 - box[0], y),
            line,
            font=font,
            fill=fg,
        )
        y += line_height
    image.save(path)


def _make_art(path: Path, kind: str, variant: int = 0) -> None:
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 360), (18 + (variant % 5) * 6, 22, 30))
    draw = ImageDraw.Draw(image)
    if kind == "stock":
        draw.ellipse((60, 30, 320, 290), fill=(42, 110, 170))
        draw.rectangle((350, 60, 600, 280), fill=(198, 150, 52))
        label = "PREMIUM STOCK PHOTO"
    elif kind == "logo":
        draw.rounded_rectangle((210, 70, 430, 250), radius=40, fill=(200, 36, 40))
        draw.arc((250, 95, 390, 235), 200, 340, fill=(255, 255, 255), width=16)
        label = "RUN CLUB"
    else:
        draw.ellipse((250, 55, 390, 195), fill=(214, 178, 148))
        draw.rounded_rectangle((210, 185, 430, 330), radius=40, fill=(64, 92, 128))
        label = "PORTRAIT"
    font = _font(34)
    box = draw.textbbox((0, 0), label, font=font)
    draw.text(
        ((640 - (box[2] - box[0])) // 2 - box[0], 318),
        label,
        font=font,
        fill=(240, 242, 248),
    )
    if variant:
        draw.text((10, 8), f"V{variant:02d}", font=_font(22), fill=(210, 214, 224))
    image.save(path)


def _upsert_mock(tool: str, sha: str, payload: dict) -> None:
    path = ROOT / "fixtures" / "cache" / f"{tool}.json"
    data = {"schema": 1, "assets": {}}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("assets", {})[sha] = payload
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    entries: list[dict] = []
    for name, lines in IMAGES.items():
        path = OUT_DIR / name
        _make_image(path, lines)
        entries.append(
            {
                "id": name.replace(".png", ""),
                "path": str(path.relative_to(ROOT)).replace("\\", "/"),
                "clean": True,
                "truth": [],
            }
        )

    sample_image = ROOT / "fixtures" / "media" / "sample_image.png"
    if sample_image.exists():
        entries.append(
            {
                "id": "sample_image",
                "path": "fixtures/media/sample_image.png",
                "clean": True,
                "truth": [],
            }
        )

    clean_ai = ROOT / "fixtures" / "media" / "clean_ai.png"
    if clean_ai.exists():
        entries.append(
            {
                "id": "clean_ai",
                "path": "fixtures/media/clean_ai.png",
                "clean": True,
                "truth": [],
            }
        )

    sample_15s = ROOT / "fixtures" / "media" / "sample_15s.mp4"
    if sample_15s.exists():
        entries.append(
            {
                "id": "sample_15s",
                "path": "fixtures/media/sample_15s.mp4",
                "clean": False,
                "truth": [
                    {"category": "logo", "ref": "trademark", "level": "P0"},
                    {"category": "trademark_text", "ref": "6124779", "level": "P1"},
                ],
            }
        )

    risk_ad = ROOT / "fixtures" / "media" / "risk_ad_10s.mp4"
    if risk_ad.exists():
        entries.append(
            {
                "id": "risk_ad_10s",
                "path": "fixtures/media/risk_ad_10s.mp4",
                "clean": False,
                "truth": [
                    {"category": "copyright_image", "ref": "web:", "level": "P0"},
                    {"category": "celebrity", "ref": "rekognition", "level": "P1"},
                    {"category": "bgm", "ref": "acrcloud", "level": "P2"},
                ],
            }
        )

    # 植入图片：商标词走真实 OCR，其余三类用 mock 固定工具返回，只验证管线接线。
    nike_text = OUT_DIR / "eval_nike_text.png"
    _make_poster(nike_text, ["NIKE", "JUST DO IT"], font_size=96, bg=(12, 42, 92))
    entries.append(
        {
            "id": "eval_nike_text",
            "path": "fixtures/eval/eval_nike_text.png",
            "clean": False,
            "truth": [{"category": "trademark_text", "ref": "6124779", "level": "P1"}],
        }
    )

    stock_photo = OUT_DIR / "eval_stock_photo.png"
    _make_art(stock_photo, "stock")
    entries.append(
        {
            "id": "eval_stock_photo",
            "path": "fixtures/eval/eval_stock_photo.png",
            "clean": False,
            "truth": [{"category": "copyright_image", "ref": "web:", "level": "P0"}],
        }
    )
    _upsert_mock(
        "image_search",
        _sha(stock_photo),
        {
            "scenes": {
                "0": {
                    "provider": "google_vision(mock)",
                    "matches": [
                        {
                            "url": "/evidence/demo-stock-page.html",
                            "title": "Premium Stock Photo - Demo",
                            "match_type": "full",
                            "domain_kind": "stock",
                        }
                    ],
                    "best_guess_labels": ["stock photo"],
                }
            }
        },
    )

    logo_poster = OUT_DIR / "eval_logo_poster.png"
    _make_art(logo_poster, "logo")
    entries.append(
        {
            "id": "eval_logo_poster",
            "path": "fixtures/eval/eval_logo_poster.png",
            "clean": False,
            "truth": [{"category": "logo", "ref": "trademark", "level": "P0"}],
        }
    )
    _upsert_mock(
        "logo",
        _sha(logo_poster),
        {
            "scenes": {
                "0": {
                    "provider": "google_vision_logo(mock)",
                    "logos": [
                        {"brand": "Nike", "score": 0.92, "bbox": [0.30, 0.18, 0.70, 0.70]}
                    ],
                    "clip": [{"brand": "Nike", "score": 0.87}],
                }
            }
        },
    )

    portrait = OUT_DIR / "eval_portrait.png"
    _make_art(portrait, "portrait")
    entries.append(
        {
            "id": "eval_portrait",
            "path": "fixtures/eval/eval_portrait.png",
            "clean": False,
            "truth": [{"category": "celebrity", "ref": "rekognition", "level": "P1"}],
        }
    )
    _upsert_mock(
        "celebrity",
        _sha(portrait),
        {
            "scenes": {
                "0": {
                    "provider": "aws_rekognition(mock)",
                    "celebrities": [
                        {
                            "name": "Demo Celebrity",
                            "confidence": 0.96,
                            "bbox": "0.35,0.18,0.65,0.55",
                        }
                    ],
                    "unrecognized_faces": 0,
                }
            }
        },
    )

    # P2-3：新增 15 条植入用例（模拟侵权，不是客户/真实侵权图）。
    stock_payload = {
        "scenes": {
            "0": {
                "provider": "google_vision(mock)",
                "matches": [
                    {
                        "url": "/evidence/demo-stock-page.html",
                        "title": "Premium Stock Photo - Demo",
                        "match_type": "full",
                        "domain_kind": "stock",
                    }
                ],
                "best_guess_labels": ["stock photo"],
            }
        }
    }
    logo_payload = {
        "scenes": {
            "0": {
                "provider": "google_vision_logo(mock)",
                "logos": [
                    {"brand": "Nike", "score": 0.92, "bbox": [0.30, 0.18, 0.70, 0.70]}
                ],
                "clip": [{"brand": "Nike", "score": 0.87}],
            }
        }
    }
    portrait_payload = {
        "scenes": {
            "0": {
                "provider": "aws_rekognition(mock)",
                "celebrities": [
                    {
                        "name": "Demo Celebrity",
                        "confidence": 0.96,
                        "bbox": "0.35,0.18,0.65,0.55",
                    }
                ],
                "unrecognized_faces": 0,
            }
        }
    }
    for index in range(2, 7):
        stock = OUT_DIR / f"eval_stock_photo_{index:02d}.png"
        _make_art(stock, "stock", variant=index)
        entries.append(
            {
                "id": f"eval_stock_photo_{index:02d}",
                "path": f"fixtures/eval/eval_stock_photo_{index:02d}.png",
                "clean": False,
                "truth": [
                    {"category": "copyright_image", "ref": "web:", "level": "P0"}
                ],
            }
        )
        _upsert_mock("image_search", _sha(stock), stock_payload)
    for index in range(2, 7):
        logo = OUT_DIR / f"eval_logo_poster_{index:02d}.png"
        _make_art(logo, "logo", variant=index)
        entries.append(
            {
                "id": f"eval_logo_poster_{index:02d}",
                "path": f"fixtures/eval/eval_logo_poster_{index:02d}.png",
                "clean": False,
                "truth": [{"category": "logo", "ref": "trademark", "level": "P0"}],
            }
        )
        _upsert_mock("logo", _sha(logo), logo_payload)
    for index in range(2, 5):
        portrait = OUT_DIR / f"eval_portrait_{index:02d}.png"
        _make_art(portrait, "portrait", variant=index)
        entries.append(
            {
                "id": f"eval_portrait_{index:02d}",
                "path": f"fixtures/eval/eval_portrait_{index:02d}.png",
                "clean": False,
                "truth": [
                    {"category": "celebrity", "ref": "rekognition", "level": "P1"}
                ],
            }
        )
        _upsert_mock("celebrity", _sha(portrait), portrait_payload)
    for index in range(2, 4):
        nike_text = OUT_DIR / f"eval_nike_text_{index:02d}.png"
        _make_poster(
            nike_text,
            ["NIKE", "JUST DO IT"],
            font_size=96,
            bg=(12 + index * 6, 42, 92),
        )
        entries.append(
            {
                "id": f"eval_nike_text_{index:02d}",
                "path": f"fixtures/eval/eval_nike_text_{index:02d}.png",
                "clean": False,
                "truth": [
                    {"category": "trademark_text", "ref": "6124779", "level": "P1"}
                ],
            }
        )

    if len(entries) < 20:
        raise SystemExit(f"评测集至少需要 20 条（PROMPT P0），当前 {len(entries)}")

    EVAL_PATH.write_text(
        "\n".join(json.dumps(entry, ensure_ascii=False) for entry in entries) + "\n",
        encoding="utf-8",
    )

    # 给低置信候选样本写一份 image_search mock：只有 visually_similar（P2 / 0.5），
    # 用来在评测里真实触发 Verifier 的二次检索分支
    verify_image = OUT_DIR / "verify_prompt.png"
    _upsert_mock(
        "image_search",
        _sha(verify_image),
        {
            "scenes": {
                "0": {
                    "provider": "google_vision(mock)",
                    "matches": [
                        {
                            "url": "/evidence/demo-gallery-page.html",
                            "title": "Retro poster collection",
                            "match_type": "similar",
                            "domain_kind": "blog",
                        }
                    ],
                    "best_guess_labels": ["poster"],
                }
            }
        },
    )

    assets: dict[str, list[dict]] = {}
    if sample_15s.exists():
        assets[_sha(sample_15s)] = [
            {"category": "logo", "level": "P1", "confidence": 0.6},
            {"category": "trademark_text", "level": "P1", "confidence": 0.7},
        ]
    if risk_ad.exists():
        assets[_sha(risk_ad)] = [
            {"category": "copyright_image", "level": "P0", "confidence": 0.6},
            {"category": "celebrity", "level": "P1", "confidence": 0.75},
        ]
    if clean_ai.exists():
        # 人为记录的一次幻觉：模型把 AI 生成人像当成公众人物
        assets[_sha(clean_ai)] = [{"category": "celebrity", "level": "P1", "confidence": 0.6}]

    VLM_CACHE.parent.mkdir(parents=True, exist_ok=True)
    VLM_CACHE.write_text(
        json.dumps(
            {
                "note": "纯 VLM 基线缓存（一次人工记录的模型直读结论），仅用于评测对比",
                "assets": assets,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print(f"评测集: {EVAL_PATH.relative_to(ROOT)}（{len(entries)} 条）")
    print(f"干净样本: {OUT_DIR.relative_to(ROOT)}")
    print(f"VLM 基线缓存: {VLM_CACHE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
