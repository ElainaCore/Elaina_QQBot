"""OneBot v11 请求和响应的统一契约。"""

from typing import Any


def action_ok(data: Any = None, **extra) -> dict[str, Any]:
    """构造标准成功响应。"""
    return {
        'status': 'ok',
        'retcode': 0,
        'data': data,
        'message': '',
        'wording': '',
        **extra,
    }


def action_failed(message: str, retcode: int = 1500, **extra) -> dict[str, Any]:
    """构造标准失败响应。

    失败响应绝不能返回 retcode=0：大量调用方只检查 retcode==0 判定成功，
    retcode=0 的 failed 会被误读成成功 (例如原生错误无数字码时的回落)。
    """
    text = str(message or 'OneBot 动作执行失败')
    try:
        code = int(retcode)
    except (TypeError, ValueError, OverflowError):
        code = 1500
    if code == 0:
        code = 1500
    return {
        'status': 'failed',
        'retcode': code,
        'data': None,
        'message': text,
        'wording': text,
        **extra,
    }


def normalize_action_response(response: Any, *, action: str = '') -> dict[str, Any]:
    """仅按 OneBot 顶层状态规范化响应。保留旧调用方的 action 关键字。"""
    if not isinstance(response, dict):
        return action_failed('机器人未连接或接口不可用', 1404)

    normalized = dict(response)
    # 本地桥直接返回动作数据，网络传输返回 OneBot 包装响应。
    if not any(key in normalized for key in ('status', 'retcode', 'data')):
        error_text = normalized.get('error') or normalized.get('error_message') or normalized.get('errMsg')
        if error_text:
            return action_failed(str(error_text), 1500)
        return action_ok(normalized)
    status = str(normalized.get('status') or '').strip().lower()
    default_code = {'async': 1, 'failed': 1500}.get(status, 0)
    try:
        retcode = int(normalized.get('retcode', default_code))
    except (TypeError, ValueError, OverflowError):
        retcode = 1500

    # OneBot 异步和限速调用仅确认已入队，尚不能记录为发送成功。
    if status == 'async' and retcode == 1:
        normalized['status'] = 'async'
        normalized['retcode'] = 1
    else:
        success = status in ('', 'ok') and retcode == 0
        normalized['status'] = 'ok' if success else 'failed'
        normalized['retcode'] = 0 if success else retcode or 1500
    normalized.setdefault('data', None)
    message = str(normalized.get('message') or normalized.get('wording') or '')
    normalized['message'] = message
    normalized['wording'] = str(normalized.get('wording') or message)
    return normalized


def action_succeeded(response: Any) -> bool:
    """判断规范化前后的动作结果是否成功。"""
    normalized = normalize_action_response(response)
    return normalized['status'] == 'ok' and normalized['retcode'] == 0
