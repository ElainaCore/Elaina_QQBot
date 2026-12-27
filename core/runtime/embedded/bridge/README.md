# 内置 QQ 桥接

该目录是 QQNT 进程内 JavaScript 与 Python 管理器之间的内部桥接，不属于插件 API。

## 组件

| 文件 | 责任 |
| --- | --- |
| `qq_runtime.mjs` | QQNT 会话、登录和运行状态 |
| `manager_channel.mjs` | 本机控制轮询、事件上报和连接复用 |
| `history_poll.mjs` | 按群分页读取历史消息，交付成功后推进游标 |
| `message_gate.mjs` | 实时消息筛选、并发投递合并和成功去重 |
| `message_identity.mjs` | 原生标识、OneBot 消息 ID 和协议序号 |
| `onebot_data.mjs` | QQNT 数据到 OneBot 字段转换 |
| `onebot_message.mjs` | 消息段转换 |
| `onebot_action_contract.mjs` | 动作名称和参数契约 |
| `packet_*.mjs` | 原生包 Hook 生命周期 |
| `qq_platform.mjs` | 平台、路径和版本适配 |
| [`../native/node/`](../native/node/README.md) | Linux 系统 Node.js 加载 QQ 原生模块时使用的注册适配器 |

## 启动隔离

每个账号使用独立 QQ 进程、数据目录和本机桥接端口；端口只监听回环地址。

Linux 的 `linux_runtime: auto` 默认按以下顺序启动。指定其中一种模式时只使用该模式。自定义 `embedded_qq.command` 优先。

1. `builtin` 在隔离副本中启动 QQ 自带的 Electron，传入 `--ozone-platform=headless --disable-gpu`，由其内置 Node.js 直接运行 `qq_runtime.mjs`。需要 Electron 动态库，无需桌面、Xvfb 或系统 Node.js。
2. `node` 用系统 Node.js 执行同一桥接脚本，先加载注册适配器，再加载 `wrapper.node`。
3. `electron` 使用原有的桌面会话或 Xvfb。

管理器分别为 `builtin` 和 `node` 等待最多 15 秒。登录服务初始化成功后，桥接向标准输出写入一行 `ELAINAQQ_NODE_READY`，再连接管理器并开始登录。收到信号后不再切换运行时。安装依赖和配置见[接入指南](../../../../docs/QQ_ACCESS.md#linux-无桌面部署)。

## 内部端点

| 方法 | 用途 |
| --- | --- |
| `POST /api/embedded/events` | 上报状态和 OneBot 事件 |
| `POST /api/embedded/red-packets` | 上报红包事件 |
| `GET /api/embedded/control/poll` | 拉取控制命令 |
| `POST /api/embedded/control/result` | 返回控制结果 |

端点仅接受当前账号 `bot_id`，不要将桥接端口暴露给其他主机。

## 事件边界

JavaScript 只处理 QQNT 会话和进程内能力；Python 负责 OneBot 字段规范化、事件去重、顺序和插件分发。

消息、通知、请求和元事件必须保持 OneBot 形状，未知消息段不得静默丢弃。

## 修改检查

- 登录、二维码、退出和异常关闭。
- 群聊、私聊、自身消息和系统事件。
- 动作成功、失败、超时和断线。
- 多账号端口、控制请求和结果不串号。
- 原生 Hook 在缺少偏移时安全降级。
