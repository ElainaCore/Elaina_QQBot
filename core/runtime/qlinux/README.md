# QLinux（Lagrange）渠道

QLinux 使用 Lagrange.Core runner 提供协议登录和消息收发，Python 只负责账号生命周期、JSON-RPC 和 OneBot 适配。

## 链路

```text
Python Manager -> RunnerRPC -> lagrange-runner -> Lagrange.Core
```

仅在需要使用 Lagrange 时，前往 **接入中心 → QLinux 协议端 → 下载协议端**。面板按操作系统下载 [runner v1.1.0](https://github.com/ElainaCore/lagrange-runner/releases/tag/v1.1.0)，校验压缩包、解压路径和可执行文件。下载不会启动进程或登录账号。Linux 协议构建号为 `46494`，与桌面 QQ 的版本独立。详见[配置与排错](../../../docs/QQ_ACCESS.md)。

框架启动、账号登录、配置重载和断线恢复只使用已通过校验的本地版本。缺失、版本不符或校验失败时保留待恢复账号，等待用户手动安装。安装完成后可在面板登录，或在下次启动框架时恢复之前在线的账号。

## 签名网关

默认不使用外部地址。请先在面板配置已获授权的上游，详见[接入指南](../../../docs/QQ_ACCESS.md#lagrange-与签名服务)。本机网关随 runner 启停，处理请求转发、超时与格式检查，不提供签名算法。runner 只拿到一次性的回环地址。

账号列表的 `sign` 字段区分服务配置、健康检查与实际请求结果。`responses_valid` 只统计符合返回格式的响应，`requests_failed` 统计网关观测到的失败，`last_request_at` 是最近一次请求完成的 Unix 秒时间戳。计数随 runner 重启清零，在多个账号间共享。请结合 `last_offline`、`offline_reason` 以及登录事件判断掉线原因。

## 登录接口

| 方法 | 用途 |
| --- | --- |
| `GET /api/qlinux/accounts` | 读取账号、签名服务及 `runner` 的安装状态和进度，不触发下载 |
| `POST /api/qlinux/runner/download` | 管理员手动发起安装。重复请求共享任务，已安装时直接返回当前状态 |
| `POST /api/qlinux/sign/health` | 检查配置的外部服务，不向服务发送账号数据 |
| `POST /api/qlinux/create` | 创建账号实例 |
| `POST /api/qlinux/login/qr` | 发起扫码登录 |
| `POST /api/qlinux/login/password` | 发起账密登录 |
| `POST /api/qlinux/submit` | 提交验证码或滑块票据 |
| `GET /api/qlinux/qr` | 获取二维码状态 |
| `POST /api/qlinux/stop` | 停止账号 |
| `POST /api/qlinux/delete` | 删除账号和 keystore |

## 事件

runner 消息会转换为标准 OneBot `message` 或 `message_sent`；在线、离线和生命周期事件会转换为 `meta_event` 或 `notice`。

支持文本、at、图片、语音、视频、文件、回复、JSON、XML 和未知扩展消息段。

## 动作

常用动作包括 `send_group_msg`、`send_private_msg`、`send_msg`、`get_login_info`、`get_group_list`、`get_group_info`、`delete_msg` 和 `get_msg`。

不支持的动作返回统一失败响应，不会静默成功。

## runner RPC

```text
请求: {"id":"q1","method":"bot.create","params":{"bot_id":"a1"}}
响应: {"id":"q1","result":{"created":true}}
事件: {"event":"message","bot_id":"a1","data":{}}
```

每行一个 JSON；stdout 只传协议数据，stderr 传诊断日志。

## 安全边界

- runner 归档只允许普通文件和目录，拒绝路径穿越与链接。
- 远程图片下载限制协议和大小，并在线程中执行。
- 登录密码只传入当前登录流程。可在管理面板配置签名服务，或用 `ELAINAQQ_SIGN_SERVER` 覆盖。不要公开包含密钥的配置文件。
