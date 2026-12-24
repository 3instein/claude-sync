#!/usr/bin/env bash
# Install claude-sync: the CLI symlink, the skill symlink, the cache
# folder, and the "status" permission rule. Safe to run more than once.
# On Windows, run it in Git Bash.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

case "$(uname -s)" in
  MINGW* | MSYS*) WINDOWS=1 PYTHON=(py -3) ;;
  *) WINDOWS="" PYTHON=(python3) ;;
esac

ensure_dir() {
  local dir="$1"
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir"
    echo "created $dir"
  fi
}

ensure_link() {
  local target="$1" link="$2"
  if [ -L "$link" ] && [ "$(readlink "$link")" = "$target" ]; then
    return
  fi
  ln -sfn "$target" "$link"
  echo "linked $link -> $target"
}

# Windows needs admin rights for a symlink, so it gets two small start scripts
# (one for Git Bash, one for cmd.exe and PowerShell) and a folder junction.
ensure_file() {
  local path="$1" content="$2"
  if [ -f "$path" ] && [ "$(cat "$path")" = "$content" ]; then
    return
  fi
  printf '%s\n' "$content" > "$path"
  echo "wrote $path"
}

ensure_junction() {
  local target="$1" link="$2"
  if [ -e "$link" ]; then
    [ "$link" -ef "$target" ] && return
    echo "error: $link exists and is not the skill of this repo; move it first" >&2
    exit 1
  fi
  MSYS2_ARG_CONV_EXCL='*' cmd /c mklink /J "$(cygpath -w "$link")" "$(cygpath -w "$target")" > /dev/null
  echo "linked $link -> $target"
}

dir_mode() {
  stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"
}

ensure_dir "$HOME/.local/bin"
ensure_dir "$HOME/.claude/skills"
if [ -n "$WINDOWS" ]; then
  script="$(cygpath -m "$REPO")/claude-sync"
  ensure_file "$HOME/.local/bin/claude-sync" "#!/bin/sh
exec py -3 \"$script\" \"\$@\""
  ensure_file "$HOME/.local/bin/claude-sync.cmd" "@py -3 \"$script\" %*"
  ensure_junction "$REPO/skill" "$HOME/.claude/skills/claude-sync"
  long_paths="$(MSYS2_ARG_CONV_EXCL='*' reg query 'HKLM\SYSTEM\CurrentControlSet\Control\FileSystem' /v LongPathsEnabled 2>/dev/null || true)"
  case "$long_paths" in
    *0x1*) ;;
    *) echo "warning: Windows long paths are off, so files with a path over 260 characters cannot sync (see README, Windows)" ;;
  esac
else
  ensure_link "$REPO/claude-sync" "$HOME/.local/bin/claude-sync"
  ensure_link "$REPO/skill" "$HOME/.claude/skills/claude-sync"
fi

ensure_dir "$HOME/.cache/claude-sync"
# Windows ignores the mode: the user folder is private through its own access list.
if [ -z "$WINDOWS" ] && [ "$(dir_mode "$HOME/.cache/claude-sync")" != "700" ]; then
  chmod 700 "$HOME/.cache/claude-sync"
  echo "set mode 700 on $HOME/.cache/claude-sync"
fi

# Add the one permission rule claude-sync needs, without touching any
# other key or rule already in settings.json.
"${PYTHON[@]}" - "$HOME/.claude/settings.json" <<'PYEOF'
import json
import os
import sys
import tempfile

path = sys.argv[1]
rule = "Bash(claude-sync status:*)"

existed = os.path.exists(path)
data = {}
mode = 0o600
if existed:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    mode = os.stat(path).st_mode & 0o777

permissions = data.setdefault("permissions", {})
allow = permissions.setdefault("allow", [])

if rule in allow:
    sys.exit(0)

allow.append(rule)

dir_name = os.path.dirname(path) or "."
os.makedirs(dir_name, exist_ok=True)
fd, tmp_path = tempfile.mkstemp(dir=dir_name)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.chmod(tmp_path, mode)
    os.replace(tmp_path, path)
except BaseException:
    os.unlink(tmp_path)
    raise

print(f"added permission rule {rule} to {path}")
PYEOF
