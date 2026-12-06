"""启动脚本：给云上部署用，不依赖 shell 变量展开。

`uvicorn ... --port $PORT` 在部分运行环境里 $PORT 不会被展开，
所以端口一律在 Python 里读，并在缺省时回落到 3000。
本地调试同样可用：`PORT=8012 python web/serve.py`
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402


def main() -> None:
    port = int(os.getenv("PORT") or 3000)
    host = os.getenv("HOST") or "0.0.0.0"
    print(f"serving on http://{host}:{port}", flush=True)
    uvicorn.run("web.app:app", host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
