# 文档索引与事实职责

**0.1.4 入口**　[按问题核对证据与追踪采纳](guides/evidence-review.md) · [示例清单](guides/examples/cit-gaps.json) · [试点记录空表](guides/examples/review-pilot.csv) · [发布验证](verification/release-0.1.4.md)。

根 [README](../README.md) 是所有读者的入口；本页说明不同文档的职责，避免从历史稿或派生材料误判当前能力。

| 目录 | 内容与事实职责 |
|---|---|
| [guides/](guides/) | 用户和部署者的安装、配置、使用、运维步骤 |
| [development/](development/) | 当前需求基线（PRD）、设计方案、开发说明、实施记录和需求追踪 |
| [verification/](verification/) | 测试计划及实际验收、环境验证证据；状态以证据和边界为准 |
| [history/](history/) | 原始交接与来源观察等历史资料，不覆盖当前规则或实现 |

代码与测试分别位于仓库根 `src/`、`tests/`。架构概览和设计宪章分别在根目录 `ARCHITECTURE.md`、`DESIGN_CONSTITUTION.md`。发生差异时，按当前 PRD 确认范围、按设计与代码核对行为、按验收记录判断实际验证状态；历史材料用于追溯来源，不作为实现证据。

- [本机受限规则自修复](guides/self-repair.md)：规则语言、验证、启用、回退与能力边界。
- [定时获取与自动补漏](guides/scheduled-acquisition.md)：30 天回看、自动续跑、来源故障暂停、工作台观察与 Linux 服务模板。

- [本机定时任务管理与人工复核](guides/local-management.md)：一次性入口、持久命令、异步执行、草稿与轮次。

- [项目代码更新检测](guides/update-check.md)：main 提交比较、CLI/工作台提醒、缓存与离线设置。

- [知识加工与领域 Wiki](guides/knowledge-wiki.md)：双执行器、人工审核发布、证据定位、更新维护与迁移回退。

- [企业所得税专题研究](guides/topic-research.md)提供定向补采、政策归组、候选预览、报告与变更闭环操作。


## 来源目录扩展入口（2026-11-06）

- [公开来源目录与有界采集](guides/source-catalog.md)：来源筛选、多选、冻结请求、公共适配器、逐源样本与日常计划 scope。
- [来源扩展验证目录](verification/source-expansion/)：逐来源事实、36 局栏目矩阵及未完成项；登记和矩阵覆盖不等于样本通过。
- [配置指南](guides/configuration.md)：整批页数、资料数、字节参数及其与每来源预算的关系；来源身份和业务 scope 不作为普通环境参数关闭或扩大。

本轮的 SQLite 当前增量为 v7；旧阶段的验收数、来源边界和版本记录保留，用对应日期解释，不能作为本轮全部通过的证明。

## 低 token 持续采集（2026-11-11）

日常入口为根 RUNTIME.md；摘要接口与低 token 配置见 [操作指南](guides/low-token-acquisition.md)，测量及工程结果见 [升级验收](verification/low-token-acquisition.md)。
