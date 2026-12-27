"""QQ 安装包归档内容的安全校验与流式目录读取。"""

from __future__ import annotations

import mmap
import shutil
import struct
import subprocess
import tarfile
import zlib
from pathlib import Path
from typing import BinaryIO

from core.runtime.qq.install_utils import run_command


def validate_archive_member_name(name: str, package_type: str) -> None:
    """拒绝绝对路径、父目录跳转和 Windows 盘符路径。"""
    normalized = str(name or '').replace('\\', '/')
    if not normalized or '\x00' in normalized:
        raise RuntimeError(f'{package_type} 安装包包含无效的文件路径')
    first = normalized.split('/', 1)[0]
    if normalized.startswith('/') or (len(first) >= 2 and first[1] == ':'):
        raise RuntimeError(f'{package_type} 安装包包含不安全的绝对路径: {name!r}')
    if '..' in normalized.split('/'):
        raise RuntimeError(f'{package_type} 安装包包含父目录跳转: {name!r}')


def validate_archive_listing(listing: str, package_type: str) -> None:
    for name in listing.splitlines():
        if name.strip():
            validate_archive_member_name(name.strip(), package_type)


def extract_windows(installer: Path, target: Path) -> Path:
    """已固定摘要的 QQNT 安装包内含若干 7z，最大的数据段为 Files/ 客户端。"""
    tar = shutil.which('tar.exe') or shutil.which('bsdtar')
    seven = shutil.which('7z.exe') or shutil.which('7za.exe')
    if not tar and not seven:
        raise RuntimeError('私有安装需要 Windows 自带的 tar.exe 或 7-Zip')
    payload = target / 'client.7z'
    with installer.open('rb') as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        offset, best, length = 0, 0, 0
        while (offset := data.find(b'7z\xbc\xaf\x27\x1c', offset)) >= 0:
            if offset + 32 > len(data):
                break
            crc, header_offset, header_size = struct.unpack_from('<IQQ', data, offset + 8)
            size = 32 + header_offset + header_size
            if length < size <= len(data) - offset and crc == zlib.crc32(data[offset + 12:offset + 32]):
                best, length = offset, size
            offset += 6
        if not length:
            raise RuntimeError('QQ 安装包缺少可识别的 7z 客户端')
        with payload.open('xb') as out:
            for start in range(best, best + length, 1024 * 1024):
                out.write(data[start:min(start + 1024 * 1024, best + length)])
    if tar:
        try:
            listing = run_command([tar, '-tf', str(payload)])
        except (RuntimeError, OSError):
            if not seven:
                raise
        else:
            validate_archive_listing(listing.stdout, 'Windows QQ')
            try:
                run_command([tar, '-xf', str(payload), '-C', str(target)])
                return target / 'Files'
            except (RuntimeError, OSError):
                if not seven:
                    raise
    # 老版本系统 tar 可能只能列出目录。另用空目录，避免混入上次的部分结果。
    if not seven:
        raise RuntimeError('无法找到 7-Zip')
    fallback = target / '7zip'
    fallback.mkdir()
    run_command([seven, 'x', '-y', f'-o{fallback}', str(payload)])
    return fallback / 'Files'


def _extract_data_tar(source: BinaryIO, target: Path) -> None:
    """只写 QQ 所需的普通文件和目录，不恢复属主、特殊位、链接或设备节点。"""
    root = target.resolve()
    total = 0
    with tarfile.open(fileobj=source, mode='r|*') as archive:
        for index, member in enumerate(archive, 1):
            validate_archive_member_name(member.name, 'DEB')
            dest = root / member.name
            if not dest.resolve().is_relative_to(root):
                raise RuntimeError('DEB 文件超出私有安装目录')
            total += member.size
            if index > 20000 or member.size < 0 or total > 2 * 1024**3:
                raise RuntimeError('DEB 文件数量或解压大小超限')
            if member.isdir():
                dest.mkdir(parents=True, exist_ok=True)
                continue
            if not member.isfile():
                raise RuntimeError(f'DEB 包含链接或特殊文件: {member.name}')
            dest.parent.mkdir(parents=True, exist_ok=True)
            reader = archive.extractfile(member)
            if reader is None:
                raise RuntimeError(f'DEB 文件读取失败: {member.name}')
            with reader, dest.open('xb') as out:
                shutil.copyfileobj(reader, out, length=1024 * 1024)
            dest.chmod(0o755 if member.mode & 0o111 else 0o644)


def extract_deb(package: Path, target: Path) -> None:
    """直接读取 ar 中的 data.tar，精简系统也可解压官方 xz/gz 包。"""
    size = package.stat().st_size
    with package.open('rb') as src:
        if src.read(8) != b'!<arch>\n':
            raise RuntimeError('DEB 文件头无效')
        for _ in range(32):
            header = src.read(60)
            if len(header) != 60 or header[58:] != b'\x60\n' or not header[48:58].strip().isdigit():
                break
            name = header[:16].strip().rstrip(b'/')
            length = int(header[48:58])
            if src.tell() + length > size:
                raise RuntimeError('DEB 数据段不完整')
            if name in {b'data.tar', b'data.tar.xz', b'data.tar.gz', b'data.tar.bz2'}:
                _extract_data_tar(src, target)
                return
            if name.startswith(b'data.tar.'):
                raise RuntimeError(f'不支持的 DEB 压缩格式: {name!r}')
            src.seek(length + length % 2, 1)
    raise RuntimeError('DEB 缺少有效的 data.tar 数据段')


def run_cpio_listing(package_path: Path, rpm2cpio: str, cpio: str) -> str:
    producer = subprocess.Popen([rpm2cpio, str(package_path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if producer.stdout is None:
        producer.kill()
        raise RuntimeError('RPM 文件目录读取失败：无法读取 rpm2cpio 输出')
    result = subprocess.run([cpio, '-it'], stdin=producer.stdout, capture_output=True, text=True, timeout=300)
    producer.stdout.close()
    producer_stderr = producer.stderr.read().decode(errors='replace').strip() if producer.stderr else ''
    producer_code = producer.wait(timeout=30)
    if producer_code or result.returncode:
        detail = (result.stderr or producer_stderr or result.stdout or '').strip()
        raise RuntimeError(f'RPM 文件目录读取失败，退出码 {result.returncode or producer_code}: {detail}')
    return result.stdout

