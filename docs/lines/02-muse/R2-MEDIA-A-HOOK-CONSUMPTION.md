# R2媒体A · Muse Hook消费说明

任务 `WBR-00-20261117-MUSE-QA-REPAIR-R2`。本线候选从固定 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0` 创建，仅消费00转交的固定接线表 `809e3a75a27604c4312daf482290afb07e30e121:docs/lines/01-core/R2-MEDIA-A-MAPPING.md`（SHA256 `05b318722813d49a2e084bf8e69ba5af0171763f36f0f9c17568d5273cfd7f89`）。无现场Hook/prompt加载或手机验收声明。

## 本次修改

现有adapter净化、资格与错误出口足够，本次不改生产Python解析器。只在仓库 `hooks/wechat-inbox-watch.json` 的prompt补媒体A消费说明，并验证实际adapter投影；其它JSON字段、delivery、poll、timeout与时间戳保持原字节含义，不将仓库定义安装到平台。

| 可见预览信息 | 固定标签及范围 |
|---|---|
| readable | 可读校验通过；get还要求可见解密状态为content_verified/plaintext_verified。矛盾组合说校验未完成。 |
| invalid | 校验未通过，原因未明；不能断言确定损坏。 |
| resource_limited | 校验受资源限制；不推断损坏、不支持或成功。 |
| unavailable／本来不可见 | 校验未完成；不把缺必需字段包装成此标签。 |

用户问校验结果时，单项说明保留“来源完整性未核实”。这些标签不要求为正常回图新建配文。本地可读、哈希或解密状态不证明源长度已核、完整原图、正确密钥或模型已看图；实际平台工具成功读图是另一条证据。

## P2-05 · 怎样解释校验未完成

仅在用户需要说明时使用以下措辞。先确认本次获授权的 `query.result.items` 中对应项或 `get.result.attachment` 与所选 ID 一致，且同一项满足 `kind=image` 或 `file`、`status=ready`、`preview_state=unavailable` 和 `decryption_state=protocol_decoded`。查询只提供目录记录，取件还要核对实际材料。

| 同一记录的格式证据 | 可用说明 |
|---|---|
| `detected_type` 精确为 `HEIC` 或 `AVIF` | 识别到图片格式标记，校验未完成。 |
| `detected_type` 键存在且明确为 JSON `null` | 这条记录未识别出图片格式，校验未完成。 |
| 其他值、证据冲突、旧记录依据不足、入口本来不提供所需信息 | 校验未完成。 |

三种说明都保留“来源完整性未核实”。格式标记只能说明识别到对应特征。空值只描述记录，现有接口没有检测版本或实际检测过程，不能据此判定非图、截断、损坏或缺少解码器。不能用文件名、声明类型、路径、大小或保存状态补证据，也不复述未知类型值。必需键缺失仍按协议报错，不能当作显式空值。

旧引用材料虽含 `detected_type`，但缺少解密状态。V2 槽、最新候选和未取到的条目不提供这组信息。仅凭这些入口不细分，不绕过快照去找其他附件。只有有效材料和实际读图成功才能描述画面。这里的措辞不改变公共配文、消息数量、文件回传或风险提示，也不能检出所有来源不完整的图片。

## 入口边界

- get：完整attachment metadata包含preview/decryption/size/hash，但没有photo_state；ready和本次有效material只证明已存对象可取。
- 旧reference：材料有preview/type/size/hash，但本来无decryption/photo_state，readable只描述本地结果，不造verified。非readable材料仍是原件授权，不增加拒收门。
- V2：slot/latest_candidate是既有身份字段加kind/status/photo_state，不含preview/decryption；材料有preview/type/size/hash但无decryption。当前ready+confirmed_photo与实际取材相互独立；missing可保留历史confirmed，不能说当前可取。观察调用的空材料与complete=true不代表取件。
- begin/refresh attachment_refs只有ID/item_index/kind/status；result.unavailable数组与材料preview_state=unavailable不混用。

固定01文档§1关于V2 slot含preview/decryption的描述已集中回00归01纠错；b9c与809真实schema相同，02未为此加键。入口本来没字段与坏响应缺必需键分开；后者在净化器仍invalid_state_result，经attachment get/reference等读调用外层保持既有storage_invalid；begin/refresh的坏V2槽仍invalid_state_result，不软化成成功或标签。V2精确字段、65536字节限制及句柄/快照/epoch/hold/显式选择不变。

## 回发与预算

原件保存/get/非readable文件回发不收紧，不转码或重压；HEIC等按既有文件路径回传。公共层负责同次caption的有限可信提示、去重、冻结和物理预算，Hook不再拼一份、不另发通知或另算8条，不复制sender/caption算法。用户正文与原安全提醒照原规则保留。queued/delivery_confirmed=false不表示API接受或手机收到。

## 保存、回发与后续追问

- 正常可读单图没有配文时，附件 reply 的 arguments 只传 `{"attachment_ids":["已选ID"]}`。Hook 不先发文字，不补校验标签。若用户提供配文，按原限制原样交给公共层。异常原件与危险文件的公共提醒保留。一次提交能否只占一次实际发送，要在组合版本核对发送顺序和额度。
- 以文件收到的 PNG 仍按文件返回。对比入站已存对象和上传内容的字节，不能倒推用户相册原件。预览失败的图片可在授权有效且原件可取时按文件回传，不把“可取”说成“已看过”或“原图完整”。
- 沿用[近期记录的授权与期限](CONTINUOUS-CONTEXT.md)。有可记新增事实且协商成功时，保存批只记核实的保存动作，回发批只记本次提交请求。旧条目仅通过当前可见的 historical_refs 引用，不复制摘要续期，不用摘要选图。终结前不预报成功，终结后不补写。
- 追问两项时，分别说明能核实的动作。先核对来源、意图和所指对象。admission.kind=attachment 表示附件任务入队，本身不能证明所选图片、API 接受或手机收到。需要核实进度时，在新批活权下按可唯一对应的 group_id 查 status，对照附件 ID。缺一项就标明该项未核实，不能推断没发生，也不重发。

## 验证范围

本轮离线回归用合成数据验证无配文请求、文件上传字节、异常图片回传、跨批两项记录和越权引用降级。既有 R2 检查验证仓库prompt的批准标签与约束、get/旧reference/V2观察及显式选取的真实adapter投影和原错误/预算出口。使用socket guard和合成临时状态，无真实账户或文件。非作者QA须绑定最终SHA；这些检查不模拟模型语言行为，不证明平台已加载prompt、worker已看图或手机实收。公共全套和最终组合由00统一，不在本线打正式包。
