# ElainaQQ 开发文档

本文档只记录稳定接口和架构约束，配置字段请直接查看 `config/*.yaml`。

## 导航

| 文档 | 内容 |
| --- | --- |
| [架构边界](ARCHITECTURE.md) | 分层、事件管线、依赖方向和性能约束 |
| [运行时容量与性能验证](RUNTIME_LIMITS.md) | 事件积压、日志丢弃、慢连接、媒体上限与本地基准 |
| [多账号收发压力测试](STRESS_TEST.md) | 持续收发、突发过载、热重载、换线重连、内存和日志核对 |
| [WebSocket 过载测试](WS_OVERFLOW.md) | 单次投递、内存与临时库缓冲、回包预留和断线结果 |
| [插件开发](PLUGIN_DEVELOPMENT.md) | 插件入口、事件、处理器、生命周期和 Web 扩展 |
| [模块开发](MODULE_DEVELOPMENT.md) | 模块入口、共享钩子、启停、配置和升级 |
| [OneBot API](ONEBOT_API.md) | 账号路由、消息段、动作调用和响应格式 |

## 稳定边界

- 插件只从 `core.plugins` 导入公开能力。
- 四种渠道统一输出 OneBot 固定字段和消息段。
- 渠道差异只允许存在于入口适配器和本地动作执行器。
- 内部模块、桥接端口和运行时对象不承诺插件兼容性。

## 验证

回归测试保存在本仓库的 [ci 分支](https://github.com/ElainaCore/Elaina_QQBot/tree/ci)。首次使用时，在框架根目录检出测试工作树。完整测试需要 Node.js 18.19 或更高版本，未安装时会跳过依赖 Node 的桥接测试。

```bash
git fetch origin ci
git worktree add .fetch/ci ci
```

已有测试工作树时，使用 `git -C .fetch/ci pull --ff-only` 更新。以下命令在框架根目录执行，测试使用当前工作区的代码。

使用已安装项目开发依赖的虚拟环境，首次准备环境可运行 `python -m pip install -e ".[dev]"`。测试使用临时插件、独立数据库和本机随机端口，测试配置关闭 QQ 自动启动。

```bash
python -X utf8 -m unittest discover -s .fetch/ci/tests -q
python -m compileall -q core web main.py .fetch/ci/tests
python -m ruff check . .fetch/ci/tests
python -m mypy . .fetch/ci/tests
python -m mypy --platform win32 . .fetch/ci/tests
python -m mypy --platform linux . .fetch/ci/tests
```

mypy 会检查未标注参数类型的函数体和测试代码。项目根目录下的用户插件、模块、运行数据及构建产物不纳入框架检查，`core/plugins` 仍在检查范围内。`--platform` 只切换静态分析目标，操作系统特有的运行行为仍需在对应系统验证。
