"""OneBot v11 API 调用封装 (含常见扩展动作; 未封装的动作可直接用 call_api)"""

import asyncio
import logging
from typing import Any, TypedDict, Unpack

from core.protocols.onebot.context import (
    ApiCallRequest,
    api_call_source,  # noqa: F401
    api_interceptors,
    bypass_api_interceptors,  # noqa: F401
    current_self_id,
    current_source,
    get_adapter,
    interceptors_bypassed,
    routed_self_id,
    set_adapter,  # noqa: F401
    set_api_interceptors,  # noqa: F401
    set_main_loop,  # noqa: F401
)
from core.protocols.onebot.contract import normalize_int
from core.protocols.onebot.identity import explicit_message_sequence
from core.protocols.onebot.inline_keyboard import (
    GROUP_MESSAGE_COMMAND,
    build_group_message_request,
    extract_inline_keyboard_buttons,
)
from core.protocols.onebot.message import normalize_action_request, resolve_send_message_type
from core.protocols.onebot.protocol import action_failed, normalize_action_response

logger = logging.getLogger('ElainaQQ.onebot.api')

# 常用 OneBot v11 与 QQ 动作；call_api 不设白名单，新增动作无需升级框架即可调用。
SUPPORTED_ACTIONS = frozenset(
    {
        '.get_word_slices',
        '.handle_quick_operation',
        '.ocr_image',
        'ArkShareGroup',
        'ArkSharePeer',
        '_del_group_notice',
        '_get_group_notice',
        '_get_model_show',
        '_mark_all_as_read',
        '_send_group_notice',
        '_set_model_show',
        'add_custom_face',
        'bot_exit',
        'can_send_image',
        'can_send_record',
        'cancel_group_album_media_like',
        'cancel_group_todo',
        'cancel_online_file',
        'check_url_safely',
        'clean_cache',
        'clean_stream_temp_file',
        'click_inline_keyboard_button',
        'complete_group_todo',
        'create_collection',
        'create_flash_task',
        'create_group_file_folder',
        'del_group_album_media',
        'delete_custom_face',
        'delete_essence_msg',
        'delete_friend',
        'delete_group_file',
        'delete_group_folder',
        'delete_msg',
        'delete_qzone_msg',
        'do_group_album_comment',
        'download_file',
        'download_file_image_stream',
        'download_file_record_stream',
        'download_file_stream',
        'download_fileset',
        'fetch_custom_face',
        'fetch_custom_face_detail',
        'fetch_emoji_like',
        'fetch_ptt_text',
        'forward_friend_single_msg',
        'forward_group_single_msg',
        'friend_poke',
        'get_ai_characters',
        'get_ai_record',
        'get_clientkey',
        'get_collection_list',
        'get_cookies',
        'get_credentials',
        'get_csrf_token',
        'get_doubt_friends_add_request',
        'get_emoji_likes',
        'get_essence_msg_list',
        'get_file',
        'get_fileset_id',
        'get_fileset_info',
        'get_flash_file_list',
        'get_flash_file_url',
        'get_forward_msg',
        'get_friend_list',
        'get_friend_msg_history',
        'get_friends_with_category',
        'get_group_album_media_list',
        'get_group_at_all_remain',
        'get_group_detail_info',
        'get_group_file_system_info',
        'get_group_file_url',
        'get_group_files_by_folder',
        'get_group_honor_info',
        'get_group_ignore_add_request',
        'get_group_ignored_notifies',
        'get_group_info',
        'get_group_info_ex',
        'get_group_list',
        'get_group_member_info',
        'get_group_member_list',
        'get_group_msg_history',
        'get_group_notice',
        'get_group_root_files',
        'get_group_share_link',
        'get_group_shut_list',
        'get_group_signed_list',
        'get_group_system_msg',
        'get_guild_list',
        'get_guild_service_profile',
        'get_image',
        'get_login_info',
        'get_mini_app_ark',
        'get_model_show',
        'get_msg',
        'get_online_clients',
        'get_online_file_msg',
        'get_packet_status',
        'get_private_file_url',
        'get_profile_like',
        'get_qun_album_list',
        'get_recent_contact',
        'get_record',
        'get_rkey',
        'get_rkey_server',
        'get_robot_uin_range',
        'get_share_link',
        'get_status',
        'get_stranger_info',
        'get_unidirectional_friend_list',
        'get_user_status',
        'get_version_info',
        'group_poke',
        'mark_all_as_read',
        'mark_group_msg_as_read',
        'mark_msg_as_read',
        'mark_private_msg_as_read',
        'move_group_file',
        'nc_get_packet_status',
        'nc_get_rkey',
        'nc_get_user_status',
        'ocr_image',
        'receive_online_file',
        'refuse_online_file',
        'rename_group_file',
        'scan_red_packet_history',
        'send_ark_share',
        'send_flash_msg',
        'send_forward_msg',
        'send_group_ai_record',
        'send_group_ark_share',
        'send_group_forward_msg',
        'send_group_msg',
        'send_group_notice',
        'send_group_sign',
        'send_like',
        'send_msg',
        'send_online_file',
        'send_online_folder',
        'send_packet',
        'send_poke',
        'send_private_forward_msg',
        'send_private_msg',
        'send_qzone_msg',
        'set_custom_face_desc',
        'set_diy_online_status',
        'set_doubt_friends_add_request',
        'set_essence_msg',
        'set_friend_add_request',
        'set_friend_remark',
        'set_group_add_option',
        'set_group_add_request',
        'set_group_admin',
        'set_group_album_media_like',
        'set_group_ban',
        'set_group_card',
        'set_group_kick',
        'set_group_kick_members',
        'set_group_leave',
        'set_group_member_invite_policy',
        'set_group_member_permissions',
        'set_group_name',
        'set_group_new_member_history_visibility',
        'set_group_portrait',
        'set_group_remark',
        'set_group_robot_add_option',
        'set_group_search',
        'set_group_sign',
        'set_group_special_title',
        'set_group_todo',
        'set_group_whole_ban',
        'set_input_status',
        'set_model_show',
        'set_msg_emoji_like',
        'set_online_status',
        'set_qq_avatar',
        'set_qq_profile',
        'set_restart',
        'set_self_longnick',
        'test_download_stream',
        'trans_group_file',
        'translate_en2zh',
        'upload_file_stream',
        'upload_group_file',
        'upload_image_to_qun_album',
        'upload_images_to_qun_album',
        'upload_private_file',
        'upload_video_to_qun_album',
    }
)


def get_supported_actions() -> list[str]:
    """返回已登记的标准动作与扩展动作清单。"""
    return sorted(SUPPORTED_ACTIONS)


class _RouteOptions(TypedDict, total=False):
    self_id: str | int | None
    _self_id: str | int | None


class OneBotAPI:
    """OneBot v11 API (内置常见扩展动作封装)"""

    def __init__(self, adapter=None):
        self._adapter = adapter or get_adapter()

    @staticmethod
    def supported_actions() -> list[str]:
        return get_supported_actions()

    def connected_self_ids(self) -> list[str]:
        """返回适配器统一维护的可调用账号。"""
        if self._adapter is None:
            return []
        selector = getattr(self._adapter, 'connected_self_ids', None)
        if callable(selector):
            return list(selector())
        return []

    def select_self_id(self, preferred: str | None = None) -> str:
        """按统一 OneBot 路由选择账号；多账号时不会随机串线。"""
        if self._adapter is None:
            return ''
        selector = getattr(self._adapter, 'select_self_id', None)
        if callable(selector):
            return str(selector(preferred) or '')
        requested = str(preferred or '').strip()
        return requested if requested in self.connected_self_ids() else ''

    def bot_accounts(self) -> list[dict[str, Any]]:
        """返回渠道无关的机器人目录，供 Web 与插件面板使用。"""
        if self._adapter is None:
            return []
        provider = getattr(self._adapter, 'bot_accounts', None)
        return list(provider()) if callable(provider) else []

    async def call_api(
        self,
        action: str,
        params: dict | None = None,
        self_id: str | int | None = None,
        *,
        _self_id: str | int | None = None,
    ) -> dict | None:
        """通过指定账号的 OneBot WebSocket/HTTP 连接调用任意 action。"""
        params = dict(params or {})
        route_id = params.pop('self_id', None)
        legacy_id = params.pop('_self_id', None)
        if not self._adapter:
            return action_failed('OneBot 适配器未初始化', 1500)
        requested_action = str(action or '').strip()
        try:
            # event.call_api 显式绑定当前账号，不能被动作参数中的旧路由字段改写。
            if self_id is not None and str(self_id).strip():
                route_id = legacy_id = None
            account: str = self._adapter.resolve_action_self_id(self_id, _self_id, route_id, legacy_id, fallback=current_self_id())
            action, params = normalize_action_request(requested_action, params)
        except ValueError as error:
            return action_failed(str(error), 1400)
        source_plugin, source_context = current_source()
        local_actions = getattr(self._adapter, 'local_actions', {})
        request = ApiCallRequest(
            action=action,
            action_suffix=requested_action[len(action):].lower(),
            params=params,
            self_id=account,
            source_plugin=source_plugin,
            context=dict(source_context),
            local=account in local_actions,
        )
        interceptors = api_interceptors()
        with routed_self_id(account):
            if interceptors and not interceptors_bypassed():
                result = await self._run_api_interceptors(request, interceptors, 0)
            else:
                result = await self._call_transport(request)
        return normalize_action_response(result, action=action)

    async def _run_api_interceptors(self, request: ApiCallRequest, interceptors: tuple, index: int):
        # 同一次调用使用同一份链快照。热重载不会改变 call_next() 的位置。
        while index < len(interceptors):
            interceptor = interceptors[index]
            if self._adapter.allows_self_id(interceptor.get('_allowed_bots'), str(request.self_id or '')):
                break
            index += 1
        else:
            return await self._call_transport(request)

        advanced = False
        entry_account, entry_local = request.self_id, request.local

        async def call_next():
            nonlocal advanced
            if advanced:
                raise RuntimeError('同一个 API 中间件不能重复调用 call_next()')
            advanced = True
            # 只在进入下一层时提交改写。清空目标不能触发唯一在线账号兜底。
            try:
                if request.self_id is None or not str(request.self_id).strip():
                    return action_failed('无法确定目标机器人 self_id', 1400)
                try:
                    target = self._adapter.resolve_action_self_id(request.self_id)
                except ValueError as error:
                    return action_failed(str(error), 1400)
                request.self_id = target
                request.local = target in getattr(self._adapter, 'local_actions', {})
                with routed_self_id(target):
                    return await self._run_api_interceptors(request, interceptors, index + 1)
            finally:
                request.self_id, request.local = entry_account, entry_local

        try:
            from core.plugins.context import plugin_scope

            with plugin_scope(interceptor['_context']):
                configured_timeout = interceptor.get('timeout')
                timeout = 30.0 if configured_timeout is None else float(configured_timeout)
                if timeout <= 0:
                    return await interceptor['func'](request, call_next)
                async with asyncio.timeout(timeout):
                    return await interceptor['func'](request, call_next)
        except TimeoutError:
            logger.error(
                '插件出站 API 中间件超时: %s (%s)',
                interceptor.get('_plugin', '?'),
                request.action,
            )
        except Exception:
            logger.exception(
                '插件出站 API 中间件异常: %s (%s)',
                interceptor.get('_plugin', '?'),
                request.action,
            )
        if advanced:
            return None
        # 失败的中间件尚未调用下一层，丢弃未完成的账号切换。
        request.self_id, request.local = entry_account, entry_local
        return await call_next()

    async def _call_transport(self, request: ApiCallRequest) -> dict:
        """选择唯一可用传输，并统一响应与调用后处理。"""
        action = request.action
        params = request.params
        self_id = request.self_id
        if not self_id:
            return action_failed('无法确定目标机器人 self_id', 1400)
        wire_action = action + request.action_suffix
        response = None
        try:
            if request.local and request.action_suffix == '_rate_limited':
                response = action_failed('当前本地渠道未实现 OneBot 限速队列', 1405)
            else:
                response = await self._adapter.call_local_action(action, params, self_id)
            if response is None:
                ws = self._adapter.get_bot_ws(self_id)
                if ws is not None:
                    response = await self._adapter.call_ws_action(ws, wire_action, params)
                elif getattr(self._adapter, 'http_clients', None):
                    response = await self._adapter.http_call_action(wire_action, params, self_id)
                else:
                    logger.debug('API 未调用: 机器人未连接 (%s, self_id=%s)', action, self_id or '-')
                # 本地桥允许直接返回数据，网络回包至少要携带一个明确的状态字段。
                if isinstance(response, dict) and not str(response.get('status') or '').strip() and response.get('retcode') is None:
                    response = action_failed(str(response.get('message') or response.get('wording') or response.get('error') or 'OneBot 接口响应缺少状态字段'))
        except TimeoutError:
            logger.warning('API 超时: %s', action)
            response = action_failed('OneBot 接口响应超时', 1500)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            logger.debug('API 连接已断开: %s', action)
            response = action_failed('OneBot 连接已断开', 1500)
        except Exception as e:
            logger.error('API 错误: %s - %s', action, e)
            response = action_failed(str(e), 1500)

        normalized = normalize_action_response(response, action=action)
        handler = getattr(self._adapter, 'action_result_handler', None)
        if handler is not None:
            try:
                await handler(str(self_id or ''), action, params, normalized)
            except Exception:
                logger.exception('OneBot 动作后处理失败: %s', action)
        return normalized

    def __getattr__(self, name):
        """将任意 OneBot action 暴露为异步方法，兼容未预先封装的扩展接口。"""
        if name.startswith('_'):
            raise AttributeError(name)

        async def action_method(**params):
            return await self.call_api(name, params)

        return action_method

    async def send_group_msg(self, group_id, message, **kwargs) -> dict | None:
        return await self.call_api('send_group_msg', {'group_id': int(group_id), 'message': message, **kwargs})

    async def send_private_msg(self, user_id, message, **kwargs) -> dict | None:
        return await self.call_api('send_private_msg', {'user_id': int(user_id), 'message': message, **kwargs})

    async def send_msg(self, message_type: str | None = None, target_id=None, message=None, **kwargs) -> dict | None:
        """支持标准 user_id/group_id 关键字和旧版 (message_type, target_id, message)。"""
        params = {'message_type': message_type, 'message': message, **kwargs}
        if message is None:
            return action_failed('send_msg 缺少 message', 1400)
        if target_id is not None:
            kind = resolve_send_message_type('send_msg', params)
            key = 'group_id' if kind == 'group' else 'user_id'
            if key in params and str(params[key]) != str(target_id):
                return action_failed(f'target_id 与 {key} 不一致', 1400)
            try:
                params[key] = int(target_id)
            except (TypeError, ValueError, OverflowError):
                return action_failed('target_id 必须是整数', 1400)
        return await self.call_api('send_msg', params)

    async def delete_msg(self, message_id, **kwargs) -> dict | None:
        return await self.call_api('delete_msg', {'message_id': int(message_id), **kwargs})

    async def get_msg(self, message_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_msg', {'message_id': int(message_id)}, **route)

    async def get_inline_keyboard_buttons(
        self,
        group_id,
        message_id,
        real_seq=None,
        bot_appid='',
        self_id=None,
        *,
        _self_id=None,
    ) -> list[dict[str, str]]:
        """通过原始 protobuf 读取群消息中的官方机器人键盘。"""
        if self._adapter is None:
            return []
        # 两步查询固定使用同一账号，避免等待 get_msg 时唯一在线账号发生变化。
        try:
            self_id = self._adapter.resolve_action_self_id(self_id, _self_id, fallback=current_self_id())
        except ValueError:
            return []
        detail = await self.call_api('get_msg', {'message_id': message_id}, self_id=self_id)
        data = detail.get('data') if isinstance(detail, dict) else None
        if not isinstance(data, dict):
            data = detail if isinstance(detail, dict) else {}
        sequence = normalize_int(real_seq) or explicit_message_sequence(data)
        embedded = data.get('_inline_keyboard')
        if isinstance(embedded, list) and embedded:
            result = [dict(item) for item in embedded if isinstance(item, dict)]
            if sequence:
                for item in result:
                    item.setdefault('msg_seq', str(sequence))
                    item.setdefault('message_seq', str(sequence))
                    item.setdefault('real_seq', str(sequence))
            return result
        if not sequence:
            return []
        try:
            packet = build_group_message_request(group_id, sequence)
        except (TypeError, ValueError):
            return []
        response = await self.call_api('send_packet', {
            'cmd': GROUP_MESSAGE_COMMAND,
            'data': packet,
        }, self_id=self_id)
        if not isinstance(response, dict):
            raise RuntimeError('send_packet 未返回 OneBot 响应')
        if response.get('status') == 'failed':
            raise RuntimeError(
                str(response.get('message') or response.get('wording') or 'send_packet 读取消息 PB 失败')
            )
        result = extract_inline_keyboard_buttons(response, bot_appid=str(bot_appid or ''))
        for item in result:
            item.setdefault('msg_seq', str(sequence))
            item.setdefault('message_seq', str(sequence))
            item.setdefault('real_seq', str(sequence))
        return result

    async def get_login_info(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_login_info', **route)

    async def get_stranger_info(self, user_id, **kwargs) -> dict | None:
        return await self.call_api('get_stranger_info', {'user_id': int(user_id), **kwargs})

    async def get_friend_list(self, no_cache=False, **kwargs) -> dict | None:
        return await self.call_api('get_friend_list', {'no_cache': no_cache, **kwargs})

    async def get_group_list(self, no_cache=False, **kwargs) -> dict | None:
        return await self.call_api('get_group_list', {'no_cache': no_cache, **kwargs})

    async def get_group_info(self, group_id, **kwargs) -> dict | None:
        return await self.call_api('get_group_info', {'group_id': int(group_id), **kwargs})

    async def get_group_member_list(self, group_id, no_cache=False, **kwargs) -> dict | None:
        return await self.call_api('get_group_member_list', {'group_id': int(group_id), 'no_cache': no_cache, **kwargs})

    async def get_group_member_info(self, group_id, user_id, no_cache=True, **kwargs) -> dict | None:
        return await self.call_api(
            'get_group_member_info',
            {'group_id': int(group_id), 'user_id': int(user_id), 'no_cache': no_cache, **kwargs},
        )

    async def set_group_kick(self, group_id, user_id, reject_add=False, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_kick', {'group_id': int(group_id), 'user_id': int(user_id), 'reject_add_request': reject_add}, **route)

    async def set_group_ban(self, group_id, user_id, duration=1800, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_ban', {'group_id': int(group_id), 'user_id': int(user_id), 'duration': duration}, **route)

    async def set_group_whole_ban(self, group_id, enable=True, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_whole_ban', {'group_id': int(group_id), 'enable': enable}, **route)

    async def set_friend_add_request(self, flag, approve=True, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_friend_add_request', {'flag': flag, 'approve': approve}, **route)

    async def set_group_add_request(self, flag, sub_type, approve=True, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_add_request', {'flag': flag, 'sub_type': sub_type, 'approve': approve}, **route)

    # ── 消息扩展 ──
    async def send_forward_msg(self, messages, **kwargs) -> dict | None:
        return await self.call_api('send_forward_msg', {'messages': messages, **kwargs})

    async def send_group_forward_msg(self, group_id, messages, **kwargs) -> dict | None:
        return await self.call_api('send_group_forward_msg', {'group_id': int(group_id), 'messages': messages, **kwargs})

    async def send_private_forward_msg(self, user_id, messages, **kwargs) -> dict | None:
        return await self.call_api('send_private_forward_msg', {'user_id': int(user_id), 'messages': messages, **kwargs})

    async def get_forward_msg(self, message_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_forward_msg', {'message_id': message_id}, **route)

    async def get_group_msg_history(self, group_id, message_seq=0, count=20, reverse_order=False, **kwargs) -> dict | None:
        return await self.call_api(
            'get_group_msg_history',
            {'group_id': int(group_id), 'message_seq': message_seq, 'count': count, 'reverseOrder': reverse_order, **kwargs},
        )

    async def get_friend_msg_history(self, user_id, message_seq=0, count=20, reverse_order=False, **kwargs) -> dict | None:
        return await self.call_api(
            'get_friend_msg_history',
            {'user_id': int(user_id), 'message_seq': message_seq, 'count': count, 'reverseOrder': reverse_order, **kwargs},
        )

    async def mark_group_msg_as_read(self, group_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('mark_group_msg_as_read', {'group_id': int(group_id)}, **route)

    async def mark_private_msg_as_read(self, user_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('mark_private_msg_as_read', {'user_id': int(user_id)}, **route)

    async def set_msg_emoji_like(self, message_id, emoji_id, enable=True, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_msg_emoji_like', {'message_id': message_id, 'emoji_id': str(emoji_id), 'set': enable}, **route)

    async def send_poke(self, user_id, group_id=None, **route: Unpack[_RouteOptions]) -> dict | None:
        params = {'user_id': int(user_id)}
        if group_id is not None:
            params['group_id'] = int(group_id)
        return await self.call_api('send_poke', params, **route)

    # ── 群组扩展 ──
    async def set_group_card(self, group_id, user_id, card='', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_card', {'group_id': int(group_id), 'user_id': int(user_id), 'card': card}, **route)

    async def set_group_name(self, group_id, group_name, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_name', {'group_id': int(group_id), 'group_name': group_name}, **route)

    async def set_group_admin(self, group_id, user_id, enable=True, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_admin', {'group_id': int(group_id), 'user_id': int(user_id), 'enable': enable}, **route)

    async def set_group_special_title(self, group_id, user_id, special_title='', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_special_title', {'group_id': int(group_id), 'user_id': int(user_id), 'special_title': special_title}, **route)

    async def set_group_leave(self, group_id, is_dismiss=False, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_leave', {'group_id': int(group_id), 'is_dismiss': is_dismiss}, **route)

    async def set_group_portrait(self, group_id, file, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_portrait', {'group_id': int(group_id), 'file': file}, **route)

    async def set_group_sign(self, group_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_group_sign', {'group_id': int(group_id)}, **route)

    async def get_group_honor_info(self, group_id, honor_type='all', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_group_honor_info', {'group_id': int(group_id), 'type': honor_type}, **route)

    async def get_group_at_all_remain(self, group_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_group_at_all_remain', {'group_id': int(group_id)}, **route)

    async def get_group_system_msg(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_group_system_msg', **route)

    async def get_essence_msg_list(self, group_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_essence_msg_list', {'group_id': int(group_id)}, **route)

    async def set_essence_msg(self, message_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_essence_msg', {'message_id': int(message_id)}, **route)

    async def delete_essence_msg(self, message_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('delete_essence_msg', {'message_id': int(message_id)}, **route)

    # ── 用户扩展 ──
    async def send_like(self, user_id, times=1, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('send_like', {'user_id': int(user_id), 'times': int(times)}, **route)

    async def delete_friend(self, user_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('delete_friend', {'user_id': int(user_id)}, **route)

    async def set_qq_avatar(self, file, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('set_qq_avatar', {'file': file}, **route)

    async def set_qq_profile(self, **kwargs) -> dict | None:
        return await self.call_api('set_qq_profile', kwargs)

    async def get_unidirectional_friend_list(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_unidirectional_friend_list', **route)

    async def ocr_image(self, image, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('ocr_image', {'image': image}, **route)

    # ── 系统扩展 ──
    async def get_version_info(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_version_info', **route)

    async def get_status(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_status', **route)

    async def can_send_image(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('can_send_image', **route)

    async def can_send_record(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('can_send_record', **route)

    async def get_cookies(self, domain='qun.qq.com', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_cookies', {'domain': domain}, **route)

    async def get_csrf_token(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_csrf_token', **route)

    async def get_credentials(self, domain='qun.qq.com', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_credentials', {'domain': domain}, **route)

    async def clean_cache(self, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('clean_cache', **route)

    # ── 文件扩展 ──
    async def upload_group_file(self, group_id, file, name, folder='', **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('upload_group_file', {'group_id': int(group_id), 'file': file, 'name': name, 'folder': folder}, **route)

    async def upload_private_file(self, user_id, file, name, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('upload_private_file', {'user_id': int(user_id), 'file': file, 'name': name}, **route)

    async def get_group_root_files(self, group_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_group_root_files', {'group_id': int(group_id)}, **route)

    async def get_group_files_by_folder(self, group_id, folder_id, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('get_group_files_by_folder', {'group_id': int(group_id), 'folder_id': folder_id}, **route)

    async def get_group_file_url(self, group_id, file_id, busid=None, **route: Unpack[_RouteOptions]) -> dict | None:
        params = {'group_id': int(group_id), 'file_id': file_id}
        if busid is not None:
            params['busid'] = busid
        return await self.call_api('get_group_file_url', params, **route)

    async def delete_group_file(self, group_id, file_id, busid=None, **route: Unpack[_RouteOptions]) -> dict | None:
        params = {'group_id': int(group_id), 'file_id': file_id}
        if busid is not None:
            params['busid'] = busid
        return await self.call_api('delete_group_file', params, **route)

    async def create_group_file_folder(self, group_id, name, **route: Unpack[_RouteOptions]) -> dict | None:
        return await self.call_api('create_group_file_folder', {'group_id': int(group_id), 'name': name}, **route)


def get_api() -> OneBotAPI:
    return OneBotAPI(get_adapter())
