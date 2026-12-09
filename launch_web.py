"""一键启动 DeepSight Web 可视化工作台并自动打开默认浏览器."""

from __future__ import annotations

import os
import sys
import threading
import time
import webbrowser
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uvicorn


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    url = f"http://{host}:{port}"

    print("=" * 68)
    print("  DeepSight Studio 可视化网页工作台正在启动...")
    print(f"  本地访问网址 : {url}")
    print("  关闭本窗口或按 Ctrl+C 即可停止网页服务。")
    print("=" * 68)

    if os.getenv("NO_BROWSER") != "1":
        def _open() -> None:
            time.sleep(1.2)
            webbrowser.open(url)

        threading.Thread(target=_open, daemon=True).start()

    uvicorn.run("app.api.server:app", host=host, port=port, reload=False, proxy_headers=False)


if __name__ == "__main__":
    main()
