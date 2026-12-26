# 01 · 微信公共底座

[项目总览](../../00-overview/README.md) · [仓库首页](../../../README.md)

01 维护各助理共用的微信收发、消息去重、附件收存、队列、回复状态和后端调度。跨助理的路由、状态或附件变更先交 00 汇总，再由 01 设计。

第一次使用请看[从本地源码安装、扫码和诊断](FIRST-RUN.md)。先选本机 Codex 测试一条文字。

## 先确认运行的是哪一份

从源码目录运行第一条命令。安装后可以在源码目录之外运行第二条命令，检查当前终端选中的程序。

```sh
python3 -m wechat_bridge --version
wechat-bridge --version
```

两条命令都显示包名和版本号，无需登录、联网或创建数据目录。版本只在 [wechat_bridge/__init__.py](../../../wechat_bridge/__init__.py) 定义，[安装配置](../../../pyproject.toml) 和命令行共用它。`.dev` 表示开发版本。同一开发版本可以对应多个提交。

如果结果不同，先用 `command -v wechat-bridge` 查看命令位置，再在目标 Python 环境中核对模块路径和已安装的包元数据。

```sh
python3 -c 'import sys, wechat_bridge; print(sys.executable, wechat_bridge.__file__, wechat_bridge.__version__)'
python3 -c 'from importlib.metadata import version; print(version("wechat-bridge"))'
```

仅有源码时可能没有安装元数据。版本查询只反映这次启动的命令。核对常驻服务时，还要记录源码提交、未提交改动、实际解释器与包路径、服务启动时间和重启证据。使用 Muse 时还要核对 Hook 与平台实际提示词。

源码发行包按根目录 `MANIFEST.in` 的明确路径收录安装入口、公共包、平台脚本、使用说明和离线测试。增加运行模块、测试或文档时同步核对清单。请从干净的发布快照构建，核对归档中的路径和内容，切勿放入本地配置或个人数据。为兼容 Python 3.8 可用的构建工具，MIT 许可元数据由 `setup.cfg` 提供，安装时须与 `pyproject.toml` 和 `LICENSE` 放在一起。

## 按任务选择入口

| 需要做什么 | 入口与判断依据 |
| --- | --- |
| 首次扫码与启动 | 先运行 `setup` 预检，再用 `setup --scan` 扫码。运行 `doctor` 核对后，自行决定是否运行 `serve`。已有手工配置见[原隔离启动说明](QUICKSTART-V1.md)。 |
| 核对后端配置 | `python3 -m wechat_bridge backend-check` 只检查本机。空目录也可能通过并显示 legacy，微信登录有效性和模型认证需另验。 |
| 查看附件处理 | [附件箱说明](ATTACHMENT-INBOX-IMPLEMENTATION.md)和[图片说明规则](R2-MEDIA-A-MAPPING.md)。原件已保存、本机可读、助理已查看是三件事。当前正常可读且无风险的无配文单图只发原图，保留旧冻结记录。 |
| 排查回复结果不明 | 按[单条输出只读检查](R2-OUTPUT-INSPECT-A.md)或[远端任务只读检查](REMOTE-JOURNAL-INSPECT.md)选择对象。API 接纳和手机实收分别核对。结果不明时不要重复发送。 |
| 本人决定某条不再交付 | [单条输出维护](OSS-OUTPUT-REVIEW.md)仅适用于具备指定排他条件的 Linux 主机。保留原状和审计，仅移除这一条输出的阻挡。该流程只完成隔离模拟，真实宿主仍待验收。 |
| 开发与回归 | [公共契约](BACKEND-CONTRACT-V1.md) · [命令行](../../../wechat_bridge/cli.py) · [微信接口](../../../wechat_bridge/ilink.py) · [收发循环](../../../wechat_bridge/serve.py) · [本地存储](../../../wechat_bridge/store.py) · [调度](../../../wechat_bridge/dispatcher.py) · [离线测试](../../../tests/run_offline.py) |

## 历史技术资料

下列文档保留当时的设计、限制和复查依据。旧版候选方案和测试结论只适用于各自标明的范围。

- **边界与迁移**　[职责表](OWNER-MAP.md) · [早期契约候选](BACKEND-CONTRACT-CANDIDATE.md) · [验证与迁移](VALIDATION-AND-MIGRATION.md) · [PEPE 公共层](PEPE-CORE-V1.md)
- **附件和图片**　[附件箱初版](ATTACHMENT-INBOX-V1.md) · [单图实现](IMAGE-FIRST-IMPLEMENTATION-20261031.md) · [单图诊断](IMAGE-FIRST-DIAGNOSTICS-20261031.md) · [收件诊断](INBOX-MEDIA-DIAGNOSTICS-V1.md) · [媒体诊断](MEDIA-DIAGNOSTICS-V2.md) · [媒体兼容候选](R2-MEDIA-COMPATIBILITY-CANDIDATE.md)
- **发送与恢复**　[发送准入](SENDER-ADMISSION-FENCE.md) · [失败记录扫描](R2-DEADLETTER-SCAN.md) · [不明输出处置设计](R2-OUTPUT-UNKNOWN-RECOVERY-CANDIDATE.md) · [上下文诊断](CONTEXT-REASON-DIAGNOSTICS.md) · [监督事件](SUPERVISION-EVENTS-V1.md)
- **历史修复与检查**　[命令行修复](CLI-REPAIR-36807DE.md) · [复查记录](QA-36807DE-NOTES.md) · [Muse 公共层修复](MUSE-PUBLIC-REPAIR-012.md)
