# Elaina_QQBot Web 面板

面板前端源码在 [Elaina_QQBot 的 web 分支](https://github.com/ElainaCore/Elaina_QQBot/tree/web)。框架主分支保留 Python 面板接口和 `web/dist/` 构建产物。回归测试见 [ci 分支](https://github.com/ElainaCore/Elaina_QQBot/tree/ci)。

## 开发

在框架主工作区首次检出前端分支。已有工作树时，直接进入 `.fetch/web-ui`。

```bash
git fetch origin web
git worktree add .fetch/web-ui web
cd .fetch/web-ui
npm ci
npm run dev
```

开发服务器监听 5178 端口，`/api` 和 `/ws` 默认转发到 `http://127.0.0.1:5201`。可通过 `ELAINAQQ_WEBUI_BACKEND` 指定其他后端地址。

## 构建

在前端工作树执行 `npm run build`，通过 TypeScript 检查后输出到当前目录的 `dist/`。确认构建产物后，将 `dist/` 的内容同步到框架主工作区的 `web/dist/`。只在 `web` 分支提交前端源码，在框架分支提交需要随框架发布的构建产物。
