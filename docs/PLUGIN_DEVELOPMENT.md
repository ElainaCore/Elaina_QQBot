# 插件开发

插件是可热重载的异步 Python 包，稳定接口统一从 `core.plugins` 导入。

## 入口

框架只加载 `plugins/<name>/main.py`，以 `_` 或 `.` 开头的目录会被忽略。

面板在新插件目录中始终创建 `main.py`。已有入口时，可以继续按指定文件名添加子模块。创建和单文件上传接口均返回实际保存的 `plugin_name`、`filename` 和 `path`。

单文件上传会先检查 Python 语法。默认上传 `weather.py` 会生成 `plugins/weather/main.py`，目录已存在时会依次尝试 `weather_1`、`weather_2`。旧面板传入的 `directory=alone` 也按此规则处理。如果原来已有 `plugins/alone/main.py`，则保留向该插件添加子模块的行为。指定其他目录时，目录中首个文件作为 `main.py` 保存，后续文件作为子模块保存，重名时添加数字后缀。

```text
plugins/weather/
├── main.py
├── handlers.py
├── assets/
├── data/
└── requirements.txt
```

入口需要显式导入包含注册逻辑的子模块：

```python
from . import handlers  # noqa: F401
```

## 最简示例

```python
from core.plugins import handler


@handler(r'^你好$', name='打招呼', cooldown=2)
async def say_hello(event, match):
    await event.reply('你好！')
```

处理器使用 `re.DOTALL` 和 `search()` 匹配 `event.content`，命令正则建议使用 `^` 与 `$`。

## 元数据

```python
__plugin_meta__ = {
    'name': '天气',
    'version': '1.0.0',
    'author': 'YourName',
    'description': '查询天气',
    'license': 'MIT',
}
```

元数据必须是静态字典，面板不会执行代码来读取它。

## 插件上下文

```python
from core.plugins import current_plugin

ctx = current_plugin()
DATA_FILE = ctx.get_data_path('state.json')
ASSET_FILE = ctx.get_resource_path('assets/panel.html')
ctx.log.info('插件已加载')
```

框架在导入插件前创建 `data/`，两个路径方法只拼接路径。插件入口在工作线程中导入，依赖事件循环的操作放在 `@on_load` 或其他异步回调中。

插件可以在加载时异步读取根目录的 `config.yaml`。首次读取会原子写入默认配置，以后只在返回值中补充缺省项。同步接口 `ctx.ensure_config(defaults)` 保留给工作线程使用。

```python
from core.plugins import current_plugin, on_load

settings = {}


@on_load
async def load_settings():
    settings.update(await current_plugin().ensure_config_async({'city': '杭州'}))
```

## handler

```text
@handler(
    pattern,
    name='',
    desc='',
    priority=0,
    owner_only=False,
    group_only=False,
    private_only=False,
    event_types=None,
    cooldown=0,
    block=False,
    fallback=False,
    timeout=30,
)
```

| 参数 | 含义 |
| --- | --- |
| `priority` | 数字越大越先执行 |
| `owner_only` | 仅接受主人账号触发的事件 |
| `group_only` | 仅群事件 |
| `private_only` | 仅私聊事件 |
| `event_types` | 单个字符串或事件类型集合，默认只接收 `message` |
| `cooldown` | 按插件、处理器名、机器人、会话和用户分别计算冷却秒数 |
| `block` | 命中后停止收集低优先级处理器 |
| `fallback` | 为真时，原文和斜杠重试均未命中才执行。支持布尔值或接收事件并返回布尔值的异步函数 |
| `timeout` | 动态兜底条件和事件处理器各自的超时秒数，默认 30 秒 |

`group_only` 与 `private_only` 不应同时启用。

动态 `fallback` 在匹配前执行。返回 `False` 让处理器按普通优先级参与匹配，返回 `True` 将它留到兜底阶段。判定超时或异常时，框架记录错误并按 `True` 处理。旧版同步判定函数在工作线程中执行，保留插件上下文。线程不会随超时强制停止，判定函数应只读取事件。

## 事件类型

| 类型 | 示例 |
| --- | --- |
| 消息 | `message`、`message_sent` |
| 通知 | `notice.group_increase`、`notice.notify`、`notice.notify.poke` |
| 请求 | `request.friend`、`request.group`、`request.group.invite` |
| 元事件 | `meta_event.lifecycle`、`meta_event.heartbeat` |

```python
from core.plugins import handler


@handler(r'.*', event_types=['notice.group_increase'])
async def welcome(event, match):
    await event.call_api('send_group_msg', {
        'group_id': event.group_id,
        'message': f'欢迎 {event.user_id}',
    })
```

非消息事件没有正文时会使用订阅类型参与正则匹配。订阅 `notice.notify` 可以接到所有此类通知，正则仍匹配 `notice.notify`。只关心戳一戳时使用下列写法。一个处理器同时订阅父类和子类型也只调用一次。

```python
@handler(r'.*', event_types='notice.notify.poke', group_only=True, cooldown=3)
async def poke(event, match):
    if str(event.target_id) == event.self_id:
        await event.call_api('send_group_msg', {'group_id': event.group_id, 'message': '我在！'})
```

## Event

所有渠道提供相同的固定字段：

| 字段 | 含义 |
| --- | --- |
| `raw_data` | 规范化后的完整事件 |
| `time` | Unix 时间戳 |
| `self_id` | 当前机器人账号 |
| `post_type` | OneBot 事件大类 |
| `event_type` | 事件类型，如 `notice.notify`。更细的分类读取 `sub_type` |
| `source` | 诊断来源，不用于业务分支 |
| `extra` | 非固定扩展字段 |

消息事件额外提供 `message_type`、`message_id`、`user_id`、`group_id`、`message`、`raw_message`、`sender`、`content`、`is_group` 和 `is_private`。

扩展字段使用 `getattr(event, 'field', default)`，不要根据 `source` 写四套逻辑。

## 回复与调用

```python
await event.reply('文本')
await event.reply_image('https://example.com/a.png')
result = await event.call_api('get_group_info', {'group_id': event.group_id})
```

通知、请求和元事件同样支持 `event.call_api()`，自动使用当前账号。后台任务使用全局 API 时请显式传入 `self_id`。

```python
from core.plugins import get_api

await get_api().send_private_msg(
    event.user_id,
    '处理完成',
    self_id=event.self_id,
)
```

完整动作与消息段见 [OneBot API](ONEBOT_API.md)。

## 事件钩子

插件和[模块](MODULE_DEVELOPMENT.md)共用同一套钩子。插件可以只注册钩子。下例为 `/hi` 添加中文命令别名，保留原消息段、`raw_message` 和日志原文。

```python
from core.plugins import current_plugin

ctx = current_plugin()


@ctx.hook('before_event', priority=50, timeout=2)
async def alias(event):
    if event.post_type == 'message' and event.content == '/hi':
        event.content = '你好'
    return event


@ctx.hook('after_event')
async def observe(event):
    ctx.log.debug('账号 %s 完成事件 %s', event.self_id, event.event_type)
```

- `on_raw_event` 在去重和会话排队之后广播，收到的对象已经完成 OneBot 字段规范化。
- `before_event` 依次传递返回值。请返回原事件或同一账号的替代事件。返回 `None` 会跳过后续前置钩子、常规日志和插件分发。不要改写 `self_id`。
- `after_event` 在处理结束时广播一次。前置钩子拦截、无处理器命中或处理器报错时也会调用。重复上报或入队失败的事件不会触发这些钩子。
- 钩子按 `priority` 从小到大执行，同优先级按注册顺序执行。默认优先级为 100，单次超时为 30 秒。异常和超时会记录日志，管道继续使用上一步的值。
- 插件钩子和处理器共用账号绑定。文件的显式绑定优先于目录绑定，清空后恢复继承。例如 `demo/main` 只覆盖入口文件，`demo/demo` 只覆盖同名子模块，旧配置中的 `.py` 后缀仍可读取。新旧键同时存在时以无后缀的键为准。
- 停用 `main.py` 会停用整个插件。停用 `demo/demo.py` 只影响该子模块。事件回调可以改写消息内容，回调结束时框架会恢复入口账号。

## 生命周期

```python
import asyncio
from contextlib import suppress

from core.plugins import on_load, on_unload

worker = None


@on_load
async def start():
    global worker
    worker = asyncio.create_task(background())


@on_unload
async def stop():
    if worker:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
```

卸载时必须取消任务并关闭 HTTP 客户端、数据库连接和文件句柄。加载失败进行清理时，部分资源可能还未创建，卸载回调应允许这种情况。代码更新失败时保留原版本，修正文件后再触发重载。

热重载成功时，框架先切换事件处理器、钩子和 Web 路由，再执行旧版本的 `on_unload`。旧版卸载函数应使用本次加载时保存的资源引用，此时重新导入同名插件可能取得新版模块。已开始运行的处理器不会因重载被强行取消，等待执行的旧处理器会被跳过。一次已开始的出站 API 调用继续使用原来的中间件链。

冷却按匹配时的机器人、会话和发送者记录，前面的处理器改写事件不会改变后续处理器的冷却归属。处理器开始执行时才计入冷却。等待期间因重载、停用或账号绑定变化而跳过的处理器不会占用冷却时间。

## 中间件

```python
from core.plugins import api_interceptor, interceptor


@interceptor(priority=100)
async def reject(event):
    return event.post_type == 'message' and '禁用词' in event.content


@api_interceptor(priority=100)
async def tag_request(request, call_next):
    return await call_next()
```

拦截器返回 `True` 时停止事件分发，API 中间件必须且只能调用一次 `call_next()`。

一次出站 API 调用使用开始时的中间件及其账号绑定。更新绑定只影响之后发起的 API 调用。事件分发则在每个处理器执行前重新检查最新的绑定。

## 文件与阻塞操作

```python
from core.plugins import read_json, run_sync, write_json

state = await read_json(DATA_FILE, default={})
await write_json(DATA_FILE, state)
result = await run_sync(blocking_function, argument)
```

并发修改同一文件时，使用 `asyncio.Lock` 保护完整的读改写事务。

## Web 扩展

```python
from aiohttp import web
from core.plugins import register_page, register_route

register_page(
    key='weather-panel',
    label='天气',
    html_file=ctx.get_resource_path('assets/panel.html'),
)


@register_route('GET', '/api/ext/weather/status')
async def status(request):
    return web.json_response({'ok': True})
```

扩展路由必须位于 `/api/ext/`，默认启用面板鉴权。公开路由需自行验证签名、请求大小和速率。

页面跟随直接调用 `register_page` 的模块，路由跟随处理函数所在的模块。停用子模块后，其页面和路由不再接受新请求，重新启用时恢复当前版本的注册项。嵌套模块使用相对路径，例如 `demo/tools/status.py` 对应 `demo/tools/status`。入口 `main.py` 的开关控制整个插件。

## 发布检查

- 所有回调使用 `async def`，同步 I/O 已移出事件循环。
- 多账号主动调用明确传入 `self_id`。
- 后台资源在 `@on_unload` 中释放。
- 密钥、Cookie、账号和日志未进入发布包。
- 群聊、私聊、通知、请求、重载和退出均已测试。
