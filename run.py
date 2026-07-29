#!/usr/bin/env python3
"""asr-hub 启动入口。

pm2 直接跑这个文件。启动前先清掉占着端口的僵尸进程 —— pm2 重启时旧进程偶尔不肯走，
不兜底的话会静默起不来。
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR / "src"))


def load_env() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.is_file():
        return
    for line in env_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


def kill_process_on_port(port: int) -> None:
    try:
        out = subprocess.run(["lsof", "-ti", f"tcp:{port}"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return
    pids = [p for p in out.stdout.split() if p.strip().isdigit()]
    me = str(os.getpid())
    for pid in pids:
        if pid == me:
            continue
        try:
            os.kill(int(pid), signal.SIGTERM)
            print(f"[run] 清理占用 {port} 的进程 {pid}")
        except (OSError, ValueError):
            pass
    if pids:
        time.sleep(1.0)


def main() -> None:
    load_env()
    import config       # 必须在 load_env 之后导入
    import uvicorn

    kill_process_on_port(config.PORT)
    print(f"[run] asr-hub v{config.APP_VERSION} → http://{config.HOST}:{config.PORT}")
    uvicorn.run("main:app", host=config.HOST, port=config.PORT,
                reload=os.getenv("ASR_HUB_RELOAD") == "1",
                log_level=os.getenv("ASR_HUB_LOG_LEVEL", "info"))


if __name__ == "__main__":
    main()
