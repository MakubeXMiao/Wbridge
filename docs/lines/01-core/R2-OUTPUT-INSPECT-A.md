# R2：单 output 零写诊断 A

任务 `WBR-00-20261117-MUSE-QA-REPAIR-R2`。本候选只实现 A，不实现 B 的人工放弃、保全、审计 overlay 或门禁消费，也不实现 C 的 job/provider/远端恢复。它是本地只读观察，不是可执行的处置计划。

```sh
wechat-bridge backends output-inspect --output-id ORIGINAL_OUTPUT_ID --base /absolute/original/root
```

`--output-id` 必填；`--base` 省略时只计算既有 `WECHAT_BRIDGE_DIR` 默认路径，不建目录、不读 session/config。成功观察退出 0；固定脱敏错误退出 1；参数错误退出 2。成功表示读到稳定观察，不表示可以发送、切换后端、恢复任务或执行 B。

## 固定结果与含义

| 字段 | 含义 |
| --- | --- |
| `schema_version / ok / output_id / phase` | 版本 1、观察结果、调用者指定 ID、DB 原 phase；不改 phase |
| `inspection_only / execution_allowed` | 恒为 `true / false` |
| `local_action_candidate` | `review_only` 仅表示 unknown 且四目录同名副本为空，或仅有 matching pending；其余 `blocked`。不是 B 许可 |
| `would_clear_output_gate` | 恒为 `not_evaluated`；不能推断为可放行 |
| `digests.binding / payload / snapshot` | DB 声明绑定、冻结 output 正文、当前两次观察的规范化 SHA256；摘要不是凭据，也不证明当前 runtime 认证域已核 |
| `copies.pending / sending / sent / failed` | 每项固定 `status=absent/matching/conflict/invalid` 与原字节 SHA256/null，不输出正文、路径、context 或 token |
| `failed_review` | `not_present/open/unknown_open/closed`，只复用原 file+SHA 审计语义；closed 不转换为 output 放弃决定 |
| `related_job` | 固定有限状态/后端、原 attempt/instance 摘要、远端 journal 状态或 `not_recorded/not_applicable`，`remote_result` 恒 `not_checked` |
| `other_blockers` | 固定原因码；恒有 `global_gates_not_evaluated`、`local_writer_exclusion_not_verified`，并列目标 job、副本与可见其它 DB blocker |

`matching` 严格比较原 sender 使用的六项 authority：`message_id/to_user_id/text/media_path/client_key/backend_v1`，采用规范 JSON 保留精确类型，缺失 media_path 按既有 sender 的 null 语义。它不验证 B 所需完整 pending 信封/无发送尝试证明；context 更新或其它字段不属于这六项。DB phase、目标 output、关联 job/attempt/instance、当前冻结 PEPE 映射独立校验。不输出 owner/bot/执行 ID/实例原值、remote task ID、URL、输入或凭据。控制 output 不制造 job/远端身份。

`other_blockers` 只是本次可见的正向提示，不能表示已穷尽 inbox、旧 Hook、其它 failed、审批、副作用、预算或远端状态。即使只有 review_only、没有其它具体提示，两项恒定原因仍保留。文件缺失、journal 无记录、404、API accepted 或取消 ACK 都不成为未发送/手机收到/远端停止的证明。

## 零写与变化规则

1. 不实例化 `Store/BackendState`，不调用 transaction/recover/snapshot 写方，不 mkdir/chmod/迁移/checkpoint，不建锁文件、辅助文件或审计，不移动/删除/重发。目录 fd 的只读共享 flock 仅避免并发改 review journal，不声称覆盖 publisher/flusher。
2. 复用既有 `remote_inspect._read_transaction`：SQLite `mode=ro&cache=private`、query_only、显式读事务及 POSIX shared-lock bridge。主库原文件安全属性/路径/header/stamp 前后核对；不额外打开并关闭主库 fd 破坏 bridge。只接受 rollback-journal 主库，WAL header 或任何 `-wal/-shm/-journal` 对象一律 `output_inspect_sqlite_auxiliary_requires_review`，不清理、不用 immutable 绕过活动 WAL。不等待忙锁，锁/SQLite I/O 异常固定失败。
3. 固定 root/state/outbox/四目录 nofollow fd；root/outbox 依既有规则要求本用户且不可由组/其它用户写，state/四叶目录私有。前后比较路径身份及完整 dev/ino/size/mtime_ns/ctime_ns/mode/uid/nlink；每目录最多 10000 项，比较所有项的名称/完整元数据，并对目标同名普通私有单链接副本两次读取/hash。目标每份最多 1MiB。大小写别名、替换、权限或读入变化拒绝稳定结果。
4. 原 review journal 保留自身 16MiB 上限；只读解析、拒绝重复键/非有限数，核全部 canonical 审计行，再按目标当前 raw SHA 读取决定。不把未知/损坏审计当成空。非目标队列正文不读取。
5. DB 只检查本诊断所需 metadata/outputs/jobs/remote_tasks 的普通表与精确列形状，不声称完整数据库只有七/八表，也不做迁移。绑定、冻结 payload 及关联身份采用严格 JSON/摘要核对；有 PEPE 映射时复用既有 SELECT-only 验证，不请求网络。

在 SQLite 读事务仍存活时完成两次文件/目录观察及 source 检查；观察到身份、内容或摘要变化固定 `output_inspect_inconsistent`。不安全、缺失、超界、忙锁或无法读取也只返回固定 `output_inspect_*` 错误，无原始异常/路径/SQL。原目录缺失不补建。

这仍是稳定双观察，**不是跨 DB/四目录的原子全快照**。未观测到变化不证明全部本地 writer 停止，最后观察后也可能变化；结果不可直接消费为 B 授权/计划。未来 B 必须另有明确授权、离线排除 scheduler/publisher/flusher/相关维护写者，并重新核验冻结计划。本候选没有任何执行开关或可绕过的门禁。

## 合成验证与交接

只在临时 synthetic Store/SQLite fixture 上运行；实际诊断阶段封禁 Store/BackendState 构造与写事务，比较整棵 fixture 的前后内容/身份/权限/mtime/ctime 清单。独立 QA 需覆盖四目录组合、job unknown、PEPE 原映射、不安全文件/目录/别名、WAL/辅助文件/锁、路径及正文变化、坏 schema/binding/审计、参数和脱敏 canary。这里只保留方法，最终 PASS/FAIL、源码 SHA 和日志绑定见任务私有 `evidence/01/.../output-inspect`；旧 SHA 结果不能覆盖新改动。
