# 宿主机基础设施、Docker 编排与 NapCat 熔断守护指南

一套长期在线的 QQ Bot，稳定性 70% 取决于**容器编排与协议端风控熔断**。本仓库 `infra/` 目录完整保存了生产宿主机侧的编排与守护代码。

---

## 1. Docker Compose 与定制 AstrBot 镜像

- **`infra/compose.yaml`**：定义 `astrbot` 与 `napcat` 双容器，均配置：
  - `restart: unless-stopped`
  - 内存与 Swap 硬上限（`astrbot`: `800m / 1600m`，`napcat`: `650m / 1300m`），避免 OOM 拖垮宿主机
  - `json-file` 日志轮转（`max-size: 10m`, `max-file: 3`），防止 Docker 日志撑爆磁盘
  - 管理面板端口仅监听 `127.0.0.1`（`6185` / `6099`），通过 SSH 端口转发访问，不暴露公网
- **`infra/image/Dockerfile` + `requirements.txt`**：在官方 AstrBot 基础镜像上预装 `parserurl` 所需的 `yt-dlp`、`gallery-dl`、`curl_cffi`、`bilibili-api-python`、`PixivPy-Async`、`msgspec` 等依赖，避免每次重建容器重复在线装包。
- **`infra/compose.override.yaml.example`**：复制为宿主机 `~/astrbot-stack/compose.override.yaml`（已被 `.gitignore` 忽略），填入你的真实 Bot QQ 号与固定局域网 MAC：
  - 固定 `hostname`、`mac_address` 与只读挂载的 `./napcat/machine-id`（`/etc/machine-id`、`/var/lib/dbus/machine-id`），最大程度减少 QQ 协议端重启导致的设备指纹漂移。
  - 只读挂载 `./ops-status:/run/astrbot-host-status:ro` 供 `/server` 指令使用。

---

## 2. NapCat 优雅停机入口（`infra/napcat/graceful-entrypoint.sh`）

- 屏蔽 `SIGPIPE`，启动时清理 `/tmp/.X1-lock` 与容器特征标记文件，默认关闭 coredump（避免异常崩溃在磁盘生成超大转储文件）。
- 捕获 `TERM / INT / HUP` 信号后先向 QQ 主进程转发 `SIGTERM` 并最多等待 15 秒自然退出，超时才兜底 `SIGKILL`，最后清理 `Xvfb`，减少暴力杀进程带来的会话损坏或异常掉线。

---

## 3. NapCat 熔断守护与告警（`hajimi-napcat-guardian`）

文件位置：
- `infra/systemd/hajimi-napcat-guardian.py` → 部署至 `/usr/local/libexec/hajimi-napcat-guardian.py`
- `infra/systemd/hajimi-napcat-guardian.service` → 部署至 `/etc/systemd/system/hajimi-napcat-guardian.service`
- `infra/systemd/smtp.json.example` → 复制到 `/etc/hajimi-napcat-guardian/smtp.json`（`chmod 600`）

### 核心熔断逻辑（为什么强烈推荐）

| 异常场景 | 判定信号 | 守护动作 |
| --- | --- | --- |
| **硬风控 / 异地顶号** | `serverErrorCode: 168`、`近期存在安全风险`、`账号已被冻结`、`KickNTEvent` | **立即熔断**停掉 `napcat`，进入冷却（白天 120m / 凌晨 02:00–07:00 180m），发送脱敏告警邮件，**绝不自动重启** |
| **普通踢下线（KickedOffLine）** | `[KickedOffLine]` / `当前登录已失效` | 给 45s 快速重连宽限；若退回扫码或快速登录失败则熔断停机 + 冷却 + 邮件告警。冷却结束后最多尝试 **1 次 / 24h** 有界 `docker start napcat` 自动恢复；若遇验证码/密码失败/90s 超时立刻再次熔断并告警，绝不死循环 |
| **无人值守扫码风暴** | 15 分钟内出现 3 次 `ErrType: 1 ErrCode: 3` 二维码超时 | 立即熔断停机 + 冷却 + 邮件告警，彻底杜绝通宵刷二维码 |
| **纯网络波动** | `1006514` / `EventChecker Failed`（无踢下线信号） | 等待 20s 二次核验状态，确认断线后执行有界重启（最小间隔 10 分钟，每小时最多 3 次；超限转熔断） |
| **手动启动触发验证** | 人工启动容器后出现验证码/新设备验证提示 | 给予 300s WebUI 人工验证宽限，超时未完成再自动熔断 |

### 常用运维命令

```bash
# 查看守护状态、冷却剩余时间、SMTP 就绪状态与自愈配额
sudo /usr/bin/python3 /usr/local/libexec/hajimi-napcat-guardian.py --status

# 人工确认已解除风控、需要提前清掉冷却锁时
sudo /usr/bin/python3 /usr/local/libexec/hajimi-napcat-guardian.py --clear-cooldown

# 发送测试告警邮件验证 SMTP 配置
sudo /usr/bin/python3 /usr/local/libexec/hajimi-napcat-guardian.py --test-email

# 运行 14 项离线状态机与脱敏自检（不触碰线上容器与真实邮箱）
python3 /usr/local/libexec/hajimi-napcat-guardian.py --self-test

# 查看 systemd 日志
journalctl -u hajimi-napcat-guardian.service -n 50 --no-pager
```

---

## 4. 宿主机状态只读采集（`hajimi-host-status`）

文件位置：
- `infra/systemd/hajimi-host-status.py` → `/usr/local/libexec/hajimi-host-status.py`
- `infra/systemd/hajimi-host-status.service` + `.timer` → `/etc/systemd/system/`

工作原理：
- `hajimi-host-status.timer` 每 30 秒触发一次 oneshot 服务（开启 `NoNewPrivileges=yes`、`PrivateTmp=yes`、`ProtectSystem=strict`，仅开放 `~/astrbot-stack/ops-status` 写权限）。
- 脚本对 `/proc/stat` 与默认公网网卡进行 1 秒采样，结合 `docker inspect` 采集 `astrbot`、`napcat` 运行状态与重启次数，以临时文件 + `fsync` + 原子 `replace` 写入 `ops-status/server-status.json`。
- `astrbot` 容器以 `:ro` 只读方式挂载该目录，管理员在 QQ 发送 `/server` 即可安全读取；超过 90 秒未刷新会自动标注“数据可能已过期”。
---

## 5. 每日自动同步、构建校验与 AI 隐私安全审查（`hajimi-git-sync`）

文件位置：
- `infra/systemd/hajimi-git-sync.py` → `/usr/local/libexec/hajimi-git-sync.py`
- `infra/systemd/hajimi-git-sync.service` + `.timer` → `/etc/systemd/system/`

工作原理（每日 `03:30 CST` 触发，**全程 Fail-Closed**）：
1. **同步与无变更早退**：执行 `scripts/sync-from-live.sh` 拉取最新插件、编排和 systemd 脚本；若相对 `origin/master` 无变更直接退出（零 AI 调用、零邮件打扰）。
2. **Root 级防泄露扫描**：以 `root` 运行 `scripts/check-leaks.py`，在内存中交叉比对线上密钥/凭据/ID，命中即拦截。
3. **构建与全量单测门禁**：依次运行 `scripts/run-tests.sh`、`docker compose config -q`、`Dockerfile`/`requirements.txt` 校验以及 `astrbot` 容器内 `pytest`（覆盖 `long_term_memory`、`parserurl`、`bilibiliobs`）。
4. **AI 隐私与安全审查**：将完整待推送 diff（超过审查上限则直接拦截，绝不跳过未审内容）送交 AI 模型审查（`gemini-flash-latest` → `gemini-4-hydrogen` → `xai/grok-4.7` 自动回退），仅当结构化 JSON 明确返回 `approved=true`、非高危且无高危问题时放行。
5. **防篡改复核与推送 / 失败告警**：推送前校验 diff 摘要未变化并复跑 `check-leaks.py --staged`，全部通过才自动 `commit & push`；**任一阶段失败均中止推送，并复用 `/etc/hajimi-napcat-guardian/smtp.json` 发送脱敏告警邮件**。

### 常用命令

```bash
# 查看上次同步状态、SMTP 就绪状态与下次定时触发时间
sudo /usr/bin/python3 /usr/local/libexec/hajimi-git-sync.py --status

# 全流程试跑（含真实构建/测试与 AI 审查，但不 commit / push）
sudo /usr/bin/python3 /usr/local/libexec/hajimi-git-sync.py --dry-run

# 立即执行一次正式同步与推送
sudo /usr/bin/python3 /usr/local/libexec/hajimi-git-sync.py --run

# 离线自检（不触碰线上仓库、API 与邮箱）
python3 /usr/local/libexec/hajimi-git-sync.py --self-test

# 查看定时任务日志与上次报告
sudo journalctl -u hajimi-git-sync.service -n 50 --no-pager
sudo cat /var/lib/hajimi-git-sync/last-report.txt
```
