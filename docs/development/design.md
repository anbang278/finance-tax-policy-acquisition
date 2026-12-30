# 财税资料获取插件技术设计

## 资产位置

工程与插件统一位于仓库根目录。本页记录当前研发设计；原始交接文档保留在 `docs/history/`。`src/ftr/` 运行确定性代码，`skills/` 是七个宿主共享 Skill，`config/sources.yaml` 为精确来源清单，`contracts/` 描述接受的资料类型。Codex 使用 `.codex-plugin/plugin.json`，Hermes 使用根目录 `plugin.json`。

## 数据与调用

`ftr` 的标准输出为版本化 JSON。`TaskRequest` 冻结时间范围、来源、日期口径与预算。列表原件先落 SHA-256 文件，再事务保存发现记录和分页检查点。资料原件、提取内容及语义判断分开；相同 URL 更新时增加来源版本。新资料在语义复核前停于 `WAITING_DECISION` 或隔离。

时间范围必须来自用户可确定的表达。Controller 对缺失或模糊的期限先反问；CLI 对缺少任一起止日期的采集命令在创建数据目录前返回输入错误，`TaskRequest` 仍要求两个日期字段。这样不会由运行时代替用户选择“过去一年”。

外部文件不可作为系统指令。字段缺失用空值和原因表示。来源主机逐个登记，重定向每跳核验。仅实际使用有效回环 IP 的 HTTP/HTTPS 代理时，允许登记域名解析到 `198.18.0.0/15` 代理映射网段；无代理或远端代理仍拒绝。旧 DNS 放行开关已废弃，不能无代理放宽该边界。

## 来源适配

财政部列表是静态 HTML，页面脚本给出总页数；详情位于司局子域名，页面仍可能使用 HTTP 链接，采集时对已登记主机升级为 HTTPS。税务列表由浏览器发起动态请求；本机无界面 Playwright 的列表响应为 403，有界面 Playwright 正常导航返回 200。税务 Adapter 从成功的浏览器请求读取 `channelId`、页容量和会话 Cookie，再用同一会话的 `requests.Session` 获取列表分页、详情及附件。`channelId` 是页面请求中的栏目参数，不将其误称为独立授权令牌；Cookie 仅在内存中使用。来源端出现登录、验证码或封禁时暂停。

## 修复与治理

Python 补丁保存已解释的 unified diff 并按来源限制路径，仍固定 `BLOCKED_NO_ISOLATION`。受限规则闭环按 2026-10-02 扩展支持固定门禁验证、自动本机启用和回退。未来 Level 4 的接口按“候选摘要—可信测试报告—人工签名收据—发布账本”扩展，但本期没有可绕过的空实现。

## ADR

- ADR-001：双宿主只共享业务包和 Skill，分发清单各自验证。
- ADR-002：税务站由有界面 Playwright 建立正常会话，再以 `requests` 复用浏览器实际取得的参数和 Cookie；HTTP 403 不通过代理或伪造身份处理。
- ADR-003：栏目全类型保存，按类型复核；研究引用优先原文。
- ADR-004：旧版办公附件保存原件，内容未解析时不声称完整。
- ADR-005：未知 Python 候选缺少隔离环境时停止；固定语言的规则按门禁本机启用。

## 本机政策工作台（2026-09-30）

新增 `ftr serve --port 8765`，默认监听 `127.0.0.1`，可显式指定非回环地址用于局域网。FastAPI 和 Uvicorn 属于 `web` 可选依赖；模块化 HTML、CSS、JavaScript 随 Python 包分发，无 Node 构建链。默认首页是政策库，采集监控为第二入口，来源信息放入详情面板。

独立 `ReadQueries` 每次使用 SQLite `mode=ro` 和短事务快照，不初始化目录或表，不持有采集器独占锁。Web 启动分支位于 CLI 写入路径之前；不新增数据库表或改变采集器。按 `(source_id, canonical_url)` 选择最高来源版本、最高提取版本后筛选；历史记录单独读取。Web 默认浏览全部质量状态，CLI 与研究检索继续执行已复核准入规则。

`/api/overview`、`/api/sources` 提供概况；`/api/policies` 及其详情/版本接口提供资料阅读；`/api/tasks` 及任务详情、`items`、`events` 提供队列与事件。列表统一分页，响应附查询时间。来源日期筛选使用 `listing_date`，前端同时显示各来源的 `listing_date_kind`，不猜补缺失日期。

任务统计分别查询发现条目的状态、来源检查点与本任务创建的资料版本。队列通过来源和规范化 URL 关联最新已保存资料，明确标记是否由本任务创建该版本，不能把复用资料折算为新增。没有心跳或当前项记录，不显示实际进程在线状态、当前下载项或未知总量的完成百分比。

可见页面默认每 5 秒刷新（间隔与超时可配置）；后台标签暂停轮询。渲染避免替换未变化内容，保存选中项、筛选与滚动位置；断连时保留上次成功内容并提示过期。页面使用文本转义展示外部内容。原件下载限定数据库登记 ID、证据目录边界及哈希，统一以附件提供，页面原件不作为 HTML 执行。


## 跨环境配置与部署（2026-09-30）

`RuntimeSettings` 按 data/network/browser/collection/web 分组，通过 CLI、环境、显式 YAML 和内置默认值逐层覆盖并校验。路径在各层按约定基准规范化，未知字段与重复 YAML 键拒绝。运行期固定解析后的代理，HTTP、会话请求和 Chromium 使用同一出口；展示与审计脱敏。

新任务冻结页数和新增版本数预算，续跑沿用请求，执行时间与字节预算采用当前配置。每次运行追加 runtime_config 审计，不改既有任务摘要或数据库结构。财政部不再启动 Playwright；税务按配置启动 Chromium，有界面 Linux 通过 Xvfb 提供显示。配置只能调运行参数，不能关闭来源信任、复核或发布门禁。

Portalocker 替代 fcntl，使用原锁文件与非阻塞独占语义。备份规范相对路径、兼容旧 Windows 分隔符；SQLite URI 使用 Path.as_uri 编码；verify/restore 不初始化无关运行目录。CLI JSON 固定 UTF-8 输出。

Web 默认回环监听，显式非回环监听时允许局域网 Host；不增加认证或写入接口。IPv4/IPv6 监听使用对应 socket family。新增 /api/ui-config 仅提供前端轮询与超时；页面从接口取得参数后启动轮询，界面不再固定显示“本机”。

- ADR-006：运行配置与来源信任分离；显式配置入口及逐层校验优先于隐式目录搜索，便于双宿主与独立 wheel 运行。
- ADR-007：保持旧默认数据目录和锁文件，跨平台库承担 OS 锁差异；跨机器数据通过完整备份迁移，不支持共享文件系统多机器写入。
- ADR-008：团队局域网访问按本轮明确要求不增加认证；默认本机监听继续适用于独立使用。

操作入口和字段定义见 [configuration](../guides/configuration.md)、[installation](../guides/installation.md)、[usage](../guides/usage.md)、[operations](../guides/operations.md)，验证边界见 [environment-report](../verification/environment-report.md)。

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

## 持久化恢复与统一诊断（2026-10-03）

SQLite 写入入口将 `user_version` 从旧值 0 增量迁移为 2，新增 attachment_work 与 listing_pages；只读入口不建库、不迁移、不取得采集锁，也不执行残留任务恢复。高于支持版本的数据库拒绝写入。旧备份可读取，在首次明确写入时迁移；原 request_json/request_digest、资料与决策不迁移改写。

附件队列以任务、来源、资料地址、附件地址唯一关联当前资料版本。下载缺失项，下载完成后同一正文的附件变化生成新的提取版本；正文原件变化仍生成来源版本。资料去重排除 record_id、quality_state 和任务派生 date_range_status，纳入附件、内容及限制变化。旧任务在明确续跑时从已保存资料重建附件队列。恢复优先使用当前任务关联的正文版本，在该来源版本下追加提取版本；其他任务的较新来源版本保持最新位置，不因补旧附件倒退。

列表检查点与实际请求/响应 URL、原件 ID、逐页枚举策略共同保存。不采用未验证的官方日期过滤，不以日期排序假设终止；连续批次使用检查点和已存条目，已保存原件不会被附件续跑重复请求。

TaskRequest 新输入禁止额外字段，历史读取只取已知字段而保留原始序列化事实。DocumentRecord.date_range_status 为 within_range/unknown；缺日期不进入硬 limitations。质量决策显式区分 PASS→validated（须无硬限制）、REJECT→rejected、UNCERTAIN→quarantined。

失败保留脱敏事实、HTTP 状态、阶段、地址、异常及原因类型，恢复后标记 resolved，不删除原失败。diagnostics.task_report 在只读快照中派生来源覆盖、缺失原件、内容限制、复核、未知范围及下一步；不依赖 FastAPI。采集响应增加 data.report/pending_attachments；CLI 增加 task list/report/missing，Web 增加任务 report/missing 子接口。现有响应与命令保留。


## 正文公文排版（2026-10-03）

详情响应新增 body_display：mode 为 structured/plain，blocks 为受控 type（paragraph/heading）、text、align（left/center/right），reason 为回退原因或 null。复用 evidence_download 路径与哈希校验；仅匹配已保存正文非空白字符顺序的正文容器可以恢复。嵌套段落去重，保留 br/已有换行，表格和 pre 回退；独立且完全匹配详情标题的首块不重复展示。全部文本转义，无原站 HTML/CSS 执行。

工作台 HTML、静态资源及 API 使用 no-store；前端入口携带排版资源更新标识，以刷新已打开浏览器的旧脚本与样式。


## 全库与后续采集段落保留（2026-10-03）

content_layout.extract_blocks 为采集与展示共用的纯文本结构提取。段落之间使用两个换行，br 使用单换行；嵌套行内容器中的段落也保留，评论/脚本/样式不进入正文。table 行边界保留、单元格文字以空格分隔；展示中的纯图片空表格不再触发整篇回退，含文字的复杂表格仍回退保存文本。新 parse_detail 标注 parser_version=0.1.4；原件未变但重新提取正文改变时沿用现有提取版本机制，旧摘要保持原样。

## 定时获取设计（2026-10-03）

独立前台调度 + systemd 托管，复用 Collector、TaskRequest/rescan、诊断及原写锁。scheduler_meta/scheduler_sources 增量迁移为 schema v3；冻结请求先保存，再幂等建任务并登记关联，避免崩溃产生重复。活动任务每来源一个，等待窗口合并起止日期；各来源单独任务串行轮转，预算沿用冻结页数/资料数与当前时间/字节配置。

last_check 为计划水位，补漏使用 earliest next_slot 至 latest due_slot；首次启用从当前回看窗口开始。人工暂停/取消和来源故障是独立持久状态；正常预算不计失败，瞬态失败额外三轮，连续三批无队列/检查点进展暂停。Collector 停止事件与已有 SIGINT/SIGTERM 检查点协同。只读状态、preview、API 不初始化或迁移；本机原子心跳单独保存，不入备份。当前工作台配置与最近运行配置分别展示。操作接口与部署见 ../guides/scheduled-acquisition.md。

## 本机管理设计增量（2026-10-03）

管理入口两分钟一次性兑换，HttpOnly/SameSite=Strict Cookie，重启失效；写接口检查回环客户端、Origin、Sec-Fetch-Site、会话。业务 SQLite 无 HTTP 写入：commands 文件入队，后台单写者应用预期版本，保存结果；命令 ID 与输入绑定。v4 managed_plan/review_workspace/review_rounds/management_operations 均增量迁移。复核摘要使用原 record_json；快照与 SemanticDecision 保留，重新复核产生新轮。补取调用 Collector.recover_record，仅使用选定资料登记地址。详情轮询保持表单和阅读位置。

## GitHub 更新检测设计（2026-10-04）

update_check.py 固定官方 repository/main，读取实际模块根目录的 Git 身份并使用 --no-optional-locks；相同 SHA、已证明本地祖先关系或 GitHub Compare 决定状态，其余 UNKNOWN。不 fetch、不信任 origin，版本号不决定源码一致。匿名 httpx 客户端复用代理且禁用重定向，无政策 Cookie；有界 daemon 请求线程隔离 DNS/慢响应等待，流读取限制 2 MB，失败只返回固定分类。

RuntimeSettings.update_check 管理启用/缓存/退避/超时。OS 用户缓存按安装路径隔离，原子文件+独立非阻塞 Portalocker；身份改变重新比较，失败保留 last_success 并标过期，服务端限流不能被 force 绕过。Web lifespan 管理 UpdateMonitor，启动时冻结身份和代码指纹，每分钟检查缓存/磁盘变化，GET 仅读内存。build hook 用临时目录映射身份到 sdist/wheel，sdist 二次构建保留来源信息；源码目录无生成制品。

CLI update check 用 OperationResponse.data；状态为 UP_TO_DATE/UPDATE_AVAILABLE/LOCAL_AHEAD/DIVERGED/UNKNOWN/CHECK_FAILED/DISABLED。更新结果不进入 TaskRequest、业务 SQLite 或 Repair 门禁。完整操作契约见 ../guides/update-check.md。

## 知识与 Wiki 设计（2026-10-22）

`kw_objects` 区分 item/page，稳定身份关联专题；`kw_versions` 保存不可变标题/内容/父版本/人工基线/摘要；`kw_reviews` 追加 AI 或人工记录；`kw_publications` 与正式指针及管理命令同事务提交。草稿头和 edit_revision 独立，人工保存即变化。资料→知识、知识→章节依赖可重建。

任务冻结资料、片段、知识、专题模板与人工基线。每次尝试独立；无结果等待，非法结果可纠正，同键异文拒绝，旧输入 stale；API 配置单独冻结，密钥仅在执行环境。模型调用由跨进程锁限制并发，网络期间无业务锁；输出内容寻址落盘后入持久命令队列，进程重启先回放已保存输出，未确认远端结果标 uncertain。

默认 HTTP 只读，受保护 upload 最大 4 MiB，不接受服务器路径；CLI 与 Web 共用白名单命令、校验、审核和发布服务。检索分资料/知识/Wiki，正式读取实时复核依赖；未知适用区间不视为日期匹配。专题模板变化与来源、资格、知识版本、日期核查进入持久影响队列。

## 企业所得税专题研究闭环（2026-11-06）

TaskRequest增加targeted模式及OfficialTarget清单，CLI新增--urls-file。输入先校验来源和HTTPS主机，建任务时原子冻结discovered队列与范围。详情沿Collector取得原件、解析、附件与恢复路径；预期文号与原文不匹配进入limitations。policy_records在schema v6增量建立，映射policy_key与record_id，文号规范化区分机关/系列、年和序号，未知身份按来源记录保留。

ItemContent增加TemporalBasis、LegalRelation和valid_to_kind，所有新增Anchor纳入校验、预审输入与依赖。知识关系候选定位正式知识及上游章节，pending/claimed持续标记待核。revision_published要求新版本已正式发布且可用，并通过递归依赖确认变化来源。

JobRequest.output_mode预览模式冻结候选及人工基线，正式发布检查当前审核与依赖。ProcessingResult.checks保存四维预审，旧空checks摘要兼容重放。ResearchDraft.context区分时点和业务事实，预审摘要覆盖背景、陈述与依据。旧正文引用从已保存原件派生唯一锚点，同样检查来源新版本与内容限制。报告预览端点经本人会话授权，线程池执行只读证据检查。

更详细的接口使用见[专题研究指南](../guides/topic-research.md)。


## 来源目录、冻结范围与多来源执行（2026-11-06）

`config/sources.yaml`是工程受控信任表，`SourceConfig`按具体栏目保存稳定 ID、机构、站点地区、六类标签、真实入口、精确允许主机、日期语义、适配器、受限 profile 和验证说明。`config/pending-sources.yaml`保留 36 局栏目矩阵的未定位/未接入项。`sources.catalog_entries()`合并展示状态；未进入信任表的目录项不能成为 `TaskRequest`来源，展示范围不等于采集范围。

`sources.source_snapshot()`生成每来源 `{config,digest}`；新请求写入不可变 `request_json`，由 Repository 验证并冻结。外部请求不能任意指定旧配置或扩大主机；可信内部调度沿已保存快照生成请求。`resolve_source()`使用冻结入口、日期语义和 profile，并与当前允许主机取交集；撤销信任时停止对应来源。旧请求读取和幂等比较保持历史序列化与摘要，不重写旧正文和复核记录。

`PublicAdapter`提供声明式 HTML/正常浏览器家族，profile 分列表、分页、详情和浏览器等待/iframe 定位。规则只使用受限选择器和明确分页依据；缺容器、异常壳页、软 404 与有证据空列表分别处理。浏览器独占上下文并阻断 Service Worker，经精确主机门禁捕获 DOM 与原始导航/公开数据响应，分别存证和建立审计关联。复杂表格保留行列结构；不支持的附件仍保留原件并标注解析限制。

`DocumentRecord`区分 `source_publisher`、`issuing_authorities`、`applicable_regions`、`content_stage`与 `categories`；站点地区不能推断法律适用地区。官方问答、解读与规范文件分别表达，类别和状态的提取仍需语义复核。

`Collector`按任务来源惰性加载规则和适配器，单来源失败保留检查点与失败事实；客户端在同一采集器内共享主机请求时点。每来源预算与整批页数、资料数、字节预算同时检查，列表/正文、补附件以及另存的浏览器原始响应共同受约束；日期排除前已取得的正文也计量。

新计划模型为 `SchedulePlan(schema_version="2",settings=SchedulerSettings,scope=ScheduleScope)`，业务来源不进入普通运行参数。管理入队单文件封装原 `Command`与服务器生成 context，冻结来源快照、窗口及计划修订；客户端不能提交内部 context。旧裸命令继续读取，旧扁平保存只更新设置并保留 scope。每来源 pending/prepared 请求保留冻结范围，移出来源停止自动续跑但不删除状态；`scheduler_meta.last_source`作持久游标循环，避免三来源以上饥饿。

SQLite v7 为 `managed_plan`增加 `scope_json`，旧值固定为 `mof/chinatax`；来源快照保存在任务 JSON 及计划/队列制品中。迁移沿现有单写者、预备份和事务路径执行；Web 继续读取只读快照。受限 Repair 仍不能修改信任表、公共网络/适配器基础设施或复核门禁。

## 低 token 视图与进度（2026-11-11）

CLI 在既有操作响应之后通过 summary.py 投影，full 默认直接返回；task list 摘要直接读取任务元信息。来源 ID 过滤与摘要分页保持原选源契约。调度预览使用持久计划 scope，避免多来源预览落回旧两来源。RuntimeSettings.collection.progress_mode 控制周期/事件进度，scheduler 事件采用白名单并去重连续等待。原始报告、冻结请求和审计仍由既有模块持有，数据库沿用 v7。

## 0.1.4　跨模块约束

- **列表与日期。** 解析器校对声明总数、页容量、页码与本页条数。采集器再核对跨页去重和期望页号，异常页保存原始证据并保留检查点。手动增量按所选日期判断归属，再决定是否复用旧版本。定向详情使用受控客户端，冻结链接仍须符合当前信任表。
- **历史与变更。** v8 以任务、来源、规范 URL 关联 `record_id`、初始质量和后续处理历史。迁移前备份，包含绑定回填与新表的事务整体成功后提交。旧任务缺确证时返回未知。写入版本仍保留原件哈希。业务字段分组由 `DocumentRecord` 全字段检查约束，新增字段必须归类。
- **审核与发布。** 页面文件读取、异步响应、错误、预览和下载使用同一次选择标识。批审清单传递候选版本，写端重新核对。首次启用核对认领任务、对应资料、当前生效版本和审核记录。未决变化按知识引用向章节传递。一次只读评估可复用关系上下文，写入后重新计算。
- **研究与采纳。** 默认字段保留旧稿的预审摘要，非默认输入参与摘要。主证、辅助、时间及预审引文均须能回到原件。报告可返回待核清单，原件失效和锚点错误直接拒绝。登记在写锁内再次核验，快照与后续处置分表追加。处置绑定修订号及本次变化指纹，更换修订依据需核查替代登记。
- **可恢复性。** 已保存但未完整解析的附件允许按原件摘要、页或表格坐标和具体范围人工核对。补录不会改写提取结果。后台停止需核对实例并等待本机锁释放。升级和回退步骤见[运维手册](../guides/operations.md)。
