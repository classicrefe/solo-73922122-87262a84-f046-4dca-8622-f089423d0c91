"""仅供端到端验证使用的 ASGI 包装：在 MAKEUP_E2E_SHUTDOWN=1 时
增加一个自退出钩子，让编排脚本可以在沙箱禁止 kill 信号的情况下
让 uvicorn 子进程“真实退出 -> 再以同一个 SQLite 文件启动新进程”，
从而验证重启后的持久化与判分一致性。

生产 / Docker 启动的是 ``app.main:app``，不会包含这个钩子。
"""
from __future__ import annotations

import os
import threading
import time

from app.main import app  # noqa: F401  (复用完整生产应用)

if os.getenv("MAKEUP_E2E_SHUTDOWN") == "1":

    @app.post("/__e2e__/shutdown", include_in_schema=False)
    def _e2e_shutdown() -> dict:
        def _exit_soon() -> None:
            time.sleep(0.4)
            os._exit(0)

        threading.Thread(target=_exit_soon, daemon=True).start()
        return {"shutting_down": True}
