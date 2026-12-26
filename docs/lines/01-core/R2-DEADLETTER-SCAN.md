# R2：死信准入扫描与历史保留

本项针对 `QA-B9C4FAA-P3-02`，基线是 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0`。旧检查每次重新读取 review JSON 和所有 failed 正文，并先累计正文大小、后判断人工决定；已对账原件总量超过 16 MiB 后也会冻结，保留原件与恢复准入无法同时做到。

## 缓存的范围和失效

每个 Dispatcher 仅拥有自己的 `UnresolvedUnknownCache`，不建立全局跨状态根缓存或磁盘索引。缓存不持有文件描述符、正文、token 或新增审计数据，只留现有有界 journal、目录/文件 stamp、SHA 和有限 sender evidence。旧 `unresolved_unknown(base)` 调用继续有效，也可由本机调用者显式持有同一 cache。

| 观察对象 | 不变时的工作 | 变化或失败时的处理 |
| --- | --- | --- |
| root/state/outbox/failed | 每次重新打开并核所有者、类型、权限和目录身份 | 更换身份后清缓存；不安全、读取失败或检查中更换时返回不可核对 |
| review journal | 以原私有文件的 dev/ino/size/mtime_ns/ctime_ns 复用已解析记录和规范 stamp→SHA 索引 | 替换、原地改动、权限或锁异常会重新校验或冻结；坏 journal 不当作空记录 |
| failed 目录 | stamp 未变时复用有界名称表 | stamp 变化后重新列目录、移除已不存在的缓存项；发现变化不会直接批准准入 |
| 每个 failed 文件 | 即使目录未变也逐个打开、核私有属性和完整 stamp；正文未变则复用 SHA/sender evidence | 原地修改、同名替换、权限或读取异常不能命中旧正文；改动后按原证据重新判断 |

因此 warm 检查仍有 O(N) 元数据成本，用来识别目录 mtime 不变的原地修改；它消除的是无变化正文的重复 SHA/JSON 工作和无变化 journal 的重复解析，不宣称 O(1)、零 I/O 或固定毫秒数。合成测试只以实际读取/解析/hash 计数验证这点。

一致性仍基于受管 sender 的原子写入、receipt 共同屏障与 review journal 短锁。逐文件校验不是整目录跨文件的单一事务快照，也不是恶意同 UID 的防篡改证明；外部维护不能绕过该写入模型并发改库或改原件。缓存可在后续校验点识别原地改动，不将这一点夸称为任意并发编辑下的完整快照保证。

每个新 journal 版本先校验全部 canonical key/file/SHA 及 notice、人工决定、配对时间和有限数值；即使 failed 为空或只有 proven_unsent，也不能把无关坏审计行静默丢掉并返回空结果。可选 file_stamp 不是人工决定本身，缺失、畸形或冲突只取消跳读优化，继续核实际 SHA。

## 已对账历史与读取预算

合法 `received`/`discarded` 决定只有在 journal 的 canonical file/SHA/key 与当前精确 file stamp 匹配、原决定字段通过校验时，才能在冷检查中跳过正文。这些原件已经是同一份人工核对证据，不再计入本轮新读取正文的累计量。不能仅凭文件名、决定存在或过期缓存忽略一个新 unknown。缺少/不匹配的旧 stamp 不作为信任依据，仍须核实际 SHA；同名内容变化不能继承旧 SHA 的决定。

现有三项保护未提高：journal JSON 自身的 16 MiB 上限、目录 10,000 项上限、单个尚需读取的 failed 元数据 1 MiB 上限继续有效。另一个同值的 16 MiB 是单轮**新读取正文**预算，不再是全部历史原件的总容量。大量尚未校验、最终属 proven_unsent 或已对账的文件可由同一 cache 逐轮完成；预算用完时固定报 `dead_letter_scan_incomplete`，返回“不可核对”而非部分列表或空列表，后续 tick 复用已验证结果继续。一次性的无 cache 只读调用在超出单轮预算时仍可能报告不可核对，不冒充完整扫描。

新 unknown、未解决 unknown、坏证据和未完成检查仍阻止派发/切换。缓存没有替代现有共同 receipt 屏障：Dispatcher 的检查到 job/route 数据库 COMMIT 仍在同一短临界区，sender 的 failed 持久提交仍用该屏障；模型和网络不在锁内。锁或 I/O 错误不被缓存成“没有 unknown”。

## 保留与后续清理

本批全部保留 failed 原件和 review 审计，没有新 TTL、容量政策、删除、归档或清理 CLI，也不改 notice/reconcile 的记录形状和人工决定语义。不因原件总字节数超过 16 MiB 删除历史；也不能据此声称无限历史已经解决。journal 自身超界、目录项超界、单未校验文件超界或不可核对时仍保守冻结，应保全现场交 00/01 核查。

若未来确需归档，须另交 00 确认最小方案：默认零写 dry-run，以原 canonical 状态根、file/SHA/stamp、有效 closed 决定与完整审计为输入，输出候选、证据匹配结果及当前引用/未决状态等阻塞项。不执行删除、不静默换目录布局、不自动重建空账本；该草案不是已授权或已实现的新接口。

本修复仅形成隔离候选和合成验证，不表示现网进程已加载，也不覆盖真实微信/手机验收或长期运行。
