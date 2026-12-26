# CLI 与公共 Worker：36807de QA 核实

1.1 `send --to` 是本地操作员显式选择目标的既有选项；正常 `cmd_send → send_budget → current_scope` 仍校验登录 owner 与预算，不能从该选项推论可向任意用户外送。本轮保留选项及既有校验，不再加重复 owner 门或 `--force` 绕过。

1.2 一次新的 `send` 命令是一次新发送；本次既有 `cli:<uuid>` 操作键在首次外送 HTTP 前显示，配文与媒体仍使用独立子键，物理分片仍由原预算 callbacks 持久记账。新命令会产生新键，可能重发此前已经接受的配文；本轮没有新增同操作恢复参数或跨命令去重保证，不要把重跑命令当作安全重试。

1.3 CLI 分别显示 caption/media/text 的 `accepted`、`unknown`、`proven_unsent` 计数。`accepted` 仅是 API 接纳，不证明手机收到；在最终 POST 的 `before_send` 边界之后未取得结果时保持 unknown，媒体上传等发前失败可与之区分。操作键及固定状态写入现有有界 `serve-supervision.jsonl`，不保存正文、token、context；诊断失败不改变发送或预算结论。

1.4 如配文 accepted、媒体 proven_unsent/unknown，先凭本次操作键核对现有 reservations 和实际收件证据；unknown 不自动重发，不能清空账本或换键冒充原操作重试。CLI `status` 会列未人工 received/discarded 的 failed/ unknown；读取不可靠时显示“无法读取”，不会报成 0。CLI 本轮未新增失败队列恢复或幂等协议。

2.1 正常 Worker 回复入队时已完成原收据并移除 inbox。若维护/重放使 inbox 复活且已有 failed 覆盖，它现在显式列入 `wechat_stuck_message`，不会静默跳过；也不会凭 failed 或人工死信决定自动补写完成收据。

2.2 原死信文件、其摘要和人工 received/discarded 决定继续保留。复活输入需本机核对；新消息仍可正常领取，卡住提示可随其唤醒一起出现。

3.1 公共后端的 `driver.close()` 契约是 30 秒有界清理。serve 停止时先最多等待 flusher 10 秒，再最多等待非 daemon 的 backend worker 35 秒；若仍存活，会记录“保留进程等待清理，未确认停止”。

3.2 该日志不证明进程或远端执行已停止。非 daemon worker 可能继续让解释器存活，主循环已停止却仍有清理工作；不能仅以 PID 文件消失、run 返回或一次日志判断清理完成。核实际受管进程、子进程、锁与对应任务证据后按原运维策略处理。本轮不改成 daemon、不新增强退或自动杀进程策略。

3.3 审批交付后记账失败的实际诊断位置与只读取证步骤见 [P3-09 处置说明](SENDER-ADMISSION-FENCE.md#p3-09审批交付后本地记账不明)。具体服务名、PID、解释器及受管停止命令须来自该实例的部署记录，本页没有已验证的统一现场命令；清理证据不足时继续标记未确认停止，不以通用命令或删除 PID/锁文件代替核实。

4.1 `serve.lock` 约束一个 state 目录；bot lock 位于当前 OS 用户家目录下的本机 `flock`，可阻止同一用户在不同 state 目录重复轮询同一已知 bot ID。它不是跨主机或跨 OS 用户的分布式 fencing。

4.2 同一 bot 首期只允许单主机、单 OS 用户下的单受管 receiver；跨宿主迁移先证明原 receiver 已停，不能叠加未知实例。缺 bot ID 的历史 session 仅保留原 state 目录锁，不可据此宣称 bot 级互斥已验证。将来需要多机接管时另定分布式认领与恢复契约，不在本轮凭本机锁声明支持。

本文件只记录代码边界与隔离回归结论，不授权现场维护、删除、重启或发送测试消息。
