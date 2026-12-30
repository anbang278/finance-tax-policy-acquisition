# 架构与运行状态

一份 Python 包、八个 Skill、两个宿主清单。`config/sources.yaml` 为来源信任表，`contracts/official-material.yaml` 为采集意图契约。`ftr` 提供 JSON CLI，原始资料按 SHA-256 写入 `FTR_DATA_DIR/evidence`，任务和版本存于 SQLite。同一数据目录使用独占锁。

采集：`CREATED → RUNNING → WAITING_DECISION / PARTIAL / COMPLETED / COMPLETED_EMPTY`。程序硬失败或附件不足进入隔离；新资料需要语义复核才能成为可检索的已验证版本。

修复分两条接口：任意 Python 补丁继续 `PATCH_PROPOSED → BLOCKED_NO_ISOLATION`；受限规则由宿主生成，固定 schema/执行器、包内可信样本、失败原件和临时库有界真实来源验证后，进入 `RULE_VERIFIED → RULE_ACTIVE / RULE_ROLLED_BACK`。通过门禁后自动本机启用，不开放正式代码治理。活动规则与上一版本原子保存，probation 未完成时下一次写入操作先回退；单一 CLI 写入锁保护切换，旧库无规则时使用内置规则。详情见 [规则自修复](docs/guides/self-repair.md)。

列表规则在 Adapter 内固定执行；正文的选择器由通用可信解析器执行。规则不包含 Python、网络调用、Cookie、主机或复核状态。故障留存原件及检查点，不把未知故障自动当作结构漂移。宿主负责候选生成和后续编排，CLI 不引入模型 API 或后台调度。

环境引导使用平台原生入口先检测 uv/Python，再补齐用户级环境。setup 与 Controller/workbench 共享返回的绝对 Python 与配置路径。工作台 lifecycle 默认回环、复用已健康服务、十端口尝试；专属随机令牌控制通道核对资料目录和进程身份后停止服务，不按猜测 PID 杀进程。

财政部 Adapter 使用 HTTP 与静态列表。税务 Adapter 先由有界面 Playwright 正常打开栏目，读取页面实际成功请求中的 `channelId`、页容量及当前会话 Cookie；随后在同一执行批次用 `requests.Session` 获取列表分页、详情和附件。Cookie 仅驻留内存，不写入日志或数据库；列表响应作为来源证据保存。无界面浏览器在本机返回 403 时不继续请求。来源新增主机需修改信任配置，不属于自动修复。


## 运行配置与跨环境（2026-09-30）

RuntimeSettings 经显式 CLI → 环境变量 → YAML → 默认值解析，并逐层校验；不会隐式读取工作目录配置。启动时解析并注入代理快照，客户端不再另读环境改变出口。网络、浏览器、运行预算与 Web 参数分别控制执行点，来源信任表与复核规则保持独立。参数字段与默认值见[配置指南](docs/guides/configuration.md)。

数据目录沿用旧默认；锁改为 Portalocker 的非阻塞独占锁。备份清单使用 POSIX 相对路径，兼容旧 Windows 清单并拒绝外平台越界；SQLite 使用编码文件 URI。财政部链路不启动浏览器；税务按配置启动 Chromium，Linux 有界面依赖 Xvfb/可用显示环境。无界面参数可配置但不自动启用，访问限制仍停止。

Web 为同源只读服务，默认回环；显式非回环地址允许团队局域网查询与下载，不增加认证。IPv4/IPv6 分别使用对应监听 socket。/api/ui-config 仅发布页面轮询与请求超时，其他运行配置不通过 Web 暴露。CLI 固定 UTF-8 JSON 输出，现有响应结构和数据库 schema 不变。

源码安装使用 uv.lock；wheel 分发内含默认来源、契约、治理材料、配置模板与静态页面。双宿主复用同一安装环境及绝对配置路径；跨机器使用备份恢复，不共享多机器写入目录。三平台 CI 与真实源站/宿主/局域网验收分别记录，详见[环境验证记录](docs/verification/environment-report.md)。

## 首次配置与运行可靠性升级（2026-10-02）

面向 Windows/macOS 由 AI 协助的普通用户，以原生 setup/run 为主；不交付 Docker 或特定宿主适配。用户提供来源和明确日期，环境优先复用、缺失补装，预算结束后等待用户要求续跑。

自动配置隔离子进程 PYTHONHOME/PYTHONPATH、保留 Web extra；显式浏览器优先，自动候选按已有 Chromium、Edge、Chrome 顺序逐个启动验证，缺失才安装。配置不重写，报告运行入口及 Git/源码包版本证据。工作台通过令牌、目录和实例握手登记实际服务 PID，保留旧状态识别；启动失败分类且仅端口冲突换端口。

网络默认三次尝试、1/2 秒基础退避加抖动；详情连续三条瞬态失败才停止，列表失败保留检查点。暂停、取消、预算和 Repair 实际请求限额约束重试。进度独立写 stderr，最终 JSON 增加停止原因、队列和续跑参数。强制中断残留只在取得独占锁后修正；查询保持只读。隔离原因由现有 limitations 派生，PDF 警告保留证据并增加内容限制，不改变旧资料状态与摘要。

接口变更为 RuntimeSettings 新增五个参数、schema 增加 runtime_settings、Web 增加 quarantine_reasons/limitation_reasons/writer_activity/last_batch，无新增数据库表，不改冻结 TaskRequest。浏览器模块纳入 Repair 执行器指纹，旧验证报告需重验。实施与真实验收分别记录，详见 acceptance-report.md 本轮记录。

## 体验升级补充（2026-10-03）

运行数据库版本 2 增加 attachment_work 与 listing_pages；CLI 写入持独占锁并迁移，普通 Repository(readonly=True) 和 Web 只读快照不初始化、不迁移、不恢复任务。附件缺失先于列表推进恢复，补齐产生新提取版本，旧资料与复核保留。日期未知是范围信息，不是硬内容限制。

diagnostics.task_report 为核心统一报告，供采集 data.report、只读 task list/report/missing 与 Web 消费。覆盖完整性、原件完整性、内容可读性与复核独立表达；失败事实脱敏后持久化，修复后保留 resolved 历史。分页记录实际请求与最终地址。未经证明的日期筛选不用于完成判定；预算后等待用户继续。

## 持续定时获取（2026-10-03）

新增 scheduler 模块和 RuntimeSettings.scheduler，默认关闭。常驻前台循环计算 IANA 时区的每日时点，首次启用立即回看含当天最近 30 天。单来源 rescan TaskRequest 冻结来源日期口径、范围与批次预算，分页仍完整枚举。scheduler_meta 保存配置/检查水位/最后执行来源；scheduler_sources 保存冻结待建请求、活动任务、合并窗口、重试和暂停；SQLite user_version 增量到 3。请求先持久化，create_task 使用稳定幂等键，关联前崩溃可复用原任务。

独立 Portalocker 防重复调度；每批复用 runtime 写锁，轮转两来源，批间释放。停机从最早遗漏计划补漏；活动范围不改写。待复核不阻塞，源站访问限制/结构/未知故障持久暂停；瞬态失败额外最多三次重试，正常预算续跑但三批无进展暂停。仅管理自有任务，人工暂停不清除，取消任务不续跑；明确恢复来源后可处理未来窗口。

每 15 秒原子写本机心跳（90 秒新鲜），不由 Web 写入或备份。API 使用只读快照并兼容无调度表旧库；配置当前值与最近运行值分别返回。Collector 可接收停止事件，SIGTERM 在请求检查点保存后退出。Linux 使用独立 systemd 服务 + Xvfb；无新模型调用、认证、宿主自动安装或自动 Repair。

## 本机受保护管理增量

默认 Web 仍只读 SQLite 快照。显式 --manage 的回环启动器签发一次性会话，HTTP 仅入队受限 Command。独立 ftr.worker 以实例握手和 .scheduler.lock 管理，串行取得 .runtime.lock；SQLite v4 保存持久计划、命令结果、草稿和不可覆盖轮次。AtomicConnection 在命令事务中延迟既有方法提交，使资料变化与命令完成原子保存。备份包含 commands，不包含私有会话与进程状态。

## GitHub 更新检测（2026-10-04）

共享 update_check 模块在启动边界执行固定官方 main 只读比较，OS 用户缓存与业务存储隔离。CLI/stdout JSON 协议保持，提醒用 stderr；Web 后台线程持有启动时冻结身份，API 只读内存快照。新构建包携带提交/版本/修改标记；普通 ZIP 缺身份不宣称最新。检测失败、限流和缓存故障不影响业务，未引入自动更新、数据库迁移或新的 Repair 权限。

## 知识与 Wiki 当前增量（2026-10-22）

新增 `ftr.knowledge`：不可变正文/附件片段与 PDF 页码、可重建索引、知识/章节版本、人工编辑基线、双执行加工、独立 AI 预审、人工审核、原子发布和影响队列。SQLite v5，早期库先备份再单事务升级；Markdown 为导出。模型 I/O 和索引解析不持业务写锁，API 成功输出先持久保存再经同一命令队列入库。默认自动建立核查队列，用户显式启动加工，人工审核与启用/发布均独立。此前“不接模型 API”是对应历史阶段边界，本轮增加可选兼容执行器；默认禁用。公共接口与状态见 [指南](docs/guides/knowledge-wiki.md)。

## 专题研究增量（2026-11-06）

schema v6新增政策身份候选映射。定向清单在创建任务时冻结，后续复用Collector及恢复队列。知识的主引用、时间依据和法律关系使用同一锚点校验；关系候选传播到正式知识和专题影响队列。预览路径支持来源完整的候选，正式发布由使用者确认。研究报告以独立上下文、定位引用和摘要绑定的逐项检查输出。原件回放与实际采集分别存证。


## 来源目录与多来源冻结执行（2026-11-06）

本节更新当前来源范围、调度模型和预算口径；此前两来源及 v5/v6 的叙述保留为对应阶段事实。来源使用稳定栏目 ID，而非任意 URL 或用户安装适配器。`config/sources.yaml`工程受控，区分机构、站点地区、六类标签、栏目、精确主机、日期语义、适配器/profile及验证状态；待接入项单独留在 `config/pending-sources.yaml`。36 局矩阵是逐栏目核验清单，不是全站接入或通过证明。

`TaskRequest.source_ids/source_snapshot`冻结本次业务范围，`sources.py`保存配置及规范 JSON 摘要。原 `mof/chinatax`不改指向，新登记不会改变旧任务；续跑按原快照并与当前主机信任取交集。新外部请求不得自带任意旧快照；受控调度队列可使用已冻结范围。撤销信任只收紧访问，不回写旧证据、正文或复核。

公共家族 `public_html/public_browser`与旧适配器并存。profile以受限语法定义容器、字段与分页；真实栏目或规则不完整就保留缺口。浏览器采用独占上下文、阻断 Service Worker、逐请求精确主机门禁，DOM与原始导航/公开数据响应分开存证。字段提取区分发布站点、发文机关、适用地区与正式/草案状态，缺失不从站点地区推断。

规则和适配器按任务来源惰性加载；单源结构、访问或信任故障保留检查点。采集器内共享主机请求时点，预算同时约束每来源与整批页数、资料数和字节。列表、正文、附件及额外原始响应纳入字节路径；筛选排除不豁免已取得内容，补附件同样受整批剩余额约束。

日常计划是 `SchedulePlan{schema_version:"2",settings,scope:{source_ids}}`；scope不进入RuntimeSettings。管理队列冻结来源快照、窗口与计划修订，旧裸命令/扁平设置兼容。来源移出后停止自动执行但保留状态；持久 last_source 游标循环支持多个来源。目录导入只授权本轮选源，日常计划不变，实际获取仍须本人预览确认。

SQLite v7 增量为 managed_plan 增加 scope_json，旧计划固定保留原两来源；任务快照在原 request_json 中保存。首次明确写入先备份、再事务迁移；只读 Web 和普通查询不升级库。安装按所选来源准备浏览器能力，旧 all 保持两来源及工作台含义。来源范围扩展不开放公共 Repair 修改、真实定时启用或绕过语义复核。使用和证据入口见[来源目录指南](docs/guides/source-catalog.md)及[逐来源验证目录](docs/verification/source-expansion/)。

## 采集摘要增量（2026-11-11）

summary.py 为 CLI 提供确定性投影，任务列表摘要直接读取元信息；完整报告仍供现有 Web 消费。采集和 scheduler 的事件进度由 collection.progress_mode 控制，调度日志采用字段白名单去重。运行与研发入口通过 RUNTIME.md 和 AGENTS.md 区分，持久计划、冻结请求与数据库 v7 沿原机制执行。

## 证据追溯与人工采纳（0.1.4）

采集、研究和知识加工共用一套本地 Python/SQLite 实现。任务锁定来源和日期口径，列表完整性由解析结果与已保存的分页证据交叉核验。`task_document_bindings` 将任务绑定到当时实际使用的资料版本，保留后续恢复记录。`material_diff.py` 把业务字段与采集观察分开，采集去重和知识等价判断共用这一划分。

`research.py` 在原件、锚点和输入摘要校验后调用 `research_checks.py`。`knowledge/relations.py` 为知识、章节和直接报告提供共用的变更范围判断。显式采纳与处置由 `research_register.py` 管理。`attachment_notes.py` 独立保存单项人工摘录，无法提升原资料的资格。

SQLite v8 只在写路径内迁移。CLI 写前取得资料目录锁；Web 的管理命令仍由受限队列执行，不能从浏览器直接写业务库。补录、登记和处置没有远程写入口。原始研究输入和复核记录保留在使用者资料目录，GitHub 分发只包含代码、说明与示例。
