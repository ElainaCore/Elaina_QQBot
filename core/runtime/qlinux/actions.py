"""QLinux OneBot 管理动作映射。"""

from __future__ import annotations


def admin_action(action: str, params: dict) -> tuple[str, dict]:
    """映射常用 OneBot 管理动作。"""
    group_id = int(params.get('group_id', 0) or 0)
    user_id = int(params.get('user_id', 0) or 0)
    if action == 'set_group_kick':
        return 'bot.group.kick', {
            'group_uin': group_id,
            'member_uin': user_id,
            'reject_add': bool(params.get('reject_add_request', False)),
            'reason': str(params.get('reason') or ''),
        }
    if action == 'set_group_ban':
        return 'bot.group.ban', {
            'group_uin': group_id,
            'member_uin': user_id,
            'duration': max(0, int(params.get('duration', 1800))),
        }
    if action == 'set_group_whole_ban':
        return 'bot.group.whole_ban', {'group_uin': group_id, 'enable': bool(params.get('enable', True))}
    if action == 'set_group_card':
        return 'bot.group.card', {'group_uin': group_id, 'member_uin': user_id, 'card': str(params.get('card') or '')}
    if action == 'set_group_special_title':
        return 'bot.group.special_title', {'group_uin': group_id, 'member_uin': user_id, 'title': str(params.get('special_title') or '')}
    if action == 'set_group_name':
        return 'bot.group.name', {'group_uin': group_id, 'name': str(params.get('group_name') or '')}
    if action == 'set_group_leave':
        return 'bot.group.leave', {'group_uin': group_id}
    if action == 'group_poke':
        return 'bot.group.poke', {'group_uin': group_id, 'member_uin': user_id}
    if action == 'friend_poke':
        return 'bot.friend.poke', {'user_uin': user_id}
    raise ValueError(f'QLinux 暂不支持动作: {action}')
