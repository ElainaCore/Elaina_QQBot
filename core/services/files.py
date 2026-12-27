"""框架与插件共用的非阻塞文件工具。"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, ExitStack, asynccontextmanager
from pathlib import Path
from typing import Any, TypeVar

from core.foundation.atomic import atomic_write_text
from core.foundation.tasks import finish_in_thread

T = TypeVar('T')


def _rename_directory(source: Path, target: Path) -> None:
    """Windows 刚解包的程序可能仍被其他进程短暂打开，换目录和回滚都需要等待。"""
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, 1.0, 1.5):
        try:
            source.rename(target)
            return
        except PermissionError as exc:
            if getattr(exc, 'winerror', None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    source.rename(target)


class DirectoryUpdate:
    """同一文件系统内暂存旧目录，调用方确认新版本可用后再删除备份。"""

    def __init__(self, staged, target, *, preserve=('config', 'data', 'config.yaml')):
        self.staged = Path(os.path.abspath(staged))
        self.target = Path(os.path.abspath(target))
        self.preserve = preserve
        self.backup = None
        self.installed = False

    def install(self):
        self.target.parent.mkdir(parents=True, exist_ok=True)
        if self.target.exists():
            for name in self.preserve:
                source, destination = self.target / name, self.staged / name
                if source.is_dir():
                    shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True)
                elif source.is_file():
                    shutil.copy2(source, destination)
            backup = Path(tempfile.mkdtemp(prefix=f'.{self.target.name}-backup-', dir=self.target.parent))
            backup.rmdir()
            _rename_directory(self.target, backup)
            self.backup = backup
        try:
            _rename_directory(self.staged, self.target)
            self.installed = True
        except OSError:
            self.rollback()
            raise

    def rollback(self):
        if self.installed:
            _rename_directory(self.target, self.staged)
            self.installed = False
        if self.backup is not None:
            _rename_directory(self.backup, self.target)
            self.backup = None

    def commit(self):
        self.installed = False
        if self.backup is not None:
            shutil.rmtree(self.backup)
            self.backup = None


def replace_directory(
    staged: str | os.PathLike[str],
    target: str | os.PathLike[str],
    *,
    preserve: tuple[str, ...] = ('config', 'data', 'config.yaml'),
) -> None:
    update = DirectoryUpdate(staged, target, preserve=preserve)
    update.install()
    update.commit()


async def run_sync(func: Callable[..., T], /, *args, **kwargs) -> T:
    """在线程中执行不可避免的阻塞操作，避免占用事件循环。"""
    return await asyncio.to_thread(func, *args, **kwargs)


@asynccontextmanager
async def threaded_resource(factory: Callable[..., AbstractContextManager[T]], /, *args, **kwargs) -> AsyncIterator[T]:
    """在线程中打开和关闭文件、临时目录等资源。打开途中取消也能完成清理。"""
    stack = ExitStack()

    def enter() -> T:
        return stack.enter_context(factory(*args, **kwargs))

    try:
        yield await finish_in_thread(enter)
    except BaseException as exc:
        if not await finish_in_thread(stack.__exit__, type(exc), exc, exc.__traceback__):
            raise
    else:
        await finish_in_thread(stack.close)


async def ensure_dir(path: str | os.PathLike[str]) -> Path:
    target = Path(path)
    await finish_in_thread(target.mkdir, parents=True, exist_ok=True)
    return target


async def read_text(path: str | os.PathLike[str], *, encoding: str = 'utf-8') -> str:
    return await asyncio.to_thread(Path(path).read_text, encoding=encoding)


def _write_text(path: Path, content: str, encoding: str, atomic: bool) -> None:
    if atomic:
        atomic_write_text(path, content, encoding)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding=encoding)


async def write_text(
    path: str | os.PathLike[str],
    content: str,
    *,
    encoding: str = 'utf-8',
    atomic: bool = True,
) -> None:
    await finish_in_thread(_write_text, Path(path), content, encoding, atomic)


async def read_json(
    path: str | os.PathLike[str],
    *,
    default: T | None = None,
) -> Any | T | None:
    target = Path(path)

    def load():
        if not target.is_file():
            return default
        with target.open(encoding='utf-8') as file:
            return json.load(file)

    return await asyncio.to_thread(load)


async def write_json(
    path: str | os.PathLike[str],
    value: Any,
    *,
    indent: int = 2,
) -> None:
    def save() -> None:
        content = json.dumps(value, ensure_ascii=False, indent=indent) + '\n'
        atomic_write_text(Path(path), content)

    await finish_in_thread(save)
