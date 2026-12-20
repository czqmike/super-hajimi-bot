# 监控服务、报警与周报

只有 Google 云端发送用量周报。云端按官方账户统计，服务器单独监控机器人请求。两路都能报警，独立去重，同一批请求可能同时计入两路。全表使用北京时间，配置时间表示检查窗口，实际运行以执行记录为准。

## 服务清单

| 编号 | 服务与入口 | 触发时间 | 作用与通知 |
| --- | --- | --- | --- |
| 1 | Cloud Scheduler → [Cloud Run Job](../infra/monitoring/collector.py) | 每小时第 10 分钟 | 写入私有 Sheets，周日 08:10 回填八天 |
| 2 | [Apps Script](../infra/monitoring/Code.gs) 的 `usageTimer` | 每 10 分钟 | 向 Foxmail 发送云端 Token 突增紧急报警，周日 09:00 起发送一份周报 |
| 3 | [服务器 Bot 用量巡检](../infra/systemd/hajimi-meter-mail.timer) | 每小时 05、35 分 | 仅在机器人 Token 突增时发普通报警邮件，周日规则相同 |
| 4 | 本机 Codex 异常用量巡检 | 已停用，原为每天 10:15 | 不再采集或通知 |
| 5 | 本机 Codex 对账周报 | 已删除，原为周日 09:00 | 不再生成本机定时周报 |
| 6 | Fairy 转发 | 已移除 | 不接收报警或周报 |
| 7 | [宿主机状态](../infra/systemd/hajimi-host-status.timer) | 每 30 秒 | 更新 CPU、内存及网络快照，供管理员通过 `/server` 查看 |
| 8 | [NapCat 守护](../infra/systemd/hajimi-napcat-guardian.service) | 常驻 | 检查掉线、风控与扫码异常，熔断时发邮件 |
| 9 | [root 登录审计](../infra/systemd/hajimi-root-audit.timer) | 每天 02:15 | 发现直接 root SSH 登录或无法核实的终端登录时发邮件 |
| 10 | [Git 同步与发布审查](../infra/systemd/hajimi-git-sync.timer) | 每天 03:30 | 同步白名单源码，脱敏、测试和审查通过后才推送，拦截时发通知 |
| 11 | [B 站直播监控](plugins.md) | 每 60 秒 | 向订阅会话发送开播、下播与时长提醒 |
| 12 | AstrBot 回复保护插件 `astrbot_plugin_resilience_guard` | 按请求计时 | 等待 30 秒仍无输出时在原会话提醒一次，切换备用线路不重复提醒 |

第 7 至 12 项独立于用量邮件。服务器的 Git 定时器使用宿主机时区，部署时核对时区与计划。守护与发布流程详见[运维手册](ops-and-guardian.md)。第 11、12 项的间隔为部署配置，插件升级后应核对实际设置。

## 用量链路

```mermaid
flowchart TD
    S["Cloud Scheduler"] --> C["Cloud Run Job · 官方账户采集"]
    G["Gemini 项目指标"] --> C
    X["Grok 团队用量"] --> C
    C --> T["私有 Google Sheets · 保留 16 天"]
    T --> A["Apps Script · 每 10 分钟"]
    A -->|每小时第 20 分钟起| D{"同平台自然小时 Token 突增？"}
    D -->|通过去重| E["紧急报警"]
    A -->|周日 09:00 起| W["哈基米bot周报 · HTML 和 CSV"]
    E --> M["Google MailApp"]
    W --> M
    M --> F["Foxmail"]
    R["AstrBot 统计接口与请求表"] --> H["服务器巡检 · 每小时 05、35 分"]
    H --> B{"核对一致且滚动小时 Token 突增？"}
    B -->|通过去重| O["普通报警 · SMTP"]
    O --> F
    B -->|否| N["静默"]
    D -->|否| N
```

## 云端紧急报警

[采集器](../infra/monitoring/collector.py)按平台写入自然小时汇总。[绑定脚本](../infra/monitoring/Code.gs)每次重看最近三个已结束小时。仅比较同平台相邻两个完整小时。通过去重后，邮件使用紧急前缀 `【哈基米bot｜紧急】`。

- 使用已确认的总 Token。当期至少 100 万且达到前一小时的 1.5 倍时触发。前一小时明确为零时，达到 100 万即可。两期任一缺失、查询失败、授权失败、当期采集超过 90 分钟或读表失败均静默。一个平台缺数据不妨碍另一个平台的有效报警。
- 对同一平台、同一小时去重。修订值仍满足增长条件，且比上次已报值再增至少 50% 才重报。多个命中合并成一封。费用、请求数、错误率、其他出口、对账和数据质量仅供报表与排查使用，均不独立触发邮件。
- 缺失值不按零处理。持续采集失败时没有即时用量邮件，需从执行记录和周报查看缺口。

## 云端周报

- 每周日 08:10 采集器回填八天。09:00 起汇总本周一到周日，周日只算已采集的完整小时，标题下标明截止时间。关键数据或回填未齐时，10:00 前每十分钟重试。10:00 起有缺口但仍有可用数据时，标注部分数据后发送。没有可用数据就继续暂缓。当天成功发送后不再重发，晚上没有固定场次。
- 一句话结论后是星期、USD、Token 三行横表，再分平台列明图表与详情。邮件含 HTML 和纯文本正文，附独立 HTML 和 14 条平台日记录的 CSV。
- 每日 USD 为 Gemini 项目估值与 Grok 团队用量费的已知合计，求和后保留两位小数。缺值不补零。环比使用上周同一时段，仅在可比时展示。
- 脚本锁防止并发。小时与周报分别记录进度，发信失败在窗口内重试。正常静默也会记录已处理的小时。脚本停运或发信额度耗尽需从外部发现。

## 服务器 Bot 报警

[主机脚本](../infra/systemd/hajimi-meter-mail.py)只读核对 AstrBot 统计接口和请求表。每轮检查最近的请求分钟，对比相邻两个滚动 60 分钟的机器人总 Token。当前窗口至少 100 万且达到前一窗口的 1.5 倍才报警。请求缺少 Token、查询失败或对账不符时静默。

同一北京时间自然日的突增告警去重。邮件使用普通前缀 `【哈基米bot】`，只列时间和两段用量。成功投递后记录去重状态。周日 09:05 照常巡检，不生成周报、附件或历史补报。旧状态中的周报日期不参与判断，升级时保留去重记录和检查时间。两个渠道的金额不能相加。

### 只读核查

- 在 Cloud Scheduler 和 Cloud Run 分别检查调度与采集结果。在 Apps Script 检查唯一的 `usageTimer` 和执行记录。核实周报是否发出需查看发信账户的已发送记录，实际收件以 Foxmail 为准。
- 在服务器上用以下命令检查计时器和最近一次用量巡检。定时器应处于等待状态，单次服务运行结束后会退出。若存在覆盖配置，以生效的 `TimersCalendar` 为准。

```sh
systemctl list-timers --all 'hajimi-*'
systemctl show hajimi-meter-mail.timer -p ActiveState -p UnitFileState -p TimersCalendar
systemctl show hajimi-meter-mail.service -p Result -p ExecMainExitTimestamp
systemctl is-active hajimi-napcat-guardian.service
```

- 在配置齐备的服务环境中执行用量脚本的 `--test` 可读取统计并返回待发数，不写状态、不发送邮件。生产任务使用 `--run`。日志中的 `mail` 为 `none` 或 `alert`。

## 部署边界

仓库保留可配置源码和合成测试数据。下列配置只在各自环境中提供。不要提交收件地址、主机名、项目或表格标识、出口地址、地址摘要、密钥、真实账单、审计事件和运行状态。不要把私有脚本直接复制回仓库。

1. Cloud Run Job 使用 Python 标准库。用环境变量提供 `USAGE_PROJECT`、`USAGE_TEAM`、`USAGE_SHEET` 和同项目写表账号的短名 `USAGE_WRITER`。设置 `USAGE_XAI_SECRET` 和 `USAGE_XAI_VERSION` 指向只读账务凭据的指定版本。可选的 `USAGE_EGRESS` 是逗号分隔的预期出口。调度身份只需启动任务。采集身份按需读取监控、指定密钥版本，申请短期写表令牌。写表身份仅访问目标表。
2. 在工作表 ID 为零、名称为「工作表1」的私有表格中预留 A1:M769。首次可用 `BACKFILL=1` 填充并校验，之后恢复按小时采集。绑定脚本的 Script Properties 只需要 `SHEET_ID` 和一个 `FOX_TO` 地址，后者限 Foxmail。仅向可信维护者开放编辑权限。首次安装运行 `setupHajimi`，保留一个每十分钟运行的 `usageTimer`。旧版本升级时保留 `foxHour`、`foxWeek`、`foxStateV1` 和脚本锁，确认新定时器就绪后移除旧定时器。运行 `verifyDelivery` 只读核验真实表格、收件人、前缀、去重及附件，不会发信。实际到达需由收件端确认。
3. [主机单元](../infra/systemd/)以标准部署路径为例。用量与登录审计程序的环境文件按各自 service 中的 `EnvironmentFile` 设置，限管理员读取。两者分别核验独立配置中的 `MONITOR_SMTP_HOST` 与 SMTP 配置。用量程序另需 `METER_HOST`、`METER_FROM_HASH`、`METER_TO_HASH`，后两者为对应地址的 SHA-256 十六进制摘要。登录审计另需 `AUDIT_SENDER`、`AUDIT_TO`。SMTP 密码独立保管。登录审计依赖主机及对应云终端的日志，核对部署环境后再启用。仓库定时器已合并半小时运行规则。
4. 仓库同步不自动复制含绑定值的私有版本。更新时先迁移逻辑，再用下面的离线测试检查。自动同步覆盖的守护和 Git 脚本仍由既有流程维护。

## 离线验证

在仓库根目录运行以下命令，需要 Python 3.11+ 与 Node.js 20+。外部 API、表格及发信均使用模拟实现。联测覆盖正常、请求、授权、费用、出口、缺数据和 Token 突增，只有最后一项产生邮件。服务器测试还覆盖周日静默、升级后的旧状态、突增去重、发送失败和只读自检。

```sh
python3 -B infra/monitoring/test_collector.py
node infra/monitoring/test_delivery.cjs
python3 -B infra/monitoring/test_pipeline.py
python3 -B infra/monitoring/test_host_mail.py
```
