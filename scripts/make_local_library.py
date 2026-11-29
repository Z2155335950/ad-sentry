"""重算本地 pHash 图库的指纹。

索引 `fixtures/library/index.json` 保存图片路径与来源/标题/许可；本脚本只更新
`phash` 字段，不修改其他元数据，也不下载任何图片。

用法：
    python scripts/make_local_library.py
    python scripts/make_local_library.py --check   # 只检查，不写回
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "fixtures" / "library" / "index.json"


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="重算本地 pHash 图库指纹")
    parser.add_argument("--check", action="store_true", help="只检查，不写回")
    args = parser.parse_args()

    if not INDEX.exists():
        raise SystemExit(f"缺少索引: {INDEX}")
    payload = json.loads(INDEX.read_text(encoding="utf-8"))
    images = payload.get("images") or []
    if not images:
        raise SystemExit("索引里没有 images 条目")

    from app.pipeline.scene import phash_of

    changed = 0
    for entry in images:
        image_path = (INDEX.parent / str(entry.get("path") or "")).resolve()
        if not image_path.is_file():
            raise SystemExit(f"图片不存在: {image_path}")
        phash = phash_of(image_path)
        if not phash:
            raise SystemExit(f"pHash 计算失败: {image_path}")
        if entry.get("phash") != phash:
            print(f"[UPDATE] {entry.get('id')}: {entry.get('phash')} -> {phash}")
            entry["phash"] = phash
            changed += 1

    if changed and not args.check:
        INDEX.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(f"本地图库条目 {len(images)} 个，更新 {changed} 个")
    if args.check and changed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
