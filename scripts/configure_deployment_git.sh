#!/usr/bin/env bash
set -euo pipefail

repo=/opt/researchpilot
git=/usr/bin/git
unset GIT_CONFIG_SYSTEM GIT_CONFIG_NOSYSTEM

if [[ ! -d "$repo/.git" || ! -f "$repo/.git/config" ]]; then
  printf '请先在 %s 部署包含 Git 历史的工作副本。\n' "$repo" >&2
  exit 1
fi

for path in /opt "$repo" "$repo/.git" "$repo/.git/config"; do
  if [[ -L "$path" ]]; then
    printf '部署路径包含符号链接，请核对 %s。\n' "$path" >&2
    exit 1
  fi
  read -r owner mode < <(stat -c '%u %a' -- "$path")
  if (( (owner != 0 && owner != EUID) || (8#$mode & 8#022) != 0 )); then
    printf '请用部署账号运行，并确认 %s 仅由受信任的部署账号或 root 写入。\n' "$path" >&2
    exit 1
  fi
done

"$git" -c "safe.directory=$repo" -C "$repo" rev-parse --verify HEAD >/dev/null

if ! "$git" config --system --get-all safe.directory | awk -v repo="$repo" '
  $0 == "" { found = 0 }
  $0 == repo { found = 1 }
  END { exit !found }
'; then
  sudo "$git" config --system --add safe.directory "$repo"
fi

printf '已确认系统 Git 信任目录 %s。\n' "$repo"
