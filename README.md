# Wbridge

在微信的 ClawBot 对话里，把消息交给自己的 AI 助理处理。Wbridge 负责接收消息、交给选定的助理，再把回复送回微信。

**[下载完整源码 · 0.3.0.dev0 开发预览](https://github.com/MakubeXMiao/Wbridge/archive/refs/tags/v0.3.0.dev0.zip)**

第一次试用，建议从本机 Codex 的一条文字消息开始。需要自备对应的助理和可用的微信机器人入口。普通好友聊天、群聊和朋友圈不在支持范围内。

## 选一个助理

| 想做什么 | 需要准备什么 | 从哪里开始 |
| --- | --- | --- |
| 让电脑上的 Codex 在指定目录里工作 | 已安装并登录的 Codex CLI，独立的运行目录和工作目录 | [本机 Codex](docs/lines/03-codex/LOCAL-TESTING.md) |
| 在微信里和已有的云端 Dot 聊天 | 自己的 Dot、可用的 Dot2API 服务和任务监听。文档以 PEPE 为例 | [云端 Dot](docs/lines/03-codex/PEPE-QUICKSTART.md) |
| 在 Muse 上处理图片、文件和后续追问 | 支持运行桥和平台脚本的 Muse 环境，以及本版的完整源码 | [Muse](docs/lines/02-muse/README.md) |

三条路线使用同一份源码。第一次只选一种，一个微信机器人只启动一个收件服务。请保留已有服务的账号和数据目录，另开测试环境。多助理模式下的附件尚未打通。

## 第一次安装

在 macOS 或 Linux 上，准备带虚拟环境支持的 Python 3，建议使用 3.12。下载并解压完整源码，在能看到 `install.py` 的目录打开终端。下文的 `python3` 指向要使用的 Python。所有命令在同一个终端里逐条执行。需要离线安装或遇到设置中断时，请看[安装和恢复指南](docs/lines/01-core/FIRST-RUN.md)。

```sh
python3 -I -B install.py --check
python3 -I -B install.py
BRIDGE="$HOME/.wbridge-venv/bin/wechat-bridge"
"$BRIDGE" --version
```

第一步只检查本地条件。第二步安装到个人目录，默认从包索引下载依赖。如果目标目录已存在，请先核对原有安装。不要为重试删除现有环境。

## 先用本机 Codex 收一条消息

确认这台电脑的 Codex CLI 已登录。第一次请用新的测试账号和空的独立目录。已有桥保持原样。请勿把工作目录、运行目录放到源码仓库或共享文件夹里。

```sh
export WECHAT_BRIDGE_DIR="$HOME/wbridge-data"
"$BRIDGE" setup
```

先看检查结果。这一步不会验证真实账号是否可用。确认助理选对、目录合适、手机在手边后，再运行以下命令。

```sh
"$BRIDGE" setup --scan
```

用微信扫描提示中的本地二维码，在手机上确认。不要把二维码发给别人。看到绑定和配置成功后，先检查状态，确认没有其他收件服务在用同一个机器人，再手动启动。

```sh
"$BRIDGE" doctor
"$BRIDGE" serve
```

保持终端运行，在微信 ClawBot 对话里发一条“只回复你好”。以手机实际收到为准。测试后在终端按 Ctrl+C 停止本地服务。若有任务在执行，停服务不能保证远端任务也停止。中断时先运行 `"$BRIDGE" doctor`，根据提示处理。已经收到请求但结果不明时，请勿盲目重发。

### 使用云端 Dot 或 Muse

选择其他助理时，跳过上面的本机 Codex 绑定步骤。

- **云端 Dot** 要先[验证监听与专用队列](docs/lines/03-codex/PEPE-QUICKSTART.md)，并在运行目录外准备配置。设置独立的 `WECHAT_BRIDGE_DIR` 后，运行 `"$BRIDGE" setup --assistant dot --config "/配置文件的绝对路径"` 预检。准备好后在同一命令末尾加 `--scan`。不要把密钥写在命令中。
- **Muse** 请从[平台接线说明](docs/lines/02-muse/README.md)开始。运行 `"$BRIDGE" setup --assistant muse` 查看指引。安装 Python 包不会在 Muse 上自动创建脚本或修改投递目标。

## 使用前要知道

- 本机 Codex 只能在配置允许的范围内工作。已有 Dot 使用自己的工具权限。两边不自动共享电脑里的对话和项目。
- 数据目录里可能有登录信息、消息、附件和任务记录。请把它放在仓库和共享目录之外。不要上传二维码、凭据、真实配置、私人附件或完整日志。
- 本版以模拟微信和助理的离线检查为准。检查范围与已知限制见[版本与测试说明](docs/00-overview/README.md)。长期在线、手机收发和平台更新需要按版本实际验证。

[公共收发](docs/lines/01-core/README.md) · [两种 Codex 接法的区别](docs/lines/03-codex/README.md) · [贡献指南](CONTRIBUTING.md) · [安全反馈](SECURITY.md) · [MIT 许可](LICENSE)
