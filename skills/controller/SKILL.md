---
name: controller
description: 确认财税资料来源与日期，调用本地采集和定时服务，通过摘要查询进度与故障。
---

# 财税资料主控

先读插件根 `RUNTIME.md`。首次或运行身份变化时使用 setup，保存返回的绝对 runner、配置、资料目录和版本。普通查询、续跑直接复用；环境错误再诊断。来源已知时调用 `sources --ids ID... --view summary`，未知时按地区/机构/类别筛选并分页；selectable 与 collectable 分别表达可配置与实际验证。

明确来源和日期后，先 `collect --preview --view summary` 展示日期口径及每来源/整批预算。明确来源可映射为登记 ID；“财税”“税务局”等歧义需澄清。“最近”等缺少长度，或只有单侧日期时先补齐。相对日期按用户本地日期换算并告知。用户提供官方 URL 清单时依 `docs/guides/topic-research.md` 通过 `--urls-file` 使用冻结清单。

手动执行 `collect ... --view summary --progress-mode summary`；“继续”对绑定任务执行一批 `task resume --task ID --view summary --progress-mode summary`。缺少任务绑定时 `task list --view summary`，依据来源/日期匹配，多候选再询问。需要请求文件时使用 full 预览，摘要不能当作请求文件。

持续采集交已有 scheduler。按 `docs/guides/low-token-acquisition.md` 准备预览和有效计划。用户明确授权来源、频率、回看窗口并启用后，由 Python 自动续跑及补漏。Agent 查询 `scheduler status --view summary`，单源问题加 `--source ID`。配置和日常询问不构成启用授权。

读取 data.report 的四项 completion、sources、stop_reasons、队列、缺失/限制计数、活动故障组和 next_step。向用户说明已保存、未完成、原因、下一步及查看入口；示例有省略数量，按需用 detail_argv 查看 full。WAITING_DECISION 只汇报待复核数量，用户另行要求复核时再加载 semantic-review。研究、知识加工分别由对应 Skill 处理。

TRANSIENT_NETWORK 读取实际重试及恢复时间；ACCESS_RESTRICTED 停止并说明；仅 STRUCTURE_DRIFT 且已有可信 Repair 样本时，按 repair Skill 走受限门禁。public profile 缺口交工程接入。未知故障保留原件并诊断。定时来源故障须处理后明确恢复，人工暂停/取消按原规则处理。更新提示由 Python 提供，简短报告后继续当前请求。
