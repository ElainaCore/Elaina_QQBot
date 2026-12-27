"""在同一文件系统内暂存框架更新，失败时恢复已替换的文件。"""

import contextlib
import json
import logging
import os
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from core.foundation.archives import safe_extractall

log = logging.getLogger('ElainaQQ.web.updater')
_FRAMEWORK_DIRS = {'core', 'web', 'config', 'data', 'plugins', 'modules', 'scripts', 'tests', 'docs'}


def _source_dir(extracted: Path) -> Path:
    items = [item for item in extracted.iterdir() if item.name != '__MACOSX']
    if len(items) == 1 and items[0].is_dir():
        folder = items[0]
        # 发布包可带外层目录。仅包含 core/ 或 web/ 的增量包需保留目录层级。
        if folder.name.lower() not in _FRAMEWORK_DIRS and not folder.name.startswith('.'):
            return folder
    return extracted


def _check_target(root: Path, relative: Path) -> Path:
    target = root / relative
    if target.resolve() != target or not target.is_relative_to(root):
        raise ValueError(f'更新路径包含链接或超出项目目录 {relative}')
    if target.exists() and not target.is_file():
        raise ValueError(f'更新目标不是普通文件 {relative}')
    return target


def install_archive(
    base_dir: Path,
    archive: str | Path,
    version: str,
    should_skip: Callable[[str], bool],
    check_running: Callable[[], None],
    *,
    base_revision: str = '',
) -> tuple[int, int]:
    """先检查全部文件，再逐个原子替换。版本记录最后写入，作为提交点。"""
    root = base_dir.resolve()
    work = Path(tempfile.mkdtemp(prefix='.update-', dir=root))
    extracted = work / 'source'
    applied: list[tuple[Path, Path | None]] = []
    created: list[Path] = []
    keep_work = False
    try:
        with zipfile.ZipFile(archive) as package:
            safe_extractall(package, str(extracted))
        check_running()
        source = _source_dir(extracted)
        files: list[tuple[Path, Path]] = []
        skipped = 0
        for src in sorted(source.rglob('*')):
            if not src.is_file():
                continue
            check_running()
            relative = src.relative_to(source)
            if relative.parts[0] in {'__MACOSX', work.name} or should_skip(relative.as_posix()):
                skipped += 1
                continue
            dst = _check_target(root, relative)
            if src.suffix.lower() == '.py':
                compile(src.read_bytes(), str(relative), 'exec', dont_inherit=True)
            files.append((src, dst))
        if not files:
            raise ValueError('更新包中没有可更新的文件')

        record = work / 'version.json'
        info = {'version': version, 'base_revision': base_revision, 'update_time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        record.write_text(json.dumps(info, indent=2, ensure_ascii=False), encoding='utf-8')
        files.append((record, _check_target(root, Path('data/version.json'))))
        for src, dst in files:
            check_running()
            relative = dst.relative_to(root)
            _check_target(root, relative)
            original = None
            if dst.exists():
                original = work / 'previous' / relative
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, original)
                shutil.copymode(dst, src)
            else:
                missing = []
                parent = dst.parent
                while parent != root and not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                for directory in reversed(missing):
                    directory.mkdir()
                    created.append(directory)
            check_running()
            os.replace(src, dst)
            applied.append((dst, original))
        return len(files) - 1, skipped
    except BaseException as exc:
        for dst, previous in reversed(applied):
            try:
                if previous is None:
                    dst.unlink(missing_ok=True)
                else:
                    os.replace(previous, dst)
            except OSError:
                keep_work = True
                log.exception('恢复文件失败 %s', dst)
        for directory in reversed(created):
            with contextlib.suppress(OSError):
                directory.rmdir()
        if keep_work:
            raise RuntimeError(f'回滚未完成，已保留恢复文件 {work}') from exc
        raise
    finally:
        if not keep_work:
            shutil.rmtree(work, ignore_errors=True)
