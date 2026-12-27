# OneBot v11 API

本文档只记录框架统一后的调用边界；动作最终是否可用取决于目标账号、权限和底层实现。

## 获取 API

```python
from core.plugins import get_api

api = get_api()
result = await api.get_login_info(self_id='10001')
```

也可以使用通用调用或动态方法：

```python
await api.call_api('get_group_info', {'group_id': 123456}, self_id='10001')
await api.get_group_info(group_id=123456, self_id='10001')
```

## 账号路由

`self_id` 选择顺序为：显式参数、当前事件账号、唯一可确定账号；多账号且无法确定时拒绝随机路由。

四种渠道都使用同一动作入口：

```text
内置 QQ / QQ 注入 / OneBot / Lagrange
              -> OneBotAPI -> 本地动作或网络传输
```

事件中的 `event.reply()` 和 `event.call_api()` 自动携带当前 `self_id`。

封装方法、动态扩展方法和 `call_api` 共用账号解析规则。`None` 和空白字符串视为未指定，兼容字段 `_self_id` 仍有效。两个字段指向不同账号时返回 `1400`，指向同一账号的别名可混用。直接调用 `call_api` 时，非空的显式参数 `self_id` 优先于 `params` 内的账号字段。

API 中间件可在调用 `call_next()` 前改写 `request.self_id`。下游中间件、嵌套调用和最终发送都使用重新解析的账号。返回或抛出异常后，调用方恢复原有账号上下文。把已选账号清空会返回 `1400`。

面板发送和撤回消息时可用 `bot_qq` 或 `self_id` 指定账号。账号不在线、字段冲突或多账号在线却未指定账号时，接口返回 HTTP 400。仅有一个可确定的在线账号时可省略。

在 `config/connections.yaml` 中，`http_client` 可以通过 `self_id` 指定目标账号。兼容字段 `bot_id` 和 `uin` 在面板保存时会统一写为 `self_id`。未指定账号时，框架使用连接名称作为账号标识。

正向和反向 WebSocket 只接受原连接上对应 `echo` 的回包。发送请求和等待回包共用 30 秒超时，正向连接的登录探测共用 10 秒。接口超时或连接断开时，调用返回失败响应。调用方主动取消任务时会收到 `asyncio.CancelledError`。发送超时不能证明对端未执行动作，重试发消息前请确认结果。

反向 WebSocket 和 HTTP 上报可以在主端口配置独立路径。路径末尾的斜杠可省略，已有的面板、插件和健康检查路由优先。同一反向入口可以接入多个账号，连接状态的 `self_ids` 列出该入口下的在线账号，`self_id` 保留首个账号以兼容旧版面板。正反向 WebSocket 单条入站消息上限均为 32 MiB。

## 发送目标

```python
await api.send_msg(group_id=123456, message='群消息', self_id='10001')
await api.send_msg('group', 123456, '原有位置参数也可用', self_id='10001')
await api.send_msg(message_type='private', user_id=234567, group_id=123456, message='私聊', self_id='10001')
```

专用动作决定发送类型。`send_msg` 和 `send_forward_msg` 优先使用 `message_type`。省略类型时，有非零 `group_id` 则按群聊处理，否则按私聊处理。临时私聊同时传入两个编号时，请明确指定 `message_type='private'`。此时群号只标明来源，实际能否建立临时会话取决于协议端。类型无效或缺少对应的目标时返回 `1400`。

## 响应

成功响应通常为：

```json
{"status":"ok","retcode":0,"data":{}}
```

失败响应通常为：

```json
{"status":"failed","retcode":1400,"data":null,"message":"...","wording":"..."}
```

按 [OneBot v11 异步与限速调用约定](https://github.com/botuniverse/onebot-11/blob/master/api/README.md#异步调用)，外部 HTTP 和 WebSocket 保留 `_async`、`_rate_limited` 后缀。API 中间件通过 `request.action` 读取基础动作名，通过 `request.action_suffix` 读取调用模式。收到 `async` 和 `1` 表示协议端已受理，框架不会据此记录发送成功。内置 QQ、QQ 注入和 Lagrange 仍同步执行 `_async`，暂未实现限速队列，`_rate_limited` 返回 `1405`，不会直接发送。

外部动作接口返回非 200 HTTP 状态、空响应或同时缺少状态和返回码时，框架按失败处理。统一响应按顶层 `status` 和 `retcode` 判定，业务数据中的 `retMsg`、`code` 等字段原样保留。内置 QQ 在解析原生回包时单独检查原生错误。调用方应区分已完成、已受理和失败三种结果。

```python
if result and result.get('status') == 'async' and result.get('retcode') == 1:
    logger.info('协议端已受理')
elif not result or result.get('status') != 'ok' or result.get('retcode') != 0:
    logger.warning('调用失败 %s', (result or {}).get('message'))
```

## 消息段

文本可以直接传字符串，也可以使用标准消息段数组：

```python
message = [
    {'type': 'text', 'data': {'text': '你好'}},
    {'type': 'at', 'data': {'qq': '123456'}},
    {'type': 'image', 'data': {'file': 'https://example.com/a.png'}},
]
await api.send_group_msg(123456, message, self_id='10001')
```

常用段：

| 类型 | 关键字段 |
| --- | --- |
| `text` | `text` |
| `at` | `qq` 或 `all` |
| `image` | `file`、`url`、`summary` |
| `record` | `file` |
| `video` | `file` |
| `file` | `file`、`name` |
| `reply` | `id` |
| `json` | `data` |
| `xml` | `data` |

框架保留未知消息段和空参数。字符串按 [CQ 码规则](https://github.com/botuniverse/onebot-11/blob/master/message/string.md#转义) 解析，损坏的前缀作为文本保留，后续合法段仍可识别。要原样发送包含 CQ 码的文字，请传 `auto_escape=True` 或使用 `text` 段。`event.reply()` 收到字符串时默认发送纯文本。

## 常用动作

| 动作 | 主要参数 |
| --- | --- |
| `send_private_msg` | `user_id`, `message` |
| `send_group_msg` | `group_id`, `message` |
| `send_msg` | `message_type`, `user_id` 或 `group_id`, `message` |
| `delete_msg` | `message_id` |
| `get_msg` | `message_id` |
| `get_login_info` | 无 |
| `get_status` | 无 |
| `get_friend_list` | 无 |
| `get_group_list` | 无 |
| `get_group_info` | `group_id` |
| `get_group_member_info` | `group_id`, `user_id` |
| `set_group_kick` | `group_id`, `user_id` |
| `set_group_ban` | `group_id`, `user_id`, `duration` |
| `set_friend_add_request` | `flag`, `approve`, `remark` |

未列出的动作可以通过 `call_api()` 透传到目标 OneBot 实现。

## 回复事件

```python
@handler(r'^状态$')
async def status(event, match):
    await event.reply('运行正常')
```

群聊回复使用 `send_group_msg`，私聊回复使用 `send_private_msg`；自身消息、通知、请求和元事件仍沿用同一 API。

## 文件参数

- `base64://...` 支持内联二进制。
- `http://` 和 `https://` 支持远程资源。
- 本地路径应只用于可信的本地动作，公开接口不要接受任意路径。

远程图片和归档下载均有大小限制，失败时返回统一的 OneBot 错误响应。

## 事件模型

事件固定字段包括：

```text
time, self_id, post_type, event_type, source, channel, raw_data, extra
```

消息事件再提供：

```text
message_type, sub_type, message_id, message_seq, real_seq,
user_id, group_id, message, raw_message, sender, content
```

事件类型使用精确名称：`message`、`message_sent`、`notice.<type>`、`request.<type>` 和 `meta_event.<type>`。

所有接入渠道（内置 QQ、QQ 注入、OneBot、QLinux）都从同一个事件入口进入，插件不应按 `source`/`channel` 分支。红包通知统一为 `notice.red_packet`，红包详细数据放在 `event.extra['red_packet']`：

```python
@handler(r'.*', event_types=['notice.red_packet'])
async def red_packet(event, match):
    packet = event.extra.get('red_packet', {})
    bill_no = packet.get('bill_no')
```

`event.channel` 仅用于日志和诊断，不影响事件匹配。动作调用通过 `event.call_api()` 或 `get_api()` 自动按 `self_id` 路由。

`message_id` 标识消息，`real_seq` 和 `message_seq` 表示协议序号。只有旧事件完全缺少序号字段时才沿用消息 ID。显式的空值和零表示没有可用序号，`realSeq`、`messageSeq` 和 `msgSeq` 等别名遵循相同规则。两个序号都有有效值时各自保留。

内置 QQ 缺少原生序号时上报零。面板的历史翻页和回复只使用有效的正序号，带符号的消息 ID 可继续用于查找消息。

QLinux 把普通消息和合并转发的回执存入对应账号的短期缓存。撤回、设为群待办、表情反馈和按钮动作可按消息 ID 查找序号，也可显式传入 `seq` 或 `sequence`。旧调用把序号填在 `message_id` 时，只有在当前账号下唯一命中才能按序号查找。消息未找到返回 `1404`，消息存在但缺少有效序号返回 `1400`。原生发包回执中的非零错误码会传给调用方，普通扩展动作的数据字段不受影响。

## 排错

1. 检查账号是否在线。
2. 多账号调用明确传入 `self_id`。
3. 检查动作参数类型和消息段格式。
4. 检查目标渠道是否实现该动作。
5. 查看 Web 面板日志和统一响应中的 `retcode`、`message`。
