#!/usr/bin/env bash
# 開機：deploy key（fly secret DEPLOY_KEY，只授權本 repo 寫入）→ 釘選 GitHub host key → 首次 clone 到 volume → 排程器。
set -euo pipefail
: "${DEPLOY_KEY:?DEPLOY_KEY secret missing}"
install -d -m 700 /root/.ssh
printf '%s\n' "$DEPLOY_KEY" > /root/.ssh/id_ed25519
chmod 600 /root/.ssh/id_ed25519
unset DEPLOY_KEY
# GitHub 公布的 ed25519 host key（釘選，不做 TOFU）
echo "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" > /root/.ssh/known_hosts
export GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=yes -o IdentitiesOnly=yes -i /root/.ssh/id_ed25519"
if [ ! -d /data/repo/.git ]; then
  git clone -q git@github.com:Ice719/bingx-data-collector.git /data/repo
fi
cd /data/repo
git remote set-url origin git@github.com:Ice719/bingx-data-collector.git
git config user.name "bdc-vm"
git config user.email "bdc-vm@users.noreply.github.com"
git config pull.rebase true
mkdir -p /data/logs /data/locks
# 舊鎖不在這裡清：sched.py 開機時先據以記錄「被重啟中斷的 run」再清（2026-12-27）。
exec python3 -u /app/sched.py
