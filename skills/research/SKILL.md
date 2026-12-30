---
name: research
description: 基于已验证的财税原文、解读和发布消息撰写带定位引用的研究摘要，并标注证据缺口。
---

# 财税资料研究

如果研究请求需要新采集政策资料，先确认用户指定了可确定的时间范围；仅说“最近”或未说明期限时，反问起止日期或明确长度，收到答案后再交给 `controller` 发起采集。查询已有资料时说明资料库目前的覆盖范围，不将“库中最新”直接称为“官网最新”。

用 `ftr search --query 关键词` 检索已验证资料；查版本沿革用 `--history`，核对受限记录用 `--include-limited`，不得将其作为正式结论。研究草稿用 `ResearchDraft` 结构表达问题、截至日期、陈述、材料类型、引用和缺口；调用 `ftr research submit --file FILE` 做引用核验和渲染。

每项陈述引用具体资料版本、证据 ID 和实际原文摘录。区分政策原文、官方解读、发布消息与推断。同一政策被两站转载不算两个独立来源。未解析附件、未知效力、缺少企业事实都须直说；不把“未找到废止信息”写成“仍然有效”。

## 先查依据再给建议

有文号与目标条款时用 `research gaps --file`，分开报告未覆盖、待复核、原件尚不可读、条款未定位及企业事实缺口。候选 URL 只用于预览，真实采集须另有授权。`as_of` 与所属期、申报日期、条文生效日分别核查。默认按当时可知资料评估，事后回顾显式使用 `review_mode=retrospective`。正文、附件、条款按实际影响范围逐项核对。

`research watch --only-needs-review` 可列出旧判断变化。只有用户明确采纳或处置的指定事项才使用 `register` 或 `dispose`。附件摘录与确认分开授权。未决关系与人工补录均不直接证明法律效力。具体字段见 `ftr schema`。

## 专题研究输出

先根据问题选择文号与主题检索词，记录每次实际查询和召回记录。通过research prepare --context传入所属期、申报日、地区、主体事实和指定法源。每条陈述保留条件、例外、时间依据和完整的支持片段，转引应包含被引文件及执行关系。

首次research submit得到定位结果与precheck_input_digest。使用独立AI核对同一背景和依据，对每条原样陈述给support、conditions、temporal、authority四维checks，明确supported、contradicted或insufficient，绑定该摘要后再次提交。输入发生变化则重新预审。缺来源与关键事实时填写missing_inputs和limitations，保留待核实状态。
