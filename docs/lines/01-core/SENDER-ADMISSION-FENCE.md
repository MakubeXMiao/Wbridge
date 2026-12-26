# sender unknown 与任务准入的共同屏障

任务 `WBR-00-20261117-MUSE-QA-REPAIR`，修复 00 对固定 `7c1668c` 前审的 R1-P2-01。原扫描虽然能够识别已有 unknown，但扫描返回后、任务或路由提交前仍可由 flusher 写入 unknown，因此旧 P2-04 不能视为完全闭合。

这里的 `7c1668c` 是历史 01 公共修复候选 `7c1668c5a0fa561fda0057ba27c3356124ad11dd`，以 `7c1d2a17e909711deafd830b0996cb05da9df44d` 为父；它不是 b9c4faa 包的 HEAD，也不是公开基线名称。本页描述的共同屏障是该候选后续追加、再由 00 集成到 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0` 的修复。R2 以 b9c4faa 核查，历史 SHA 不替代新版本的测试绑定。

本轮复用既有 `message_receipt_lock`，不新增外部协议、分布式锁或重试机制。任务派发从 unknown 检查直到 backend 数据库 running 事务提交持同一屏障；路由变更由 ingest 原有 receipt 临界区保护至事务提交。sender 的 `_fail_job` 在这把锁内原子保存 failed 记录，再撤销 sending 副本；坏 pending 文件直接隔离至 failed 的备用路径也使用同锁。

线性化点是持锁期间的持久提交顺序：unknown 先提交，则后来的任务/切换不能通过；准入先提交，则保留此前已提交的真实任务/路由，不把它追溯改成未准入。之后的准入仍受 unknown 门禁，既有任务不因检查重试而重复启动。测试用两个线程和事件屏障证明两种先后，不以同线程重入 sender 的夹具代替并发核验。

failed 写入失败时保留原 sending 文件。新任务准入还会保守等待所有 sending 单元收口，避免 failed 未写成时把不明发送看成不存在；`/status` 显示发送尚未收口。pending/sending 共用显式、有限的 scandir 判据，读取错误或超界是“不可核对”，保持冻结并在 status 提示，不用会吞 OSError 的 glob 将坏目录当空。正常 flusher 恢复继续使用原发送状态和原身份，不重新 POST unknown。failed 与 SHA 人工决定、发送账本、队列及游标不清空、不回退。

屏障只围住本机文件/数据库的短提交；最终 HTTP、driver 创建/start、远端请求准备及 provider 清理在锁外。异常通过上下文管理释放锁；进程退出由 OS 释放文件锁。锁顺序是 receipt 屏障在外，原 backend 或 dead-letter 状态短锁在内；人工审核原状态锁不反向领取 receipt。锁、磁盘或证据读取失败维持冻结/停止，不降级为准入成功。

适用范围仍是同机同 OS 用户的单 bot 接收模型，不提供跨主机 fencing。未操作真实服务或手机；最终组合 SHA 的独立 06 由 00 安排。

## P3-09：审批交付后本地记账不明

诊断位置是实际 `WECHAT_BRIDGE_DIR` 下的 `state/approval_delivery_unknown/<digest>.json`，不是 Muse Hook 目录。文件名 digest 来自执行 ID 与审批 ID 的组合，不是 action_digest 本身；源代码位置为 `Dispatcher._deliver_decision`。诊断仅含 schema_version、固定 error_code=`approval_delivery_commit_unknown`、execution_id、attempt_id、approval_id 与 action_digest，不是审批工具正文或 token。文件写入也可能失败，不能凭没有文件断言审批未交付。

只读处置顺序：先由该实例实际部署记录确定原状态根、解释器、源码/补丁、进程启动时间及 supervisor，保留当时证据；在本机检查上述固定字段，按执行/attempt/审批身份对应原审批与 job 状态，并区分“已经交付但本地提交未确认”和“远端是否执行尚未核实”。诊断副本对外只交这些标识和摘要，不附审批正文、凭据或完整库。现有 PEPE `remote-inspect` 不支持 Codex/CC 审批核验，不能替代此处的对应关系取证。

正常完成本地恢复时，原 fail-stop/recover 会把相应审批置为 invalidated、job 置为 unknown；若恢复仍因存储失败而未完成，按实际未决状态记录，不能倒填这些已提交结果。本批没有受控审批恢复命令。禁止凭该诊断重复 respond、将审批直接改 consumed、解冻 job 或补发输出。output 的 unknown、failed/sending 的发送 unknown 与 job/provider unknown 是不同状态，不能用其中一项处理结果代替其他项；输出恢复仅作为 R2 方案交 00 审核，不提供手工 SQL 绕过。

清理状态须按该实例真实的受管进程、子进程和锁证据核对。原收尾等待或 PID 文件消失不证明进程/远端停止；无法确认时保持“未确认停止”。这里不编造实际部署路径、PID、服务名或 stop/kill 命令，也不以删状态、删锁或强退来冒充完成清理。
