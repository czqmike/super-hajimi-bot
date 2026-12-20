# Super Hajimi Bot（哈基米 QQ Bot 全流程插件与运维套件）

基于 **AstrBot (>=4.30.4) + NapCat (OneBot11 / aiocqhttp)** 打造的个人 / 小群生产级 QQ AI Bot 全套插件与宿主机防护方案。

相比“装一个聊天模型就能回消息”的最小配置，这套仓库把长期稳定运行 QQ Bot 最关键的完整闭环纳入了版本控制：

> **私聊与群聊隔离记忆 + 防拦截锁死** → **按需语音 / 绘图 / 表情包多模态互动** → **每日不重样主动早安** → **B站 / 小红书 / Pixiv 链接分级搬运与开下播追踪** → **出站拟人节流防风控** → **宿主机 NapCat 熔断自愈与 API 成本账本**

---

## 整体架构与消息/运维双链路

[监控服务清单与架构图](docs/usage-monitoring.md)列出各项服务的触发时间、通知渠道及核查方法。Google 云端直发 Foxmail 周报和紧急用量报警。服务器每半小时检查 Bot 用量，仅在 Token 突增时发普通报警。

```mermaid
flowchart LR
    QQ[QQ 私聊 / 群聊] <--> NapCat[NapCat 容器<br/>固定指纹 + 优雅停机]
    NapCat <-->|OneBot11 WS| AstrBot[AstrBot 容器]

    subgraph Plugins[8 大核心插件闭环]
        direction TB
        LTM[long_term_memory<br/>私聊/群隔离记忆 + 失败回退]
        MEDIA[hakimi_media<br/>/voice 单次语音 + /draw 绘图]
        GREET[daily_greeting<br/>08:10 14风格轮换早安]
        MEME[meme_manager<br/>AI 智能表情包 · 市场原版]
        PARSE[parserurl<br/>多平台搬运 + 分群4级控制]
        LIVE[bilibiliobs<br/>B站/YT 开播 + 下播时长]
        PACE[qq_pacing<br/>0.5~2s 出站拟人节流]
        OPS[ops_commands<br/>/api 费用账本 + /server 巡检]
    end

    AstrBot <--> Plugins

    subgraph Host[宿主机 systemd 守护与采集]
        GUARD[hajimi-napcat-guardian<br/>踢下线/168风控/扫码风暴熔断<br/>SMTP 告警 + 冷却后有界自愈]
        STAT[hajimi-host-status.timer<br/>每 30s 原子采集宿主机指标]
    end

    GUARD -.->|监控日志 / 熔断启停| NapCat
    STAT -.->|只读 JSON 挂载| OPS
```

---

## 插件全景一览（用法与核心推荐点）

> 详细指令参数表、配置项说明与协作建议见 [docs/plugins.md](docs/plugins.md)；宿主机守护、Docker 编排与部署细节见 [docs/ops-and-guardian.md](docs/ops-and-guardian.md)。

| 插件目录 / 名称 | 来源与版本 | 定位 | 常用指令 | 最值得推荐的亮点 |
| --- | --- | --- | --- | --- |
| [`astrbot_plugin_long_term_memory`](plugins/astrbot_plugin_long_term_memory) | **自研** `v1.3.0` | 私聊/群隔离长期记忆 + 失败上下文防污染守卫 | `/记忆` `/记住` `/忘掉` `/记忆整理` `/群记忆` | **私聊与群 100% 物理隔离**；后台静默整理零拖慢；**单条拦截/坏图报错自动回退防锁死会话**；白名单群自动联动原生群感知并定期压缩提炼 |
| [`astrbot_plugin_hakimi_media`](plugins/astrbot_plugin_hakimi_media) | **自研** `v1.2.1` | 甜美小猫单次语音回复 + 绘图 | `/voice` (`/v`, `/语音`) `/draw` (`/画图`, `/生图`) | **按需单次发语音，说完自动恢复文字**；内置 ffmpeg QQ SILK 防爆音/防吞字调音链 + 自动滤除括号动作词；支持 Gemini Interactions TTS 与绘图工具双入口 |
| [`astrbot_plugin_daily_greeting`](plugins/astrbot_plugin_daily_greeting) | **自研** `v1.0.0` | 每天 08:10 不重样私聊早安 | `/早安状态` `/早安预览` `/早安发送` | **14 种风格轮换 + 7 天不重样 + 结合星期/季节动态生成**；0–45s 随机秒级抖动防机械特征；**自动写回私聊上下文**方便醒来直接接梗 |
| [`astrbot_plugin_qq_pacing`](plugins/astrbot_plugin_qq_pacing) | **自研** `v1.0.0` | QQ 出站拟人延迟与防连发节流 | 无指令（后台透明生效） | **零侵入 Hook `aiocqhttp` 全插件生效，不影响 WebChat**；回复保持 0.5–2s 拟人阅读时间（LLM 本身慢时不额外拖延），连发消息强制 0.8–2s 间隔防风控 |
| [`astrbot_plugin_ops_commands`](plugins/astrbot_plugin_ops_commands) | **自研** `v1.0.4` | 管理员 API 费用账本 + 宿主机巡检 | `/api` (`/check-api-usage`) `/server` (`/check-server-status`) | **直读 AstrBot 请求账本按日/周/月算 Token、缓存与美元月预算进度条**；`/server` 零特权只读宿主机 30s 原子快照，无需给容器挂 `docker.sock` |
| [`astrbot_plugin_parserurl`](plugins/astrbot_plugin_parserurl) | **二次维护** `v2.8.2` | 多平台链接自动解析与搬运（B站/小红书/Pixiv等） | `/搬运等级` `/开启解析` `/关闭解析` `/登录B站` `/订阅up` | 本地深度增强：**分群 4 级搬运控制**（视频+简介/只搬视频/只搬简介/不搬运，只搬简介跳过视频下载省流量）、**屏蔽其他 Bot 防互搬**、**B站备用流+Range 修复**、**群视频自动 Reply 原消息** |
| [`astrbot_plugin_bilibiliobs`](plugins/astrbot_plugin_bilibiliobs) | **二次维护** `v1.3.3` | B站 / YouTube 直播开下播监控 | `/添加监控` `/批量添加监控` `/监控列表` `/检查直播` `/开启关播通知` | 本地增强：**B站下播提醒展示北京时间开播/下播时刻与精确直播时长**，基于 `live_time` 持久化跨重启续算；轮播判下播；缺开播时间时诚实标注不编造 |
| `meme_manager` | **市场原版** `v5.5.4` | WebUI 表情包管理与 AI 自动发图 | `/表情管理` + WebUI 面板 | **未改上游源码，直接市场安装 `anka/meme_manager`**；资源广场一键装包（推荐 `kipfel`），无需改人格 Prompt 即可主模型低成本自选配图，支持聊天自动收集 |

---

## 各插件核心用法与推荐点详解

### 1. `astrbot_plugin_long_term_memory` — 长期记忆与防上下文污染守卫（强烈推荐）

- **用法速览**：
  - **私聊（开箱即用，全自动）**：正常聊天即可，每 6 轮或触发对话压缩时后台静默沉淀个人记忆；需要手动管理时用 `/记忆` 查看、`/记住 <内容>` 新增、`/忘掉 <编号或关键词>` 删除、`/记忆整理` 立即整理；聊天中直接说“帮我记住……”也会通过 LLM Tool 即时保存。
  - **白名单群（管理员按需开启）**：`/群记忆 开启 [群号]` → 自动联动 AstrBot 原生群聊上下文感知（默认保留近期 60 条普通消息 + 700 条持久化历史），并按“满 40 条消息”或“每 60 分钟（至少 8 条新消息）”在后台自动压缩摘要与提炼群长期记忆。支持 `/群记忆 查看|整理|记住|忘掉|清空|关闭|列表`。
- **为什么推荐**：
  1. **严格隐私边界**：私聊个人桶（`platform:user_id`）与群聊桶（`group:group_id`）100% 物理隔离，非白名单群连记忆工具都会在请求前被摘除，绝不会把私聊秘密串到群里。
  2. **彻底解决“单条报错锁死整段对话”痛点**：内置全会话失败回退守卫（私聊和群聊均生效）。当某条消息触发模型安全拦截、坏图解析失败或首步异常且未生成有效回复时，自动从会话上下文剔除本轮用户输入，避免后续每一轮聊天都反复撞同一条坏历史。
  3. **零感知成本控制**：后台提炼避让回复发送（默认延迟 1.5s），且群聊压缩支持通过 `group_distill_provider_id` 单独指定更便宜的模型（如 Flash），同时自动过滤 `sk-...` 等密钥防止隐私误存。

### 2. `astrbot_plugin_hakimi_media` — 甜美小猫单次语音 + 绘图（强烈推荐）

- **用法速览**：
  - `/v <问题>`（或 `/voice`、`/语音`）：仅本次回复合成语音条发出，下一句自动恢复文字。
  - `/draw <描述>`（或 `/画图`、`/生图`）：调用原生 Gemini 图像模型生图；同时注册了 `hakimi_generate_image` LLM 工具，自然对话里明确要求画图也能直接出图。
- **为什么推荐**：
  1. **单次按需语音最适合 QQ 场景**：全天候开 TTS 既打扰又费钱，按需触发 `/v` 既保留交互惊喜感又可控成本。
  2. **真正在意听感的语音后处理**：内置 `ffmpeg` 调音链（95Hz 高通去轰鸣、280Hz 减闷、3.2kHz 提亮人声、10.5kHz 低通、Limiter 防爆音、开头 40ms + 结尾 60ms 缓冲），专门对抗 QQ SILK 压缩导致的爆音和吞首尾字。
  3. **口播文本自动清洗**：自动剔除 Markdown 标记和 `（竖起耳朵）`、`（晃尾巴）` 这类猫猫动作括号描写，让语音自然不尴尬。

### 3. `astrbot_plugin_daily_greeting` — 每日不重样早安陪伴

- **用法速览**：
  - 在插件配置填入 `target_umo`（如 `qq-napcat:FriendMessage:<你的QQ号>`），默认每天北京时间 `08:10` 自动问好。
  - 管理员指令：`/早安状态` 查看计划与最近记录、`/早安预览` 试看效果（不发出也不污染历史）、`/早安发送 [force]` 手动补发或强制发一条。
- **为什么推荐**：
  1. **14 种风格轮换 + 7 天不重样**：涵盖软萌蹭醒、元气打气、星期几应援、早餐热饮诱惑、猫咪清晨视角、傲娇轻怼、今日喵喵好运签、RPG 新一天等，Prompt 注入真实日期/星期/季节和近期历史防复读；即使 LLM 超时也有对应风格的自然兜底文案。
  2. **自动写回私聊上下文**：开启 `record_in_conversation` 后，发出的早安会同步记录进主号当前私聊对话历史，早上直接回消息就能顺着早安话题聊下去。
  3. **反风控细节拉满**：0–45s 随机秒级抖动避免每天整点整秒发送的机器特征；支持容器重启 5 分钟内的补发宽限与当日防重锁。

### 4. `astrbot_plugin_qq_pacing` — QQ 出站拟人节流器（QQ 必装）

- **用法速览**：
  - 安装即生效，无需任何指令。可在配置中微调 `min_reply_delay_sec` / `max_reply_delay_sec`（默认 `0.5~2.0s`）和 `min_send_gap_sec` / `max_send_gap_sec`（默认 `0.8~2.0s`）。
- **为什么推荐**：
  1. **全局透明防风控**：在 `AiocqhttpMessageEvent.send_message` 层面统一节流，无论是 LLM 分段回复、表情包连发还是链接搬运并发出图，都能避免毫秒级连发撞上 QQ 风控。
  2. **聪明不拖慢体验**：回复延迟按「当前时间 − 收到消息时间戳」计算剩余等待量，如果 LLM 推理本身已耗时 2 秒以上则**零额外等待**；且仅作用于 `aiocqhttp`，不影响 WebChat。

### 5. `astrbot_plugin_ops_commands` — 管理员费用账本与宿主机巡检

- **用法速览**（仅管理员）：
  - `/api`（别名 `/check-api-usage`）：查看今日 / 近 7 日 / 本月 Token 用量、缓存命中、请求成功率进度条、分模型美元折算以及月预算使用进度。
  - `/server`（别名 `/check-server-status`）：查看宿主机 CPU 实时采样、Load、内存/Swap、磁盘、默认公网网卡实时速率与累计流量，以及 `astrbot`、`napcat` 容器运行状态与重启次数。
- **为什么推荐**：
  1. **预算心里有数**：直接查 AstrBot 本地 SQLite 请求账本，区分缓存 Token 与普通输入 Token，对混合输出模型还保留价格上下限区间，避免月底账单惊喜。
  2. **最小权限安全架构**：宿主机通过 `hajimi-host-status.timer` 每 30 秒原子写入一个只读 JSON 文件并挂载到容器，容器无需任何宿主机权限或 `docker.sock` 即可巡检。

### 6. `astrbot_plugin_parserurl` — 多平台链接搬运（本地深度增强版）

- **用法速览**：
  - 群聊/私聊发出 B站、小红书、Pixiv、抖音等链接或小程序卡片即可自动解析搬运。
  - **本地新增管理员指令 `/搬运等级`**（别名 `/视频搬运等级`、`/搬运模式`、`/video-level`、`/forward-level`）：
    - `/搬运等级 视频+简介`（`all` / `3`）：完整搬运预览卡片 + 视频
    - `/搬运等级 只搬视频`（`video_only` / `2`）：只发视频本体，不刷卡片简介
    - `/搬运等级 只搬简介`（`intro_only` / `1`）：只发预览卡片与简介，**直接跳过视频下载**
    - `/搬运等级 不搬运`（`off` / `0`）：该群静默忽略链接
    - 支持远程按群设置：`/搬运等级 <群号> 只搬简介`、`/搬运等级 <群号> 恢复默认`、`/搬运等级 全局 <等级>`、`/搬运等级 列表`
  - 其他常用：`/开启解析`、`/关闭解析`、`/登录B站`（`/blogin`）、`/订阅up` 等。
- **本仓库相对上游 `Ishning/astrbot_plugin_parserURL v2.8.2` 的推荐增强点**：
  1. **不同群按需降噪**：水群设为「只搬简介」既能看标题封面又不占流量刷屏；核心群设为「只搬视频」或「视频+简介」，互不干扰。
  2. **多 Bot 共存不打架**：新增 `ignored_sender_ids` 配置，直接忽略群内其他机器人发出的链接，避免两个 Bot 互相循环搬运。
  3. **B站下载抗 403/断流修复**：强制附带 `Range: bytes=0-` 请求头并优先采用 B站返回的 `backup_url` 备用流。
  4. **群聊阅读体验优化**：视频发出时自动 `Reply` 引用原消息，群聊刷屏快也能一眼知道是谁发的链接；命中防抖或跳过下载时自动取消异步任务防资源泄漏。

### 7. `astrbot_plugin_bilibiliobs` — B站 / YouTube 直播监控（本地增强版）

- **用法速览**：
  - `/添加监控 <UID或直播间URL>`、`/批量添加监控 <UID1> <UID2>`、`/移除监控 <UID>`、`/监控列表`、`/检查直播`
  - `/开启通知` / `/关闭通知`、`/开启关播通知` / `/关闭关播通知`、`/插件状态`
  - YouTube 同样支持 `/添加youtube`、`/移除youtube`、`/youtube列表`、`/检查youtube`（需配置 `youtube_enabled` 与代理）
- **本仓库相对上游 `BB0813/astrbot_plugin_bilibiliobs v1.3.3` 的推荐增强点**：
  1. **完整的 B站下播详情与直播时长**：新增 `bilibili_session.py` 持久化记录开播 `live_time`，容器重启后继续累计不丢计时；下播通知清晰展示北京时间下播时间、直播时长、开播时间、最后标题与可点击的个人主页链接。
  2. **数据严谨不乱编**：识别 B站轮播状态作为下播处理；当接口未给出开播时间时明确展示「至少 X 分钟（自监测起）」或「未知」，绝不伪造时长。

### 8. `meme_manager` — 表情包管理与 AI 自动配图（上游市场原版）

- **安装方式**：在 AstrBot WebUI 插件市场直接搜索安装 **`anka/meme_manager`**（当前实测稳定版本 `v5.5.4`，上游仓库 [anka-afk/astrbot_plugin_meme_manager](https://github.com/anka-afk/astrbot_plugin_meme_manager)）。本仓库未修改其源码，已在 [`plugins.manifest.json`](plugins.manifest.json) 中登记版本与推荐图包。
- **用法与推荐点**：
  - WebUI 进入「表情包管理器 → 资源广场」一键安装表情包（本栈主推 `kipfel`），保存默认使用规则即可让 AI 自动带表情回复。
  - 默认「分类级标签 · 主模型自选」模式**无需额外选图模型费用**，即可按会话/人格组合图包，并可用 `/表情管理 开始收集` 在日常聊天中顺手收集好图。

---

## 宿主机防风控与高可用组件（`infra/`）

跑 QQ Bot 最大的敌人不是代码 Bug，而是**断线重连风暴与二维码刷屏引发的账号风控**。本仓库同时纳入整套宿主机基础设施：

- **`infra/systemd/hajimi-napcat-guardian.py` + `.service`**：宿主机 NapCat 熔断守护进程
  - 精准区分四类异常：`[KickedOffLine]` 踢下线、风控 `168`/异地顶号、无人值守扫码刷新风暴（15 分钟 3 次）、纯网络波动（`1006514`）。
  - 命中硬风控或风暴立即优雅停机并进入持久化冷却（白天 120 分钟 / 凌晨 02:00–07:00 180 分钟），发送脱敏 SMTP 邮件告警；对普通踢下线支持冷却结束后最多 1 次/24h 的有界自动恢复，遇到验证码或失败立刻再次熔断绝不死循环。
- **`infra/napcat/graceful-entrypoint.sh` + `compose.override.yaml.example`**：转发 `SIGTERM` 给 QQ 进程优雅退登，并固定 `hostname`、`mac_address`、`machine-id`，减少重启后的设备指纹变动。
- **`infra/systemd/hajimi-host-status.*`**：每 30 秒原子采集宿主机资源与容器状态供 `/server` 指令只读使用。
- **`infra/compose.yaml` + `infra/image/`**：预装 `yt-dlp`、`gallery-dl`、`curl_cffi`、`bilibili-api-python` 等解析依赖的 AstrBot 定制镜像与内存/日志上限约束。

---

## 仓库目录结构

```text
super-hajimi-bot/
├── README.md                     # 本文件：全景架构、插件用法与推荐点
├── plugins.manifest.json         # 8 个插件 + 宿主机组件清单（含市场插件声明）
├── docs/
│   ├── plugins.md                # 8 个插件完整指令表、核心配置与联动建议
│   ├── usage-monitoring.md       # 用量、主机和插件监控清单及投递规则
│   └── ops-and-guardian.md       # Docker、NapCat 熔断守护、宿主机监控部署手册
├── plugins/                      # 纳入 Git 版本控制的 5 个自研 + 2 个二次维护插件
│   ├── astrbot_plugin_long_term_memory/
│   ├── astrbot_plugin_hakimi_media/
│   ├── astrbot_plugin_daily_greeting/
│   ├── astrbot_plugin_qq_pacing/
│   ├── astrbot_plugin_ops_commands/
│   ├── astrbot_plugin_bilibiliobs/
│   └── astrbot_plugin_parserurl/
├── infra/
│   ├── compose.yaml
│   ├── compose.override.yaml.example
│   ├── image/{Dockerfile,requirements.txt}
│   ├── napcat/graceful-entrypoint.sh
│   ├── monitoring/               # 云端采集、Apps Script 和投递测试
│   └── systemd/                  # 主机状态、Bot 用量、登录审计、NapCat 守护与 Git 同步
└── scripts/
    ├── sync-from-live.sh         # 从线上 ~/astrbot-stack 同步代码到仓库（自动排除运行数据）
    ├── deploy-to-live.sh         # 从仓库同步插件/宿主机脚本到线上（不覆盖配置与数据）
    ├── run-tests.sh              # 防泄露检查 + 语法检查 + Guardian 14 项自检 + 插件离线单测
    └── check-leaks.py            # 防泄露/脱敏自动扫描（同步后与 pre-commit 自动触发）
```

---

## 快速上手与日常版本管理工作流

### 1. 首次部署
1. 参考 [docs/ops-and-guardian.md](docs/ops-and-guardian.md) 准备 `compose.yaml`、`compose.override.yaml`（从 `.example` 复制并填入你的 Bot QQ 号）、`napcat/machine-id` 与 systemd 守护服务。
2. 将 `plugins/*` 部署到 AstrBot 的 `data/plugins/`：
   ```bash
   ./scripts/deploy-to-live.sh
   # 如需同时安装/更新宿主机守护与状态采集脚本：
   ./scripts/deploy-to-live.sh --with-host
   ```
3. 在 AstrBot 插件市场安装 `anka/meme_manager`（可选但强烈推荐）。
4. 在 AstrBot WebUI 中按需配置：
   - `astrbot_plugin_daily_greeting`：填写 `target_umo`（如 `qq-napcat:FriendMessage:<你的QQ号>`）
   - `astrbot_plugin_hakimi_media`：确保已配置对应的 Gemini TTS 与生图 Provider ID
   - `astrbot_plugin_parserurl`：如群内有其他机器人，填入 `ignored_sender_ids`；用 `/搬运等级` 按群设置搬运策略
   - `astrbot_plugin_long_term_memory`：私聊直接生效；需要群记忆的群由管理员执行 `/群记忆 开启`

### 2. 日常修改与提交（线上 → Git）
```bash
./scripts/sync-from-live.sh   # 同步最新插件与宿主机脚本到仓库
./scripts/run-tests.sh        # 跑语法检查、Guardian 自检与离线单测
git diff                      # 务必人工确认未带入真实 QQ 号、群号、邮箱或密钥
git add -A && git commit -m "feat: ..."
git push origin master
```

---

## 安全与脱敏约定

- 仓库**绝不纳入** `.env`、`credentials.json`、`napcat-auth.env`、`smtp.json`、`data/cmd_config.json`、`data/config/*`、`data/data_v4.db`、Cookie、聊天记录及真实 QQ 号/群号/邮箱。
- 所有示例与测试用例中的 QQ 号、群号与邮箱均已脱敏为占位符。

## 许可证

- 本仓库原创插件、宿主机运维脚本与文档采用根目录 [LICENSE](LICENSE)（MIT License）。
- 二次维护插件保留各自上游原始许可证：
  - `plugins/astrbot_plugin_bilibiliobs`：保留上游 `AGPL-3.0`（见目录内 `LICENSE`）
  - `plugins/astrbot_plugin_parserurl`：保留上游 `MIT`（见目录内 `LICENSE`）
