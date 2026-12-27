"""数据库浏览器 — 查询/浏览/删除 (OneBot)"""

import asyncio
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from aiohttp import web

from core.foundation.archives import is_within
from core.foundation.tasks import finish_in_thread
from web.protocol import json_body, ok

log = logging.getLogger('ElainaQQ.web.database')

_app = None
_base_dir = ''
_READ_PATTERN = re.compile(r'^\s*(SELECT|PRAGMA|EXPLAIN|WITH)\b', re.IGNORECASE)
_QUERY_LIMIT = 1000


def _quote_identifier(value: str) -> str:
    """安全引用 SQLite 标识符。"""
    return '"' + str(value).replace('"', '""') + '"'


def set_context(app_instance, base_dir: str):
    global _app, _base_dir
    _app = app_instance
    _base_dir = base_dir


def _log_base_dir():
    from core.foundation.config import cfg

    log_dir = cfg.get('settings', 'logging.dir', 'log')
    return os.path.join(_base_dir, 'data', log_dir)


def _find_databases():
    base = _log_base_dir()
    result: list[dict] = []
    if not os.path.isdir(base):
        return result
    _collect(result, base, '')
    for sub in sorted(os.listdir(base)):
        sp = os.path.join(base, sub)
        if os.path.isdir(sp):
            _collect(result, sp, sub)
    return result


def _collect(result, directory, label):
    for f in sorted(os.listdir(directory)):
        fpath = os.path.join(directory, f)
        if f.endswith('.db') and os.path.isfile(fpath):
            result.append(
                {
                    'bot_qq': label or 'log',
                    'label': label or '全局日志',
                    'name': f,
                    'path': fpath.replace('\\', '/'),
                    'size': os.path.getsize(fpath),
                    'date': label if re.match(r'^\d{4}-\d{2}-\d{2}$', label) else '',
                }
            )


def _validate_db_path(db_path):
    base = os.path.abspath(_log_base_dir())
    abs_path = os.path.abspath(db_path)
    if not is_within(base, abs_path) or not abs_path.endswith('.db') or not os.path.isfile(abs_path):
        return False, ''
    return True, abs_path


def _open(db_path, readonly=True):
    if readonly:
        conn = sqlite3.connect(f'{Path(db_path).absolute().as_uri()}?mode=ro', uri=True, timeout=30)
    else:
        conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.text_factory = lambda b: b.decode('utf-8', errors='replace')
    return conn


def _list_tables(db_path: str) -> list[dict]:
    with closing(_open(db_path)) as conn:
        tables = []
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
            name = row['name']
            quoted = _quote_identifier(name)
            count = conn.execute(f'SELECT COUNT(*) AS c FROM {quoted}').fetchone()['c']
            columns = [
                {'name': column['name'], 'type': column['type'], 'notnull': bool(column['notnull']), 'pk': bool(column['pk'])}
                for column in conn.execute(f'PRAGMA table_info({quoted})')
            ]
            tables.append({'name': name, 'count': count, 'columns': columns})
        return tables


def _query_table(db_path: str, table: str, order_clause: str, page_size: int, offset: int):
    with closing(_open(db_path)) as conn:
        quoted = _quote_identifier(table)
        total = conn.execute(f'SELECT COUNT(*) AS c FROM {quoted}').fetchone()['c']
        rows = conn.execute(
            f'SELECT rowid AS _rowid, * FROM {quoted} {order_clause} LIMIT ? OFFSET ?',
            (page_size, offset),
        ).fetchall()
        data = [dict(row) for row in rows]
        columns = [{'name': column['name'], 'type': column['type']} for column in conn.execute(f'PRAGMA table_info({quoted})')]
        return data, columns, total


def _execute_sql(db_path: str, sql: str, is_read: bool):
    with closing(_open(db_path, readonly=is_read)) as conn:
        statements = [statement.strip() for statement in sql.split(';') if statement.strip()]
        if len(statements) > 1 and not is_read:
            conn.executescript(sql)
            conn.commit()
            return {'message': f'已执行 {len(statements)} 条语句', 'affected': -1}
        cursor = conn.execute(sql)
        if is_read:
            # 从结果集限制返回行数，避免改写 PRAGMA、尾注释或已有 LIMIT 的语句。
            rows = cursor.fetchmany(_QUERY_LIMIT + 1)
            columns = [{'name': description[0], 'type': ''} for description in cursor.description] if cursor.description else []
            data = [dict(row) for row in rows[:_QUERY_LIMIT]]
            return {'data': data, 'columns': columns, 'total': len(data), 'truncated': len(rows) > _QUERY_LIMIT}
        affected = cursor.rowcount
        conn.commit()
        return {'message': f'执行成功, 影响 {affected} 行', 'affected': affected}


def _delete_rows(db_path: str, table: str, rowids: list[int]) -> int:
    with closing(_open(db_path, readonly=False)) as conn:
        placeholders = ','.join('?' * len(rowids))
        cursor = conn.execute(f'DELETE FROM {_quote_identifier(table)} WHERE rowid IN ({placeholders})', rowids)
        conn.commit()
        return cursor.rowcount


async def handle_list_databases(request: web.Request):
    databases = await asyncio.to_thread(_find_databases)
    return web.json_response({'success': True, 'databases': databases})


async def handle_list_tables(request: web.Request):
    body = await json_body(request)
    db_path = body.get('path', '')
    if not db_path:
        return web.json_response({'success': False, 'message': '缺少 path'}, status=400)
    valid, abs_path = await asyncio.to_thread(_validate_db_path, db_path)
    if not valid:
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)
    try:
        tables = await asyncio.to_thread(_list_tables, abs_path)
        return web.json_response({'success': True, 'tables': tables})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)


async def handle_query_table(request: web.Request):
    body = await json_body(request)
    db_path = body.get('path', '')
    table = body.get('table', '')
    page = max(1, int(body.get('page', 1)))
    page_size = min(200, max(1, int(body.get('page_size', 50))))
    order_by = body.get('order_by', '')
    order_dir = body.get('order_dir', 'DESC')

    if not db_path or not table:
        return web.json_response({'success': False, 'message': '缺少参数'}, status=400)
    valid, abs_path = await asyncio.to_thread(_validate_db_path, db_path)
    if not valid:
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)
    if not re.match(r'^[\w]+$', table):
        return web.json_response({'success': False, 'message': '无效表名'}, status=400)
    if order_dir.upper() not in ('ASC', 'DESC'):
        order_dir = 'DESC'

    try:
        order_clause = f'ORDER BY "{order_by}" {order_dir}' if order_by and re.match(r'^[\w]+$', order_by) else 'ORDER BY rowid DESC'
        offset = (page - 1) * page_size
        data, columns, total = await asyncio.to_thread(_query_table, abs_path, table, order_clause, page_size, offset)
        return await asyncio.to_thread(ok, data, columns=columns, total=total, page=page, page_size=page_size)
    except Exception as e:
        log.warning(f'查询表失败: {e}')
        return web.json_response({'success': False, 'message': str(e)}, status=500)


async def handle_execute_sql(request: web.Request):
    body = await json_body(request)
    db_path = body.get('path', '')
    sql = (body.get('sql', '') or '').strip()
    if not db_path or not sql:
        return web.json_response({'success': False, 'message': '缺少参数'}, status=400)
    valid, abs_path = await asyncio.to_thread(_validate_db_path, db_path)
    if not valid:
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)

    is_read = _READ_PATTERN.match(sql)
    try:
        run = asyncio.to_thread if is_read else finish_in_thread
        result = await run(_execute_sql, abs_path, sql, bool(is_read))
        return await asyncio.to_thread(ok, **result)
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=400)


async def handle_delete_rows(request: web.Request):
    body = await json_body(request)
    db_path = body.get('path', '')
    table = body.get('table', '')
    rowids = body.get('rowids', [])
    if not db_path or not table or not rowids:
        return web.json_response({'success': False, 'message': '缺少参数 (path/table/rowids)'}, status=400)
    if not re.match(r'^[\w]+$', table):
        return web.json_response({'success': False, 'message': '无效表名'}, status=400)
    if not isinstance(rowids, list) or not all(isinstance(r, int) for r in rowids):
        return web.json_response({'success': False, 'message': 'rowids 必须是整数数组'}, status=400)
    valid, abs_path = await asyncio.to_thread(_validate_db_path, db_path)
    if not valid:
        return web.json_response({'success': False, 'message': '无效路径'}, status=403)
    try:
        deleted = await finish_in_thread(_delete_rows, abs_path, table, rowids)
        return web.json_response({'success': True, 'deleted': deleted})
    except Exception as e:
        return web.json_response({'success': False, 'message': str(e)}, status=500)
