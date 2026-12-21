#!/usr/bin/env bash
# 将仓库中的插件同步部署到运行中的 AstrBot 目录（不覆盖 data/config/*.json 与运行数据）
# 用法：
#   ./scripts/deploy-to-live.sh              # 仅同步插件代码
#   ./scripts/deploy-to-live.sh --with-host  # 同时同步宿主机 systemd 脚本（需要 sudo）
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STACK_DIR="${STACK_DIR:-/home/ubuntu/astrbot-stack}"
WITH_HOST=false
if [ "${1:-}" = "--with-host" ]; then
  WITH_HOST=true
fi

PLUGINS=(
  astrbot_plugin_long_term_memory
  astrbot_plugin_hakimi_media
  astrbot_plugin_daily_greeting
  astrbot_plugin_qq_pacing
  astrbot_plugin_resilience_guard
  astrbot_plugin_ops_commands
  astrbot_plugin_bilibiliobs
  astrbot_plugin_parserurl
  astrbot_plugin_group_vote
)

for p in "${PLUGINS[@]}"; do
  src="${REPO_DIR}/plugins/${p}"
  dst="${STACK_DIR}/data/plugins/${p}"
  if [ ! -d "${src}" ]; then
    continue
  fi
  echo "[DEPLOY] plugin: ${p} -> ${dst}"
  mkdir -p "${dst}"
  rsync -a \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='.pytest_cache' \
    "${src}/" "${dst}/"
done

if [ "${WITH_HOST}" = true ]; then
  echo "[DEPLOY] host scripts & systemd units (sudo)"
  sudo install -o root -g root -m 0755 "${REPO_DIR}/infra/systemd/hajimi-host-status.py" /usr/local/libexec/hajimi-host-status.py
  sudo install -o root -g root -m 0755 "${REPO_DIR}/infra/systemd/hajimi-napcat-guardian.py" /usr/local/libexec/hajimi-napcat-guardian.py
  sudo install -o root -g root -m 0755 "${REPO_DIR}/infra/systemd/hajimi-git-sync.py" /usr/local/libexec/hajimi-git-sync.py
  sudo install -o root -g root -m 0644 "${REPO_DIR}/infra/systemd/hajimi-host-status.service" /etc/systemd/system/hajimi-host-status.service
  sudo install -o root -g root -m 0644 "${REPO_DIR}/infra/systemd/hajimi-host-status.timer" /etc/systemd/system/hajimi-host-status.timer
  sudo install -o root -g root -m 0644 "${REPO_DIR}/infra/systemd/hajimi-napcat-guardian.service" /etc/systemd/system/hajimi-napcat-guardian.service
  sudo install -o root -g root -m 0644 "${REPO_DIR}/infra/systemd/hajimi-git-sync.service" /etc/systemd/system/hajimi-git-sync.service
  sudo install -o root -g root -m 0644 "${REPO_DIR}/infra/systemd/hajimi-git-sync.timer" /etc/systemd/system/hajimi-git-sync.timer
  sudo systemctl daemon-reload
  echo "[INFO] 如需生效，请按需执行: sudo systemctl restart hajimi-napcat-guardian.service"
fi

echo ""
echo "[DONE] 部署完成。请按需重载插件或执行 docker compose restart astrbot。"
