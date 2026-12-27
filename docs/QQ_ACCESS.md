# Windows 与 Linux 接入指南

## 首次部署

从仓库根目录执行对应的启动命令。脚本会优先使用现有 Python 3.11 及以上版本，创建或复用项目的 `.venv`。缺少可用解释器时会尝试引导安装 Python 3.13。

| 环境 | 仅准备依赖 | 启动框架 |
| --- | --- | --- |
| Windows PowerShell | `.\start.bat --setup-only` | `.\start.bat` |
| Linux Bash | `bash start.sh --setup-only` | `bash start.sh` |

镜像访问失败时可设置 `ELAINAQQ_PIP_MIRROR=https://pypi.org/simple`。Windows 上需要直接使用系统浏览器时设置 `ELAINAQQ_SYSTEM_BROWSER=1`。安装完成后进入 [Web 面板](http://localhost:5201/web/)，在“接入中心”选择接入方式。第一次登录需要查看本机 `config/settings.yaml`。

| 接入方式 | 适用场景 | 入口 |
| --- | --- | --- |
| OneBot v11 | 已有外部 OneBot 实现 | “OneBot 接入”配置 WebSocket 或 HTTP |
| 内置 QQ | 框架管理本机客户端和账号目录 | 在“内置 QQ”安装所需版本，再添加账号并启动登录 |
| 现有 QQ 进程 | Windows 本机已运行 QQ | “注入 QQ”查看连接状态。连接已建立后仍需核实账号已登录 |
| QLinux | Windows 或 Linux x64，独立运行 Linux 协议 | 在“QLinux 协议端”手动下载协议端，配置签名服务并添加账号 |

多个不同 QQ 号同时在线时，调用动作要提供 `self_id`。同一 QQ 号从多个本地渠道接入会优先使用先上线的渠道，断开后才启用下一条可用路由。重复接入仍可能造成同一事件被不同来源上报。

## 内置客户端版本

[腾讯 QQ 发布清单](https://qq-web.cdn-go.cn/im.qq.com_new/latest/rainbow/pcConfig.json)会随官网更新。项目将已核验的版本、大小和 SHA-256 固定在 [catalog.py](../core/runtime/qq/catalog.py)。新包经核验后再更新清单。

| 平台 | 本次核对的客户端 | 内置选择 |
| --- | --- | --- |
| Windows x64 | 9.9.38-55723 | 内置兼容版为 9.9.33-52230。新版可点击“独立安装”，仅供桌面运行 |
| Linux x64、ARM64 | 3.2.36-55723 | 提供 DEB 和 RPM，保留 3.2.32-52194 作为兼容版 |

Windows 兼容包来自[归档发布页](https://github.com/Rodert/qq-versions/releases/tag/qq-packages-20260813-1d08f1d4)，解包前会校验文件摘要。Windows 使用系统的 `tar.exe` 或 PATH 中的 7-Zip 解包。若系统自带的 tar 无法读取 7z，可安装 7-Zip 后重试。

“独立安装”将桌面版解包到 `data/qq/client/windows_x64_latest/`，保留系统 QQ 和框架的兼容版。面板会显示桌面客户端的可执行文件路径。该版本不在内置账号列表中，也没有经过进程接入验证。已安装其他版本时，请先检查面板识别的实际构建号。Windows 解包后切换目录时遇到临时文件占用会等待重试。持续返回 `WinError 5` 时，请检查安装目录权限以及对应私有客户端是否还在运行。

Linux 会根据 CPU 架构和发行版选包。在 RPM 系统上需要 `bsdtar`，或者同时安装 `rpm2cpio` 和 `cpio`。没有这些工具时，框架会选用可直接解包的 DEB。安装器只将客户端提取到项目目录。

### Electron 启动与登录

框架在隔离副本中安装 Electron 入口，保留原入口备份。桥接与客户端通过 CommonJS 缓存复用已加载的模块。Windows 的 `embedded_qq.single_process` 默认关闭，开启后会给框架启动的 QQ 添加 `--single-process`。部分客户端版本在单进程模式下无法正常登录，遇到问题时请关闭该选项。

历史登录列表中只有明确标记为已登录的账号才会被采用。扫码可持续等待。确认账号后，群服务和消息服务各有最多 15 秒的就绪等待时间，两类监听器注册完成后才会上报在线。退出登录或停止账号会取消等待，旧会话迟到的结果不能让账号重新上线。

共享会话启用群历史轮询时，各群独立查询和翻页。消息按时间顺序交付，整批转换和上报成功后才推进该群游标。失败时下一轮重试，已成功上报的消息在去重窗口内跳过。移除群会停止该群后续交付，重新添加时使用新游标。

群列表查询会合并相同请求，普通查询和强制刷新依次执行。部分 QQ 版本的回调不含请求编号，若请求超时后才收到回调，客户端无法可靠判定该结果属于哪次查询。

### Linux 无桌面部署

内置 QQ 默认先用 QQ 自带的 Node.js 运行桥接，**无需预装系统 Node.js、桌面或 Xvfb**。框架在客户端隔离副本中以无头模式启动 Electron，仍需安装它依赖的系统动态库。首次启动时请为隔离副本预留一份 QQ 安装目录的空间，同一版本的多个账号可复用该副本。

已有配置无需修改。可在 `config/settings.yaml` 的 `embedded_qq` 下设置 `linux_runtime`，下次启动账号时生效。若已指定 `embedded_qq.command`，框架优先执行该命令。

| `linux_runtime` | 启动行为 |
| --- | --- |
| `auto`（默认） | 按 `builtin` → `node` → `electron` 的顺序尝试，跳过不可用的运行时。 |
| `builtin` | 只用 QQ 自带的 Electron 和 Node.js，无需显示服务。 |
| `node` | 只用系统 Node.js 直接加载 QQ 的 `wrapper.node`，无需显示服务或客户端副本。 |
| `electron` | 只用桌面兼容模式。优先复用 `DISPLAY` 或 `WAYLAND_DISPLAY`，无桌面时启动 Xvfb。 |

`builtin` 和 `node` 各自最多等待 15 秒让登录服务初始化。仅 `auto` 会在初始化失败或超时时切换模式。进入登录流程后，扫码等待、登录失败和掉线都不会触发切换。各模式沿用同一账号目录，账号状态中的 `runtime_mode` 显示实际启动方式。

#### Debian 12 依赖

按所用模式安装，其他发行版请按实际包名调整。默认的 `builtin` 和桌面兼容模式 `electron` 使用以下常用依赖。

```bash
sudo apt-get update
sudo apt-get install -y libgtk-3-0 libnotify4 libnss3 libxss1 libxtst6 \
  libx11-xcb1 libatspi2.0-0 libuuid1 libsecret-1-0 libcups2 libgssapi-krb5-2 \
  libgbm1 libasound2 libdrm2 libxkbcommon0 libgl1 libgl1-mesa-dri \
  fonts-noto-cjk xdg-utils usbutils
```

如果选用 `node` 或希望保留这条备用路径，推荐安装与系统架构一致的 Node.js 22 或 24，并为 QQ 原生模块安装以下动态库。请确认框架运行用户的 `PATH` 中能找到 `node` 或 `nodejs`。

```bash
sudo apt-get update
sudo apt-get install -y libstdc++6 libx11-6 libx11-xcb1 libxext6 libuuid1 \
  zlib1g libgcc-s1 libgssapi-krb5-2 libgcrypt20 libgnutls30
```

仅在无桌面服务器上使用 `electron` 兼容模式时需要额外安装 Xvfb。Fedora 系发行版通常使用 `xorg-x11-server-Xvfb`。

```bash
sudo apt-get install -y xvfb xauth x11-utils dbus-x11
```

### 升级、回退和排错

1. 先停止正在使用该版本的内置账号。在“内置 QQ”选择推荐版或兼容版，点击“安装”。只点“下载”会将文件放入缓存。
2. 在账号卡片上选择同一版本，再点击“启动登录”。旧账号已安装的版本会保留到手动安装新版。客户端不兼容时可以切回已安装的兼容版。跨系统迁移后应重新选择当前系统对应的版本。
3. 如配置过 `embedded_qq.command`、账号自定义路径、`embedded_qq.qq_path` 或 `QQ_PATH`，检查其是否仍指向正确的可执行文件。优先使用默认配置即可使用私有安装。
4. 如果遇到 HTTP 403 或 404，可将清单中同名、同摘要的文件放进 `data/qq/downloads/`，再点击安装。若提示大小或 SHA-256 不符，请清理该版本的缓存，检查代理、下载地址和包版本。断点下载使用同目录的 `.part` 文件。
5. 若报告 `error while loading shared libraries`，检查退出信息里的库名。也可对已通过校验的私有客户端运行下列命令，再根据发行版补齐缺少的包。

```bash
# 各模式共用的 QQ 原生模块
ldd data/qq/client/linux_x64_deb/opt/QQ/resources/app/wrapper.node | grep 'not found'
# builtin 和 electron 还需要检查 QQ 可执行文件
ldd data/qq/client/linux_x64_deb/opt/QQ/qq | grep 'not found'
```

`linux_x64_deb` 是示例版本键。其他系统请从面板的当前客户端路径取得实际文件名。客户端安装目录为 `data/qq/client/`，Electron 运行副本位于 `data/qq/runtime/`。为安装包、解包和副本预留足够空间。卸载私有客户端不会清理外部安装、运行副本或账号会话。账号目录默认在 `data/qq/<账号标识>/`，可以通过 `embedded_qq.data_dir` 修改。不要将两个账号指向同一目录。

## Lagrange 与签名服务

使用 Lagrange 时，在 **接入中心 → QLinux 协议端** 点击 **下载协议端**。面板会显示下载进度，并在校验通过后显示“已安装”。只使用其他渠道时可以跳过此步骤。

框架启动、查询账号、创建账号、登录和重连均不会自动下载或更新。缺少文件、版本不匹配或校验失败时，原有账号保留待恢复状态。请按面板提示手动安装，之后可以直接登录，也可以在下次启动时恢复之前在线的账号。

[lagrange-runner v1.1.0](https://github.com/ElainaCore/lagrange-runner/releases/tag/v1.1.0) 安装在 `data/qlinux/bin/`。Linux 协议构建号为 `46494`，独立于桌面 QQ 版本。上游提供 Windows x64 和 Linux x64 两种二进制。ARM64 主机可使用内置 Linux QQ 或外部 OneBot。

在“QLinux 协议端”选择“配置服务”，或编辑 `config/settings.yaml`。原公网服务已停用，旧配置会提示更换地址。地址留空时不会启动 runner，也不会回退到公共服务。内置 QQ 和外部 OneBot 可以独立使用。

框架为每个 runner 在本机回环地址启动一个临时网关。它只向配置的上游转发请求并检查响应格式，不生成签名。要完成登录，需要支持当前构建号且已获授权的签名服务。请优先使用 HTTPS，服务会收到待签名的协议数据。下方域名仅作示例。

```yaml
qlinux:
  enabled: true
  sign_server: "https://sign.example.com"
  sign_health_path: "health"
  resume_on_disconnect: true
```

- `ELAINAQQ_SIGN_SERVER` 优先于配置文件。支持服务根路径和含版本的完整服务地址。若使用带查询参数的地址，健康检查会去掉查询参数。不要将真实密钥提交到版本库。
- `sign_health_path` 可以是相对服务根目录的路径，也可用 `/` 开头选择站点根目录，设为 `""` 可关闭检查。面板显示“状态未知”可能是服务未提供健康接口。
- 更换地址时会停止旧网关和 runner，并尝试恢复先前在线的账号。清空地址会断开 QLinux 会话并保留账号凭据。设置环境变量时请在框架进程环境中更新地址并重启。
- 健康检查只验证可达性和服务声明的版本。即使签名请求返回 HTTP 503，runner 仍有可能发出二维码。请同时检查面板中本次运行的请求统计和近 5 分钟内的错误。HTTP 401 或 403 时向提供方核对授权。响应格式正确也不能证明 QQ 接受了签名，请以账号在线和 OneBot 路由建立为准。
- 已在线的账号收到 `Disconnected` 时，框架等待 10 秒让协议端自行恢复，再尝试一次会话恢复。每个账号 5 分钟内最多一次。可用 `resume_on_disconnect: false` 关闭这项行为。主动下线、被踢、登出、扫码过期或取消均不会触发重登。若会话已失效，请按手机提示重新确认。
- 下线会保留本地会话。删除账号会删除该账号的 keystore。请勿公开登录二维码、密钥、账号文件或含签名参数的原始日志。

## 维护和验证

先按[开发文档](README.md#验证)检出 `ci` 分支。测试使用本机回环地址和临时目录，无需 QQ 登录。Windows 在 PowerShell 里用 `.\.venv\Scripts\python.exe`，Linux 用 `.venv/bin/python`。

```bash
python -m unittest discover -s .fetch/ci/tests -v
```

上游 runner 源码固定为 [bffdf6e](https://github.com/ElainaCore/lagrange-runner/tree/bffdf6e25f9ad94cedb33c009ddc6a547c24ea46)，包含 Lagrange.Core。更新时需要同时核对平台产物摘要、RPC 接口和协议版本。

框架主分支分发已构建的面板，前端源码在本仓库的 [web 分支](https://github.com/ElainaCore/Elaina_QQBot/tree/web)。首次开发时从框架根目录检出工作树。已有工作树时跳过前两条命令。

```bash
git fetch origin web
git worktree add .fetch/web-ui web
cd .fetch/web-ui
npm ci
npm run build
```

构建成功后，将前端工作树 `dist/` 下的发布文件同步到框架主工作区的 `web/dist/`。
