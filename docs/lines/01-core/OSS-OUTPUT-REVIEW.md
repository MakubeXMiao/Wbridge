# 单条输出不再交付的本机维护说明

WBR-00-20261226-OSS 第一阶段，01 公共底座。本文是[早期处置设计](R2-OUTPUT-UNKNOWN-RECOVERY-CANDIDATE.md)中 B 的实现说明。批准开发和合成检查不授予处置任何真实消息的权限。当前只做了隔离模拟，未在 Linux 宿主验证或启用。

## 只处理一条

先通过现有 `backends output-inspect` 查看一条输出。能进入维护计划的只有已冻结为 `unknown` 的受管输出。四个队列按原输出 ID 检查同名对象和大小写别名。允许全无副本，或只有一份完整信封逐字段匹配的私有 pending 文件。发现 sending、sent、failed、额外尝试字段、别名、链接、缺失权限或身份冲突就停下。failed 的人工核对仍走原流程。

维护成功后只免除这一条对新调度、切换和状态提示的阻挡。输出原行继续是 `unknown`，不取得发送资格。未确认是否已发送、手机是否收到、远端是否停止。其他输出、任务、审批、远端映射和发送账本各自保留。命令不会发消息、重跑任务、调用模型、改数据库或重启服务。

## 唯一支持的环境

由受信管理员预先核定单机 Linux、systemd 系统管理器、cgroup v2、专用无交互服务 UID、私有本地磁盘。所有写者只能由同一个受管服务及其子进程启动，维护时只允许指定维护进程。存在其他计划任务、同步工具、手工写者、旧入口、容器、外部 Hook、Muse 或 legacy 根时不适用。管理员负责清点并限制启动入口，程序无法自行证明没有不受管的外部写者。禁止在该边界不明时登记。安全边界信任管理员、专用 UID 和 00 原记录的所有者。

服务名固定为 `wbridge-managed.service`。管理员部署在可被 /etc 永久屏蔽的单元位置，按以下条件登记。

- `User` 使用数字 UID，`UMask=0077`，`Slice=wbridge.slice`，`KillMode=control-group`，`Delegate=no`。专用 slice 在维护及重启后也必须保持 active 且可查。
- `WorkingDirectory` 和 `WECHAT_BRIDGE_DIR` 同为唯一规范根目录。ExecStart 直接执行固定绝对解释器及参数 `-I -B -m wechat_bridge serve`。管理员与维护者使用同一个只读安装和同一路径的解释器。目录内私有配置须与数据库绑定一致。四把旧锁、媒体使用者目录和原数据库必须已存在，维护命令不补建。数据库有 WAL、SHM、journal 或不兼容结构时停止。
- 管理员预置 `/etc/wbridge/output-maintenance`、其下 `decisions/`、`revoked/` 和 `profile.json`。祖先和这些对象必须由 root 持有，禁止组或其他用户写入、符号链接和文件多链接。限制目录仅 root 和维护组可读、可遍历。服务只读登记，不可写。
- profile 为精确 JSON 对象。字段 `version` 是整数 1，`base` 是原根绝对路径，`uid` 是服务 UID，`runtime` 是同一安装中 `wechat_bridge.output_maintenance_profile.runtime_identity()` 的返回值，包含解释器版本、位置、字节和包源码摘要。`session`、`session_id`、`session_uid` 分别绑定受信 00 对话原始 JSONL 的本机绝对路径、UUID 和文件所有者 UID，必须与服务 UID 分离。原件由 00 管理员直接核定，私有、单链接。没有可信本机来源就不能使用。普通命令不接受原信路径或自由授权字符串。

## 维护顺序

以下均为 `python -I -B -m wechat_bridge backends` 的子命令，每次必须显式指定同一 `--base ROOT`。这套程序只检查服务状态，不代替管理员操作系统服务。

1. 服务仍在运行时，由 root 运行 `output-review-capture`。核对单元、InvocationID、专用 slice、实际主进程成员关系、解释器、参数和工作目录，写入不可覆盖的窗口回执 `window.json`。禁止用 PID 消失推断已经退出。
2. 管理员在唯一启动入口施加持久屏蔽并停服，维持到复核成功。工具要求 /etc 下的 root 屏蔽链接指向 /dev/null、系统管理器报告 masked、inactive、无排队作业，专用 slice 的 cgroup.events 只有一项 `populated 0`。参考 [systemctl 的 mask 说明](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html) 和 [内核 cgroup v2 文档](https://docs.kernel.org/admin-guide/cgroup-v2.html)。临时屏蔽、仅有锁或退出超时不足以通过。
3. 服务 UID 运行 `output-review-plan --output-id ID`。仅展示 ID、原状态、动作、是否保全 pending 和摘要。00 将这一个计划与本人核对。本人在登记的 00 对话单独回复下行文字，将 HEX 换成完整计划摘要。

   `批准 WBR-00-20261226-OSS do_not_send HEX 同版本可续办，直至本机撤回`

4. root 在一小时内运行 `output-review-import --plan-sha256 HEX`。只认原会话头及有界尾部最新直接用户消息的完整匹配。导入记录绑定原消息摘要、任务、窗口计划、执行者和版本。后续撤回由 root 运行 `output-review-revoke --decision-id DECISION`，该决定随即失效。离线工具不会自动同步将来的聊天。导入失败不得靠手填决定文件继续。
5. 服务 UID 运行 `output-abandon --output-id ID --decision-id DECISION`。按顺序非阻塞独占媒体、服务、收件、后端和 state 目录锁，检查媒体使用者和原 SQLite 只读事务。多次核对窗口、锁、路径、原始信封、配置、任务绑定、远端映射和有效授权。拒绝扩大到其他对象。
6. 仅正常退出且复核输出为 `closed_no_send` 时，本次本地处置完成。管理员核对本窗口每项结果和其他独立阻挡，保留窗口原回执归档，另按已有服务管理权限决定是否解除屏蔽。工具从不授予重启许可。新窗口需重新捕获，不能拿上次计划开启新维护。

## 中断与回退

私有审计目录为 `state/output_reviews_v1/records/<摘要>/`。先持久化 authorization 和 planned，再用同文件系统原子无覆盖改名保全唯一原件，核对 inode、字节和安全属性，依次同步文件、目标和源目录。空计划不造原件。closed 同步并重新核验后才发布 released。后者记录完成复核的进程，不证明掉电前最后一次同步已返回。

任何失败均保持持久屏蔽。原执行者同一版本、同一窗口和同一决定可重跑第 5 步，重验后续办或幂等同步。仅有 planned、仅有 closed 均继续阻挡。源和目标同时存在、原件不见、临时残片、未知对象、授权撤回或版本变化均须保留现场，交 00 核对。不得删账本、改写审计或把原件移回队列。回退旧代码仍看到原 unknown，保守阻挡。恢复服务后的每次准入重新核对已关闭记录、授权和原件，证据变化就重新阻挡。
