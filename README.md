# Wbridge · 微信助理桥

用微信与 Muse、本机 Codex 或云端 Dot 对话。

## 新用户从这里开始

**[下载 0.3.0.dev0 完整源码 ZIP](https://github.com/MakubeXMiao/Wbridge/archive/refs/tags/v0.3.0.dev0.zip)** · [安装和扫码指南](https://github.com/MakubeXMiao/Wbridge/blob/v0.3.0.dev0/README.md#第一次安装) · [版本说明与已知限制](https://github.com/MakubeXMiao/Wbridge/blob/v0.3.0.dev0/docs/00-overview/README.md)

这份开发预览包含三种接法，试用时选一个助理。建议先用 Python 3.12 在新目录安装。请使用上方下载链接，页面顶部绿色 Code 按钮下载的是下方的历史分支。真实微信收发、平台唤醒和长期运行需要在你的环境中验证。

## 历史分支

**[微信 · Muse](https://github.com/MakubeXMiao/Wbridge/tree/wechat/muse) · [微信 · Codex](https://github.com/MakubeXMiao/Wbridge/tree/wechat/codex)**

当前分支 **`wechat/muse`** 保留 2026-10-29 公开版（业务源 `1f0160b`）。下面的目录与说明对应这份历史代码。

## 按编号找功能

| 编号 | 板块 | 从这里进入 |
| --- | --- | --- |
| 00 | 项目总览：分工、版本与后续安排 | [项目总览](docs/00-overview/README.md) |
| 01 | 公共底座：微信收发、附件、排队与状态 | [公共底座](docs/lines/01-core/README.md) |
| 02 | Muse：平台接线与使用说明 | [Muse 桥](docs/lines/02-muse/README.md) |
| 03 | Codex：PEPE 文字接入与本机接入说明 | [Codex 桥](docs/lines/03-codex/README.md) |

开发预览按功能分工。00 管版本，01 管微信收发，02 接 Muse，03A 接本机 Codex，03B 接云端 Dot。

## 代码放在哪里

| 目录 | 内容 |
| --- | --- |
| [wechat_bridge/](wechat_bridge/) | 公共运行代码及各助理适配器 |
| [hooks/](hooks/) | Muse 平台 Hook 与 worker |
| [tests/](tests/) | 离线检查与合成测试 |
| [docs/](docs/) | 安装、边界、QA 与历史记录 |

## 使用与边界

先看 [Muse 接入说明](docs/lines/02-muse/README.md) 和 [隔离启动指南](docs/lines/01-core/QUICKSTART-V1.md)。

早期 Codex 和 PEPE 文字测试代码保留在 `wechat/codex` 分支。同一微信切换助理仍在规划中。

一个微信机器人只运行一个收件服务。源码整理不会自动更新云端实例。

[MIT 许可](LICENSE) · [源码来源与版本记录](SOURCE-SNAPSHOT.json)
