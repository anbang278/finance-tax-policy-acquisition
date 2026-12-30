# 低 token 采集与定时查询

日常操作先读根 RUNTIME.md 与 controller，首次按需使用 setup。复用已确认的绝对 runner、配置、资料目录和版本，研发文档按维护需要读取。

## 摘要命令

下列参数由同一 shell/PowerShell runner 转交。示例中的日期和来源按用户请求填写。

```sh
sh scripts/run.sh sources --ids mof chinatax --view summary
sh scripts/run.sh sources --region 上海 --view summary --page 1 --page-size 20
sh scripts/run.sh collect --sources mof --date-from 2026-09-01 --date-to 2026-09-30 --preview --view summary
sh scripts/run.sh task list --view summary
sh scripts/run.sh task report --task TASK_ID --view summary
sh scripts/run.sh scheduler preview --view summary
sh scripts/run.sh scheduler status --view summary
sh scripts/run.sh scheduler status --source mof --view summary
```

`--view` 接受 summary/full，默认 full。sources 与 scheduler status 的摘要页默认20项，page-size 范围1–100；task list 沿用原分页。sources 的 --ids 支持目录内的登记及待接入 ID，可与现有过滤组合。摘要保留可选、实际验证和日期口径信息，待接入项按实际能力显示。

采集预览摘要含日期、日期口径、来源及每来源/整批预算。请求文件使用 full 预览返回的完整 request。collect、task resume、task status/report/list 均可显式使用 summary。缺失和限制显示总数、最多3条示例及省略数；活动故障按来源/类别汇总，完整历史通过 detail_argv 查看。detail_argv 是子命令参数，应交给绑定的绝对 runner 执行。

采集结束时按实际状态说明待复核数量；需要复核时由用户另行发起。

## 持续获取与进度

用户确认来源、时区、频率、回看窗口和预算后，按现有本机管理页先预览再启用计划，或由部署者配置既有 scheduler。有效持久计划优先于 YAML。后台负责预算续跑、网络重试及停机补漏，工作台显示状态，Agent 在用户查询或处理故障时读取摘要。

```yaml
collection:
  progress_mode: summary
```

periodic 为原有周期进度，summary 在来源/阶段切换、首次异常和批次始末输出事件。已有后台在下次启动时读取配置。collect、task resume、scheduler run 可使用 `--progress-mode summary` 临时覆盖。进度进入 stderr，最终结果进入 stdout；独立心跳仍每15秒更新。

scheduler 日志采用固定字段摘要，同一连续等待状态只输出一次。状态中的 heartbeat_fresh 表示心跳新鲜，来源暂停、积压、重试和配置一致性分别查看。访问限制、结构与未知故障按原规则暂停，处理后显式恢复对应来源。

## 离线基准

```sh
uv run --frozen --no-sync python scripts/benchmark_collection_views.py
# 可选读取已有历史任务，并将测量结果保存到本地
uv run --frozen --no-sync python scripts/benchmark_collection_views.py --reports-root /绝对路径/历史任务目录 --output .ftr-data/low-token-upgrade/benchmark.json
```

基准在新临时库模拟早晚时点、预算续跑、瞬态失败、重启和停机补漏。历史库通过 mode=ro 读取。目录以相同条目全集比较，调度轮询按相同状态重复60次计算文本量。输出记录 Unicode 字符量，host_token_usage 留空；实际宿主 token 需通过宿主用量获取。受控调度和真实来源运行分别验收，结果见低 token 升级验收记录。
