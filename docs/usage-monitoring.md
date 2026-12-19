# 官方用量监控与周报

云端用量监控仅投递到一个 Foxmail 邮箱。时间均为北京时间。Google 执行采集、计算与投递，个人电脑休眠不影响运行。

```mermaid
flowchart TD
    S["Google Cloud Scheduler · 每小时第 10 分钟"] --> C["Cloud Run Job · 采集最近 3 个完整小时"]
    G["Gemini 项目指标"] --> C
    X["Grok 团队用量费"] --> C
    C --> T["私有 Google Sheets · 保留 16 天"]
    T --> A["绑定的 Apps Script · 每 10 分钟检查"]
    A -->|每小时第 20 分钟起| D{"有新增或升级的异常？"}
    D -->|否| N["静默"]
    D -->|是| U{"本次有 Token 越线或升级？"}
    U -->|是| E["【哈基米bot｜紧急】"]
    U -->|否| O["【哈基米bot】"]
    A -->|周日 09:00 起| W["哈基米bot周报 · HTML 与 CSV"]
    W --> O
    O --> M["MailApp → Foxmail"]
    E --> M
```

## 报警

[采集器](../infra/monitoring/collector.py)只写入分平台的小时汇总。[绑定脚本](../infra/monitoring/Code.gs)根据数值重新判断事件。单项 Token 暂缺、没有活动点或参考价提示均不会单独触发报警。

| 每平台每自然小时的事件 | 主题前缀 |
| --- | --- |
| 总 Token、输入或输出任一达到 100 万 | 【哈基米bot｜紧急】 |
| 费用或估值达到 2 美元、请求达到 100 次、错误至少 15 次且占比至少 30%、其他出口请求大于零 | 【哈基米bot】 |
| 授权失败、整行缺失、采集延迟超过 90 分钟、三小时内至少两档采集失败、重读后仍无可用表格 | 【哈基米bot】 |
| 周报及服务器其他邮件 | 【哈基米bot】 |

按平台、小时、指标去重，已报数值达到上次通知的 1.5 倍时再次提醒。持续中断只报一次，恢复后重新判断。合并报警时，仅本次需要新报或升级的 Token 项触发紧急前缀。历史峰值不升级周报。

## 周报

- 每周日 08:10 采集器回填八天。09:00 起汇总本周一到周日，周日只算已采集的完整小时，标题下标明截止时间。关键数据或回填未齐时，10:00 前每十分钟重试。之后有数据就标注部分数据，无可用数据则继续暂缓。
- 一句话结论后是星期、USD、Token 三行横表，再分平台列明图表与详情。邮件含 HTML 和纯文本正文，附独立 HTML 和 14 条平台日记录的 CSV。
- 每日 USD 为 Gemini 项目估值与 Grok 团队用量费的已知合计，求和后保留两位小数。缺值不补零。环比使用上周同一时段，仅在可比时展示。
- 脚本锁防止并发。小时与周报分别记录进度，发信失败在窗口内重试。正常静默也会记录已处理的小时。脚本停运或发信额度耗尽需从外部发现。

## 范围

[服务器巡检](../infra/systemd/hajimi-meter-mail.py)只读核对机器人请求和滚动一小时峰值。机器人与官方账户的统计范围有重叠，金额不能相加。服务器的机器人邮件、安全告警和本机备份独立运行，不参与云端邮件转发。

## 部署边界

仓库保留可配置源码和合成测试数据。下列配置只在各自环境中提供。不要提交收件地址、主机名、项目或表格标识、出口地址、地址摘要、密钥、真实账单、审计事件和运行状态。不要把私有脚本直接复制回仓库。

1. Cloud Run Job 使用 Python 标准库。用环境变量提供 `USAGE_PROJECT`、`USAGE_TEAM`、`USAGE_SHEET` 和同项目写表账号的短名 `USAGE_WRITER`。设置 `USAGE_XAI_SECRET` 和 `USAGE_XAI_VERSION` 指向只读账务凭据的指定版本。可选的 `USAGE_EGRESS` 是逗号分隔的预期出口。调度身份只需启动任务。采集身份按需读取监控、指定密钥版本，申请短期写表令牌。写表身份仅访问目标表。
2. 在工作表 ID 为零、名称为「工作表1」的私有表格中预留 A1:M769。首次可用 `BACKFILL=1` 填充并校验，之后恢复按小时采集。绑定脚本的 Script Properties 只需要 `SHEET_ID` 和一个 `FOX_TO` 地址，后者限 Foxmail。仅向可信维护者开放编辑权限。首次安装运行 `setupHajimi`，保留一个每十分钟运行的 `usageTimer`。旧版本升级时保留 `foxHour`、`foxWeek`、`foxStateV1` 和脚本锁，确认新定时器就绪后移除旧定时器。运行 `verifyDelivery` 只读核验真实表格、收件人、前缀、去重及附件，不会发信。实际到达需由收件端确认。
3. [主机单元](../infra/systemd/)以标准部署路径为例。用量与登录审计程序的环境文件按各自 service 中的 `EnvironmentFile` 设置，限管理员读取。两者分别核验独立配置中的 `MONITOR_SMTP_HOST` 与 SMTP 配置。用量程序另需 `METER_HOST`、`METER_FROM_HASH`、`METER_TO_HASH`，后两者为对应地址的 SHA-256 十六进制摘要。登录审计另需 `AUDIT_SENDER`、`AUDIT_TO`。SMTP 密码独立保管。登录审计依赖主机及对应云终端的日志，核对部署环境后再启用。仓库定时器已合并半小时运行规则。
4. 仓库同步不自动复制含绑定值的私有版本。更新时先迁移逻辑，再用下面的离线测试检查。自动同步覆盖的守护和 Git 脚本仍由既有流程维护。

## 离线验证

在仓库根目录运行以下命令，需要 Python 3.11+ 与 Node.js 20+。外部 API、表格及发信均使用模拟实现。联测覆盖静默、请求、授权、费用、出口和紧急 Token，重复执行同一时段不应产生第二批邮件。

```sh
python3 -B infra/monitoring/test_collector.py
node infra/monitoring/test_delivery.cjs
python3 -B infra/monitoring/test_pipeline.py
python3 -B infra/monitoring/test_host_mail.py
```
