# R2 output unknown：本地处置候选

任务 `WBR-00-20261117-MUSE-QA-REPAIR-R2`，分析基线 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0`。**本页只给审阅方案，不提供 SQL、已存在的恢复命令或执行授权；未更改状态、队列或账本。** 本次按固定 `a07c0039685cd5ea58289a69ef42f6cb2fc99043` 的 06 设计复核收紧 B 的 D1–D4；A 的只读实现另行承办，C 不扩大。以下 sidecar、授权导入与 gate 消费均为待 00/人类确认的新本地维护契约，尚未实现。

## 一页归口摘要

**推荐：A 保持零写诊断；B 仅允许有排他证明的离线本地维护，保留 unknown 原事实，以私有 sidecar 记 do_not_send 并保全唯一匹配 pending。放弃输出不等于证明未发送，也不等于恢复 job/provider。B 当前只交设计，不实施。**

| 项目 | 可审的最小候选 |
| --- | --- |
| 输入 | 原 state 根、一个 output ID、原 DB 绑定/冻结 payload 摘要、当前版本与历史加载证据；不读凭据，不请求远端 |
| 现有状态 | publishing 重启变 unknown，sender 只认 admitted；pending残留与job/provider unknown是独立blocker；没有现成unknown恢复命令 |
| 具体改哪处 | A 由另一实现任务交只读候选；本页只修 B。选定 `state/output_reviews_v1/records/<review_key>/` sidecar，不加 DB 表；未来 `_busy`、`_start_next`、status 统一消费同一有效审计判据，sender 不改 |
| 用户表现 | dry-run明确列“哪一门禁仍阻塞、哪些证据不足、是否仅能计划本地放弃”，不显示“已恢复”。do_not_send只表示以后不交付这份输出，不写proven_unsent/received/provider stopped |
| 不变范围 | 原phase优先保留unknown；sender仍只认admitted；不改job/审批/remote任务状态，不重POST、不补发、不换key、不删队列/游标/账本 |
| 异常 | 仅 unknown＋无同名副本，或 unknown＋唯一完全匹配 pending 可候选；任意 sending/sent/failed、重复/冲突、不可读、授权不明、本地 writer 排他证据不足均拒绝 B；provider unknown 是独立 blocker，不是假装已停，也不是本地放弃意愿的否决理由 |
| 回滚 | 推荐unknown行加审计overlay：旧版本不懂审计仍冻结，避免新phase被旧门禁漏掉。不得把保全文件放回pending或删审计求解冻 |
| QA | 离线排他与 publisher/flusher/准入两种先后；四目录组合；planned→原子无覆盖保全→closed 的写/rename/fsync 故障；当前证据变化使 overlay 失效；旧 reader/回滚仍保守冻结；0 次远端与重 POST |
| 需确认 | 00 收一个 B 业务范围决定：允许人工放弃指定不明输出的未来交付，保全原件，只移除该 output 门禁；工程锁、布局与故障规则由本方案固定。未来实际动作另绑定具体冻结计划及授权；不要求人类选表名/锁，也不把 A 逐字段许可化 |

以下给出前后状态、拒绝原因及未来写路径必须解决的细节，均不是已经批准或实现的接口。

## 1. 已证缺口与不可合并的事实

1.1 本地 output 发布流程是 prepared→publishing→admitted；重启会把 publishing 改为 unknown。崩溃可发生在 pending 写入之前或之后。`managed_output_admitted` 仍只接受同绑定、同原输出字段、phase=admitted 的受管信封，unknown 不能获发送许可。当前没有正式 output recovery API、审计决定或 unknown→failed 语义。

1.2 06 在合成临时库验证：只把假设 phase 改为 failed，没有残留时 output busy 可清；有残留 pending 时路由仍 busy，但 `_start_next` 能启动别的 queued job；独立 job unknown 仍会阻派。故一条“unknown→failed”既不是现有恢复协议，也不能保证队列、路由、provider 全部解冻。

1.3 “用户决定放弃这个不明输出”与“证明它从未发送”是两种事实。手机未见、404、没有 task ID/文件/进程、API 接纳、取消 ACK 或本地发送记录缺失，均不能单独证明未发送/未执行/已停止。候选允许表达的是“不再尝试交付这份本地输出”，不能把人工选择重写为 proven_unsent、received 或 provider stopped。

1.4 output 本地发布、sender 最终 POST、backend job/provider 可能副作用、审批交付和 remote task 映射分别保留。处理一个 output 不修改 job、approvals、remote_tasks、会话或原发送身份；不重新 POST、不换 key、不自动重投结果，不清队列/游标/账本。

## 2. 最小工作分段

| 阶段 | 建议范围 | 本轮状态 |
| --- | --- | --- |
| A：零写 dry-run | 检查一个 output 的冻结身份、原 payload 摘要、关联副本及独立门禁，只输出 review_only；would_clear_output_gate=not_evaluated、execution_allowed=false，不生成可执行保全计划 | 具体只读候选与字段见 [诊断 A](R2-OUTPUT-INSPECT-A.md)；不构造会建库/恢复的 Store/BackendState |
| B：离线人工 do_not_send | 有排他证明的本地维护，只处置 unknown＋无同名副本或唯一 matching pending；sidecar 保全与审计只影响这一 output gate | 新写契约，待 00/人类确认；本轮仅修文档，不实施、不移动实际原件 |
| C：job/provider/remote 恢复 | 原认证域查 ID、operator 绑定、停止证据、job unknown 结案、结果重取/发布或重新准入 | 不属于 A/B；涉及 01/03，由 00 另派并确认 |

建议先固定 A 的只读范围与 B 的候选模型，不把 A 的结果说成恢复成功。对外默认零写；dry-run 不 GET、SSH、启动进程或访问凭据。

## 3. dry-run 的最小输入、核验与输出

3.1 输入只指定原 state 根与一个稳定 output ID；绑定当前候选/执行者证据并核原 DB identity（owner/bot/base/config 摘要）、output 原 payload 的 canonical SHA、当前 phase。不能只凭当前磁盘 HEAD 倒填历史进程加载版本。原绑定、当前处理者版本或当前运行隔离不能确认时，不可执行写处置。历史源码/Hook/prompt/投递版本证据缺失则明确记“历史事实不明”，不据此证明未发；用户仍可表达 do_not_send 意愿，但它须受当前可核的执行屏障保护，并保留历史 unknown，不得被包装成未发送证明或整体恢复。

3.2 A 可运行态只读检查四目录同名副本：pending、sending、sent、failed；但不把分步读取称为天然跨 DB/文件的原子快照。核验前后 DB/目录/文件身份、stamp 或关联行变化，忙锁、SQLite 辅助文件不能在既有只读规则内安全解释，或任何读取失败时，结果为 `inconsistent/changed/unavailable`，不输出可直接执行的肯定写计划；B 必须离线重新核验，不能消费 A 的陈旧快照。A 不 recover、建目录、chmod、checkpoint、迁移，不实例化 Store/BackendState。记录固定存在/类型/安全属性、file stamp/SHA，并核 message_id、client_key、backend_v1、to/text/media 等原字段。正文/URL/token/context/lease/绝对材料路径不进 stdout；原件不能上传到报告。A 的具体只读事务与脱敏字段由其承办候选固定，不由本次 B 修订改成新的写权限。

3.3 有关联 execution/attempt/instance 时同时核 job 与 frozen remote identity，列明独立阻塞，不查询远端。控制输出无 job 时明确标 control，不制造 provider 身份；有 job 时不能凭最后一条文字推定 job 已终止。现行 PEPE journal prepared/submitting/bound 只表示原提交/映射阶段；本地 inspect 的 remote_result=not_checked 保持原含义。

3.4 候选 dry-run 结果逻辑字段：指定 output ID、绑定/原 payload/快照摘要、当前 phase、四目录副本的固定状态及 SHA、job/provider_evidence 的固定类别、`local_action_candidate`、`would_clear_output_gate`、`other_blockers`、`inspection_only=true`。任何不可读、冲突、变化、未知 schema 或缺少证据均给固定拒绝/待核代码，不回显 SQL/异常原文。具体公开字段与命令名由 A 的可审实现固定，不要求人类逐字段批准；此处不表示当前存在可执行接口。

| 前置状态 | A 应给出的结论 | B 不能越过的边界 |
| --- | --- | --- |
| output unknown，无同名副本，绑定匹配 | 可以列为本地 do_not_send 的审阅候选；不证明未发送 | 当前处理者/运行隔离仍须可核；历史缺失保留 unknown，文件缺失本身不能作为未投递证明 |
| unknown，仅一个完全匹配的 pending | 本地输出仍无发送许可；A 仅列残留证据，B 的计划仍须另行离线核定 | 不只改 DB phase 后留 pending，也不删除它；先明确保全与审计的崩溃一致性 |
| 任意 sending、sent、failed，或副本/摘要冲突 | B 明确 reject；分别列 sending_unsettled/terminal_copy_present/copy_conflict | 不写本 output 的 planned/closed，不移动任何副本；failed 即使已有 received/discarded 也只走原 file+SHA 协议，不复制为 output-review |
| job 为 running/waiting_approval/cancelling/unknown | 明确列独立 blocker；本地 output 决定不能恢复整个派发 | provider/审批/远端副作用不因放弃一条回复而消失 |
| output 不是 unknown、已审计、身份/文件变化 | 非候选、幂等结果或冲突结果，明确区分 | 不从 prepared/admitted 等正常阶段强行转为恢复，不把旧计划套给新字节 |

## 4. D1：B 固定为排他证明充分的离线本地维护

4.1 **receipt fence 不是全 writer 锁。** 基线 `Dispatcher.publish()` 在 SQLite publishing 提交、pending 发布与 admitted 更新之间分步，未持 receipt；flusher 的认领、sending 恢复、sent 移动也并非全在该锁内。B 不设计在线协调新协议：必须先证明本机相关 writer 已停止/退出、调度入口被受信维护操作者禁止自动重启，且排他控制覆盖本次重验到持久化收尾。不能凭 PID 文件消失、一次日志、join 超时或只取得 receipt 锁作此证明；未知自定义 writer/无法枚举的旧版本 writer 直接 `local_writer_exclusion_unproven`。

| 必须排除的本地 writer | 涉及对象；应有的排他证据 |
| --- | --- |
| 同一 bot/state 的 serve 主进程及其 flusher、发送/CDN 本地子执行者、启动/自恢复路径 | 四目录、receipt/session/媒体引用；经核的实际进程/线程/子执行者退出与重启入口抑制，原进程启动身份/包版本可追溯；serve 锁释放不足以替代子执行者退出证明 |
| 受管 Dispatcher/scheduler，包括 publish、poll/approval 回调及 acquire/close/recover | outputs/jobs/approvals/remote_tasks 和 pending；scheduler 实例与子任务已退出、无未完成本地回调，backend-worker 锁可独占；远端任务仍可能继续，另列 blocker |
| Muse/legacy WorkerState、Hook/worker 回复发布与 recover-batch，以及所有配置 legacy/worker state roots | reply_batches、pending、receipt/claim、sent prune；已核实际运行版本/外部 state roots，全部相关本地写者退出；不依赖它们恰好使用 receipt 锁 |
| 同根 CLI/人工维护/定时器 | login/bind/config 写者、直接 send、deadletter notice/reconcile、retention、附件维护、旧脚本/备份还原/同步工具；维护窗口内无并发写或发送，入口抑制明确；不能仅查当前三个服务名 |

这里排除的是**本地修改者及本地发送执行者**。远端 provider 未停止或 job unknown 不伪装成 stopped；它们可与“放弃本地输出意愿”并存，但 B 不解除其任何门禁。未知远端状态不是本地排他证明，反之亦然。

4.2 候选固定锁序为：安全打开并固定 canonical root/state 目录身份 → `media_usage.lock` EX/NB → `serve.lock` EX/NB → `message_receipts.lock` EX/NB → `backend-worker.lock` EX/NB → state 目录的 review `flock` EX/NB → SQLite **只读**事务。前四锁序沿现离线 media retention；全部非阻塞，任一失败立即逆序释放并拒绝，不持部分锁等待。state 目录锁与现 deadletter review journal 共用同一对象；B 不反向拿 claim/Hook 锁，不调用 Store/BackendState/Dispatcher 构造器或 recover，不制造 DB 写事务。新 sidecar 不需要第二种“全 writer 锁”。原锁文件缺失、不安全或被替换即拒绝，B 不为通过检查创建/替换原锁。

4.3 上述锁是离线排他的辅助核验，**不约束忽略锁的旧/自定义 writer**；所有者、目录 fd、所有锁 fd 与路径 inode 关系及媒体 client pins 也须复核。固定 DB 必须为原私有普通单链接文件、精确已支持 schema，且无 WAL/SHM/journal 活动/遗留不能解释；遇此类辅助文件一律拒绝，本工具不 checkpoint/删文件。仅在已证离线、无这些辅助文件后采用现有只读模式固定 DB 快照，前后核文件及 binding/output/关联 identity。B 不写 backend DB。

4.4 三个重验点固定为：取得所有排他条件后、写 planned 之前；保全前；写 closed 之前。每次重验原 DB identity/binding、output phase/payload、四目录/sidecar、安全属性及授权/计划绑定；改变即冲突冻结，不重算一个“当前看似合适”的新计划。锁/排他控制持续到 closed 或故障现场已保全、最终目录同步/复核完成；途中失去排他证明即停止并保留现场。掉电/退出后不得自动恢复 writer，需在仍受控的离线窗口重新核验，现有部署能否提供这种控制须有证据，不能宣称已经具备。

## 5. D2/D3：固定 sidecar、授权与可处置副本

5.1 **选定 sidecar，不加 DB 表。** `outputs.phase` 全程保持 unknown；无新 output phase、DB 列/表、provider 字段或发送许可。布局固定为原 state 根下 `state/output_reviews_v1/records/<review_key>/`，其中 `review_key` 是 canonical JSON `["output_review_v1", binding_digest, output_id, output_payload_sha256]` 的 SHA256 小写64位。每个目录只允许以下定义对象及有界临时写入文件，未知对象/多份审计拒绝；路径不由调用方指定：

| 文件 | 含义与不可变关系 |
| --- | --- |
| `authorization.json` | 受信 00 授权导入回执，绑定人类决定来源摘要、任务/范围决定、具体冻结 plan hash、原 state/DB/output、批准动作、授权执行者/运行版本与有效/撤回条件；不是自由文本授权 |
| `planned.json` | schema/version=1、review_key、do_not_send、完整 canonical 计划与 plan hash、authorization hash、初始原件清单及本地维护窗口/执行者证据摘要；只发布一次，不覆盖改写 |
| `original.pending.json` | 仅初始计划为唯一 matching pending 时存在；原文件通过同文件系统原子无覆盖 rename 保全，字节不改、不复制正文进审计；原计划为空时必须不存在 |
| `closed.json` | state=`closed_no_send`，绑定上述授权/plan/原输出、保全前后关系与当前目标完整 stamp/SHA、实际维护执行者/版本与收尾结果；只发布一次，不覆盖；不写 received/proven_unsent/stopped |

目录0700、文件0600，当前维护 UID 所有，普通文件单链接、无符号链接；按目录 fd 安全打开，父链/根身份不漂移、同文件系统，权限或路径不明拒绝。新目录逐级创建后同步其父目录；若只能跨文件系统复制或平台不能提供已验证的原子 no-replace rename，B 拒绝，不用 exists＋replace 模拟。临时文件唯一命名、0600、保留任何失败残留供核对；不顺手清理孤儿。表名/锁/目录由此候选固定，不交人类猜选。

5.2 **可信授权链固定为“00 人类决定记录 → 冻结 plan hash → 已授权本机维护执行者与运行版本”。** 先由 00 直接确认本页 B 业务范围；未来实际 output 必须另有 00 呈给人类的脱敏冻结计划及人类明确响应。受控 00 交接路径核原人类来源记录/任务归口、记录版本与字节摘要、批准动作及撤回情况，再把授权回执交给绑定的本机维护执行者；该执行者核自身身份、可执行/源码 SHA、原解释器/包与本次进程启动身份并重验计划。授权回执只保存来源 ID/摘要、动作、主体/版本和有效条件，不抄聊天正文、凭据、token/context/lease。任意 CLI 正文、调用者给的文件路径、`--authorized`、自由字符串/`authorized=true`、仅 plan hash 存在都不能生成授权。

这是一项**待实现和确认的受信本机交接约定**，没有现成签名密钥/验证服务；本轮不引入它们。新 B 未具备可核的 00 来源导入与执行者绑定前不得启用。持久回执依赖与现私有 DB 相同的可信本机执行代码及同 UID 管理边界，不声称抵御恶意同 UID 改写全部状态；00 原记录不可核、撤回、scope/版本/执行者不符、过期或授权不明时均不消费 overlay。gate 不能把一个未受信导入的 JSON 仅因字段齐全视为授权。

原进程退出后的续步只有在受信决定明确允许同一主体/版本继续**同一冻结计划**时才可进行；新进程启动身份与新的离线排他证据记入最终 closed 的续步关系，不改原 planned/plan hash，也不倒填旧窗口已成功。未允许新实例续步、版本改变或决定失效时只读拒绝，交00重新确认；不能用“相同决定幂等”绕过执行者绑定。

5.3 计划至少冻结：原 canonical base、root/state/DB 文件身份与 metadata binding（owner/bot/config/base）摘要；output ID、unknown phase、原 payload canonical SHA；job/control 分类及原 execution/attempt/backend instance/frozen remote mapping（存在时）的 identity 摘要；维护执行者版本与排他证据；四目录同名对象的**完整**存在清单；每个原件 raw SHA、原 stamp、安全属性及精确语义匹配结果；确定的空清单或唯一 pending→固定目标关系。plan hash 使用严格 canonical JSON（精确 schema/键、拒绝重复键/非有限数/未知版本），不包含由其自身产生的 hash/closed 结果；授权另绑定该 plan hash。raw SHA 与 payload canonical SHA 分列，不能只凭名字、部分字段或调用方正文匹配。pending 必须与冻结 output 信封完整语义一致；多余投递进度/已尝试状态、别名/覆盖组关系或未知字段无法完整核定时拒绝。历史 loaded-version 缺失保留 unknown，不倒填。

root/state/DB 的长期绑定指 dev/ino、所有者/类型/安全属性及原 metadata binding、目标 output/原关联 identity；离线快照的完整 DB/目录 stamp 只用于本次变化检测，不能把后续无关 job 的合法更新当成旧审计失效，也不能忽略目标行/身份变化。本次创建 sidecar 引起的父目录 mtime/ctime 变化属于已列明的本工具转换，须以相同固定目录 fd/身份复核；不得泛化为容许外部变更。

| pending | sending | sent | failed | 首次 B 结论/可写范围 |
| --- | --- | --- | --- | --- |
| 无 | 无 | 无 | 无 | `candidate_empty`；其它前置与授权全过后可写明确空清单 planned/closed，绝不据无文件推断未发 |
| 唯一安全、完全匹配原信封 | 无 | 无 | 无 | `candidate_matching_pending`；可计划保全这唯一原件，再闭合 |
| 有但不安全/不可读/不完整匹配 | 无 | 无 | 无 | reject `pending_evidence_invalid`；不写 planned/closed、不移动 |
| 任意 | 有 | 任意 | 任意 | reject `sending_unsettled`；不写 planned/closed、不移动 |
| 任意 | 无 | 有 | 任意 | reject `terminal_copy_present`；不写 planned/closed、不移动 |
| 任意 | 无 | 无 | 有 | reject `terminal_copy_present`；无论 failed 是 unknown/proven_unsent/已对账，一概由原协议处理，不复制其决定 |
| 目录不可读、名称/大小写别名/对象冲突、多份或摘要变化 | 任意 | 任意 | 任意 | reject `copy_conflict/evidence_unavailable`；不选一份移动，不删掉另一份“修正” |

output 非 unknown、原绑定变化或未知 schema 也一律拒绝。已有同 review_key 的审计不按“首次 B”再写：同授权/计划且全证据吻合给幂等核验结果；不同计划/决定/授权或孤儿对象给冲突；只有5.5指定的同一计划续步可继续。上述拒绝不创建本 output 审计或移动任何对象。

5.4 **固定持久化顺序**，不在锁内访问远端、等模型或等人类响应：

1. 人类先确认冻结计划；进入4节排他窗口并重新计算相同 plan hash，确认 sidecar 无冲突。安全创建所需私有目录并逐级 fsync 父目录；按5.2受信导入 `authorization.json`，文件 fsync→原子无覆盖发布→父目录 fsync，再同法发布 `planned.json` 并复读核对。未完成 planned 持久化前绝不移动源。
2. 原计划为空则不创建保全目标；再次证明四目录同名对象全无。原计划含唯一 pending 时，重新核源完整 stamp/raw SHA/绑定和目标不存在，通过同文件系统原子 no-replace rename 从 `outbox/pending/<output_id>.json` 移到该记录的 `original.pending.json`。既有目标绝不覆盖。
3. 核源已无、目标 raw 字节/SHA 与计划相同、dev/ino/size/mtime/owner/单链接/私有属性符合该次原件；rename 造成位置/ctime 的变化是**计划内转换**，不是要求目标原 stamp 与源 ctime 完全相等。目标 inode/字节或其它属性不符是外部冲突。fsync 原件 fd→目标父目录→源 pending 父目录，两个父目录都须成功；原计划为空则核目标也无。
4. 再核 DB/binding/output phase/payload、四目录全无同名对象、授权仍有效及保全关系；写 `closed.json` 临时文件并 fsync→原子无覆盖发布→记录父目录 fsync。closed 绑定 planned/authorization hash、原 source stamp 与实际目标完整 stamp/raw SHA，空计划则绑定显式空结果；最后复读所有关联证据。成功才报告局部闭合，逆序释放锁与维护控制。

任何 write/rename/fsync/重验失败都不得启动本地 writer 或报告完成；维持离线控制、保留可见现场。崩溃后 closed 文件可见不等于曾完成最后一次 fsync；只能在同样有授权/排他证明的离线复核中核全部证据、完成所需同步并给幂等结果。没有有效续步授权时只读拒绝。不能靠额外“成功文件”声称证明掉电前 fsync 返回，更不能在失败后自动补发或清账。

5.5 **冲突/故障闭合表**：

| 审计与原件现状 | gate 与续步固定结果 |
| --- | --- |
| planned＋计划中的源唯一存在，目标无 | 仍冻结；仅同一有效人类决定明确允许继续该冻结计划、重新取得离线排他并核完整 source stamp/SHA 后，可继续原保全步骤；不改计划 |
| planned＋目标唯一存在、源无，符合计划内 source→target inode/字节关系 | 仍冻结；不凭目标存在当 closed。核授权/原计划/转换关系、同步文件及双方父目录、重验后才可闭合同一本地步骤 |
| planned＋源/目标两处都有，或计划应有原件却两处都无 | 冲突/缺失，冻结；不删其一、不补造原件/closed、不把缺失改成空计划 |
| 无 planned 却有保全目标，或仅授权/临时文件/未知审计 | orphan/不完整，冻结；不倒造已批准/已完成审计。仅授权未动原件的重试也须从受信00原冻结计划重验，不能据当前状态自造计划 |
| closed＋目标变字节/身份/权限、丢失；原 pending 重现；sending/sent/failed 出现 | overlay 立即不可消费，冻结并保留诊断；不删审计/副本，不重发。其它新 blocker 也独立保留 |
| closed＋授权/计划/schema/DB binding/payload 变化或来源无法核定 | overlay 不可消费，冻结；不使用曾经 closed 的缓存结论 |
| 原计划为空，planned/closed 的空清单及当前四目录/目标仍均为空 | planned 仍冻结；有效 closed 可在全套核验后仅移除此 output gate；不得事后用“没文件”伪造原空计划 |
| closed 完整且同决定/同计划/全证据仍匹配 | 只返回该 output 的幂等闭合；不重复移动/写审计、不重置原 output，不表示其它门禁已清 |

5.6 **引用与旧版兼容范围**：不新增 DB 表，避免基线 retention 只接受精确七表/八表时触发 `unknown_reference_database`；不放宽此 schema 防护。sidecar 位于旧 sender 从不扫描的非 outbox 位置，保全文件保持 `.json` 原字节；现 retention 的整根 JSON 引用扫描可继续看到原 `media_path` 等引用，原 outputs payload 也未删。审计只放摘要/固定类别，不新增会被旧引用 reader 误解的相对 `path/media_path` 字段，不做媒体副本、TTL、删除或回流接口。新目录/JSON仍计入现有深度、文件数、字节预算；坏 JSON、未知引用、遗留 `.tmp-`、不支持对象会使旧 reader 保守冻结，**不能承诺全透明或功能等价**，须合成兼容验证后才实施。旧程序不懂 overlay 仍看见 unknown；回滚不删审计、不把保全副本放回 pending、不改 admitted，保守冻结不是整体恢复。

## 6. D4：只移除这一 output 的门禁贡献

6.1 未来统一的 `effective_output_review` 判据必须在同一最终候选中供 `_busy`、`_start_next`、status 使用：精确支持 schema、受信授权/plan/closed 链有效，原 DB/binding/output unknown 与 payload/关联 identity 不变，四目录全无同名副本，保全对象符合原计划与 closed 当前 stamp/SHA。任一不可读/缺失/改变返回不可消费；每次当前证据重验，不能缓存“曾 closed”永久放行。sender 继续只认 admitted，任何 overlay 均不授予 POST 或再发布资格。

| 当前 output 行/审计 | 本行贡献 `blocks_unknown_output` | 发送资格/说明 |
| --- | --- | --- |
| unknown，未审计/planned/审计缺损或未知 schema/授权不明 | true | 无；诊断固定原因 |
| unknown，closed 但原件/四目录/DB/授权任一不满足 | true | 无；保持不明事实，标失效审计 |
| unknown，有效 closed_no_send 且全部当前证据匹配 | false，仅这一行 | 仍无；含义只是不再交付该本地输出 |
| prepared/publishing/admitted/其它 phase | overlay 不适用 | 保留各调用点原 phase 规则；不能用本审计跳过 prepared/publishing 或改成 admitted |
| DB/目录/审计无法安全检查 | unavailable，按阻塞处理 | 不把不可读当0个 unknown |

6.2 `would_clear_output_gate` 只投影指定 output 的门禁贡献，不等于 dispatcher 可运行。局部结果与其它检查按“任一阻塞或不可核对即保留原阻塞”组合；原 `_busy` 与 `_start_next` 对其它 phase/队列/路由的不同用途不被统一审计趁机改写：

| 本 output overlay | 其它现有状态 | 固定结果 |
| --- | --- | --- |
| 无效 | 任意 | 本 output 仍阻塞；另列其它 blocker |
| 有效 | 另一个 unknown output | 另一行仍阻塞，不批量放弃 |
| 有效 | 另一个 prepared/publishing output | 保留原路由/发布阶段规则，不改其 phase/权限 |
| 有效 | job running/waiting_approval/cancelling/unknown，或原 provider/审批约束 | 保留原 job/provider gate；B 不结案、不取消、不改 remote mapping |
| 有效 | sending 存在/不可读、pending 不可读、failed unknown 或 deadletter scan unavailable/incomplete | 保留原 queue/deadletter gate；不能被 output-review 覆盖 |
| 有效 | 其它 pending/legacy 工作存在 | 保留原各调用点业务规则：route `_busy` 可仍 busy；`_start_next` 原可接受的普通 pending 不新增/放宽规则；不称整体恢复 |
| 有效 | 当前范围全部其它门禁均可核且按原规则无阻塞 | 只可说指定 output 不再构成本地 output gate；是否派发仍由原调度条件决定，不能说 provider 已停止/可以安全重跑 |

最终集成还须核与当前 deadletter cache 接线无旁路；本次设计修订不评判 cache WIP，不把其缓存或人工 received/discarded 转换为 output 授权。

## 7. 需确认、合成 QA 与交付限制

7.1 00 向人类收一个最小 B 业务范围决定即可：**对指定不明本地输出决定以后不再交付，保留 unknown 与审计，必要时保全唯一匹配 pending，只移除此 output 的门禁影响，其余 job/provider/死信 unknown 原样冻结，绝不补发或重跑。** 选定的锁/sidecar/故障规则是01工程提案，不要求人类逐项选技术设施；B 范围决定也不授权处置任意现场 output。未来实际动作仍须有具体冻结计划、人类响应、受信00交接与本机执行者绑定。未确认前仅可继续 A 与设计/合成验证；C 仍需00另派01/03，不加入本批。

7.2 后续 B 实施前必须以纯合成状态集中验证，下表是验收要求，**本次仅改文档，没有执行这些测试**：

| QA 组 | 必须观测到的结果 |
| --- | --- |
| publisher/flusher/准入先于维护，维护先于它们；以及不遵守 receipt 的 publisher | writer 活跃或锁/重启抑制证据不足时拒绝B，无 planned/移动；维护排他期间新受管 writer 不能进入，解除控制前完成重验；不重发、不覆盖、不误解冻 |
| serve 父已退但 flusher/本地子执行者未确认退出、旧 Hook/外部 state writer/自启动入口漏项 | 本地排他不足拒绝；不把远端 unknown 当本地停止证明；未知 writer 不靠零次采样推定不存在 |
| 两个 publishing 崩溃点及全部四目录组合 | 仅空与唯一完全匹配 pending 为候选；sent/failed（含已对账）/sending/别名/冲突均拒绝；不写其它行 |
| 每步 authorization/planned/closed write、file fsync、no-replace rename、源/目标父目录 fsync 注入失败及重启 | 按5.5冻结/续步；目录双存/双失/孤儿不删改，不越过未完成planned；闭合只在完整复核后；0次POST/provider调用 |
| 空计划、matching pending 预期 ctime 转换、同名替换/原地修改/EXDEV/目标已存在/锁路径替换 | 合法rename转换可验证；其它拒绝，无覆盖/复制/部分清账；源/目标原字节及raw SHA保留 |
| 伪CLI授权/自由字符串、错plan/output/root/config、错执行者/版本、撤回/过期、同计划重试/冲突计划 | 不受信输入不生成许可；同有效决定幂等，授权变更失效；重启续步须显式许可且仍核原计划 |
| closed 后删/坏审计、unknown schema、改目标/源重现/任意终态副本、改DB/attempt/mapping | busy/start/status使用同判据使该overlay失效；不可读不当空，不移除其它blocker |
| 每个独立 job/provider/其它output/deadletter/队列状态与有效/无效overlay交叉 | 符合6节真值表；sender只认admitted、无审计获得发送资格；取消ACK/API accepted/手机未见均不变成未发证明 |
| 精确7/8表旧reader、原件引用、预算/坏sidecar/临时文件与旧版回滚 | DB schema不变；有效JSON原引用仍可见；不支持/超预算保守冻结；旧版见unknown仍阻塞，绝不将保全件放回队列 |

7.3 对外仅报告 output ID/脱敏摘要、本地审计/保全状态、门禁贡献及剩余 blockers，不输出原 payload/URL/token/context/lease/绝对材料路径。没有受支持的 B 恢复入口时明确保全现场交00/01只读取证；不提供 SQL、删文件或未经确认的运行命令。此设计不是实施、设计批准、现场处置、整体恢复、真实微信/手机验收或发布证据，也不代替 P2-03 远端恢复设计。

## 8. 依据

- 固定基线：[output gate 与 recover](../../../wechat_bridge/backend_state.py)、[发布/准入/路由](../../../wechat_bridge/dispatcher.py)、[最终发送门禁](../../../wechat_bridge/serve.py)、[remote journal](../../../wechat_bridge/remote_tasks.py)、[现有只读 inspect](../../../wechat_bridge/remote_inspect.py)。链接会随未来分支变化，历史事实以本页完整基线 SHA 为准。
- 共享协调目录 `evidence/00/WBR-00-20261117-MUSE-QA-REPAIR-R2/deadletter-preflight/REPORT.md`、`probe-result.json`：两个发布崩溃点、残留 pending 与独立 job unknown 的结论均为固定 b9c4faa 的合成只读核验；其中假设 failed phase 仅在临时夹具中注入，不是现有维护协议。
- 原 `QA-REPORT-b9c4faa.md`，SHA256 `05441f4cdf2c32dc6f9dd314ec23f482850cebf497fc3b9f3e065d79ae720192`。报告所称手工 SQL/删文件不是本设计认可的恢复步骤。
- `evidence/00/WBR-00-20261117-MUSE-QA-REPAIR-R2/recovery-design-review/REPORT.md`：固定 a07c003 的设计 FAIL 及 D1–D4；本次修订逐项响应，不把它改写成批准。
- 固定 b9c4faa 源码：`dispatcher.py:86–98, 433–460, 693–708`（scheduler/recover、receipt准入、分步publish）；`serve.py:1209–1278, 1434–1476, 1699–1738, 1848–1862`（flusher/恢复/退出限界）；`store.py:35–56, 85–97`（Store副作用与receipt）；`worker_state.py:52–72, 549–595, 789–801`（外部worker状态/发布/恢复/prune）；`media_retention.py:21–35, 347–379, 402–470, 543–561`（引用扫描、精确表集、既有离线非阻塞锁序）；`backend_state.py:30–67, 117–156`（只认admitted、事务/recover）。这些是设计事实依据，不是本次运行命令或现场绑定证据。
