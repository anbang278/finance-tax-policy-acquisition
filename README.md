---
type: project_document
status: active
updated_at: 2026-12-30
depends_on:
  - docs/development/prd.md
  - docs/verification/acceptance-report.md
terms: [公开财税资料, 来源版本, 语义复核, 跨环境配置]
confidence: implementation_verified_locally
---

# 财税 AI 共创：政策获取子模块

本项目从财政部政策发布和国家税务总局政策法规库获取公开资料，保存原始证据、日期出处和资料版本；经语义复核后，供带引用的研究使用。核心是一份 Python 包，既可从 CLI 运行，也可由 Codex/Hermes 的八个 Skill 调用；工作台用于只读查询与任务观察。

## 从一个财税问题开始

想知道某条规定是否影响已经整理的意见，可以先查本地证据。下面的示例分别核对正文第十条和附件目录第 66 项，输出需要补的原件、缺少的企业事实及待确认的变更范围。即使本地没有资料，也可先运行前两条命令。

```sh
ftr --version
ftr research gaps --file docs/guides/examples/cit-gaps.json
ftr search --query 企业所得税 --history
ftr research watch --only-needs-review
```

示例文件来自源码包。`watch` 需要已有资料库，仅读取人工登记的采纳记录。详见[问题核查与变化追踪](docs/guides/evidence-review.md)、[版本验收](docs/verification/release-0.1.4.md)。

## 最简使用：一句话开始采集

将下面这句话直接发给具备本机终端和文件访问能力的 AI（如 Codex、Hermes）：

```text
请加载 https://github.com/anbang278/finance-tax-policy-acquisition ，按仓库说明完成配置，并采集【去年】至【今日】的财政部和税务总局政策，汇报结果并启动可视化界面。
```

## 按角色开始

- **使用者**：按[安装与部署](docs/guides/installation.md)获取完整项目，让 AI 调用 setup 自动准备用户级环境，再按[使用流程](docs/guides/usage.md)运行；已有配置和数据会保留。迁移与故障处理见[运维手册](docs/guides/operations.md)。
- **开发者**：从根目录运行 `uv sync --frozen --extra dev --extra web`；阅读[开发说明](docs/development/development.md)、[架构](ARCHITECTURE.md)和[回归要求](tests/REGRESSION.md)。
- **Agent**：日常采集先读 [运行契约](RUNTIME.md) 和 controller；研发维护先读本页、[当前需求基线](docs/development/prd.md)、[验收记录](docs/verification/acceptance-report.md)和[Agent 契约](AGENTS.md)，再按任务阅读相关专题。`CONTRIBUTING.md` 提供贡献入口。


## 覆盖范围与环境要求

| 使用范围 | 实际覆盖与日期语义 | 本机环境要求 |
|---|---|---|
| 财政部 `mof` | 仅“政策发布”栏目直接条目及直接附件；默认日期为栏目日期 | uv、Python 3.13、锁定核心依赖；HTTP 采集无需 Chromium |
| 税务总局 `chinatax` | 登记的政策法规库栏目、受信详情及直接附件，默认日期为成文日期 | 栏目采集需要 Chromium 和可用显示环境。经校验的定向详情可直接用 HTTP 访问，仍需源站接受请求 |
| 本机查询工作台 | 已保存资料、任务、版本和原件；不代表官网实时状态 | 核心环境与 Web extra；无需 Chromium、无需政策源站网络 |
| Linux 无桌面税务 | 与税务栏目范围相同；源站准入需实测 | Chromium 系统库、Xvfb/xauth；管理员系统安装由部署者完成，本轮桌面验收不含此场景 |

当前两个入口不等于全国官方财税法规政策全集，不覆盖地方政策、其他官方机构或递归关联页面。两来源均支持指定起止日期、历史回填和断点续跑，但不能把有限预算、14 天增量回看或 CI 测试称为完整历史覆盖证明。

HTML 和文本 PDF 可提取；Word、Excel、扫描件仅保留原件并显示限制。附件下载成功不代表正文可供研究；未复核资料默认不进入研究检索。成文、发布、施行日期与法律效力需分别判断，缺失日期不猜补。

## 快速启动

获取完整项目：使用 `git clone https://github.com/anbang278/finance-tax-policy-acquisition`，或在仓库页面选择 Code → Download ZIP 后解压。下载失败先检查网络和已配置的代理；不自动修改全局代理。源码包须包含 `pyproject.toml`、`uv.lock`、`scripts/` 和 `skills/`。

让 AI 使用 `setup` Skill；手动入口为：

```sh
# macOS；仅财政部选 mof，仅查询选 workbench
sh scripts/setup.sh all
# 后续命令不重新安装依赖
sh scripts/run.sh config validate
sh scripts/run.sh workbench start --open
```

```powershell
# Windows 原生 PowerShell，无需 WSL 或 Docker
& .\scripts\setup.ps1 -Capability all
& .\scripts\run.ps1 config validate
& .\scripts\run.ps1 workbench start --open
```

setup 自动准备用户级 uv、Python 3.13 和锁定依赖，优先复用可启动的 Chromium、Edge、Chrome，缺浏览器时才下载 Chromium；显式浏览器路径失效则报告。报告包含环境、浏览器启动、配置/数据/运行入口及代码版本；不访问源站，也不初始化资料库。无资料库时工作台提示先采集，已有空库可正常浏览。自定义配置用 `FTR_CONFIG`，数据目录用 `FTR_DATA_DIR`；参数见[配置指南](docs/guides/configuration.md)。

用户提供明确来源与起止日期后，AI 用运行入口执行有界采集，例如 `sh scripts/run.sh collect --sources mof --date-from 2026-09-01 --date-to 2026-09-28 --max-pages 1 --max-documents 2`。达到预算或中断后报告 `PARTIAL`、剩余队列与续跑入口，由用户要求续跑。进度写 stderr，最终结果保持 JSON。查询使用 `workbench` Skill；研究仍要求资料经复核。

开发与 Linux Xvfb 入口、局域网监听和独立 wheel 安装见[安装部署](docs/guides/installation.md)。八个 Skill 为 controller、setup、workbench、semantic-review、research、repair、change-review、knowledge-wiki；受限自修复见[本机规则修复](docs/guides/self-repair.md)。

## 能力与边界

完整工作流是：用户明确来源与日期范围 → 创建任务并冻结任务预算 → 保存列表原件与分页检查点 → 下载正文及直接附件 → 提取字段和文本 → 保存资料版本与内容限制 → 语义复核 → 已验证资料检索 → 带证据引用的研究。

列表和原件 HTTP 成功不代表资料已经复核。资料类型包含政策文件、公告、官方解读、发布消息等；成文、发布与栏目日期分别记录，不猜测缺失日期。法律效力和企业适用性需要另外判断。

资料质量状态为 `collected`、`validated`、`quarantined`、`rejected`。工作台展示各状态的最新版本；研究默认仅使用已验证资料。有证据的结构故障可由宿主生成受限规则，经可信样本与有界真实来源验证后自动本机启用、续跑及失败回退。未知 Python 补丁仍只登记，正式代码隔离、发布治理未开放。

当前交付是本地可验证研发演示，不代表正式权限隔离或生产发布已完成。跨环境真实运行、Codex/Hermes 模型会话、两来源完整覆盖及跨电脑局域网访问仍需分别验收；详见[验收记录](docs/verification/acceptance-report.md)和[环境记录](docs/verification/environment-report.md)。

团队局域网工作台不增加认证，能够访问监听地址的成员可查询及下载已保存资料。请在部署前评估网络暴露范围。

## 版本变更

当前版本为 `0.1.4`；变更与升级边界见 [CHANGELOG](CHANGELOG.md)，验证证据见验收记录及 GitHub Actions。

## 许可证

本项目依据 Apache License 2.0 发布，详见 [LICENSE](LICENSE)。

## 文档导航

| 内容 | 入口 |
|---|---|
| 文档索引与职责 | [docs/README.md](docs/README.md) |
| 需求范围与成功标准 | [PRD](docs/development/prd.md) |
| 设计、实施与追踪 | [设计](docs/development/design.md)、[实施记录](docs/development/implement.md)、[追踪矩阵](docs/development/traceability.md) |
| 安装、配置、使用与运维 | [指南目录](docs/guides/) |
| Agent 与开发交接 | [AGENTS.md](AGENTS.md)、[开发说明](docs/development/development.md)、[CONTRIBUTING.md](CONTRIBUTING.md) |
| 测试、验收与环境证据 | [测试计划](docs/verification/test-plan.md)、[验收记录](docs/verification/acceptance-report.md)、[环境记录](docs/verification/environment-report.md) |
| 历史交接与来源观察 | [历史材料](docs/history/)；仅作历史证据，不覆盖当前文档或代码 |

## 工程入口

仓库根目录是唯一工程与插件入口。运行代码和可信测试分别位于 `src/ftr/` 与 `tests/`；来源信任表在 `config/sources.yaml`，资料契约在 `contracts/official-material.yaml`。Codex 与 Hermes 共享 `skills/`，各自清单位于 `.codex-plugin/plugin.json` 和根 `plugin.json`。SQLite 与原件存放在运行数据目录，独立于源码与虚拟环境。

## 可靠采集与结果说明（2026-10-03）

每批结束后，Agent 分来源说明已获取内容、已知缺失、未读范围、原因及下一步，并分别报告范围核查、原件下载、内容可读性和复核状态。说“继续”只恢复一批；失败或预算未下载的附件也会进入恢复队列，已保存附件不重复下载。

政策日期不明确时保存为空，仍可采集成功并按正常门禁复核；日期未知不等于属于指定日期区间，日期筛选会保留并标明这些资料。官网日期筛选的完整覆盖未被证明时，继续按栏目逐页核查，不能仅遇到旧日期便宣告完成。

Agent 可只读调用 `task list`、`task report --task ID` 和 `task missing --task ID`，普通用户无需输入任务 ID。Office/扫描件保留原件，查看方式与解析限制分开说明。升级前报告见[体验审计](docs/verification/usability-audit-2026-10-03.md)，本轮结果见[升级复验](docs/verification/usability-upgrade-2026-10-03.md)。

## 持续获取最新政策

新增可选定时服务：北京时间每天 09:00、18:00 回看最近 30 天，自动续跑、补正文与附件，并在采集监控显示计划、积压和异常。默认关闭，启用后独立于 Agent 会话运行；未复核资料仍受原有研究门禁约束。Linux 服务模板、启停与验收边界见[定时获取指南](docs/guides/scheduled-acquisition.md)。

## 本机管理工作台

`ftr --config /绝对路径/ftr.local.yaml workbench start --manage --open` 打开本人管理入口，新增定时任务与资料复核。普通启动和非回环监听仍只读。先预览再保存，操作入队与实际生效分别展示；后台关闭页面后继续运行。详见 [本机管理操作](docs/guides/local-management.md)。

## 项目代码更新提醒

启动采集或工作台时默认检查官方 main，有更新时提醒并继续；工作台顶部显示版本状态。手动入口 `sh scripts/run.sh update check`（Windows 使用 run.ps1），`--force` 重新检查；离线可关闭。ZIP 缺提交身份时明确无法确认。详见[更新检测](docs/guides/update-check.md)。

## 知识加工与领域 Wiki（2026-10-22）

工作台新增“知识与 Wiki”入口：已复核正文/附件 → 知识候选 → AI 预审 → 人工确认启用 → 跨资料专题 → 人工发布 → 来源变化核查。支持 Codex/Hermes 任务包与可选 OpenAI 兼容 API；首个可编辑导航为企业所得税优惠。加工任务完成、人工审核和正式发布分别展示。操作、迁移、API 配置与边界见 [知识与 Wiki 指南](docs/guides/knowledge-wiki.md)。新增第八个 Skill `knowledge-wiki`；数据库 v5，兼容早期库迁移，只读入口不升级。

## 企业所得税专题研究闭环（2026-11-06）

新增官方URL清单补采、政策身份候选归组、时间与法律关系证据、独立预审四维检查、Wiki候选预览及结构化研究报告。该阶段引入 schema v6，当前写入版本为 v8。操作见[专题研究指南](docs/guides/topic-research.md)，本机工程、模型回放及真实源站状态见[升级记录](docs/verification/cit-research-loop/REPORT.md)。


## 来源目录与逐源扩展（2026-11-06）

本节补充当前来源能力；前文的两来源范围及历史验收记录保留用于追溯。当前接入以受控来源目录为准，覆盖税收、财政、会计、证券期货监管、法律法规、官方解读与实务六类标签，并为全国省级及计划单列市税务局建立逐局、逐栏目核验矩阵。36 局矩阵是覆盖清单，不代表所有栏目已接入或通过验证。

工作台“查看采集来源”可按地区、机构、类别筛选并多选，设置日期和每来源预算后预览、下载冻结任务请求。目录同时展示已登记栏目及待定位/待验证项；待接入项不能作为有效采集来源，配置可运行与实际样本通过分别展示。`mof`、`chinatax`继续表示原栏目，省市、内容标签与发布站点机构不自动等同于政策适用地区、发文机关或法律效力。

新任务冻结来源栏目、日期语义和解析配置；续跑仍受当前精确主机信任约束。新增 `public_html`、`public_browser`适配器，保留列表、详情、浏览器 DOM 与原始响应的证据关系；访问限制和缺失解析规则明确报告。采集、语义复核、知识启用和 Wiki 发布继续分别设门禁。

日常计划使用独立 `SchedulePlan.scope.source_ids`，新增登记项不会加入旧任务或旧计划。目录导入只改变“立即获取”本轮选源，仍须预览计划窗口并明确确认；本轮扩源交付不启用定时服务。每来源预算之外增加整批页数、资料数和字节限额。该阶段扩展至 v7，旧资料及复核历史保留，Web 只读不迁移。

使用方式见[来源目录指南](docs/guides/source-catalog.md)，参数见[配置指南](docs/guides/configuration.md)，真实样本及未完成项见[逐来源验证目录](docs/verification/source-expansion/)。登记数量、隔离回归与逐站真实访问分别判断，不以目录规模证明全国完整覆盖。

## 低 token 定时采集（2026-11-11）

Agent 可通过 `--view summary` 获取来源、任务与调度摘要，通过 `--progress-mode summary` 精简进度。已有命令默认 full，完整原件与报告可按入口查看。持续获取由已有 Python scheduler 执行，工作台与按需摘要提供状态反馈。使用、参数、离线基准及验收见 [低 token 采集指南](docs/guides/low-token-acquisition.md)。
