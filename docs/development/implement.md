# 实施记录

本页追踪交接文档 T00—T12。状态以实际命令与验收结果为准；未执行项保持待验证。

| 任务 | 状态 | 实施内容及待验证 |
|---|---|---|
| T00 | 部分完成 | 已核对本地宿主、Git 状态和两站页面；尚需宿主实装验收 |
| T01 | 已实现，待宿主验收 | 独立工程、类型模型、配置、宪章与双宿主清单；wheel 从源码目录之外可读取资源 |
| T02 | 部分完成 | SQLite 任务、分页、资料、证据与决策状态；并发和复杂恢复仍需扩展测试 |
| T03 | 部分完成 | 精确主机、限量下载、原件哈希；附件和下载总预算的真实多样本待验收 |
| T04 | 部分完成 | 财政部真实单页单详情成功；税务有界面 Playwright 建立会话后，`requests` 真实获取第一页、第二页、详情和附件；无界面模式仍返回 403，全年覆盖待验收 |
| T05 | 部分完成 | 类型、日期、隔离和版本代码已落地；真实旧 URL 修订与多样本待验收 |
| T06 | 部分完成 | 七个 Skill、复核、研究引用接口；双宿主加载及真实模型研究未验收 |
| T07 | 部分完成 | 静态补丁路径门禁；自动诊断和未知补丁执行按本轮决策延期 |
| T08 | 延期 | 无隔离环境，不运行候选回归 |
| T09 | 延期 | 正式审批收据与发布器不在本地演示范围 |
| T10 | 部分范围 | Repair 与 Change Review 仅形成候选及审查包 |
| T11 | 部分范围 | 正常链路、暂停与续跑接口、备份恢复；复杂中断与正式发布／回退延期 |
| T12 | 部分完成 | wheel 和两清单静态验证、离线测试、验收报告；宿主实装待验收 |

工程未取得单独提交或推送授权；本地更改保持未提交状态，其他工作区文件不参与该阶段。

详细证据、未通过项及追踪编号见 [acceptance-report](../verification/acceptance-report.md)、[traceability](traceability.md)。


## 跨环境实施补充（2026-09-30）

| 事项 | 实施状态 | 验证边界 |
|---|---|---|
| 统一配置与 CLI | 已实现 | RuntimeSettings、显式 YAML/环境/CLI、路径基准、逐层校验、脱敏、config show/validate、doctor |
| 采集与网络 | 已实现 | 启动代理快照、参数注入、惰性浏览器、续跑配置审计；真实多出口待验收 |
| 跨系统锁与备份 | 已实现，本机验证 | Portalocker、规范清单与旧 Windows 清单兼容；Windows/Linux 实际执行待 CI |
| 局域网工作台 | 已实现，本机验证 | 可配置 host、IPv4/IPv6、只读 ui-config 与轮询；跨电脑访问待验收 |
| 文档与测试矩阵 | 已形成 | 总入口、Agent 契约、专题手册、REGRESSION、三平台工作流、独立 wheel 验证脚本 |

原有未提交工作台内容保留并完成配置接入。没有提交、推送、宿主安装、真实政策采集或长期知识写入。具体命令与结果见验收报告；历史记录保持原样。

## 伙伴开箱使用与受限规则闭环（2026-10-02）

本轮在原两来源范围内新增 setup、workbench Skill；用户级环境引导返回绝对运行路径，按来源/查询能力安装依赖，不触发采集。只读工作台新增启动、复用、身份验证停止及自动打开浏览器接口。

受限规则自修复使用固定执行器与可信样本，支持列表/正文定位、预定义日期、分页和 JSON 字段映射；失败原件绑定候选及验证报告，最多两轮候选。有界真实来源验证通过后自动本机启用并续跑，失败及中断回退；不执行未知 Python，不更改资料复核门槛，governed 仍未开放。详见 ../guides/self-repair.md 与当前架构。

追踪入口：setup → scripts/setup.sh、setup.ps1、setup_runtime.py → tests/test_setup.py；规则闭环 → rules.py、rule_repair.py、runtime.py → tests/test_rule_repair.py；工作台 → workbench.py → tests/test_workbench_lifecycle.py。既有回归、wheel 与三平台 CI 继续执行。

验收须分开记录离线故障注入、真实源站及 macOS/Windows × Codex/Hermes 会话。受控网络替身不代表真实访问成功，缺宿主/设备不能计通过。当前实现结果以 acceptance-report.md 本轮补充为准。

## 首次配置与运行可靠性升级（2026-10-02）

面向 Windows/macOS 由 AI 协助的普通用户，以原生 setup/run 为主；不交付 Docker 或特定宿主适配。用户提供来源和明确日期，环境优先复用、缺失补装，预算结束后等待用户要求续跑。

自动配置隔离子进程 PYTHONHOME/PYTHONPATH、保留 Web extra；显式浏览器优先，自动候选按已有 Chromium、Edge、Chrome 顺序逐个启动验证，缺失才安装。配置不重写，报告运行入口及 Git/源码包版本证据。工作台通过令牌、目录和实例握手登记实际服务 PID，保留旧状态识别；启动失败分类且仅端口冲突换端口。

网络默认三次尝试、1/2 秒基础退避加抖动；详情连续三条瞬态失败才停止，列表失败保留检查点。暂停、取消、预算和 Repair 实际请求限额约束重试。进度独立写 stderr，最终 JSON 增加停止原因、队列和续跑参数。强制中断残留只在取得独占锁后修正；查询保持只读。隔离原因由现有 limitations 派生，PDF 警告保留证据并增加内容限制，不改变旧资料状态与摘要。

接口变更为 RuntimeSettings 新增五个参数、schema 增加 runtime_settings、Web 增加 quarantine_reasons/limitation_reasons/writer_activity/last_batch，无新增数据库表，不改冻结 TaskRequest。浏览器模块纳入 Repair 执行器指纹，旧验证报告需重验。实施与真实验收分别记录，详见 acceptance-report.md 本轮记录。

## 体验审计整改实施（2026-10-03）

以 8c31e1a 和 usability-audit-2026-10-03 为基线进行普通授权开发。先建立失败回归，复现未知字段、附件跨实例恢复、空日期、REJECT 映射和 CLI search 写库；随后实现增量迁移、附件恢复、新版本、只读查询、失败持久化、统一任务报告、分页 URL 和中文工作台说明。

Controller/Repair 统一普通批次等待，增加来源名称容错、必要日期澄清、会话任务关联和五项汇报规则。可信 Repair 历史样本仍逐字段与内置规则比较，缺日期容许不允许候选删除样本中原有日期。

D-02 采用已确认的完整性优先回退：分页证据与检查点可追踪，未完成范围明确未知；官方筛选与无日期条目覆盖尚未证明，效率缺陷不强行关闭。详见本轮升级复验记录。没有提交、推送、插件安装、业务资料状态代判或常驻部署。


## 正文公文排版（2026-10-03）

新增 web/body_display.py，详情只读查询生成展示块，前端受控渲染与 CSS 排版。未修改采集正文、版本、哈希与复核状态，无迁移或官网请求。


## 全库与后续采集段落保留（2026-10-03）

采集改用共享 body_text_of，而标题/文号等字段继续使用原 text_of。所有规则正文路径一致应用新版提取；共享模块纳入 Repair executor_fingerprint。可信样本旧 body 字段保留，新增 body_layout 明确新版排版，仍逐字符严格匹配，不放宽候选验证。

## 定时获取实现（2026-10-03）

新增 scheduler.py：时点/窗口预览、持久计划、冻结请求幂等恢复、轮转批次、有限重试/无进展与暂停、只读状态、停止事件和进程心跳。config/CLI/repository/Collector 接入；Web 及工作台子进程透传调度配置，新增只读 API 与监控区域。tzdata 随锁定依赖提供跨平台时区数据，SQLite 增量到 v3，旧任务摘要不改写。

新增 tests/test_scheduler.py，旧迁移测试与独立 wheel 的当前版本预期更新到 v3；参数模板、操作/部署说明、授权契约与研发文档同步。Linux 服务模板位于 deploy/systemd，未安装或启动；真实源站、Linux 云端开机恢复与新远程 CI 未执行。实际测试结果见 ../verification/acceptance-report.md 本轮记录。

## 本机管理实现增量（2026-10-03）

新增 management.py（命令验证/队列/原子应用/复核查询）、worker.py（独立进程/实例控制/串行批次）、web/management.py（管理会话与接口）、static/manage.js（定时与复核页面）。workbench --manage 通过私有环境传递完整运行配置，一次性入口不入日志。scheduler 读取持久计划，支持停用期间明确一轮和来源本人暂停。Collector 定向补取不列举列表；备份加入 commands。验证见 test_management.py 与验收记录。

## GitHub 更新检测实现（2026-10-04）

新增共享 update_check.py、UpdateCheckSettings、update check/--force、setup 独立报告和启动阶段 stderr 提醒。Web lifespan 后台检测与 /api/update-status 快照，前端顶部显示版本及非弹窗提醒，资源标识 update-check-1。hatch_build.py 将提交、版本、dirty 身份映射到构建制品；独立 wheel 验证 sdist 身份一致与脱离源码识别。既有未提交定时/管理工作台改动保留，无迁移或发布版本变更。验证结果见 ../verification/acceptance-report.md 本轮记录。

## 知识与 Wiki 实施（2026-10-22）

在 codex/finance-tax-wiki 分支实施，保留既有 README 与本文件链接修改及旧嵌套仓库现场。新增 knowledge 包和独立 /wiki 工作台；通过管理队列连接后台与人工操作。原有采集流程继续复用，未执行真实采集、真实库迁移、实际资料复核、正式知识发布、提交推送或部署。M0–M5 对照与实际验证见 ../verification/knowledge-wiki-acceptance.md。

## 企业所得税专题研究闭环实施（2026-11-06）

以8b5e782与0.1.2为基线，在codex/cit-research-loop实现定向清单、政策身份、schema v6、时间与法律关系、候选预览、研究报告校验和影响关闭。主路径复用采集器、证据索引、宿主任务包、持久命令与审核发布。实现过程中以失败回归确认旧正文引用、空报告状态、预审扩展锚点和旧回传幂等缺口，再补修复。

本轮真实试跑、官方原件隔离回放、模型预审修订与交付结果见[专题升级记录](../verification/cit-research-loop/REPORT.md)。


## 来源目录扩展实施补充（2026-11-06）

本节追加记录本轮实现，前文原始需求、历史状态及验收数字保持原样；最终工程与真实来源结果由对应验收制品记录，本节不汇总尚在进行的完整回归或源站通过数量。

| 实施面 | 当前代码与交付 | 验证边界 |
|---|---|---|
| 来源目录与范围 | 受控栏目登记、待接入矩阵、六类标签、来源筛选/多选、CLI/网页只读预览与冻结请求下载 | 36 局矩阵不代表各栏目已通过；缺入口/缺 profile/访问阻断分别保留 |
| 快照与数据兼容 | `sources.py`、TaskRequest 来源快照、Repository 幂等兼容和 SQLite v7 `scope_json` | 旧 ID/请求/复核保留，只读查询不迁移；真实业务库迁移须另有授权 |
| 公共来源家族 | `public_html/public_browser`、受限 profile、HTML/浏览器 DOM 与原始响应关联、正文表格及附件限制 | 工程替身不证明真实源站准入、完整覆盖或专业语义正确 |
| 多来源安全与预算 | 惰性规则、单源故障隔离、采集器内同主机间隔、每源及整批预算、缺失正文/附件恢复 | 日期排除正文、补附件和额外导航原件纳入预算回归 |
| 计划范围 | 独立 SchedulePlan.scope、旧计划兼容、入队冻结、多来源持久轮转、来源移除保留检查点 | 实现和隔离测试不启用真实定时服务 |
| 前端目录链路 | 1440/390px 隔离 Chromium 筛选、多选、日期预算预览、JSON 下载和本轮选源导入 | 验证无横向溢出、无采集命令提交、日常计划与测试数据库不变；真实网络单独核验 |

测试入口为 `test_source_expansion.py`、`test_public_adapters.py`、`test_source_schedule.py`、`test_source_integration.py`；源站样本使用逐来源隔离制品。用户操作见[来源目录指南](../guides/source-catalog.md)，实际来源状态见[本轮验证目录](../verification/source-expansion/)。本轮定时仅交付扩源能力，不安装、启动或启用定时服务。

## 低 token 持续采集实施（2026-11-11）

增加 RUNTIME.md、CLI summary/full 视图、来源精确过滤及摘要分页、任务列表元信息查询、调度摘要和事件进度。Controller 使用绑定 runner 与摘要接口，纯采集汇报待复核数量，持续获取沿已有 scheduler 执行。新增离线视图/调度基准和隔离专项回归，具体结果见 docs/verification/low-token-acquisition.md。本轮保留任务前未提交文档内容，相关更新在原文基础上追加。

## 0.1.4　实现与交接

将已有的低 token 采集、固定范围预览和进度输出与本轮改动合并。历史任务沿用原 ID 与请求摘要。`repository.py` 统一执行 v8 迁移，包含版本绑定、附件摘录、研究采纳与处置表。`ftr --version` 可在离线环境辨别源码、构建件、提交与修改标记。

Web 的报告文件切换、撤审统计、批审目标、章节检索及首次启用已联动。研究 CLI 支持缺口检查、历史检索、附件核对与采纳追踪。实际命令见[使用指南](../guides/evidence-review.md)，验收与未验证项见[版本记录](../verification/release-0.1.4.md)。
