#!/usr/bin/env bash
# 运行仓库中各插件的离线单测与宿主机 Guardian 自检
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "=== 0. 防泄露与脱敏检查 ==="
python3 "${REPO_DIR}/scripts/check-leaks.py"

echo "=== 1. Python 语法检查 ==="
python3 -m compileall -q "${REPO_DIR}/plugins" "${REPO_DIR}/infra/systemd" "${REPO_DIR}/scripts"
echo "Syntax check PASS"

echo "=== 2. NapCat Guardian 自检 ==="
python3 "${REPO_DIR}/infra/systemd/hajimi-napcat-guardian.py" --self-test

echo "=== 2b. Git 自动同步与 AI 审查自检 ==="
python3 "${REPO_DIR}/infra/systemd/hajimi-git-sync.py" --self-test
python3 "${REPO_DIR}/scripts/test-review.py"

echo "=== 2c. 用量采集、静默判定和邮件主题离线测试 ==="
python3 -B "${REPO_DIR}/infra/monitoring/test_collector.py"
node "${REPO_DIR}/infra/monitoring/test_delivery.cjs"
python3 -B "${REPO_DIR}/infra/monitoring/test_pipeline.py"
python3 -B "${REPO_DIR}/infra/monitoring/test_host_mail.py"

echo "=== 3. 插件离线单测 ==="
PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_daily_greeting" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_daily_greeting/tests" -v

PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_qq_pacing" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_qq_pacing/tests" -v

PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_resilience_guard" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_resilience_guard/tests" -v

PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_bilibiliobs" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_bilibiliobs/tests" -v

PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_ops_commands" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_ops_commands/tests" -v


PYTHONPATH="${REPO_DIR}/plugins/astrbot_plugin_group_vote" \
  python3 -m unittest discover -s "${REPO_DIR}/plugins/astrbot_plugin_group_vote/tests" -v

echo ""
echo "提示：依赖 AstrBot 运行时类型的单测（long_term_memory / parserurl / ops_commands）可在 AstrBot 容器内执行 pytest。"
