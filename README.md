# Elaina_QQBot 回归测试

`ci` 是 [Elaina_QQBot](https://github.com/ElainaCore/Elaina_QQBot) 的测试分支。测试代码保存在 `tests/`，应用代码来自要验证的框架工作区。前端源码在 [web 分支](https://github.com/ElainaCore/Elaina_QQBot/tree/web)。

## 运行测试

在框架主工作区准备好 Python 3.11 或更高版本和项目依赖。首次运行时检出测试分支。

```bash
git fetch origin ci
git worktree add .fetch/ci ci
```

已有工作树时，可用 `git -C .fetch/ci pull --ff-only` 更新测试。从框架根目录运行以下命令，Python 会导入当前工作区的框架代码。

```bash
python -m unittest discover -s .fetch/ci/tests -v
```

测试使用临时目录、独立数据库、模拟协议端和回环地址，无需登录 QQ。测试依赖对应版本的框架接口，验证历史版本时请同时选择匹配的测试提交。

## 维护

在 `.fetch/ci/tests/` 内编辑用例，使用 `git -C .fetch/ci status` 核对改动。只在此工作树内提交测试，避免把运行数据和账号配置带入仓库。
