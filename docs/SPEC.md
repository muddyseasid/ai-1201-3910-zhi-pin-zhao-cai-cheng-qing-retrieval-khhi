# 织品招采澄清检索接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 决策

- 匹配现场或公开发放许可的版本与角色，并计算最迟可领时间。
- 对疑问承接词展开上文检索词，按局部证据分检索句段。
- 按半衰期折算观测信号，近期开场作小幅时效加成。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 按批次和生效时间解析补遗替换链，保留当前公开条款。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 从现行可见句段提取原文，保留修订号、字符跨度与引用摘要。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。

## 条款级误答反馈

`POST /outcomes` 在原有 `event/run/epoch/at/failed` 之外，允许 `failed:true` 的反馈携带 `clause`（单条）或 `clauses`（列表）指认便笺中的具体片段。指认可直接回传 `/answer-tender` 决定 `citations[]` 里的对象（`document/revision/start/end/digest/quote`），也接受 `fragment`、`target`、`citation` 等别名与仅含坐标或摘要的最小引用；服务端把指认回锚到该回执已记录的引文，无法锚定返回 422 `CLAUSE_NOT_IN_DECISION`，且本次反馈整体回滚。`POST /clause-feedback` 是同一契约的别名入口，`GET /blocks?question=` 查看拦截标记及其解析状态。

拦截标记以“同一问题”为作用域：键由规范化后的 `query` 与 `follow_up` 派生，不含 `at`、角色、分面或 `request_id`；因此同一问法换幂等键再问会生效，换问法或别的主题不受影响。片段身份为 `(业务键 document, 片段正文摘要 digest)`：

- 被指认片段在同一问题的重查结果中从 `citations` 与 `answer` 移除，同篇其他句段与其他文档的条款照常返回；决定视图新增 `blocked_clauses[]`（含 `document/revision/start/end/digest/quote/reason=FEEDBACK_BLOCKED`、来源 `run/event`、`carried_across_revision`）、`blocked_reasons` 与 `feedback_markers[]`。
- 补遗换版后，同一业务键下文字逐字未改的片段按摘要继承标记，`carried_across_revision=true`，标记状态为 `BLOCKED`；新版本文字已变则旧标记不继承，状态为 `TEXT_CHANGED` 且不拦截任何引文；文档被撤回为 `DOCUMENT_REMOVED`，原文仍在但未进入本次便笺为 `PRESENT_NOT_RETURNED`。
- 标记写入使用确定性 `marker_key` 去重：同一反馈重试返回 `duplicate:true` 且不新增标记；`/answer-tender` 是只读裁决，重查与同 `request_id` 重试都不会写入标记，重复请求的返回视图逐字一致。标记保存在回执库 `clause_marks` 表，进程重启后继续生效。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效。已提交的决定可以通过原来相同条件重试，当前登记代际变化后使用新状态重新求值。条款反馈标记在裁决返回时按当前内容投影，因此同一 `request_id` 的回执重放也会反映最新标记，但回执原文保持不变。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放投标人追问的织物验收、色差与补遗条款，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。
