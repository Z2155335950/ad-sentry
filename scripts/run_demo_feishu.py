"""飞书演示启动器：离线真实检测 profile + 飞书长连接。

Makefile 的内联变量赋值（`FEISHU_ENABLED=true ...`）在 Windows cmd 下不生效，
所以用脚本设置环境变量再启动 uvicorn；进程环境优先级高于 env-file。
"""

from __future__ import annotations

import os

import uvicorn


def main() -> None:
    os.environ["FEISHU_ENABLED"] = "true"
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8000,
        env_file=".env.offline-real",
    )


if __name__ == "__main__":
    main()
