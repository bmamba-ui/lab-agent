import asyncio
import os
import sys
from pathlib import Path

# 告诉 Windows 切换成 psycopg 兼容的异步模式
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# 确保 Python 能找到 backend/app（同时传入 app_dir 兼容热重载子进程）
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import uvicorn

if __name__ == "__main__":
    # 本地开发默认开启热重载；如需关闭可传 --no-reload 或设置 BACKEND_RELOAD=0
    no_reload_flag = "--no-reload" in sys.argv
    reload_env = os.getenv("BACKEND_RELOAD", "1").strip().lower() not in {"0", "false", "no"}
    enable_reload = reload_env and not no_reload_flag

    uvicorn.run(
        "app.main:app",
        app_dir=str(BACKEND_DIR),
        host="127.0.0.1",
        port=8000,
        loop="asyncio",
        reload=enable_reload,
        reload_dirs=[str(BACKEND_DIR / "app")] if enable_reload else None,
        reload_includes=["*.py"] if enable_reload else None,
    )
