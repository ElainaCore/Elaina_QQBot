"""底层同步文件写入工具，异步调用方通过工作线程执行。"""

import contextlib
import os
import tempfile
from pathlib import Path


def atomic_write_text(path: Path, content: str, encoding: str = 'utf-8') -> os.stat_result:
    """写完并关闭同目录的独占临时文件后再替换目标。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding=encoding) as file:
            file.write(content)
        # 替换后目标可能立即被外部编辑器改写，只返回本次写入的版本。
        stat = os.stat(temporary)
        os.replace(temporary, path)
        return stat
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
