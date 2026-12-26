# R2 媒体兼容候选：原件收存与图片可用性

任务 `WBR-00-20261117-MUSE-QA-REPAIR-R2`。分析基线为 `b9c4faa831e4ab30d3fd302d2e3d9acd42a16bd0`。**当前 A 已由 00 在既有原件保留/校验提示授权内归口实施；精确接线以 [媒体 A 映射](R2-MEDIA-A-MAPPING.md) 为准。以下保留 a07c003 的方案论证，涉及 A 的“需用户确认/未实施”是历史设计状态，不再构成本轮前置许可；B 新字段与 CBC 新例外仍未实施。公共实现不表示 02 消费、真实运行或 P2-05 已闭合。**

## 一页归口摘要

**推荐最小范围：复用现有 ready / photo_state / preview_state / decryption_state，在材料消费和既有文字渠道补真实含义及固定提示；本轮不新造完整性字段。** 精确区分“坏图”与“未支持”的新结果可另确认，不能拿当前 image_invalid 直接定性。

| 项目 | 可审的最小候选 |
| --- | --- |
| 输入 | 现有附件 metadata、reference v2 的 photo_state、原件 SHA/size；不依赖未证明普遍存在的来源声明，不新采样 |
| 现有状态 | ready=已存/可取；confirmed_photo 是更严格的已核图片资格；15B 候选虽 ready，当前并非 confirmed_photo；BMP/HEIC/AVIF 可能合法但 preview unavailable |
| 具体改哪处 | 01：统一从现有可信 metadata 生成有限提示，并在现有 acquire/回发预检与最终冻结 caption 使用同一结果；不改 catalog status/schema。02：在已有材料/提示消费处按现有状态区分原件与图片，不新增 warning 字段；由 00 派发同步。reference v2 的既有图片资格规则不变 |
| 用户表现 | readable 可说“原件已保存，通过本地可读校验”；其它状态说“原样字节已保存，当前图片校验未完成/未通过”，资源受限可具体说明；不能说确定损坏、完整原图或模型已读。不新发一轮通知；回发沿现规则，非可读图片仍可原文件取回 |
| 不变范围 | padding/声明/HTTP 明确不符的现有失败规则、原字节、HEIC等收存、文件范围/限额、预算、holds、unknown冻结、既有密钥/variant、严格声明比较全部保留；无转码和二压 |
| 异常 | 缺 decoder、未知格式、旧 invalid 的歧义或诊断失败均不能当坏图；无法生成可信提示时不得提升为 confirmed/readable。提示须在现有 caption/预算预检前计入并冻结，重放不按变化后的 metadata 重生成 |
| 回滚 | 不迁移旧 catalog/ledger；新冻结私有 intent 使用版本2，让旧 b9c 在 prepared/已有组两个阶段都拒绝恢复。原件与原字段保留；不删对象、清 ledger 或交旧代码重建 caption。e21 历史候选 v1+suffix 尚无组时不能保证旧版冻结，不能当作最终回滚保证 |
| QA | 15B、有效BMP/AVIF、HEIC无decoder、正常图片、资源限额、声明缺/错/匹配、旧metadata、新旧Hook、原文件回发、caption预算与重放；真正跨层验证“不冒充已验证图片”，不只验validator |
| 需确认 | 00/用户确认上述用户表现作为兼容验收；00核01/02接线、固定文字与预算处理。若要机器区分 unsupported/invalid、持久来源完整性或改变图片资格，再交独立新契约。CBC仍无普遍+16依据，本轮不放宽 |

现有 `attachment_caution` 只按名字/MIME 提醒可执行/宏类信号，**当前没有给图片完整性作上述提示**；不能把本候选写成已完成。以下保留详细论证及独立新契约备选。

## 1. 已核事实与保留约束

1.1 用户要求保留原样收存能力：协议解码成功后保存收到的明文字节，不二次压缩、不转码；完整校验结果用于提示，不能因本地缺 decoder 丢掉 HEIC 等合法格式。当前用途仍为小图、小视频，附件接收范围及原有限额不变。本候选不新增解码器或文件格式支持承诺。

1.2 `ready` 的现有含义是目录内已保存、可取回，不是“已证明完整图片”。`decryption_state=protocol_decoded` 只证明协议候选解码；`preview_state` 表示本地预览/校验能力。`confirmed_photo` 已有更严格条件：已核栅格格式、readable、内容验证状态同时成立。不能更改 ready 词义来掩盖风险，也不能把 ready 与 confirmed_photo 混为一谈。

1.3 06 对固定基线的合成结果：15B 非图片候选可原样保存并登记 ready；有效 BMP 被原样路径记为 unavailable，即使同一独立验证器可读；有效 AVIF 在 Pillow 13 可读，却被当前验证器白名单记为 image_invalid。HEIC/AVIF 的 ftyp 分支只分类，不调用图片验证器。因此 `preview_state != readable` 硬拒原件会确定削弱既有能力；当前 image_invalid 也不能单独证明文件损坏。

1.4 已检测到的可比 HTTP 长度不符、有效来源声明不符、块长/padding 非法仍走原失败路径。本候选不把这些失败改成成功，不无差别忽略声明，也不扩大私人留样。无声明、未知格式的协议解码字节可继续按既有规则收存，但来源完整性仍未知；本地 SHA 只标识已存字节，不证明它等于发送方的完整原件。

## 2. 既有能力、缺口与选择

| 选择 | 保留及可做到的事情 | 不能据此声称的事情 |
| --- | --- | --- |
| A：复用现有字段和提示 | 保持 ready、decryption_state、preview_state；原件始终按原规则可取；未 readable 时按文件回发；现有 reference v2 继续只投射 confirmed_photo | 现有 unavailable 不能分出“未识别/未支持”；旧 invalid 混有 decoder/白名单失败；只有文案不能形成持久的机器完整性证据 |
| B：保留 A，并增加独立、版本化图片评估 | 原件状态不变；将本地可用、未支持、结构失败、资源受限、未核实分别记录并供已协商客户端消费 | 仍不能证明无声明数据源完整，也不能证明模型已读；需要 01/02 公共契约、旧数据和回发行为的确认 |
| C：把非 readable 一律拒存或改成非 ready | 实现表面上减少 ready 中的不可读项 | 与既有 HEIC/BMP/AVIF/未知格式收存冲突，混淆存储与验证；不推荐 |

**建议本轮采用 A，并补足目前尚未实现的可信消费/固定文字；B 只作为后续独立选择。** A 不声称获得区分所有损坏与未支持格式的新分类能力；它要实际保证 ready 不被当作图片验证成功、非可用图片仍可取原文件，并给出准确提示。应由 00 归口确认兼容验收目标，而不是保证识别所有缺少来源证据的截断件；在确认并完成实现/跨层验证前，P2-05 状态不改为已闭合。

## 3. 后续可选：需要精确分类时的新评估契约

3.1 只有用户选择 B 后，才考虑候选逻辑对象 `image_assessment_v1`。它与既有存储 status、preview_state 并列，**不是本轮推荐实施项、已存在的字段或可调用接口**。候选最小内容为固定 `state`、固定 `reason` 及评估策略版本；不包含原始异常字符串、密钥、URL、正文或本机路径。具体 wire 字段和 capability 名称须由 00 归口后固定，不能单线把任意键加到 V1 response。

| 候选 state | 充分条件/固定 reason 示例 | 原件与图片使用 |
| --- | --- | --- |
| readable | 当前明确支持的具体编码完成既有有界 verify 与全帧 load；reason=bounded_decode_ok | 可保留现有图片使用能力；这只证明本地结构可读，不是来源认证或模型已读 |
| unsupported | 已识别具体格式，但本地支持/decoder 能力明确不足；reason=format_unsupported | 原字节保留；不声称坏图，不转码；按原文件取回并提示当前无法完成图片校验 |
| invalid | 具体格式与本地 decoder 支持已确定，且本次失败已排除资源、超时与能力问题；reason=supported_content_invalid | 原字节按用户既有政策保留；不作为已确认图片使用，明确提示该次结构校验失败 |
| resource_limited | 预算、内存、帧/尺寸或时间上限终止；reason=validation_limited | 原字节保留；完整性/可用性未完成，不归为坏图 |
| unknown | 未识别格式、未评估、旧数据或证据不足；reason=not_assessed/format_unidentified/legacy_unverified | 原字节保留；不提升为可用图片，提示尚未完成验证 |

3.2 现有 image_invalid 不能直接映射为新 invalid。旧 preview=unavailable 也不能凭扩展名变为 unsupported。必须先让验证结果能区分“不在支持策略/未装 decoder”和“已支持编码的结构失败”；仅 magic、ftyp 品牌、MIME、文件名或一次普通 decoder 异常都不足以证明容器完整或确定损坏。15B other 候选至少是 unknown，不因它被声明为 image 就伪造明确的损坏分类。

3.3 缺少有效来源长度/摘要时，提示必须保留“来源完整性未核实”。声明匹配仅为长度一致性，readable 仅为本地结构可读，两者都不升级成 authenticated。若将“来源长度一致/缺失”也持久化并投射为新机器字段，这是另一个待确认的小维度，不能用 image_assessment 的 readable 含义暗中代替。

3.4 新评估只依据原件的当前 SHA/size 与当前有界策略。已存对象字节变化则沿既有 object_changed/missing 处理，旧评估不得转移给改了字节的同名材料；不通过重压缩生成“修好的原件”。尚未评估仍可保存，评估失败不得撤销已成功保存的原件或入队收据。

## 4. 01、02 和旧数据的兼容边界

4.1 当前附件记录严格匹配字段集合，`attachment_runtime.PUBLIC_METADATA` 固定投影，02 Hook `_metadata` 严格校验字段与枚举。新增字段或枚举都需要双方同步；现有 warning 也不是可任意新增的白名单字段。01 负责落库/读取、评估、安全使用和可信提示；02 负责能力协商、净化/投影及真实平台消费说明，均由 00 派发。

4.2 A 只消费已经存在的字段，不增加 warning 或 assessment 键。如果以后选择 B，推荐新客户端显式协商图片评估能力后，才返回版本化 assessment；未协商的 V1 客户端仍得到原字段。不能在 V1 默认响应中直接多塞字段，再依赖旧 Hook“忽略”。如果新语义影响是否以图片上传/投射给模型，服务端也必须按当前受信评估决策，不能信任客户端自报 readable。

4.3 旧记录不批量重写、不倒填历史验证。A 保留旧字段及既有合法图像/原文件使用能力。若以后选择 B，新增读者将缺失 assessment 的旧记录投射为 unknown/legacy_unverified；原 preview 和 decryption 字段按原值保留，不仅因新字段缺失而砍掉旧版已经支持的合法原件或图片回发。已有 content_verified/readable 是旧版证据，不能冒充新策略实际跑过。任何显式重新评估都须绑定原件 SHA，并单独记录发生时间与策略，不改变原字节或来源时间。

4.4 基线回发已经对 `kind=image && preview_state=readable` 选图片，其余通常以文件发送；reference v2 也只将 confirmed_photo 作为图片材料。A 保留这种保守降级，采用映射文档的固定文字，不从旧 invalid/unavailable 推断损坏或格式不支持。提示不新增通知轮次、不扩大额度；与 caption 一起冻结，按既有分片/预算计数，可能增加物理文字单元。基线 `attachment_caution` 只有名字/MIME 提示；本轮公共提示只是准确描述既有字段，不能替代新评估或来源完整性证据。

4.5 降级/回滚时，原件、holds、送达账本与所有旧字段保持。未识别新评估的旧客户端应回到“原件可取、图片验证未知”，不得把新 invalid 自动改成拒存；若旧 catalog reader 会因新增私有键拒绝记录，需在落库前先确认向后读取/版本方案，不能只保证网络投影兼容。

## 5. CBC 与声明口径

5.1 保持已核口径：mid_size/video_size 比较整个收到的密文体，file len 比较解码后的明文；可比 HTTP Content-Length 始终比较完整 HTTP 响应体。固定 Tencent 源码使用 AES-128-ECB 与 PKCS7，发送的 fileSizeCiphertext 直接填入声明，未提供 CBC 的剔 IV 声明例外；encrypt_type 不是 ECB/CBC 开关。

5.2 06 合成证据中 CBC-prefix-IV 的 96B 完整体配声明 96 已被接受；仅声明 80（排除 16B IV）的条件被拒。因此不能把本地 cipher_limit+16、推测 variant 或“相差恰好 16”当作普遍声明豁免。当前没有真实 CBC 入站口径、字段普遍性或真实 HEIC 验收证据。

5.3 只有以后取得已识别来源/协议版本的充分证据，明确声明排除 IV，且唯一选中既有 CBC-prefix-IV、确实消费该 16B 前缀并通过原有完整有界验证时，才可另提 `body_bytes-16 == declaration` 的窄兼容规则。ECB/CBC0/CBC-key/未知或歧义策略不适用；资源受限也不得放行。本轮不实施此例外、不采真实密钥或媒体、不扩大推测模式集合。

## 6. 确认与验收

6.1 A 的实施及验收由 00 按既有授权归口，不再重复询问原件政策。固定文字、三入口、私有冻结与物理预算见映射文档；02 同步与跨层验收须有实际证据。若要额外区分明确损坏、未支持或持久来源完整性，再独立选择 B 并固定版本契约。CBC 的声明例外没有证据，本轮不启用。

6.2 批准后的必要合成矩阵：正常 JPEG/PNG/GIF/WEBP、现有 BMP/AVIF 反例、无 decoder 的 HEIC 类 fixture、15B padding 合法截断、已支持格式结构失败、资源/超时、缺/错/匹配来源声明、旧无字段记录、旧 Hook/新 Hook 能力协商、原件 acquire/原文件回发、reference v2、预算与重启恢复。逐项核原件 SHA 不变、不自动图像提升、不新建私人留样；新增语义须有实际 serve→catalog→接口→02 净化/投影链路，不能只测纯函数。

6.3 这些是未来实现的验收条件。本设计未运行测试、模型、CDN、微信或手机，也未更改任一上述行为。

## 7. 依据

- 固定基线：[media 原样解码](../../../wechat_bridge/media.py)、[图片验证器](../../../wechat_bridge/image_validation.py)、[附件目录](../../../wechat_bridge/attachments.py)、[公开投影/回发](../../../wechat_bridge/attachment_runtime.py)、[Hook 净化](../../../hooks/muse-worker.py)。这些链接在未来分支可变化，历史结论以本页完整基线 SHA 为准。
- 00 的本轮 `media-preflight/REPORT.md`，SHA256 `759e2afab3788a1aa6100776a454cc8bb940a8912544eb005f9ea8f299d5dda5`；`RESULT.json`、`OFFICIAL-SOURCES.json` 位于共享协调目录 `evidence/00/WBR-00-20261117-MUSE-QA-REPAIR-R2/`，是合成预核及固定源码，不是真实来件。
- Tencent/openclaw-weixin 固定 `f91fa87818d79013fd787249e05fa2fa371f753c`：[AES ECB](https://github.com/Tencent/openclaw-weixin/blob/f91fa87818d79013fd787249e05fa2fa371f753c/src/cdn/aes-ecb.ts)、[上传](https://github.com/Tencent/openclaw-weixin/blob/f91fa87818d79013fd787249e05fa2fa371f753c/src/cdn/upload.ts)、[发送字段](https://github.com/Tencent/openclaw-weixin/blob/f91fa87818d79013fd787249e05fa2fa371f753c/src/messaging/send.ts)、[类型](https://github.com/Tencent/openclaw-weixin/blob/f91fa87818d79013fd787249e05fa2fa371f753c/src/api/types.ts)。已核本地保存六份源码与 OFFICIAL-SOURCES 逐文件大小/SHA 一致，未把该版本当作所有入站端的普遍行为。
