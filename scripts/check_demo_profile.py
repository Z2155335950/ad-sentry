#!/usr/bin/env python3
"""联网演示 profile 预检：只读 .env.demo / .env，不发起任何网络请求。

退出码：0 通过；2 缺少 profile、配置不安全或缺少 SERPAPI_API_KEY。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEMO_ENV = ROOT / ".env.demo"
DOTENV = ROOT / ".env"

REQUIRED = {
    "TOOLS_MODE": "live",
    "IMAGE_SEARCH_PROVIDER": "serpapi",
    "SERPAPI_CACHE_ONLY": "false",
    "ELEMENT_SEARCH_STRATEGY": "manual",
}
# .env.demo 里写密钥会以空值覆盖 .env 的真实 key，必须禁止
FORBIDDEN_KEYS = {"SERPAPI_API_KEY"}


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.split("#", 1)[0].strip().strip('"').strip("'")
        if key:
            values[key] = value
    return values


def key_present(
    profile: dict[str, str],
    dotenv: dict[str, str],
    environ: dict[str, str],
) -> bool:
    if profile.get("SERPAPI_API_KEY", "").strip():
        return True
    return bool(
        environ.get("SERPAPI_API_KEY", "").strip()
        or dotenv.get("SERPAPI_API_KEY", "").strip()
    )


def check(
    profile: dict[str, str],
    dotenv: dict[str, str],
    environ: dict[str, str],
) -> list[str]:
    errors: list[str] = []
    for key, expected in REQUIRED.items():
        actual = (profile.get(key) or "").strip().lower()
        if actual != expected:
            errors.append(f"{key} 应为 {expected}，实际为 {actual or '未设置'}")
    for key in FORBIDDEN_KEYS:
        if key in profile:
            errors.append(f"{key} 不能写进 .env.demo（会覆盖 .env 里的真实 key）")
    if not key_present(profile, dotenv, environ):
        errors.append(
            "缺少 SERPAPI_API_KEY：请写进 .env 或 export，再运行 make demo-live"
        )
    return errors


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    profile = parse_env_file(DEMO_ENV)
    dotenv = parse_env_file(DOTENV)
    if not profile:
        print(f"缺少 {DEMO_ENV}，无法启动联网演示", file=sys.stderr)
        return 2

    print("联网演示 profile 预检（不发网络请求）")
    for key in (
        "TOOLS_MODE",
        "IMAGE_SEARCH_PROVIDER",
        "SERPAPI_CACHE_ONLY",
        "SERPAPI_EXACT_PASS",
        "ELEMENT_SEARCH_STRATEGY",
        "ELEMENT_FAST_TARGETED",
    ):
        print(f"  {key}={profile.get(key, '未设置')}")
    print("  预估：每张未录制图 1 次整图 + 最多 2 次补搜（≤3 次）；20 张 ≤60 次")
    print("  注意：exact 默认 off；改成 whole 会每图多 1 次额度")
    print("  停止：Ctrl-C；回到离线：make run")

    errors = check(profile, dotenv, dict(os.environ))
    if errors:
        print("\n预检未通过：", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 2
    print("\n通过：key 已就绪（不打印明文）。可以运行 make demo-live。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
