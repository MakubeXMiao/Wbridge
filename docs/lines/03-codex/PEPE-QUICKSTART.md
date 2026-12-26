# 云端 Dot 文字接入

[返回接入选择](README.md) · [配置示例](backends.pepe.example.json)

PEPE 是示例中的 Dot 实例名。微信桥每次把当前这条文字交给专用队列，由 Dot 用默认模型回答。桥不传图片、文件或本机项目，也不保证共享 Dot 主聊的历史。工具权限和确认由 Dot 平台管理，微信里不能逐项审批。

## 先确认 Dot 能独立接单

需要可用的 Dot 账号和已部署的 Dot2API 服务。桥使用提交和查询任务的身份，Dot 使用能订阅、领取并完成任务的工作身份。这条路线无需登录本机 Codex CLI。

在 Dot 中配置专用队列的 MCP 连接和事件处理任务。先用一条无隐私的测试文字，确认 Dot 能自动领取、读取 `payload.messages`，再把非空文字结果写回原任务。只有连接成功还不够。确保没有其他接单程序争用该队列，订阅恢复后检查积压任务。

## 配置并试用

**向导和手工方式二选一。** 如果 Dot 向导加 `--scan` 已完成绑定和配置，`state/backends.json` 已生成，直接[运行 doctor 并启动](README.md#预检和启动)。不要再次绑定或覆盖配置。中断时先[按提示续办](README.md#首次绑定微信)。

首次设置先在运行目录和仓库之外，按[云端示例](backends.pepe.example.json)准备一个仅自己可读写的配置文件（权限 `0600`）。

1. 只启用 `pepe`。保留 `default_backend` 和 `provider` 为 `pepe`，即使你的 Dot 叫别的名字。确认接受平台原生委派权限后使用示例中的 `execution_policy`。
2. 设置独立的 `account_scope` 和 `instance_id`。按服务配置填写 `tenant`、桥的调用身份 `principal` 和专用队列 `queue`。`base_url` 指向桥能访问的 Dot2API 服务，跨机器使用 HTTPS，明文 HTTP 只限本机回环地址。
3. `credential_env` 只填环境变量名。预检前安全设置对应凭据，确保运行向导、`doctor` 和服务的进程都能读取该环境变量。勿把凭据写进配置、网址、命令行或聊天。

- **推荐使用向导。** 按[仓库首页](../../../README.md#第一次安装)安装，再按[云端 Dot 步骤](../../../README.md#使用云端-dot-或-muse)设置独立的 `WECHAT_BRIDGE_DIR`。跳过本机 Codex 绑定，用 `"$BRIDGE" setup --assistant dot --config "/外部配置文件的绝对路径"` 预检，再在同一命令末尾加 `--scan`。成功后按上方说明检查并启动。
- **仅手工方式。** 尚未绑定时，先按[手工步骤](README.md#手工方式)绑定微信。`wait-login` 成功后才将准备好的配置保存到 `$WECHAT_BRIDGE_DIR/state/backends.json`，保持权限 `0600`。按[预检和启动](README.md#预检和启动)操作，确认默认后端为 `pepe`。`native_delegation_configured` 只表示已配置委派。

实际测试时分别核对 Dot 是否完成原任务、手机是否收到回复。

## 失败与停用

先发 `/status`。如果任务为 `unknown`，远端可能已经接单，**不要重复提交**。在运行桥的机器上，沿用原运行目录，执行 `wechat-bridge backends remote-inspect --execution-id <原任务编号>`，将尖括号及内容替换为以 `job-` 开头的编号。

- `submitting` 且没有 `task_id` 表示还不能确定是否提交成功。
- `bound` 表示本机保存了远端任务编号，可请队列管理员核对原任务。命令只查本机记录，不能找回远端结果。

按[停用说明](README.md#没收到回复或需要停用)停止桥。超时、取消或停止桥都不能证明 Dot 已停止执行。需要停掉自动接单时，另在 Dot 端停用本实例的订阅和处理任务，并核对在途任务。
