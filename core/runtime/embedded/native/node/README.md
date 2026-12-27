# Linux Node 注册适配器

仅 `node` 模式使用本适配器。`builtin` 和 `electron` 使用 QQ 自带的运行时。系统 Node.js 进程先加载本目录与 `process.arch` 匹配的模块，再加载 QQ 安装包里的 `wrapper.node`。架构选择、加载顺序和作用域见 [qq_platform.mjs](../../bridge/qq_platform.mjs)。两个预编译模块均由本目录的 [qq_register.cc](qq_register.cc) 构建。

适配器把 QQ 的模块描述符交给 Node-API 注册，加载客户端依赖的系统库 `libgnutls.so.30`，并通过 Node 环境清理回调报告进程的退出状态。每个账号单独运行一个进程。无需设置系统级 `LD_PRELOAD` 或修改客户端文件。

## 重新构建

在本目录中，使用 Zig 0.14.1 和 Node.js 22.24.0 的头文件。将 `NODE_INCLUDE` 设为包含 `node_api.h` 的目录。

```sh
set -eu
for pair in x86_64:x64 aarch64:arm64; do
  zig cc -target "${pair%:*}-linux-gnu.2.17" -I "$NODE_INCLUDE" \
    -fno-exceptions -fno-rtti -Wall -Wextra -O2 -fPIC -shared -lc -ldl \
    -s -Wl,-z,relro,-z,now -o "qq_register.linux.${pair#*:}.node" qq_register.cc
done
```

在相应架构的 Linux 上执行以下命令，单独检查适配器和 GnuTLS 能否加载。此检查不启动 QQ。

```sh
node -e 'const {RTLD_NOW, RTLD_GLOBAL} = require("node:os").constants.dlopen
process.dlopen({exports: {}}, "./qq_register.linux." + process.arch + ".node", RTLD_NOW | RTLD_GLOBAL)'
```
