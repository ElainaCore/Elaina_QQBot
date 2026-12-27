# 模块开发

模块适合管理跨插件共用的服务和事件钩子。消息命令和 Web 扩展可使用[插件接口](PLUGIN_DEVELOPMENT.md)。模块入口为 `modules/<目录名>/main.py`，目录名不能以 `_` 或 `.` 开头。面板通过静态字典 `__module_meta__` 读取展示信息。

## 最小示例

将下列代码保存为 `modules/event_counter/main.py`，然后在面板启用该模块。它按机器人统计进入事件处理流程的次数，并在卸载时输出总数。

```python
from collections import Counter

__module_meta__ = {
    'name': '事件计数',
    'version': '1.0.0',
    'description': '按账号统计本次启用以来处理的事件',
}

counts = Counter()
logger = None


async def setup(ctx):
    global logger
    logger = ctx.log

    @ctx.hook('after_event')
    async def count(event):
        counts[event.self_id] += 1

    return counts


async def teardown():
    if logger is not None:
        logger.info('本次共处理 %d 条事件', counts.total())
    counts.clear()
```

## 上下文与钩子

| 接口 | 用途 |
| --- | --- |
| `ctx.name`、`ctx.module_dir`、`ctx.log` | 获取显示名、模块目录与日志记录器 |
| `ctx.get_data_path('state.json')` | 拼接模块的 `data/` 下的文件路径。框架在 `setup` 前创建数据目录 |
| `await ctx.ensure_config_async(defaults)` | 读取模块根目录的 `config.yaml`，为返回值补充缺省项。文件不存在时原子写入默认配置 |
| `@ctx.hook(name, priority=100, timeout=30)` | 注册异步回调，数值小的优先执行 |
| `ctx.register_hook(name, callback)` | 直接注册已有异步函数 |
| `await ctx.emit(name, *args, **kwargs)` | 依次广播，忽略返回值 |
| `await ctx.pipeline(name, data)` | 逐步传递处理结果，遇到 `None` 立即结束 |

内置钩子的参数与返回值见[事件钩子](PLUGIN_DEVELOPMENT.md#事件钩子)。自定义钩子建议使用模块目录作为前缀，例如 `weather.updated`。模块接收各账号的事件，使用 `event.self_id` 分开存储各账号状态。

模块入口文件在工作线程中导入，需要事件循环的初始化代码放在 `async def setup(ctx)` 内。读取配置时使用异步接口，例如在 `setup` 内执行 `settings = await ctx.ensure_config_async({'enabled': True})`。同一上下文内的并发读取会依次执行，配置解析失败时框架记录警告，保留原文件并返回默认值。旧的同步接口 `ctx.ensure_config(defaults)` 仍可在线程中使用。

钩子与生命周期函数在框架的事件循环中执行。调用同步文件或数据库接口时，用 `await asyncio.to_thread(func, *args)` 将完整的阻塞操作移到工作线程。等待期间其他会话可以继续处理消息。

## 启停与更新

- 框架发现模块时仅读取元数据。已启用模块在插件加载前执行 `async def setup(ctx)`。初始化完成后才发布钩子。返回的对象可作为模块实例，省略返回值也能正常启用。
- 停用、重载及初始化失败时，框架撤销本实例的钩子并调用已定义的 `async def teardown()`。清理函数需兼容初始化仅完成一部分的情况，并负责取消后台任务、释放文件和网络连接。
- 整个框架关闭时优先调用可选的 `async def teardown_on_shutdown()`，未定义时调用 `teardown()`。常规初始化和卸载各有 30 秒时限，停机清理时限为 3 秒。
- 面板更新模块使用 `<目录名>.zip`。`main.py` 可放在压缩包根目录或唯一的外层目录中。更新时保留已有的 `config/`、`config.yaml` 和 `data/`。已启用模块的新版本启动失败时恢复旧目录并尝试重新启动旧版本。
- 面板保存运行中模块的配置后会触发重载。若响应为 HTTP 409 且 `saved` 为 `true`，配置已写入，模块未能重新启动。请检查日志，修正配置后重新启用模块。
