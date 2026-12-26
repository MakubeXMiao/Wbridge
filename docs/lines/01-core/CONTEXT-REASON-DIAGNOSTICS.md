# 近期上下文原因诊断

P3-13 仅补实际调用的净化持久诊断，不改变缓存保留策略、公共返回值或 Hook 输出。

公共 `context_commit` 在得到原结果后，向现有 `state/serve-supervision.jsonl` 写一条 `context_diagnostic`；`recent_context_maintain` 同样记录实际 recent 维护结果。字段只有固定 event/schema/component/operation/status/reason，以及诊断自身的有限非负时间戳。没有 entry/batch/message ID 或摘要、scope、正文、quotes、handle、lease、路径、token、context 或异常字符串。

status 与 reason 都严格按本地有限枚举净化。原有错误原因及 disabled、capsule_unavailable、no_candidate、invalid_candidate、source_expired、duplicate_batch、late_batch、historical_reference_unavailable、snapshot_too_large 等原有拒绝类别可被记录；applied、absent、unchanged、pruned、cleared、expired 等结果使用固定值。未知/畸形状态折为 unavailable，未知/畸形原因折为 context_unavailable，不截取或回显任意原字符串。该净化只影响日志，原业务结果保持不变。

日志复用现有 BoundedLogSink：单文件 256 KiB，保留一份备份，合作写者成功写入后两份合计不超过 512 KiB；单事件仍受现有 4096 字节上限约束。锁竞争不等待，磁盘不可用、危险文件、轮转失败或诊断异常可以丢弃该事件，不能影响已入队回复、缓存提交或维护结果。写前核现有可信 root/private state，不为诊断新建缺失状态目录。它是有界、best-effort 的观察记录，不是可靠投递或审批账本，也不是内容留存。

损坏、scope 不匹配/不可用或时钟倒退时，原来的整份 recent.json 安全清理继续；合法项的原始来源时间、48 小时 TTL、10 项上限和到期边界均不改变。未增加逐项挽救、跨批策略或任何额外原文保留。

该入口只记录实际经过 01 的 commit 调用与 recent maintain 调用。接入方根本未调用 commit，或者在到达本入口之前退出，01 无法据此生成真实调用证据；不能用日志缺失推断“没有候选”或其他根因，因为日志自身也可能丢失。这部分仍由 00 核对 02 接入及对应版本的实际调用证据。本批未改 Hook、现网或平台配置，未运行真实模型、微信或私人上下文。
