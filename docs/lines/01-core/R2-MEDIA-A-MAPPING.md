# R2 媒体 A：既有字段、固定文字与冻结预算

任务 `WBR-00-20261117-MUSE-QA-REPAIR-R2`；00 已归口在既有原件保留和校验提示要求内实施 A。本页先固定 01/02 接线规格，不新增公开 metadata、warning、评估枚举或 capability。02 的 Hook/prompt 修改与实测由 00 派给 02；本页和公共实现不能证明 02 已消费或运行版本已更新。

## 1. 三个材料入口和显式回发

| 入口 | 已有字段/事实 | 保守消费与文字 | 本轮责任 |
| --- | --- | --- | --- |
| query/get | query 返回 status/kind/preview_state/decryption_state/detected_type；get 成功 acquire 后返回现有 attachment metadata 和原件 material path/hold。没有 photo_state | status 非 ready 或 acquire 失败不能说当前可取。成功 get 只证明原件可取；图片类来件按第 2 节解释 preview，不能把 path 或 ready 当读图成功。可交付原文件；模型图片消费须按本地可读/平台能力，且不得声称来源完整或模型已读 | 01 保留 API 字节形状；02 用既有字段做说明/材料决策，不能期待新 warning 键 |
| 旧 reference | materials 已有 path、preview_state、detected_type、size、sha256；context slot 独立表示当前 status。旧入口不含 photo_state/decryption_state，不因有路径便是 confirmed_photo | materials 是原件授权，不是图片认证；非 readable/缺字段只作为文件材料、说明校验未完成/未通过。readable 仅说明本地可读，不能合成缺失的 confirmed_photo 或来源验证。unavailable/missing 不说当前可取 | 01 不更改材料资格或字段集合；02 不把旧路径无条件升级成已核图片 |
| reference_v2 | 仅 `WECHAT_REFERENCE_V2=1` 启用产生 V2；context slot 有 kind/status/photo_state，不含 preview/decryption；materials 有 preview_state/detected_type/size/sha256，不含 decryption_state。已有 materials 门槛是 ready 且 confirmed_photo | 沿既有门槛；confirmed_photo 也可能在 missing 时保留历史内容证据，因此仍须 ready/acquire 成功。unverified/not_photo 不作为已核图片；无法取的 slot 不说已取 | 01 保留门槛和开关；02 保留已有 V2 净化并按字段解释。代码存在不证明线上启用 |
| 显式附件回发 | 现有发送选择：kind=image 且 preview_state=readable 用图片，其余图片类原件走文件；get/文件取回资格独立于图片校验 | 有效 BMP/AVIF/HEIC 及未核实原字节继续按原规则保存/文件回发；不拒存、不转码、不重压。可读不表示经过来源认证，图片发送 API 接受也不表示手机收到 | 01 在本次 caption 准入前生成可信提示并冻结；02 使用同一词表，不另发自动通知 |

query/get/旧 reference/V2 都不增加字段。仅 V2 有 confirmed_photo 结论；其它入口缺失该字段时不能推造。photo_state 由已有格式白名单、readable 和 content_verified/plaintext_verified 联合产生；protocol_decoded 不能单独提升图片资格。

## 2. 固定、有限的文字映射

仅对本次已确认 ready、且实际 acquire 将沿原规则核原件身份的 `kind=image` 来件生成保存说明。ready 是已存字节，不是内容认证。其它状态不生成“已存/可取”新说明；已有原件/状态错误沿原流程返回。

| preview_state | 本轮固定标签 | 不得推断 |
| --- | --- | --- |
| readable | 可读校验通过 | 来源完整、声明长度已核、正确密钥、完整原图或模型已读 |
| invalid | 校验未通过，原因未明 | 确认损坏；现有白名单/decoder 失败也可能产生 invalid |
| resource_limited | 校验受资源限制 | 损坏、不支持或校验成功 |
| unavailable，且 protocol_decoded，detected_type 明确为 HEIC、AVIF、JPEG、PNG、GIF 或 WEBP | 可辨图片格式标记，校验未完成 | 标记能证明完整格式、缺少解码器、可以读图 |
| unavailable，且 protocol_decoded，detected_type 字段存在且为 null | 未识别出图片格式，校验未完成 | 确认不是图片、截断或损坏 |
| 其余 unavailable、缺失或未知 | 校验未完成 | 确认格式不支持、确认损坏或来源完整 |

查询和取件继续返回原字段。本地展示可以把 query 的单个 item 或 get 的 attachment 传给 `wechat_bridge.attachment_caution.image_preview_label`。仅展示当前可用的图片类记录，其他情况返回空串。旧记录缺少格式字段和明确的 null 分开处理。未知标记、MP4、文件名、大小或声明类型都不能替代图片识别证据。提示描述桥在接收时识别到的标记，未重新解码。合法图片也可能未被识别。

公共可信 caption 对 readable 还要求现有 decryption_state 为 content_verified/plaintext_verified；矛盾/缺失组合降为“校验未完成”，不提升资格。旧 reference 本来不含 decryption_state，只可描述其 preview 本地结果，不补造 verified 或 confirmed_photo。响应本应有的必需字段缺失/非法保留既有错误层次：Hook 内部 _metadata/_attachment_result 抛 invalid_state_result；真实 get/reference 经 _dispatch_attachment 捕获后 wire 是 storage_invalid 且 must_stop=true；begin/refresh 坏 V2 槽仍直接 invalid_state_result。不用降级文字遮掩结构错误，也不为统一字面错误码改生产映射。

可信组级提示为 `图片类来件已存字节：<标签按表顺序去重，以；连接>；来源完整性未核实。`。同组最多六种标签；不逐附件重复大段文字。02 单项消费时使用同一标签含义，并在可见说明保留“来源完整性未核实”。现有字段没有持久来源长度核对结果；SHA/size/decryption_state 不能补出该事实。

原文件名/MIME 可执行、安装包或宏提示 `DOWNLOAD_CAUTION` 原文保留，先于图片组提示。两类整句分别精确去重；仅当同一整句已在 caption 中才不再追加，不删除或改写用户正文。同组全部六种标签与原安全提示共存时，包含换行的新增 suffix 仍在原 trusted_caution 总上限 128 字符内。正常可读、无风险且没有配文的单张图片只发图片。

## 3. 预算、冻结和旧 intent

3.1 caption 仍按原公共上限 16000 字符；可信 suffix 不超过原 128 字符。合并后按原 `split_text(2000)` 形成物理文字单元，空 caption 或恰好占满一片时可能多一个文字单元；照原账本和分页额度计数，不提高额度、不丢正文、不丢原安全提醒、不另起通知轮次。预算耗尽沿原分页/显式继续流程，不额外 POST。

3.2 fresh 原件回发的只读预检从既有目录 metadata 生成有限 suffix；在 `attachment_group_v1` 私有 intent 中以 `caption_caution` 冻结，再做任何持久准入。新含该冻结值的 intent 使用私有 schema_version=2，且读取必须有 attachment_ids 与类型/长度/有限组合均合法的 suffix。它不是公开附件协议版本或 warning/metadata 字段，不存正文副本或新评估事实；任意调用者不能通过 reply payload 指定它。

3.3 首次发布实际 acquire 每一原件后，重新核其既有 metadata 生成结果与已冻结 suffix 相同，才以原 caption + suffix 建立原账本组。后续重放使用已冻结 suffix 对照原组 caption/digest，不再读取变化后的 metadata 重生成文字；已发送/终止的原件无须为重放重新 acquire。有限字段变坏或 ledger/intent 不一致保持原 storage_invalid/unknown 保守流程，不制造第二组。

恢复旧版尚未建组的记录时，若现行提示与原冻结值不同，还须按旧版四种标签重算整段，逐字相同才可沿用。旧版已冻结的可读单图提示也保留。新请求只用现行规则，不能在校验中退回旧版。新标签无法由旧版识别，回退前应先核对在途记录，不能删记录或重发。

3.4 无冻结字段的旧 v1 intent 保留旧名称/MIME 提示算法，不补填或自动追加新图片提示，不重写旧 caption 或已分片 payload。新 reader 也保留对 e21 历史候选 v1+suffix 的冻结读取，但不将这类记录迁移或交旧 b9c 恢复。该历史候选的**已有新组**会因旧 caption 校验保守失败，**尚无组的 prepared** 却可能被旧发布器恢复成无新图片提示的组，不能说旧版必然冻结。最终新记录改用私有版本2，让 b9c 在读取入口即拒绝，覆盖 prepared 与已有组两个窗口；不改 catalog/ledger 表或公开 API。回滚仍不等于功能等价，保留 intent/ledger/原件并使用支持冻结文字的版本恢复；不得清账本、伪造版本或补发。

3.5 普通本地文件 CLI 仍只有原名称/MIME 提示；没有目录图片验证证据时不猜测图像状态，不打开文件补验证。Hook 的 get/reference 消费提示由 02 接线，公共 caption 完成不等于所有模型入口完成。

3.6 begin/refresh 的 attachment_refs 只有 ID/item_index/kind/status，不含 preview/decryption/photo_state，只可说明保存/处理状态。V2 只在 WECHAT_REFERENCE_V2=1 时启用；省略 ordinals 是观察，空 materials/unavailable 与 complete=true 不表示取件或已读图。V2 materials 本身也不含 decryption_state，资格依 context 的 ready+confirmed_photo 与实际 acquire。02 保留既有 65536 字节附件请求限制、必需字段错误出口和句柄/快照/epoch/显式选择约束，不重复拼发送 caption、不另算“平台8条”。

02 只读前置映射位于共享协调目录 `evidence/02/WBR-00-20261117-MUSE-QA-REPAIR-R2/CONSUMER-COMPATIBILITY-PREFLIGHT.md`；原文 SHA256 为 `2ce239e35f9b7ae32cd007fb51d6b7799fb95cd62d27477c2684de7c2a054e8c`。此哈希绑定的是前置核对，不代表 Hook/prompt 已修改。

## 4. 验证与交接边界

4.1 必要离线用例：四 preview 标签/缺字段/missing；混合组与 16 件去重；原安全提醒共存；空/2000/16000 caption、分页额度及重放；新 intent 冻结后 metadata 状态变化；旧 intent 不改；正常图片、合法 BMP/AVIF/HEIC 和 15B 合成候选原 SHA/get/文件回发；旧 reference 与 V2 资格差异。01 不修改 02 Hook 以制造跨线 PASS。

4.2 `media.py`/crypto/解码器/声明校验保持原版：不增加通用 CBC +16，不将所有非 readable 拒收，不新增私人留样、decoder 或重新评估。A 不声称识别所有合法 padding 的截断；验收对象是原件保留、未核实字节不冒充已验证图片、提示含义与预算准确。跨层 02 接线和手机真实到达仍须绑定各自版本另验。

4.3 对照材料：00 的 `media-design-review/REVIEW.md`、`media-preflight/REPORT.md` 与历史 a07c003 设计。后者“绝不增加物理分片”“A 要重新请用户批准”等说法以本页明确规则和 00 本轮归口为准。
