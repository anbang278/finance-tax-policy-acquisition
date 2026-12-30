# 从一个问题查到一条可复核的依据

先核对原件和时间，再决定能交付哪些内容。以下命令使用已安装的 `ftr`。在源码目录也可使用 `uv run --frozen --extra web ftr`。请把业务输入、人工结论和导出文件放在源码目录之外。

## 1. 先看证据缺在哪里

以“某项办理时间变了，原来整理的留存要求是否也要改”为例。打开[企业所得税补证单](examples/cit-gaps.json)，分别检查正文和附件。示例是核验计划，文号、链接、条款和局部修改都需回到原文核对。

```sh
ftr --version
ftr research gaps --file docs/guides/examples/cit-gaps.json
ftr search --query '企业所得税' --history
```

| 核查问题 | 先找什么 | 还要确认什么 |
|---|---|---|
| G5-01 留存期限从何时起算 | 2018 年第 23 号公告正文第十条 | 把留存对象、起点和期限一同摘录，单独核对后续变动 |
| G4-02 哪个期间按新安排办理 | 2025 年第 17 号公告第一条、第八条和所涉附件 | 区分所属期、申报日、施行日和过渡期，补问实际办理时间 |
| G2-02 影响整份文件还是部分规定 | 新条文指向的旧附件目录第 66 项、对应办理时间 | 逐项对照。正文第十条、目录其他项目各自核对，不由一个条目的变化推断全篇效力 |

`research gaps` 读取本地库和输入清单，在空目录也可运行。先看 `summary`、`items`、`missing_facts` 和 `relation_checks`。一个文件已下载、可读、已审、能够支撑某条陈述是四项独立判断。只有正文提到另一份文件或写了“参见第十条”，还缺被引条文。待核附件、条款位置不明或晚于截止日公开的材料需进一步核实。即便预检通过，仍须对照原文和企业事实。

`search` 默认保留当前检索资格。`--history` 单列历史线索、较新候选和限制原因，旧版不会因此重新生效。`--include-limited` 用于检查受限材料。空结果请结合查询诊断和 `task report` 的栏目覆盖判断。某一栏目未读完时，未读匹配数为未知。

## 2. 只预览缺少的官方原件

`collection_preview.official_urls` 是候选清单。将核准的数组单独保存为 `urls.json` 后，可按实际调查范围预览。示例的时间区间只用于演示。

```sh
ftr collect --urls-file urls.json --date-from 2018-01-01 --date-to 2026-11-06 --preview
```

预览校验来源、主机、日期与预算，不访问目标政策页面。真实采集需另行授权。定向税务总局详情可以直接请求已登记的 URL。访问被拒时保留失败记录，不切换入口规避。提示标题或文号不能充当证据。列表采集仍校验页码、总数、去重与进度。

查看 `ftr task report --task TASK_ID`。`document_versions` 中的 `original_record_id` 和 `original_quality_state_at_bind` 说明当时拿到了什么，`current_quality_state` 描述绑定版本现在的状态，`follow_up_versions` 列出同任务后续变化。`unknown_versions` 需要查旧证据，`date_unknown_items` 需要补日期。使用 `--view summary` 时，来源下的 `review_at_task` 是原始复核状态，`review` 是当前复核状态。按 `detail_argv` 回查完整报告可见日期缺项的标题、链接和原因。

## 3. 区分政策说明与企业意见

```sh
ftr research prepare --query '留存备查' --context context.json
ftr research submit --file draft.json
ftr schema
```

`schema` 返回各类 JSON 输入定义。`draft.json` 使用 `research_draft`。每项陈述都要绑定实际版本、证据和逐字引文。引文位置为左闭右开字符区间。下面是研究背景的一个例子。

```json
{
  "tax_period": "2025年度",
  "required_authorities": ["国家税务总局公告2018年第23号"],
  "missing_policy_materials": ["目标附件条目和后续变更原文"],
  "missing_enterprise_facts": ["资产取得日、实际申报日期和所办事项"]
}
```

- `as_of` 是资料截止日。默认 `review_mode=as_of` 按当时可知的资料检查。`retrospective` 将事后资料另列，不能拿事后公开的内容证明当时已经知道。成文、公开、施行及业务期间分开记录。
- `citations[].role` 默认主证。辅助引文应标出用途，例如 `context`、`supplement` 或 `temporal`。条件、例外和跨文件转引须包含完整上下文。时间依据填 `temporal_basis`。
- 初稿提交后按 `precheck_input_digest` 绑定独立检查。对同一陈述逐项核对 `support`、`conditions`、`temporal` 和 `authority`，修改陈述、依据或背景后重新预审。空检查覆盖为零。确认引文定位和四维回传后，程序仍会拦截已识别的时间、阶段、数值和关系冲突。
- 分开看 `policy_gaps` 和 `enterprise_fact_gaps`。材料足够时可整理带引文的政策说明，缺企业事实则列出下一步追问。`ai_checked` 只说明通过约定检查。`needs_review` 仍需人工处理，不能登记为已采纳。

## 4. 处理阻断研究的附件

先执行 `ftr research notes --record-id RECORD_ID`。对已保存、未完整解析的附件，可在核对原件后录入一条摘录。`research_note_add` 要求 `record_id`、`evidence_sha256`、`clause_scope`、`excerpt` 及具体 `page_number` 或 `table_coord`。同一摘要对应多个附件时还需 `attachment_url`。

```sh
ftr research note-add --file note.json
ftr research note-confirm --file review.json
ftr research notes --record-id RECORD_ID
```

复核文件按 `research_note_confirm` 填写返回的 `note_id`、`excerpt_digest`、复核人 `reviewer`、结论 `decision`、`reason` 和是否实际核对原件 `original_verified`。保留各轮记录。原件变化或损坏时需重新核查。补录只供指定范围复核，不改资料质量、正文或附件状态，也不自动加入研究引文。姓名是本机自报信息，无法据此验证身份。

## 5. 只跟踪明确采纳的判断

普通提交、网页预览和下载不会登记。由财税人员确认后，按 `research_register` 将完整 `draft`、`owner`、`rationale`、显式 `confirmed=true` 和可选事项标识 `matter_id` 放入本机输入文件。登记时重新校验。

```sh
ftr research register --file adoption.json
ftr research watch --only-needs-review
ftr research list --matter MATTER_ID
ftr research show --id REGISTRATION_ID
```

`watch` 在查询时检查主引、时间依据、预审引用、原件和未决关系。先按 `owner` 和 `matter_id` 找到要处理的事项，再看 `findings` 中从 1 开始的陈述序号、文号、正文或附件位置。整份补充材料没有对应的原陈述序号。新版差异列在 `changed_fields`，按 `detail_argv` 可回查登记。系统保留各站原件，同文号候选只用来排查影响。定位明确时分别检查正文和附件，定位不清时保留待核。

使用 `research_dispose` 准备处置文件。抄取当前 `registration_id`、`revision` 对应的 `expected_revision`、`change_fingerprint`，填写唯一的 `idempotency_key`、`owner`、`reason` 和 `confirmed=true` 后运行 `ftr research dispose --file disposition.json`。

| `action` | 用途 |
|---|---|
| `no_impact` | 说明为什么这次变化不影响该事项。证据损坏时不能据此清除提醒 |
| `supplement` | 提供核对过的补证资料或锚点，保留原登记。不能用补证清除原件丢失或损坏提醒 |
| `revised` | 先用相同的 `matter_id` 登记修订稿，在 `supersedes_id` 填原登记 ID，再用 `replacement_registration_id` 指向新登记 |

处置只针对当次核查。后续变化需要重新判断。登记和补录含本地敏感业务信息，请限制资料目录及备份的访问。CLI 查询不会主动通知外部人员，也无法召回已下载的文件。

## 6. 做一次独立试点

复制[脱敏记录空表](examples/review-pilot.csv)。经办人与复核人先写预期动作和关键依据，再看辅助结果。建议按难度交叉分配人工和辅助流程。只对可答题填写“一次复核可采纳”，对其余题填写“错误肯定”。两项用“是”或“否”，待核项留空。两次分钟数要成对，辅助用时包含查找、补录、核引、纠错与复核。

```sh
uv run --frozen python scripts/pilot_metrics.py pilot.csv --maintenance-minutes 15
```

脚本返回样本数、复核分子分母、错误肯定数、两组用时中位数和扣除本批维护时间后的净节省分钟数。可答题未全部复核时不报采纳率。未评测项不能按零错误计入。另记每份新增证据解决了哪些问题，以及哪些变更提醒与事项无关。历史练习题可供回归，收益需用独立样本衡量。
