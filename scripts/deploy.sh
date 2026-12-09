#!/usr/bin/env bash
# ============================================================================
# 发布到线上：本机提交推送后运行，远端拉代码、重建镜像、重启容器并自检。
#
#   ./scripts/deploy.sh              # push 当前分支 + 远端重建
#   STELLAR_SKIP_PUSH=1 ./scripts/deploy.sh   # 已推送过，只重建
#   STELLAR_BRANCH=v1.2.0 ./scripts/deploy.sh # 发布到指定 tag/分支（回滚也用它）
#
# 线上目录是 git 检出，不是 rsync 副本；config.yaml 在 .gitignore 里，
# reset --hard 不会碰它——所以线上配置与本机配置可以不同（凭据、MCP 地址）。
# ============================================================================
set -euo pipefail

REMOTE="${STELLAR_REMOTE:-esim-new}"
DIR="${STELLAR_DIR:-/opt/amiya-stellar}"
BRANCH="${STELLAR_BRANCH:-main}"
PIP_INDEX="${PIP_INDEX_URL:-https://pypi.org/simple}"

cd "$(dirname "$0")/.."

# 有未提交改动就别发：线上拿到的是 commit，不是工作区
if [ -n "$(git status --porcelain)" ]; then
  echo "工作区有未提交改动，先 commit 或 stash；否则线上会缺东西。" >&2
  git status --short >&2
  exit 1
fi

if [ "${STELLAR_SKIP_PUSH:-0}" != "1" ]; then
  echo "==> push $BRANCH"
  git push origin "$BRANCH"
fi

echo "==> 远端拉取并重建"
ssh "$REMOTE" bash -s <<EOF
set -euo pipefail
cd "$DIR"
git fetch --quiet origin "$BRANCH"
git reset --hard --quiet "origin/$BRANCH"
PIP_INDEX_URL="$PIP_INDEX" docker compose build
docker compose up -d
EOF

echo "==> 等容器就绪"
sleep 8
ssh "$REMOTE" "cd $DIR && docker compose ps --format '{{.Name}} {{.Status}}'"

# 配置校验失败时容器会反复 Restarting：把日志甩出来，别让人去猜
if ssh "$REMOTE" "cd $DIR && docker compose ps --format '{{.Status}}' | grep -q Restarting"; then
  ssh "$REMOTE" "cd $DIR && docker compose logs --tail 40 stellar" >&2
  echo "容器在重启，先看上面日志。" >&2
  exit 1
fi

ssh "$REMOTE" "cd $DIR && docker compose logs --tail 300 stellar 2>&1 | grep -E 'connected|配置校验失败' | tail -2"
