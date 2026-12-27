"""框架更新 — 镜像测速, 环境检测"""

import asyncio
import os
import tempfile
import time
from pathlib import Path

import aiohttp as _aiohttp

from web.tools._updater.shared import (
    GITHUB_FILE_MIRRORS,
    _build_mirror_url,
    _load_mirror_cache,
    _save_mirror_cache,
    clear_mirror_cache,  # noqa: F401  # 供处理器模块复用
)

_mirror_testing: asyncio.Task[list[dict]] | None = None


async def _test_one_mirror(session, mirror, timeout=3):
    """通过响应头请求测试镜像延迟，成功或重定向均视为可用。"""
    test_url = _build_mirror_url('https://github.com/ElainaCore/Elaina_QQBot/releases/latest', mirror)
    start = time.monotonic()
    try:
        async with session.head(
            test_url,
            timeout=_aiohttp.ClientTimeout(total=timeout),
            allow_redirects=False,
        ) as resp:
            latency = time.monotonic() - start
            # 部分镜像不支持响应头请求，但服务本身仍然可用。
            ok = (200 <= resp.status < 400) or resp.status == 405
            return {
                'mirror': mirror,
                'latency': round(latency, 3),
                'success': ok,
                'status': resp.status,
            }
    except (_aiohttp.ClientError, TimeoutError) as e:
        return {
            'mirror': mirror,
            'latency': round(time.monotonic() - start, 3),
            'success': False,
            'error': type(e).__name__,
        }


async def test_one_mirror(mirror, timeout=3):
    """使用独立会话测试单个镜像，供管理接口调用。"""
    connector = _aiohttp.TCPConnector(limit=2, ttl_dns_cache=300)
    async with _aiohttp.ClientSession(
        connector=connector,
        headers={'User-Agent': 'ElainaQQ-Mirror-Test'},
    ) as session:
        return await _test_one_mirror(session, mirror, timeout)


async def test_all_mirrors(timeout=3):
    """使用共享连接池并行测试镜像并按延迟排序。"""
    connector = _aiohttp.TCPConnector(limit=16, limit_per_host=4, ttl_dns_cache=300)
    async with _aiohttp.ClientSession(
        connector=connector,
        headers={'User-Agent': 'ElainaQQ-Mirror-Test'},
    ) as session:
        mirrors = [*GITHUB_FILE_MIRRORS, '']
        results = await asyncio.gather(*(_test_one_mirror(session, mirror, timeout) for mirror in mirrors))
    results = sorted(results, key=lambda r: (not r['success'], r['latency']))
    return results


async def _measure_available_mirrors() -> list[dict]:
    results = await test_all_mirrors()
    available = [row for row in results if row['success']]
    await asyncio.to_thread(_save_mirror_cache, available)
    return available


def _finish_measurement(task: asyncio.Task[list[dict]]) -> None:
    global _mirror_testing
    if task is _mirror_testing:
        _mirror_testing = None
    if not task.cancelled():
        task.exception()  # 所有请求都已断开时，也要回收后台异常。


async def get_fast_mirrors(force: bool = False) -> list[dict]:
    """复用同一轮测速的可用结果，某个请求取消时其他请求可继续等待。"""
    global _mirror_testing
    if not force:
        cached = await asyncio.to_thread(_load_mirror_cache)
        if cached:
            return cached
    if _mirror_testing is None or _mirror_testing.done():
        _mirror_testing = asyncio.create_task(_measure_available_mirrors(), name='mirror-latency-test')
        _mirror_testing.add_done_callback(_finish_measurement)
    return await asyncio.shield(_mirror_testing)


async def stop_mirror_test() -> None:
    task = _mirror_testing
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


# ==================== 环境检测 ====================


def detect_environment(base_dir: str | Path | None = None):
    """检测运行环境, 返回 {docker, writable, warning}"""
    warnings: list[str] = []
    info = {'docker': False, 'writable': True, 'warnings': warnings}
    # 检测 Docker 环境
    if os.path.exists('/.dockerenv'):
        info['docker'] = True
    else:
        try:
            with open('/proc/1/cgroup') as f:
                cgroup = f.read()
                if 'docker' in cgroup or 'containerd' in cgroup:
                    info['docker'] = True
        except Exception:
            pass
    # 可写性检测
    try:
        root = Path(base_dir) if base_dir else Path(__file__).resolve().parents[3]
        with tempfile.NamedTemporaryFile(dir=root, prefix='.write-test-') as probe:
            probe.write(b'test')
    except OSError:
        info['writable'] = False
        warnings.append('项目目录不可写, 更新将失败')
    if info['docker']:
        warnings.append('检测到 Docker 环境, 请确保项目目录已挂载 volume 以持久化更新')
    return info
