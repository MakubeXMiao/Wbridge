# 第一次用微信和本机 Codex 对话

适用于已经下载完整源码的 macOS 或 Linux 用户。先用独立的微信机器人和空工作目录试一条文字。需要本人有权使用的微信机器人入口，以及已安装、已登录的 Codex CLI。向导不会登录 Codex、复制账号文件或自动启动服务。

## 1. 从本地源码安装

进入有 [install.py](../../../install.py) 和 pyproject.toml 的源码根目录。建议使用 Python 3.12。可以先用 `python3 -I -B install.py --check` 只检查本地条件。正式安装只需执行一条命令。

```sh
python3 -I -B install.py
```

脚本在主目录新建仅本人可访问的 `.wbridge-venv`。它从本地源码安装 Wbridge，默认从 Python 包索引获取依赖的 wheel 文件。无需 sudo，不修改系统 Python、Shell 启动文件或旧环境。安装位置已存在时会停止。要另装一份，用 `--venv "$HOME/.wbridge-venv-new"` 指定新位置，并相应替换下文的命令路径。

离线安装可加 `--wheelhouse "/本机依赖目录的绝对路径"`。请提前备齐匹配当前系统和 Python 版本的 wheel，包括 setuptools、wheel、qrcode、Pillow、pycryptodome 和对应的依赖。预检只看本地条件，依赖能否完整安装要等安装时确认。失败后请保留未完成的目录，核对原因后另选空缺路径。

## 2. 选一个助理，先检查本机

在同一个终端设置命令和数据目录。换终端后请重新执行前两行，确保指向同一个实例。数据目录应在源码、虚拟环境和共享目录之外，使用全新路径，或本人独占、权限 0700 的空目录。

```sh
BRIDGE="$HOME/.wbridge-venv/bin/wechat-bridge"
export WECHAT_BRIDGE_DIR="$HOME/wbridge-data"
"$BRIDGE" setup
```

默认选择本机 Codex。预检从 PATH 查找 codex，检查依赖、路径和配置，不运行助理、不创建目录、不联网。找不到时可用 `--codex "/已安装的/codex"` 指定可执行文件的绝对路径。工作目录默认为 `$HOME/wbridge-work`，可以用 `--workspace "$HOME/another-empty-work"` 改成其他全新路径或专用空目录。两个目录不能相同或相互包含。

首次设置沿用显式审批和 workspace-write 策略。请核对每次审批请求，工作区写入限制无法保证外部文件都不可读。不要把私人文件放进试用目录。详情见[本机 Codex 说明](../03-codex/LOCAL-TESTING.md)。

## 3. 微信扫码并等待

确认使用新的独立机器人。请先检查其他电脑和服务，避免同一个机器人重复收件。如果上一步指定了其他选项，这里保留全部原选项再加 `--scan`。

```sh
"$BRIDGE" setup --scan
```

终端提示二维码已生成后，在本机打开 `$WECHAT_BRIDGE_DIR/qrcode.png`。用手机微信扫码并确认，保持命令运行。二维码刷新后重新打开图片。不要把二维码、验证码、登录记录或完整日志发给别人。

微信返回完整身份后，向导只在本实例保存会话，再写入 `state/backends.json` 并复用后端预检。本机 Codex 无需手填 JSON。成功后还没有启动收件服务。

## 4. 先诊断，再决定是否启动

```sh
"$BRIDGE" doctor
```

可以重复运行。该命令只检查本地身份记录、配置、运行条件和可核对的任务状态。空目录会提示未设置并返回非零。检查通过也不能证明微信登录仍有效、助理已登录、队列有人接单或手机已收到消息。

确认没有其他实例使用同一机器人，且本人准备好开始实际收发后，再单独运行以下命令。

```sh
"$BRIDGE" serve
```

保持终端运行，先在微信的 ClawBot 对话里发一条无隐私的短文字，等待手机实际收到回复。结果不明时不要重发或重新执行。停止前先核对在途任务，再在前台终端按 Ctrl+C，不要清空队列或删除数据目录。

## 设置中断怎么办

| 现象 | 下一步 |
| --- | --- |
| 目录已使用、路径重叠或权限不合适 | 保留原目录。检查 WECHAT_BRIDGE_DIR、工作目录及权限，首次绑定另用全新路径。 |
| 申请二维码失败或等候中断 | 先运行 `"$BRIDGE" doctor`。原向导未绑定且可以重新扫码时，使用原参数加 `--resume --scan`。 |
| 手机要求验证码或提示验证受限 | 当前版本不支持提交验证码，请停止重试，按手机提示处理。 |
| 已保存会话，配置尚未完成 | 原参数加 `--resume`。保留原助理、工作目录和输入配置，不会重复扫码。切勿混用旧版 login / wait-login 流程。 |
| 已有实例或登录锁被占用 | 先核对原终端和其他机器。不要抢锁、删除锁文件或再启一个服务。 |
| 有结果不明的任务或输出 | 先按[只读检查说明](R2-OUTPUT-INSPECT-A.md)或[远端任务检查](REMOTE-JOURNAL-INSPECT.md)核对。保留原件和账本。 |

## 已有云端 Dot 或 Muse

**Dot** 需要自己的 Dot2API、专用队列和已能接单的 Dot。先按[云端说明](../03-codex/PEPE-QUICKSTART.md)准备单一 pepe 配置，放在数据目录外的私有文件中，权限 0600。配置只填凭据环境变量名，在启动桥的环境中自行设置对应凭据。先用下面的命令检查，确认原生委派权限和外部监听后，再给同一命令加 `--scan`。后续仍按第 4 步诊断和启动。

```sh
"$BRIDGE" setup --assistant dot --config "$HOME/my-dot.json"
```

**Muse** 运行 `"$BRIDGE" setup --assistant muse` 查看人工核对提示。这里会停止，不扫码、不写配置。请按 [Muse 平台说明](../02-muse/README.md)核对完整源码、Hook 运行环境、旁聊目标及真实提示词。仅安装 Python 包无法完成平台接入。
