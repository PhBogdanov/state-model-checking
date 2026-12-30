#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
SKILL_SRC=$(CDPATH= cd -- "$SCRIPT_DIR/../skills/state-model-checking" && pwd -P)

usage() {
  cat <<'EOF'
Usage: ./scripts/install.sh [--force] [--claude | --codex | --agents | --cursor | --antigravity | --project <dir> [--with-claude]]

Options:
  --force         Replace an existing installation after staging its replacement
  --claude        Install into ~/.claude/skills/state-model-checking
  --codex         Install into $CODEX_HOME/skills/state-model-checking (or ~/.agents/skills/state-model-checking if CODEX_HOME is unset)
  --agents        Install into ~/.agents/skills/state-model-checking
  --cursor        Install into ~/.cursor/skills/state-model-checking
  --antigravity   Install into ~/.gemini/config/skills/state-model-checking
  --project DIR   Install into DIR/.agents/skills/state-model-checking
  --with-claude   With --project DIR, also symlink DIR/.claude/skills/state-model-checking
EOF
}

if [ "$#" -eq 0 ]; then
  usage
  exit 1
fi

paths_overlap() {
  a="$1"
  b="$2"
  [ "$a" = "$b" ] && return 0
  case "$a/" in
    "$b/"*) return 0 ;;
  esac
  case "$b/" in
    "$a/"*) return 0 ;;
  esac
  return 1
}

resolve_target_path() {
  target="$1"
  case "$target" in
    /) printf '/\n'; return 0 ;;
  esac
  while [ "${target%/}" != "$target" ] && [ "$target" != "/" ]; do
    target="${target%/}"
  done
  cur="$target"
  suffix=""
  while [ ! -d "$cur" ]; do
    if [ "$cur" != "$target" ] && { [ -e "$cur" ] || [ -L "$cur" ]; }; then
      printf 'Parent path is not a directory: %s\n' "$cur" >&2
      return 1
    fi
    base=$(basename -- "$cur")
    if [ -n "$suffix" ]; then
      suffix="$base/$suffix"
    else
      suffix="$base"
    fi
    next_cur=$(dirname -- "$cur")
    if [ "$next_cur" = "$cur" ]; then
      break
    fi
    cur="$next_cur"
  done
  if [ ! -d "$cur" ]; then
    printf 'Cannot resolve ancestor directory for %s\n' "$1" >&2
    return 1
  fi
  cur_real=$(CDPATH= cd -- "$cur" && pwd -P)
  if [ -n "$suffix" ]; then
    if [ "$cur_real" = "/" ]; then
      printf '/%s\n' "$suffix"
    else
      printf '%s/%s\n' "$cur_real" "$suffix"
    fi
  else
    printf '%s\n' "$cur_real"
  fi
}

preflight_dest() {
  dest="$1"
  force="$2"
  parent=$(dirname -- "$dest")
  leaf=$(basename -- "$dest")
  if { [ -e "$parent" ] || [ -L "$parent" ]; } && [ ! -d "$parent" ]; then
    printf 'Parent path is not a directory: %s\n' "$parent" >&2
    return 1
  fi
  parent_real=$(resolve_target_path "$parent") || return 1
  dest_real="$parent_real/$leaf"

  if paths_overlap "$SKILL_SRC" "$dest_real"; then
    printf 'Refusing to install: destination %s overlaps source %s\n' "$dest" "$SKILL_SRC" >&2
    return 1
  fi

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ -d "$dest" ]; then
      existing_real=$(CDPATH= cd -- "$dest" && pwd -P)
      if paths_overlap "$SKILL_SRC" "$existing_real"; then
        printf 'Refusing to install: existing destination %s resolves to source %s\n' "$dest" "$SKILL_SRC" >&2
        return 1
      fi
    fi
    if [ "$force" -ne 1 ]; then
      printf 'Destination already exists: %s (pass --force to overwrite)\n' "$dest" >&2
      return 1
    fi
  fi
}

preflight_claude_project() {
  proj_dir="$1"
  force="$2"
  agents_parent="$proj_dir/.agents/skills"
  claude_parent="$proj_dir/.claude/skills"
  claude_dest="$claude_parent/state-model-checking"
  if { [ -e "$agents_parent" ] || [ -L "$agents_parent" ]; } && [ ! -d "$agents_parent" ]; then
    printf 'Parent path is not a directory: %s\n' "$agents_parent" >&2
    return 1
  fi
  if { [ -e "$claude_parent" ] || [ -L "$claude_parent" ]; } && [ ! -d "$claude_parent" ]; then
    printf 'Parent path is not a directory: %s\n' "$claude_parent" >&2
    return 1
  fi
  agents_parent_real=$(resolve_target_path "$agents_parent") || return 1
  claude_parent_real=$(resolve_target_path "$claude_parent") || return 1
  project_dest_real="$agents_parent_real/state-model-checking"
  claude_dest_real="$claude_parent_real/state-model-checking"

  if [ "$claude_parent_real" = "$agents_parent_real" ]; then
    return 0
  fi
  if paths_overlap "$project_dest_real" "$claude_dest_real"; then
    printf 'Refusing to link overlapping installation paths: %s and %s\n' "$project_dest_real" "$claude_dest_real" >&2
    return 1
  fi
  if [ -d "$claude_dest" ]; then
    existing_claude_real=$(CDPATH= cd -- "$claude_dest" && pwd -P)
    if [ "$existing_claude_real" = "$project_dest_real" ]; then
      return 0
    fi
  fi
  preflight_dest "$claude_dest" "$force"
}

install_skill() {
  dest="$1"
  force="$2"
  source_link="${3:-}"
  parent=$(dirname -- "$dest")
  leaf=$(basename -- "$dest")
  mkdir -p -- "$parent"
  parent_real=$(CDPATH= cd -- "$parent" && pwd -P)
  dest_real="$parent_real/$leaf"

  if paths_overlap "$SKILL_SRC" "$dest_real"; then
    printf 'Refusing to install: destination %s overlaps source %s\n' "$dest" "$SKILL_SRC" >&2
    return 1
  fi

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ -d "$dest" ]; then
      existing_real=$(CDPATH= cd -- "$dest" && pwd -P)
      if paths_overlap "$SKILL_SRC" "$existing_real"; then
        printf 'Refusing to install: existing destination %s resolves to source %s\n' "$dest" "$SKILL_SRC" >&2
        return 1
      fi
    fi
    if [ "$force" -ne 1 ]; then
      printf 'Destination already exists: %s (pass --force to overwrite)\n' "$dest" >&2
      return 1
    fi
  fi

  stage_root=$(mktemp -d "$parent_real/.smc-stage.XXXXXX")
  stage_dest="$stage_root/$leaf"
  if [ -n "$source_link" ]; then
    # A relative target is resolved from the final location after the move.
    if ! ln -s "$source_link" "$stage_dest"; then
      rm -rf -- "$stage_root"
      printf 'Failed to stage Claude skill link for %s\n' "$dest" >&2
      return 1
    fi
  else
    if ! cp -R "$SKILL_SRC" "$stage_dest"; then
      rm -rf -- "$stage_root"
      printf 'Failed to copy skill into staging directory for %s\n' "$dest" >&2
      return 1
    fi
    rm -rf -- "$stage_dest/scripts/__pycache__"
  fi

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    if [ "$force" -ne 1 ]; then
      rm -rf -- "$stage_root"
      printf 'Destination appeared during installation: %s\n' "$dest" >&2
      return 1
    fi
    if ! backup_root=$(mktemp -d "$parent_real/.smc-backup.XXXXXX"); then
      rm -rf -- "$stage_root"
      return 1
    fi
    backup_dest="$backup_root/$leaf"
    if ! mv -- "$dest" "$backup_dest"; then
      rmdir -- "$backup_root" 2>/dev/null || true
      rm -rf -- "$stage_root"
      printf 'Failed to back up existing destination %s\n' "$dest" >&2
      return 1
    fi
    if ! mv -- "$stage_dest" "$dest"; then
      if mv -- "$backup_dest" "$dest" 2>/dev/null; then
        rmdir -- "$backup_root" 2>/dev/null || true
        rm -rf -- "$stage_root"
        printf 'Failed to move staged skill into %s (restored previous installation)\n' "$dest" >&2
      else
        rm -rf -- "$stage_root"
        printf 'Failed to move staged skill into %s; previous installation preserved at %s\n' "$dest" "$backup_dest" >&2
      fi
      return 1
    fi
    rm -rf -- "$backup_root"
  else
    if ! mv -- "$stage_dest" "$dest"; then
      rm -rf -- "$stage_root"
      printf 'Failed to move staged skill into %s\n' "$dest" >&2
      return 1
    fi
  fi

  rm -rf -- "$stage_root"
  if [ -n "$source_link" ]; then
    printf 'Linked Claude skill -> %s\n' "$dest"
  else
    printf 'Installed state-model-checking -> %s\n' "$dest"
  fi
}

link_claude_project() {
  proj_dir="$1"
  force="$2"
  agents_parent="$proj_dir/.agents/skills"
  claude_parent="$proj_dir/.claude/skills"
  claude_dest="$claude_parent/state-model-checking"
  mkdir -p -- "$agents_parent" "$claude_parent"
  proj_real=$(CDPATH= cd -- "$proj_dir" && pwd -P)
  agents_parent_real=$(CDPATH= cd -- "$agents_parent" && pwd -P)
  claude_parent_real=$(CDPATH= cd -- "$claude_parent" && pwd -P)
  project_dest_real="$agents_parent_real/state-model-checking"
  claude_dest_real="$claude_parent_real/state-model-checking"

  if [ "$claude_parent_real" = "$agents_parent_real" ]; then
    printf 'Claude skill already available at %s\n' "$claude_dest"
    return 0
  fi
  if paths_overlap "$project_dest_real" "$claude_dest_real"; then
    printf 'Refusing to link overlapping installation paths: %s and %s\n' "$project_dest_real" "$claude_dest_real" >&2
    return 1
  fi
  if [ -d "$claude_dest" ]; then
    existing_claude_real=$(CDPATH= cd -- "$claude_dest" && pwd -P)
    if [ "$existing_claude_real" = "$project_dest_real" ]; then
      printf 'Claude skill already available at %s\n' "$claude_dest"
      return 0
    fi
  fi
  if [ "$claude_parent_real" = "$proj_real/.claude/skills" ] && [ "$agents_parent_real" = "$proj_real/.agents/skills" ]; then
    link_target="../../.agents/skills/state-model-checking"
  else
    link_target="$project_dest_real"
  fi
  install_skill "$claude_dest" "$force" "$link_target"
}

FORCE=0
WITH_CLAUDE=0
DO_CLAUDE=0
DO_CODEX=0
DO_AGENTS=0
DO_CURSOR=0
DO_ANTIGRAVITY=0
PROJECT_DIR=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --force)
      FORCE=1
      shift
      ;;
    --with-claude)
      WITH_CLAUDE=1
      shift
      ;;
    --claude)
      DO_CLAUDE=1
      shift
      ;;
    --codex)
      DO_CODEX=1
      shift
      ;;
    --agents)
      DO_AGENTS=1
      shift
      ;;
    --cursor)
      DO_CURSOR=1
      shift
      ;;
    --antigravity)
      DO_ANTIGRAVITY=1
      shift
      ;;
    --project)
      [ "$#" -ge 2 ] || { usage >&2; exit 2; }
      PROJECT_DIR="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      printf 'Unknown option: %s\n' "$1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [ "$WITH_CLAUDE" -eq 1 ] && [ -z "$PROJECT_DIR" ]; then
  printf '%s\n' '--with-claude requires --project DIR' >&2
  exit 2
fi

if [ "$DO_CLAUDE" -eq 0 ] && [ "$DO_CODEX" -eq 0 ] && [ "$DO_AGENTS" -eq 0 ] && \
   [ "$DO_CURSOR" -eq 0 ] && [ "$DO_ANTIGRAVITY" -eq 0 ] && [ -z "$PROJECT_DIR" ]; then
  usage >&2
  exit 2
fi

agents_dest="$HOME/.agents/skills/state-model-checking"
codex_dest=""
if [ "$DO_CODEX" -eq 1 ]; then
  if [ -n "${CODEX_HOME:-}" ]; then
    codex_dest="$CODEX_HOME/skills/state-model-checking"
  else
    codex_dest="$agents_dest"
  fi
fi

if [ "$DO_CLAUDE" -eq 1 ]; then
  preflight_dest "$HOME/.claude/skills/state-model-checking" "$FORCE"
fi
if [ "$DO_CODEX" -eq 1 ]; then
  preflight_dest "$codex_dest" "$FORCE"
fi
if [ "$DO_AGENTS" -eq 1 ] && [ "$codex_dest" != "$agents_dest" ]; then
  preflight_dest "$agents_dest" "$FORCE"
fi
if [ "$DO_CURSOR" -eq 1 ]; then
  preflight_dest "$HOME/.cursor/skills/state-model-checking" "$FORCE"
fi
if [ "$DO_ANTIGRAVITY" -eq 1 ]; then
  preflight_dest "$HOME/.gemini/config/skills/state-model-checking" "$FORCE"
fi
if [ -n "$PROJECT_DIR" ]; then
  preflight_dest "$PROJECT_DIR/.agents/skills/state-model-checking" "$FORCE"
  if [ "$WITH_CLAUDE" -eq 1 ]; then
    preflight_claude_project "$PROJECT_DIR" "$FORCE"
  fi
fi

if [ "$DO_CLAUDE" -eq 1 ]; then
  install_skill "$HOME/.claude/skills/state-model-checking" "$FORCE"
fi
if [ "$DO_CODEX" -eq 1 ]; then
  install_skill "$codex_dest" "$FORCE"
fi
if [ "$DO_AGENTS" -eq 1 ] && [ "$codex_dest" != "$agents_dest" ]; then
  install_skill "$agents_dest" "$FORCE"
fi
if [ "$DO_CURSOR" -eq 1 ]; then
  install_skill "$HOME/.cursor/skills/state-model-checking" "$FORCE"
fi
if [ "$DO_ANTIGRAVITY" -eq 1 ]; then
  install_skill "$HOME/.gemini/config/skills/state-model-checking" "$FORCE"
fi
if [ -n "$PROJECT_DIR" ]; then
  install_skill "$PROJECT_DIR/.agents/skills/state-model-checking" "$FORCE"
  if [ "$WITH_CLAUDE" -eq 1 ]; then
    link_claude_project "$PROJECT_DIR" "$FORCE"
  fi
fi

exit 0
