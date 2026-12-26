# 本地 remote journal 检查

本入口是 `WBR-00-20261117-MUSE-QA-REPAIR` 在公共候选 `7c1668c` 后的独立追加，只检查一个已有 PEPE execution 的本地记录，不恢复任务。

`7c1668c` 指历史 01 公共候选 `7c1668c5a0fa561fda0057ba27c3356124ad11dd`，不是本包基线或最终集成 SHA。本入口随后以独立追加提交进入 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0`；本轮 R2 从该集成版本核查。历史候选、公开基线和实际被测版本分别记录，不能互换。

```sh
wechat-bridge backends remote-inspect --base /absolute/original/state-root --execution-id job-ORIGINAL-ID
```

`--execution-id` 必填，不提供列表或跨账号扫描。`--base` 是包含 `state/backend_jobs.sqlite3` 的原状态根；省略时使用既有 `WECHAT_BRIDGE_DIR` 或默认根目录。不存在时返回固定错误，不创建目录或数据库。

成功 JSON 仅显示请求的 execution ID、固定 `submit_state`（prepared/submitting/bound）、`job_status`、已存原 task ID（如果有）及映射摘要。task ID 须为最多 512 字符的 ASCII 字母、数字、下划线、点、冒号或连字符；其他原 ID 保留在原库，入口返回不可显示，不原样打印。owner、bot、endpoint、tenant、principal、queue、原幂等键、instructions、正文、token、context 均不输出。失败只显示固定 `remote_inspect_*` code，不回显 SQLite 原错或字段值。

核验范围包括原库 binding 的类型、版本、根目录与摘要形状，job 与冻结 identity 的 execution/attempt/instance 等字段，原 submit 的摘要、scope/request/task 映射，以及按现行 PEPE 纯校验函数从 job 重建的输入摘要、提交正文与原幂等键。只核库内冻结绑定，不读取 session、凭据或当前 provider 配置，也不证明当前登录或远端认证有效。通用 journal 的其他 backend 尚不在此入口范围内。

成功仍是 `inspection_only=true`、`remote_result=not_checked`。unknown 保持 unknown；缺记录、无 task ID、prepared/submitting、404 或同正文都不能证明远端未提交。本入口不请求 GET/POST/SSH，不绑定、取消、解锁、发布结果、补发或再次提交。受控对账与恢复仍是独立待办，不能将重新发送当作 inspect 的下一步。

## SQLite 与文件边界

在单独 CLI 进程、本机标准 POSIX SQLite VFS 下运行；不从持有同一数据库连接的长驻服务内调用。入口不实例化 Store/BackendState，不调用 journal.snapshot 或写事务。主库用 `mode=ro` 打开，启用 `query_only`，仅使用一个短 `BEGIN` 读事务，不使用 `BEGIN IMMEDIATE`、immutable 或 nolock。

本轮明确拒绝 WAL 模式及任何已有 `-wal`、`-shm`、`-journal` 辅助文件，均返回待核错误，不忽略 WAL 返回旧主库内容，也不清理或 checkpoint。这是一项保守兼容边界；运维人员不能为使命令成功而删除辅助文件或改变现场日志模式。SQLite 官方说明：[WAL 只读库](https://sqlite.org/wal.html#read_only_databases)、[URI 参数](https://sqlite.org/uri.html)、[rollback 锁协议](https://sqlite.org/lockingv3.html)。

入口用只读 pinned fd 的共享 POSIX 锁桥接 header 检查到 SQLite 读事务，schema/data 读取均在 BEGIN 后，结果及源一致性检查在事务结束前完成。只用该 fd 的 pread/fstat 核原文件，避免额外同 inode fd 的关闭释放进程锁；SQLite close 后不再读取源。不同进程的正常 SQLite writer 会遵循共享锁，忙碌或变化则返回不可核对，短查询也可能暂时阻挡 writer。该边界不覆盖其他同进程连接提前解锁、非标准/网络 VFS、恶意同 UID 修改文件、状态根或目录项整体替换，以及不可信主体可写的祖先目录。不能将原 inode 的共享锁说成整棵路径树的防替换保证。

在无并发写者的合成验证中，原目录名称、文件内容、mode、mtime/ctime 均应保持；读操作的 atime 与文件系统自身行为不作零变化保证。不修改权限以强行取得只读效果。错误或超时不会重置任务、队列或账本。真实运行库和远端任务均未由本批离线测试验证。
