"""SQLite 日志存储服务 (异步架构)"""

import asyncio
import contextlib
import datetime
import heapq
import os
import sqlite3
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from weakref import WeakValueDictionary

from core.foundation.logging import SYSTEM, get_logger
from core.foundation.tasks import finish_in_thread

log = get_logger(SYSTEM, '日志存储')
_ENQUEUE_BATCH = 512
_MAX_IDLE_CONNECTIONS = 64
# 64 个空闲分库的页缓存目标合计 48 MiB，不含 SQLite 连接本身和正在执行的查询。
_PAGE_CACHE_KIB = 768


class LogService:
    """SQLite 日志服务 — 异步批量写入与定期清理"""

    _instance = None

    def __init__(
        self,
        base_dir: str,
        wal_mode: bool = True,
        insert_interval: float = 2.0,
        retention_days: int = 30,
        max_queue_entries: int = 100_000,
        max_batch_size: int = 500,
        max_queue_bytes: int = 128 * 1024 * 1024,
    ):
        self._base_dir = base_dir
        self._wal_mode = wal_mode
        self._insert_interval = max(0.05, float(insert_interval))
        self._retention_days = int(retention_days)
        self._max_queue_entries = max(1, int(max_queue_entries))
        self._max_queue_bytes = max(1, int(max_queue_bytes))
        self._max_batch_size = max(1, int(max_batch_size))
        self._queued_entries = 0
        self._queued_bytes = 0
        self._dropped_entries = 0
        self._last_drop_warning = 0.0
        self._queues: dict[tuple[str, str], deque[tuple[dict, int]]] = {}
        # 只有归还后的空闲连接参与 LRU，正在读写或初始化的分库单独跟踪。
        self._connections: OrderedDict[tuple[str, str], sqlite3.Connection] = OrderedDict()
        self._in_use: set[tuple[str, str]] = set()
        self._closed = False
        self._queue_lock = threading.Lock()
        self._connection_lock = threading.Condition()
        # 正在获取锁的线程或协程也持有强引用，避免清理时为同一分库创建两把锁。
        self._database_locks: WeakValueDictionary[tuple[str, str], threading.RLock] = WeakValueDictionary()
        self._flush_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._running = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._flush_ready = asyncio.Event()
        self._wake_scheduled = False
        self._flush_task: asyncio.Task[None] | None = None
        self._cleanup_task: asyncio.Task[None] | None = None
        LogService._instance = self

    async def start(self):
        if self._running:
            return
        await asyncio.to_thread(os.makedirs, self._base_dir, exist_ok=True)
        with self._connection_lock:
            self._closed = False
        self._running = True
        with self._queue_lock:
            self._loop = asyncio.get_running_loop()
            self._flush_ready = asyncio.Event()
            self._wake_scheduled = False
            self._wake_if_needed()
        self._flush_task = asyncio.create_task(self._flush_loop(), name='log-flush')
        self._cleanup_task = asyncio.create_task(self._cleanup_loop(), name='log-retention-cleanup')
        log.info(f'日志服务启动: {self._base_dir}')

    async def shutdown(self):
        self._running = False
        with self._queue_lock:
            self._loop = None
        tasks = [task for task in (self._flush_task, self._cleanup_task) if task]
        for task in tasks:
            task.cancel()
        self._flush_task = self._cleanup_task = None
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._flush_all()
        finally:
            await finish_in_thread(self._close_connections)
            if LogService._instance is self:
                LogService._instance = None

    def _close_connections(self):
        with self._connection_lock:
            self._closed = True
            self._connection_lock.wait_for(lambda: not self._in_use)
            connections = tuple(self._connections.values())
            self._connections.clear()
        for connection in connections:
            connection.close()

    @staticmethod
    def _key(log_type: str, bot_qq: str) -> tuple[str, str]:
        """入队、刷新和 SQLite 连接必须使用相同的分库键。"""
        return str(log_type), str(bot_qq or '')

    def _database_lock(self, key: tuple[str, str]) -> threading.RLock:
        with self._connection_lock:
            lock = self._database_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._database_locks[key] = lock
            return lock

    def _flush_lock(self, key: tuple[str, str]) -> asyncio.Lock:
        lock = self._flush_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._flush_locks[key] = lock
        return lock

    @property
    def stats(self) -> dict[str, int]:
        """返回无需磁盘访问的队列状态快照。"""
        with self._queue_lock:
            return {
                'queued': self._queued_entries,
                'dropped': self._dropped_entries,
                'limit': self._max_queue_entries,
                'queued_bytes': self._queued_bytes,
                'limit_bytes': self._max_queue_bytes,
            }

    def update_config(
        self,
        *,
        insert_interval: float | None = None,
        retention_days: int | None = None,
        max_queue_entries: int | None = None,
        max_batch_size: int | None = None,
        max_queue_bytes: int | None = None,
    ) -> None:
        """热更新不需要重建 SQLite 连接的日志参数。"""
        if insert_interval is not None:
            self._insert_interval = max(0.05, float(insert_interval))
        if retention_days is not None:
            self._retention_days = int(retention_days)
        with self._queue_lock:
            if max_queue_entries is not None:
                self._max_queue_entries = max(1, int(max_queue_entries))
            if max_queue_bytes is not None:
                self._max_queue_bytes = max(1, int(max_queue_bytes))
            if max_batch_size is not None:
                self._max_batch_size = max(1, int(max_batch_size))
            self._wake_if_needed()

    @contextlib.contextmanager
    def _connection(self, key: tuple[str, str]) -> Iterator[sqlite3.Connection]:
        """分库锁覆盖打开、执行和归还。全局条件锁只保护缓存和停机状态。"""
        with self._database_lock(key):
            with self._connection_lock:
                if self._closed:
                    raise RuntimeError('日志服务已关闭')
                self._in_use.add(key)
                conn = self._connections.pop(key, None)
            try:
                if conn is None:
                    conn = self._open_connection(key)
                yield conn
            finally:
                try:
                    if conn is not None:
                        self._return_connection(key, conn)
                finally:
                    with self._connection_lock:
                        self._in_use.remove(key)
                        if self._closed and not self._in_use:
                            self._connection_lock.notify_all()

    def _open_connection(self, key: tuple[str, str]) -> sqlite3.Connection:
        db_path = self._database_path(key)
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        try:
            self._initialize_connection(conn, key[0])
        except BaseException:
            conn.close()
            raise
        return conn

    def _return_connection(self, key: tuple[str, str], conn: sqlite3.Connection) -> None:
        with self._connection_lock:
            self._connections[key] = conn
            if len(self._connections) <= _MAX_IDLE_CONNECTIONS:
                return
            stale_key, stale = self._connections.popitem(last=False)
        # close 可能执行 WAL 检查点，不能阻塞其他分库借还连接，也不能让已提交的批次重试。
        try:
            stale.close()
        except sqlite3.Error as error:
            log.warning('关闭空闲日志分库失败 %s: %s', stale_key, error)

    def _initialize_connection(self, conn: sqlite3.Connection, log_type: str) -> None:
        with conn:
            conn.row_factory = sqlite3.Row
            conn.execute(f'PRAGMA cache_size=-{_PAGE_CACHE_KIB}')
            if self._wal_mode:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA synchronous=NORMAL')
            conn.execute("""
                CREATE TABLE IF NOT EXISTS log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT,
                    content TEXT,
                    source TEXT DEFAULT '',
                    level TEXT DEFAULT 'INFO',
                    user_id TEXT DEFAULT '',
                    group_id TEXT DEFAULT '',
                    message_id TEXT DEFAULT '',
                    message_type TEXT DEFAULT '',
                    raw_data TEXT DEFAULT '',
                    extra TEXT DEFAULT ''
                )
            """)
            conn.execute('CREATE INDEX IF NOT EXISTS idx_log_timestamp ON log(timestamp)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_log_group ON log(group_id)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_log_user ON log(user_id, group_id)')
            if log_type == 'message':
                # 覆盖会话分组和游标分页，只有每个会话的最新一条才需读取原始 JSON。
                conn.execute('CREATE INDEX IF NOT EXISTS idx_log_group_recent ON log(group_id, timestamp DESC, id DESC)')
                conn.execute("CREATE INDEX IF NOT EXISTS idx_log_private_recent ON log(group_id, user_id, timestamp DESC, id DESC) WHERE group_id = ''")
                # 内置 QQ 的实时回调和历史同步可能命中同一条消息，先清理旧重复。
                schema_version = int(conn.execute('PRAGMA user_version').fetchone()[0])
                if schema_version < 2:
                    conn.execute('DROP INDEX IF EXISTS idx_log_message_identity')
                    conn.execute(
                        """DELETE FROM log
                           WHERE message_id != ''
                             AND id NOT IN (
                                 SELECT MIN(id) FROM log
                                 WHERE message_id != ''
                                 GROUP BY message_type, group_id,
                                          CASE WHEN group_id = '' THEN user_id ELSE '' END,
                                          message_id
                             )"""
                    )
                conn.execute(
                    'CREATE UNIQUE INDEX IF NOT EXISTS idx_log_message_identity '
                    "ON log(message_type, group_id, "
                    "CASE WHEN group_id = '' THEN user_id ELSE '' END, message_id) "
                    "WHERE message_id != ''"
                )
                if schema_version < 2:
                    conn.execute('PRAGMA user_version=2')

    def _database_path(self, key: tuple[str, str]) -> str:
        log_type, bot_qq = key
        if bot_qq:
            account = str(bot_qq)
            base = os.path.realpath(self._base_dir)
            path = os.path.join(base, account, f'{log_type}.db')
            candidate = os.path.realpath(path)
            # Windows 并发首次建立账号目录时，realpath 可能短暂返回带扩展路径前缀
            # 的盘符。重新解析原路径，仍按相同的目录边界检查最终结果。
            if os.name == 'nt' and os.path.splitdrive(candidate)[0] != os.path.splitdrive(base)[0]:
                candidate = os.path.realpath(path)
            # bot_qq 只允许是账号分库的单层目录名；拒绝 ../、绝对路径以及任意
            # 路径分隔符 (/ 与 \，Windows 下 os.sep 只是其中之一)。
            has_separator = any(sep in account for sep in ('/', '\\')) or account.strip(os.sep) != account
            if has_separator or os.path.commonpath((base, candidate)) != base:
                raise ValueError(f'非法的日志账号分库: {bot_qq!r}')
            return candidate
        return os.path.join(self._base_dir, f'{log_type}.db')

    def _warn_queue_drop(self, log_type: str) -> None:
        now = time.monotonic()
        if now - self._last_drop_warning < 30:
            return
        self._last_drop_warning = now
        log.warning(
            '日志队列已满，开始丢弃新日志 [%s]（queued=%d, bytes=%d, dropped=%d）',
            log_type,
            self._queued_entries,
            self._queued_bytes,
            self._dropped_entries,
            extra={'web_skip': True},
        )

    def _wake_if_needed(self) -> None:
        """持有队列锁时调用。日志可来自工作线程，每次刷新最多唤醒一次。"""
        if self._loop is None or self._wake_scheduled:
            return
        if self._queued_entries >= min(self._max_batch_size, self._max_queue_entries) or self._queued_bytes * 2 >= self._max_queue_bytes:
            self._loop.call_soon_threadsafe(self._flush_ready.set)
            self._wake_scheduled = True

    def add_nowait(self, log_type: str, entry: dict, bot_qq: str = '') -> bool:
        """同步入队，仅追加到内存队列，不执行磁盘读写。"""
        return self._enqueue(log_type, (entry,), bot_qq)

    def _enqueue(self, log_type: str, entries: list[dict] | tuple[dict], bot_qq: str, *, remaining: int = 0) -> bool:
        key = self._key(log_type, bot_qq)
        accepted = 0
        with self._queue_lock:
            queue = self._queues.get(key)
            for entry in entries:
                if self._queued_entries >= self._max_queue_entries:
                    break
                # SQLite 行只含标量字段。固定快照，避免入队后改写导致字节预算失准。
                row = dict(entry)
                size = sys.getsizeof(row) + sum(map(sys.getsizeof, row.values()))
                if self._queued_bytes + size > self._max_queue_bytes:
                    break
                if queue is None:
                    self._queues[key] = queue = deque()
                queue.append((row, size))
                self._queued_entries += 1
                self._queued_bytes += size
                accepted += 1
            if accepted != len(entries):
                self._dropped_entries += len(entries) - accepted + remaining
            self._wake_if_needed()
        if accepted != len(entries):
            self._warn_queue_drop(log_type)
            return False
        return True

    async def add(self, log_type: str, entry: dict, bot_qq: str = '', durable: bool = False):
        """添加日志条目；关键事件可要求在返回前确认 SQLite 已提交。"""
        accepted = self.add_nowait(log_type, entry, bot_qq)
        if not accepted:
            return False
        if durable:
            await self.flush(log_type, bot_qq)
        return True

    async def add_many(self, log_type: str, entries: list[dict], bot_qq: str = '', durable: bool = False):
        """批量添加日志，供 QQ 原生历史同步使用。"""
        if durable and entries:
            await self.flush(log_type, bot_qq)
            # 热更新批次大小可能在两次 await 之间发生，步长和切片必须一致。
            batch_size = self._max_batch_size
            for offset in range(0, len(entries), batch_size):
                await finish_in_thread(
                    self._write_entries,
                    log_type,
                    str(bot_qq or ''),
                    entries[offset : offset + batch_size],
                )
            return True
        # 大批次快照和字节估算分段处理，避免持续占用主循环或阻塞其他日志线程。
        for offset in range(0, len(entries), _ENQUEUE_BATCH):
            if offset:
                await asyncio.sleep(0)
            batch = entries[offset : offset + _ENQUEUE_BATCH]
            if not self._enqueue(log_type, batch, bot_qq, remaining=len(entries) - offset - len(batch)):
                return False
        return True

    async def mark_recalled(self, bot_qq: str, message_id: str, *, group_id='', user_id='') -> int:
        """同一消息 ID 可出现在多个会话。缺少会话信息时只标记唯一匹配。"""
        if not message_id or str(message_id) == '0':
            return 0
        sql = "UPDATE log SET extra='recalled' WHERE "
        params: tuple[str, ...]
        if group_id:
            where, params = 'message_id=? AND group_id=?', (message_id, group_id)
        elif user_id:
            where, params = "message_id=? AND group_id='' AND user_id=?", (message_id, user_id)
        else:
            where, params = 'id=(SELECT MIN(id) FROM log WHERE message_id=? HAVING COUNT(*)=1)', (message_id,)
        return await self.execute('message', sql + where, params, bot_qq=bot_qq)

    async def execute(self, log_type: str, sql: str, params=None, bot_qq: str = '') -> int:
        """异步执行更新或删除操作。"""
        await self.flush(log_type, bot_qq)
        return await finish_in_thread(self._execute_sync, log_type, sql, params, bot_qq)

    def _execute_sync(self, log_type: str, sql: str, params=None, bot_qq: str = '') -> int:
        try:
            key = self._key(log_type, bot_qq)
            with self._connection(key) as conn, conn:
                cursor = conn.execute(sql, params or [])
                return cursor.rowcount
        except Exception as e:
            log.warning(f'执行写操作失败 [{log_type}]: {e}')
            return 0

    async def query(self, log_type: str, sql: str, params=None, bot_qq: str = '') -> list:
        """异步查询日志。"""
        # 面板读取前立即写出目标分库的待处理项，使最新历史无需等待定时写入。
        await self.flush(log_type, bot_qq)
        return await finish_in_thread(self._query_sync, log_type, sql, params, bot_qq)

    async def query_page(self, log_type: str, bot_ids: list[str], offset: int, size: int) -> tuple[list[dict], int]:
        """按时间倒序合并账号日志，只读取所请求页的消息正文。"""
        keys = list(dict.fromkeys(self._key(log_type, bot_qq) for bot_qq in bot_ids))
        await asyncio.gather(*(self.flush(*key) for key in keys))
        return await asyncio.to_thread(self._query_page_sync, keys, offset, size)

    def _query_page_sync(self, keys: list[tuple[str, str]], offset: int, size: int) -> tuple[list[dict], int]:
        with contextlib.ExitStack() as stack:
            databases = []
            total = 0
            for key in keys:
                try:
                    path = Path(self._database_path(key))
                    if not path.is_file():
                        continue
                    # 独立只读事务使计数和翻页看到相同的快照，不占用写入连接。
                    conn = stack.enter_context(contextlib.closing(sqlite3.connect(f'{path.absolute().as_uri()}?mode=ro', uri=True)))
                    conn.row_factory = sqlite3.Row
                    conn.execute('BEGIN')
                    count = conn.execute('SELECT COUNT(*) FROM log').fetchone()[0]
                    if count:
                        databases.append(conn)
                        total += count
                except (sqlite3.Error, OSError, ValueError) as error:
                    log.warning('读取日志分库失败 %s: %s', key, error)

            if offset >= total:
                return [], total
            if len(databases) == 1:
                rows = databases[0].execute('SELECT * FROM log ORDER BY timestamp DESC, id DESC LIMIT ? OFFSET ?', (size, offset))
                return [dict(row) for row in rows], total

            # 各库沿时间索引倒序扫描，归并时只保留每个分库的下一条索引记录。
            streams = [
                conn.execute('SELECT timestamp, id, ? AS db FROM log ORDER BY timestamp DESC, id DESC', (index,))
                for index, conn in enumerate(databases)
            ]
            ordered = heapq.merge(*streams, key=lambda row: (row['timestamp'] or '', row['id']), reverse=True)
            page = [
                dict(databases[row['db']].execute('SELECT * FROM log WHERE id = ?', (row['id'],)).fetchone())
                for row in islice(ordered, offset, offset + size)
            ]
            return page, total

    async def flush(self, log_type: str | None = None, bot_qq: str = '') -> None:
        """立即写出指定分库的待处理日志；不传类型时写出全部。"""
        with self._queue_lock:
            keys = tuple(self._queues) if log_type is None else (self._key(log_type, bot_qq),)
        if keys:
            results = await asyncio.gather(*(self._flush_key(key) for key in keys), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    async def _flush_key(self, key: tuple[str, str]) -> None:
        """分批写出开始刷新时已有的日志，不长期占用该分库的刷新锁。"""
        async with self._flush_lock(key):
            with self._queue_lock:
                queue = self._queues.get(key)
                remaining = len(queue) if queue else 0
            while remaining > 0:
                with self._queue_lock:
                    queue = self._queues.get(key)
                    if not queue:
                        return
                    batch_size = min(len(queue), remaining, self._max_batch_size)
                    entries = [row for row, _ in islice(queue, batch_size)]
                # 线程可能在调用者取消后仍然提交。提交成功再出队，失败保留原顺序。
                await finish_in_thread(self._commit_batch, key, entries)
                remaining -= len(entries)

    def _commit_batch(self, key: tuple[str, str], entries: list[dict]) -> None:
        self._write_entries(key[0], key[1], entries)
        with self._queue_lock:
            queue = self._queues[key]
            for _ in entries:
                self._queued_bytes -= queue.popleft()[1]
            self._queued_entries -= len(entries)
            if not queue:
                del self._queues[key]

    def _query_sync(self, log_type: str, sql: str, params=None, bot_qq: str = '') -> list:
        try:
            key = self._key(log_type, bot_qq)
            with self._connection(key) as conn:
                cursor = conn.execute(sql, params or [])
                return [dict(row) for row in cursor]
        except Exception as e:
            log.warning(f'查询日志失败 [{log_type}]: {e}')
            return []

    async def _flush_loop(self):
        retry = False
        while self._running:
            if retry:
                # 磁盘故障期间继续接收日志时，也不能因队列已满而连续重试。
                await asyncio.sleep(self._insert_interval)
            else:
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(self._insert_interval):
                        await self._flush_ready.wait()
            with self._queue_lock:
                self._wake_scheduled = False
                self._flush_ready.clear()
            try:
                await self._flush_all()
                retry = False
            except Exception as error:
                retry = True
                log.warning(f'定时写入日志失败，将在下次重试: {error}')

    async def _cleanup_loop(self):
        """定期执行日志保留清理，并回收 WAL 文件。"""
        while self._running:
            try:
                await self.cleanup()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning('日志清理失败: %s', error)
            await asyncio.sleep(86_400)

    async def _flush_all(self):
        await self.flush()

    def _write_entries(self, log_type: str, bot_qq: str, entries: list):
        key = self._key(log_type, bot_qq)
        with self._connection(key) as conn:
            statement = (
                'INSERT OR IGNORE INTO log ' if log_type == 'message' else 'INSERT INTO log '
            ) + """(timestamp, content, source, level, user_id, group_id, message_id, message_type, raw_data, extra)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
            try:
                conn.execute('BEGIN')
                timestamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                conn.executemany(
                    statement,
                    [
                        (
                            entry.get('timestamp', timestamp),
                            entry.get('content', ''),
                            entry.get('source', ''),
                            entry.get('level', 'INFO'),
                            entry.get('user_id', ''),
                            entry.get('group_id', ''),
                            entry.get('message_id', ''),
                            entry.get('message_type', ''),
                            entry.get('raw_data', ''),
                            entry.get('extra', ''),
                        )
                        for entry in entries
                    ],
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    async def cleanup(self):
        """异步清理过期日志。"""
        if self._retention_days <= 0:
            return
        await self.flush()
        await finish_in_thread(self._cleanup_sync)

    def _cleanup_sync(self):
        cutoff = (datetime.datetime.now() - datetime.timedelta(days=self._retention_days)).strftime('%Y-%m-%d %H:%M:%S')
        with self._connection_lock:
            keys = list(dict.fromkeys((*self._connections, *self._in_use)))
        active_paths = {os.path.realpath(self._database_path(key)) for key in keys}
        for key in keys:
            with self._connection(key) as conn:
                self._cleanup_connection(conn, cutoff, self._database_path(key))

        # 未在本次进程中打开的历史账号分库也必须遵守保留期限。
        for root, dirs, files in os.walk(self._base_dir):
            dirs[:] = [name for name in dirs if name != '__pycache__']
            for filename in files:
                if not filename.endswith('.db'):
                    continue
                path = os.path.realpath(os.path.join(root, filename))
                if path in active_paths:
                    continue
                try:
                    conn = sqlite3.connect(path, timeout=30)
                    try:
                        self._cleanup_connection(conn, cutoff, path)
                    finally:
                        conn.close()
                except Exception as error:
                    log.warning('清理历史日志失败 [%s]: %s', path, error)

    def _cleanup_connection(self, conn: sqlite3.Connection, cutoff: str, path: str) -> None:
        try:
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='log'").fetchone()
            if table is None:
                return
            while True:
                cursor = conn.execute(
                    'DELETE FROM log WHERE id IN '
                    '(SELECT id FROM log WHERE timestamp < ? LIMIT 5000)',
                    (cutoff,),
                )
                conn.commit()
                if cursor.rowcount < 5000:
                    break
            if self._wal_mode:
                conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except Exception as error:
            with contextlib.suppress(Exception):
                conn.rollback()
            log.warning('清理历史日志失败 [%s]: %s', path, error)
