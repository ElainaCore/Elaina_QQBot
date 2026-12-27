"""QQ 安装流程的系统工具。"""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_command(command: list[str], timeout: int = 300) -> subprocess.CompletedProcess:
    """执行安装命令并检查退出码。"""
    result = subprocess.run(command, check=False, capture_output=True, text=True, errors="replace", timeout=timeout)
    if result.returncode:
        detail = (result.stderr or result.stdout or '').strip()[-400:]
        raise RuntimeError(f'{Path(command[0]).name} 执行失败（退出码 {result.returncode}）{detail}')
    return result
