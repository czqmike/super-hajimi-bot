#!/usr/bin/env bash
# 从运行中的 ~/astrbot-stack 与宿主机 systemd/libexec 同步最新代码到 Git 仓库
# 注意：绝不复制任何密钥、Cookie、数据库、运行时配置；同步后需人工 git diff 确认再提交。
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STACK_DIR="${STACK_DIR:-/home/ubuntu/astrbot-stack}"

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
  src="${STACK_DIR}/data/plugins/${p}"
  dst="${REPO_DIR}/plugins/${p}"
  if [ ! -d "${src}" ]; then
    echo "[SKIP] 未找到运行目录: ${src}"
    continue
  fi
  echo "[SYNC] plugin: ${p}"
  mkdir -p "${dst}"
  rsync -a --delete \
    --exclude='__pycache__' \
    --exclude='*.pyc' \
    --exclude='*.pyo' \
    --exclude='.pytest_cache' \
    --exclude='.git' \
    --exclude='.github' \
    --exclude='/data' \
    --exclude='/pixiv' \
    --exclude='*.bak' \
    --exclude='*.tmp' \
    "${src}/" "${dst}/"
done

echo "[SYNC] infra & systemd"
cp "${STACK_DIR}/compose.yaml" "${REPO_DIR}/infra/compose.yaml"
cp "${STACK_DIR}/image/Dockerfile" "${REPO_DIR}/infra/image/Dockerfile"
cp "${STACK_DIR}/image/requirements.txt" "${REPO_DIR}/infra/image/requirements.txt"
cp "${STACK_DIR}/napcat/graceful-entrypoint.sh" "${REPO_DIR}/infra/napcat/graceful-entrypoint.sh"

for f in hajimi-host-status.py hajimi-napcat-guardian.py hajimi-git-sync.py hajimi_review.py; do
  if [ -f "/usr/local/libexec/${f}" ]; then
    cp "/usr/local/libexec/${f}" "${REPO_DIR}/infra/systemd/${f}"
  fi
done
for u in hajimi-host-status.service hajimi-host-status.timer hajimi-napcat-guardian.service hajimi-git-sync.service hajimi-git-sync.timer; do
  if [ -f "/etc/systemd/system/${u}" ]; then
    cp "/etc/systemd/system/${u}" "${REPO_DIR}/infra/systemd/${u}"
  fi
done

echo ""
echo "[DONE] 同步完成。请务必检查 git diff，确认没有带入真实 QQ 号、群号、邮箱或密钥后再提交！"
git -C "${REPO_DIR}" status -s

echo "=== 运行脱敏与防泄露检查 ==="
python3 "${REPO_DIR}/scripts/check-leaks.py"
