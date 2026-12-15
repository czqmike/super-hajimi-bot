# 插件详细使用手册与配置建议

本文档覆盖 Super Hajimi Bot 全部 **8 个插件**（5 个自研 + 2 个本地增强维护 + 1 个市场原版）的指令清单、关键配置项、测试方式与组合推荐。

---

## 1. `astrbot_plugin_long_term_memory`（自研 `v1.3.0`）

> 轻量级全自动跨对话长期记忆 + 失败上下文防污染守卫（私聊个人记忆 + 白名单群原生感知与独立定期压缩长期记忆）

### 指令与工具清单

| 指令 / 工具 | 别名 | 权限 / 范围 | 说明 |
| --- | --- | --- | --- |
| `/记忆` | `/memories`, `/memory` | 仅私聊 | 查看当前用户的全部跨对话长期记忆 |
| `/记住 <内容>` | `/remember` | 仅私聊 | 手动新增一条跨对话长期记忆 |
| `/忘掉 <编号\|ID\|关键词>` | `/forget` | 仅私聊 | 删除指定编号、ID 或关键词命中的长期记忆 |
| `/记忆整理` | `/memory-sync` | 仅私聊 | 立即从当前私聊对话历史中提炼并更新长期记忆 |
| `/群记忆 [查看] [群号]` | `/group-memory`, `/group-memories`, `/群长期记忆` | 群内成员可查本群；指定群号需管理员 | 查看当前群或指定群的压缩摘要与长期记忆 |
| `/群记忆 开启 [群号]` | 同上 | 仅管理员 | 为当前群或指定群开启自动记忆，并自动同步 AstrBot 原生群上下文/历史路由 |
| `/群记忆 关闭 [群号]` | 同上 | 仅管理员 | 关闭该群自动记忆并清理对应托管原生路由（保留已存记忆以便随时复开） |
| `/群记忆 整理 [群号]` | 同上 | 仅管理员 | 立即压缩并提炼该群待整理消息 |
| `/群记忆 记住 [群号] <内容>` | 同上 | 仅管理员 | 手动添加群长期记忆 |
| `/群记忆 忘掉 [群号] <编号\|词>` | 同上 | 仅管理员 | 删除群长期记忆 |
| `/群记忆 清空 [群号]` | 同上 | 仅管理员 | 清空该群全部记忆与摘要 |
| `/群记忆 列表` | 同上 | 仅管理员 | 查看全部白名单群的记忆条数、待整理数与上次压缩时间 |
| LLM Tool（私聊/白名单群） | 自动注册 | 用户明确说“记住/忘掉”时 | 即时增删当前隔离桶内的长期记忆，普通聊天不触发 |

### 推荐配置项

| 配置键 | 默认值 | 推荐说明 |
| --- | --- | --- |
| `private_only` | `true` | 保持开启，确保私聊个人桶与群聊桶 100% 物理隔离 |
| `auto_extract_every_turns` | `6` | 每 6 轮私聊在后台异步整理一次；延迟 `bg_extract_delay_seconds=1.5` 避让主回复 |
| `rollback_failed_user_context` | `true` | **强烈建议保持开启**，在所有会话（私聊+群聊）防拦截/坏图报错污染历史 |
| `rollback_failed_mode` | `all_unanswered_errors` | 首步失败未回复均自动剔除该条用户输入；如只想针对安全拦截，可改为 `block_only` |
| `group_memory_whitelist` | `[]` | 建议只对活跃核心小群用 `/群记忆 开启`，避免泛娱乐大群白白消耗提炼 Token |
| `group_distill_provider_id` | `""` | **省钱技巧**：可填一个更经济的模型（如 `google_gemini/gemini-flash-latest`）专门跑后台群消息压缩，主聊天继续用强模型 |
| `group_ignore_sender_ids` | `[]` | 建议填入群内其他 Bot 的 QQ 号，避免机器播报污染群记忆 |

---

## 2. `astrbot_plugin_hakimi_media`（自研 `v1.2.1`）

> 复用原生 Gemini 提供商的单次语音回复与绘图插件

### 指令与工具清单

| 指令 / 工具 | 别名 | 说明 |
| --- | --- | --- |
| `/voice <问题>` | `/v`, `/语音` | 仅本次回复合成语音条发出（自动关闭流式并走 TTS + ffmpeg 后处理），下一轮自动恢复文字 |
| `/draw <描述>` | `/画图`, `/生图` | 调用原生 Gemini 图像提供商直接生成并发送图片 |
| LLM Tool `hakimi_generate_image` | 自动注册 | 仅在用户明确要求画图/生图时触发，不用于链接搬运或下原图 |

### 关键配置与音质链

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `tts_provider_id` | `hakimi_gemini_tts` | AstrBot 中配置的原生 Gemini TTS Provider ID |
| `voice_style` | `""` | Gemini 3.8 Interactions TTS 语气提示词；留空最清晰稳定，完全跟随自定义声线基线 |
| `image_provider_id` | `hakimi_gemini_image/gemini-nano-banana-3` | AstrBot 中配置的原生 Gemini 生图 Provider ID |

**内置 ffmpeg QQ SILK 调音参数亮点**：
- `highpass=f=95`（去低频轰鸣）→ `equalizer 280Hz -2.5dB`（去闷声）→ `equalizer 3200Hz +2.0dB`（提亮人声清晰度）→ `lowpass=f=10500` → `alimiter=limit=0.63`（防 SILK 编码爆音）→ `afade` + `adelay=40ms` + `apad=60ms`（防 QQ 吞头尾字）。
- 同步清洗 Markdown 语法与 `（竖起耳朵）` 等动作括号，避免 TTS 机械念出舞台指示。

---

## 3. `astrbot_plugin_daily_greeting`（自研 `v1.0.0`）

> 每天早上 08:10（北京时间）用 14 种不重样风格向主号私聊道早安

### 指令清单（仅管理员）

| 指令 | 别名 | 说明 |
| --- | --- | --- |
| `/早安状态` | `/morning-status` | 查看启用开关、目标 UMO、定时配置、下次预计发送时间与最近 5 条记录 |
| `/早安预览` | `/morning-preview` | 按当前轮换规则实时试生成一条早安（**不发送、不写入历史**） |
| `/早安发送 [force]` | `/morning-send` | 立即触发今日早安；如今日已发过，附加 `force` / `强制` 可强发一条 |

### 14 种轮换风格与核心配置

内置 14 套独立风格（软萌蹭醒、元气打气、星期几专属应援、早餐热饮诱惑、猫咪清晨视角、傲娇轻怼叫早、今日喵喵好运签、清晨醒脑小趣味、温柔慢节奏关心、清新晨光画面、今日轻松小支线、早安小电台播报、三秒开机小仪式、RPG 新一天上线），保证 **7 天内风格绝不重复**，并在 Prompt 中附带近期历史文案防止复读。

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `target_umo` | `""` | **首次部署必填**，例如 `qq-napcat:FriendMessage:<你的QQ号>`；留空时自动暂停调度防误报错 |
| `hour` / `minute` | `8` / `10` | 北京时间 08:10 |
| `jitter_max_seconds` | `45` | 0–45 秒随机抖动，仍落在 08:10 分内，规避整点整秒机械特征 |
| `misfire_grace_minutes` | `5` | 若容器在 08:10 左右重启，5 分钟内启动会自动补发 |
| `record_in_conversation` | `true` | 将发出的早安同步写入主号当前私聊会话上下文，醒来回消息自然接话 |

---

## 4. `astrbot_plugin_qq_pacing`（自研 `v1.0.0`）

> QQ（aiocqhttp）出站平滑延迟与防连发节流器

- **生效方式**：无指令，加载插件即自动 Hook `AiocqhttpMessageEvent.send_message`；卸载插件时干净还原。
- **配置项**：
  - `enabled`（默认 `true`）：总开关
  - `min_reply_delay_sec` / `max_reply_delay_sec`（默认 `0.5` / `2.0`）：单条回复距消息到达时间戳的最小/最大拟人延迟
  - `min_send_gap_sec` / `max_send_gap_sec`（默认 `0.8` / `2.0`）：全局连续两条 QQ 出站消息间的随机最小/最大间隔
- **设计细节**：只针对 `aiocqhttp` 生效，WebChat 零延迟；若 LLM 生成本身耗时已超过目标延迟，则直接发送不再额外等待；内部异常 fail-open 绝不吞消息。

---

## 5. `astrbot_plugin_ops_commands`（自研 `v1.0.4`）

> 管理员专用 API 费用账本与宿主机健康巡检

| 指令 | 别名 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/api` | `/check-api-usage` | 仅管理员 | 统计今日 / 近 7 日 / 本月请求数、成功率进度条、入/出/缓存 Token、分模型美元折算与月预算进度 |
| `/server` | `/check-server-status` | 仅管理员 | 读取宿主机 `/run/astrbot-host-status/server-status.json` 只读快照，汇报 CPU/Load/内存/Swap/磁盘/实时网卡速率以及 `astrbot` + `napcat` 容器状态与重启次数 |

> **定价说明**：`reports.py` 中维护了 `TOKEN_PRICES`、`OUTPUT_UPPER_PRICES` 与 `MONTHLY_BUDGET_USD`（默认 `$40.00`）。更换模型或官方调价时只需修改 `reports.py` 顶部常量表即可。

---

## 6. `astrbot_plugin_parserurl`（基于 `Ishning/astrbot_plugin_parserURL v2.8.2` 本地增强）

> 多平台链接自动解析（B站 / 小红书 / Pixiv / 抖音 / 微博 / Twitter 等）与主动订阅

### 常用指令

| 指令 | 别名 | 权限 | 说明 |
| --- | --- | --- | --- |
| `/搬运等级` | `/视频搬运等级`, `/搬运模式`, `/video-level`, `/forward-level` | 仅管理员 | **本地新增**：查看/设置当前群、指定群或全局默认搬运等级 |
| `/开启解析` / `/关闭解析` | — | 仅管理员 | 快捷开启或关闭当前会话的自动解析（与搬运等级联动） |
| `/登录B站` | `/blogin`, `/登录b站` | 仅管理员 | 扫码登录 B站获取高画质与更高 API 限额 |
| `/订阅up` / `/取消订阅up` / `/查询订阅up列表` | — | 管理员 | 订阅 B站 UP 主动态与直播状态 |
| `/订阅pixiv用户` / `/订阅pixiv每日榜单` | — | 管理员 | Pixiv 画师与日榜订阅 |

### `/搬运等级` 四档模式示例

```text
/搬运等级                    # 群聊看本群状态，私聊看全部群总览
/搬运等级 只搬视频           # 设置当前群为 video_only（2）：只发视频，不发预览卡片
/搬运等级 只搬简介           # 设置当前群为 intro_only（1）：只发预览卡片，跳过视频下载省流量
/搬运等级 视频+简介          # 设置当前群为 all（3）：完整搬运
/搬运等级 不搬运             # 设置当前群为 off（0）：静默忽略本群链接
/搬运等级 100000001 只搬简介 # 私聊或任意会话远程设置指定群
/搬运等级 100000001 恢复默认 # 清除该群单独覆盖，跟随全局默认
/搬运等级 全局 只搬简介      # 设置未单独配置群聊的全局默认等级
/搬运等级 列表               # 查看全局默认与所有已单独配置的群
```

### 本地增强补丁清单（相对上游 `v2.8.2`）
1. `core/forward_level.py` + `core/config.py` + `main.py`：完整分群 4 级搬运策略与 `/搬运等级` 远程管理指令，含 500+ 行单测 `tests/test_forward_level.py`。
2. `core/download.py` + `core/sender.py` + `core/exception.py`：`intro_only` 模式下利用 `ContextVar` 直接短路视频下载，防抖命中/跳下载时安全取消孤儿协程任务。
3. `ignored_sender_ids`：屏蔽其他 Bot 的消息，彻底解决多 Bot 同群互相解析刷屏问题。
4. `core/parsers/bilibili/__init__.py`：追加 `Range: bytes=0-` 并优先采用 `backup_url` 备用流，改善 B站 CDN 403/断流。
5. `core/sender.py`：群聊发送视频时自动 `Reply` 原链接消息，方便刷屏时溯源。

---

## 7. `astrbot_plugin_bilibiliobs`（基于 `BB0813/astrbot_plugin_bilibiliobs v1.3.3` 本地增强）

> B站与 YouTube UP 主开播 / 下播监测

### 常用指令

| 指令 | 说明 |
| --- | --- |
| `/添加监控 <UID或链接>` / `/批量添加监控 <UID列表>` | 为当前会话添加 B站主播监控（支持跨会话独立订阅） |
| `/移除监控 <UID>` / `/批量移除监控 <UID列表>` | 移除监控 |
| `/监控列表` / `/检查直播` | 查看本会话监控清单或手动立即检查 |
| `/开启通知` / `/关闭通知` | 开关开播通知 |
| `/开启关播通知` / `/关闭关播通知` | 开关 B站下播通知（YouTube 不发关播通知） |
| `/添加youtube` / `/移除youtube` / `/youtube列表` / `/检查youtube` | YouTube 频道直播监控（需配置 `youtube_enabled=true` 与代理） |
| `/插件状态` | 查看当前监控数与配置状态 |
| 私聊发送 `更新cookie` | 管理员私聊扫码续期 B站 Cookie |

### 本地增强补丁清单（相对上游）
- 新增 `bilibili_session.py` 与单元测试 `tests/test_bilibili_duration.py`、`tests/test_bilibili_session.py`。
- 持久化记录每个会话每个 UID 的开播 `live_time` 到 `bilibili_live_sessions`，容器重启后继续累计时长。
- 下播通知新增 `{start_time}`、`{end_time}`、`{duration}`、`{uid}`、`{profile_url}` 占位符，统一北京时间，轮播状态视作下播；缺失开播时间时诚实标注「至少…（自监测起）」或「未知」。

---

## 8. `meme_manager`（市场原版 `anka/meme_manager v5.5.4`）

> 集 WebUI 表情包管理、资源广场、AI 智能发送与自动收集于一体

- **安装方式**：在 AstrBot 管理面板 → 插件市场搜索 `anka/meme_manager` 直接安装（无需手动复制源码）。
- **推荐初始化流程**：
  1. 安装后打开 WebUI 侧栏「表情包管理器 → 资源广场」，推荐先安装 **`kipfel`**（Kipfel 表情包）等轻量高表现力图包。
  2. 在使用规则中设置默认绑定图包，保持默认的「分类级标签 · 主模型自选」模式（无需额外选图模型，成本几乎为零）。
  3. 常用指令：`/表情管理 查看图库`、`/表情管理 添加表情 [类别]`、`/表情管理 开始收集` / `结束收集`。

---

## 插件联动推荐实践

1. **多 Bot 同群防打架**：把群里其他机器人的 QQ 号同时填入 `astrbot_plugin_parserurl.ignored_sender_ids` 和 `astrbot_plugin_long_term_memory.group_ignore_sender_ids`。
2. **省钱提炼组合**：主聊天使用高质量对话模型，同时在 `astrbot_plugin_long_term_memory.group_distill_provider_id` 指定轻量 Flash 模型负责群聊定期压缩，配合 `/api` 每日盯紧预算进度条。
3. **群降噪组合**：活跃大群默认 `/搬运等级 只搬简介`（省流量不刷屏）+ 不加群记忆白名单；亲友小群 `/搬运等级 视频+简介` + `/群记忆 开启`，体验最平衡。
4. **运行测试验证**：
   ```bash
   # 宿主机离线单测（daily_greeting + qq_pacing + bilibiliobs + guardian）
   ./scripts/run-tests.sh

   # 容器内完整单测（含依赖 AstrBot 运行时的 long_term_memory 与 parserurl）
   docker exec -e PYTHONPATH=/AstrBot/data/plugins:/AstrBot -w /AstrBot/data/plugins astrbot python -m pytest astrbot_plugin_long_term_memory/tests
   docker exec -e PYTHONPATH=/AstrBot/data/plugins:/AstrBot -w /AstrBot/data/plugins astrbot python -m pytest astrbot_plugin_parserurl/tests/test_forward_level.py
   ```
