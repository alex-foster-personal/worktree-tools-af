#!/usr/bin/env bash
# worktree_sweep.sh: remove stale linked git worktrees under the roots you name.
#
#   wt-af sweep [--dry-run] [--config FILE] [--root DIR]... [--idle-hours N]
#               [--unmerged-pushed-idle-hours N] [--state-dir DIR] [--no-fetch]
#   wt-af keep <worktree>      # opt a checkout out of every sweep (writes .worktree-keep)
#   wt-af unkeep <worktree>    # undo keep
#
# THE GATE. A linked worktree is removed only when every line holds; the first that
# fails is logged as the reason it was kept:
#   1 linked worktree, never a main clone
#   2 no keep marker: .worktree-keep at its root, `git config --worktree worktreeTools.keep true`,
#     or `git worktree lock`; and no other registered worktree inside it
#   3 clean: `git status --porcelain` is empty (ignored files do not count and are deleted)
#   4 nothing local-only: `git rev-list --count HEAD --not --remotes` is 0
#   5 merged into the default branch origin reports, OR pushed-idle: on a named local branch,
#     reachable from an origin ref, and idle for the longer pushed_idle_hours (0 disables)
#   6 idle: no process has its cwd in it or names it in its arguments, no launchd plist, systemd
#     unit or crontab line names it, and it has not been touched for idle_hours
#   7 removal is `git worktree remove` without --force; no branch is deleted. Submodule clones
#     that block removal are dropped first, only when every commit in them is on a remote.
# A probe that cannot measure is KEEP with verdict UNKNOWN, and the run exits 3.
#
# Output: one VERDICT<TAB>reason<TAB>path<TAB>detail line per worktree. A live run also writes
# sweep.log, last-run.json and runs.jsonl in state_dir.
# Kept compatible with bash 3.2.
set -uo pipefail
PYTHON=${WT_AF_PYTHON:-python3}  # wt-af picks one that is new enough

SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
CONFIG_PY="$SELF_DIR/config.py"
RESCUE_PY="$SELF_DIR/rescue.py"
KEEP_FILE=".worktree-keep"
KEEP_CONFIG="worktreeTools.keep"
DRY_RUN=0
FETCH=1
ROOTS=()

die() { echo "[ERROR] $*" >&2; exit 2; }
now_utc() { date -u +%Y-%m-%dT%H:%M:%SZ; }

#------------------------------------------------------------------ keep / unkeep
_worktree_top() {
  local top
  top=$(git -C "$1" rev-parse --show-toplevel 2>&1) || die "not a git worktree: $1 ($top)"
  (cd "$top" && pwd -P)
}

keep_worktree() {
  local top common exclude
  top=$(_worktree_top "$1") || exit 2
  common=$(cd "$top" && cd "$(git rev-parse --git-common-dir)" && pwd -P) || die "no git common dir for $top"
  : > "$top/$KEEP_FILE" || die "cannot write $top/$KEEP_FILE"
  exclude="$common/info/exclude"
  mkdir -p "$common/info"
  grep -qxF "/$KEEP_FILE" "$exclude" 2>/dev/null || printf '\n/%s\n' "$KEEP_FILE" >> "$exclude"
  echo "[OK] kept: $top/$KEEP_FILE written (ignored via $exclude)"
}

unkeep_worktree() {
  local top rc
  top=$(_worktree_top "$1") || exit 2
  [ -e "$top/$KEEP_FILE" ] && { rm -f "$top/$KEEP_FILE" || die "cannot remove $top/$KEEP_FILE"; }
  if [ "$(git -C "$top" config --type=bool --get extensions.worktreeConfig)" = true ]; then
    git -C "$top" config --worktree --unset "$KEEP_CONFIG" 2>/dev/null; rc=$?
    [ "$rc" -eq 0 ] || [ "$rc" -eq 5 ] || die "git config --worktree --unset failed (rc $rc) in $top"
  fi
  echo "[OK] unkept: $top can be swept again"
}

#------------------------------------------------------------------ process and job snapshots
# $SNAPSHOT holds `<pid> TAB args|cwd TAB <value>` for every process outside this sweep's own tree.
_own_tree_pids() {
  awk -v root="$$" '{ parent[$1]=$2 } END {
    for (p in parent) { q=p; for (i=0; i<64 && q!=""; i++) { if (q==root) { print p; break } q=((q in parent) ? parent[q] : "") } } }'
}

_drop_own() { awk 'NR==FNR { skip[$1]=1; next } !($1 in skip)' "$WORK/own" -; }

take_process_snapshot() {
  ps -eo pid=,ppid= | _own_tree_pids > "$WORK/own" || return 1
  [ -s "$WORK/own" ] || { echo "UNKNOWN: cannot find this sweep's own pid in ps" >&2; return 1; }
  ps -ww -eo pid=,args= | awk '{ pid=$1; sub(/^[ \t]*[0-9]+[ \t]+/, ""); print pid "\targs\t" $0 }' \
    | _drop_own > "$SNAPSHOT" || return 1
  if [ -d /proc/self ]; then
    # find exits 1 on unreadable entries; the empty-snapshot check below is the real gate.
    find /proc -mindepth 2 -maxdepth 2 -name cwd -printf '%h\t%l\n' 2>/dev/null \
      | awk -F'\t' '$2 != "" { sub("/proc/", "", $1); if ($1 ~ /^[0-9]+$/) print $1 "\tcwd\t" $2 }' | _drop_own >> "$SNAPSHOT"
  else
    command -v lsof >/dev/null || { echo "UNKNOWN: lsof missing, cannot see process cwds" >&2; return 1; }
    lsof -n -d cwd -Fpn 2>/dev/null | awk '/^p/ { pid=substr($0, 2) } /^n/ { print pid "\tcwd\t" substr($0, 2) }' \
      | _drop_own >> "$SNAPSHOT"
  fi
  grep -q $'\tcwd\t' "$SNAPSHOT" || { echo "UNKNOWN: process cwd snapshot is empty" >&2; return 1; }
  # Processes whose cwd this user cannot read are counted and reported; their args are still checked.
  BLIND=$(awk -F'\t' '$2=="args" { a[$1]=1 } $2=="cwd" { c[$1]=1 } END { n=0; for (p in a) if (!(p in c)) n++; print n }' "$SNAPSHOT")
}

# A scheduled job that runs from a worktree is idle between runs, so its definition keeps it.
take_job_snapshot() {
  local f cron rc
  : > "$JOBS" || return 1
  for f in "$HOME"/Library/LaunchAgents/*.plist "$HOME"/.config/systemd/user/*.service \
           "$HOME"/.config/systemd/user/*.timer /etc/systemd/system/*.service; do
    [ -f "$f" ] || continue
    { printf '%s\t' "$f"; tr '\n' ' ' < "$f"; echo; } >> "$JOBS" || return 1
  done
  if command -v crontab >/dev/null; then
    cron=$(crontab -l 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then echo "$cron" | awk '{ print "crontab\t" $0 }' >> "$JOBS"
    elif ! echo "$cron" | grep -qi "no crontab"; then echo "UNKNOWN: crontab -l failed: $cron" >&2; return 1
    fi
  fi
}

job_naming() {
  A="$1" B="$2" awk -F'\t' 'index($2, ENVIRON["A"]) || index($2, ENVIRON["B"]) { print $1; exit }' "$JOBS"
}

process_using() {
  A="$1" B="$2" awk -F'\t' '
    BEGIN { a=ENVIRON["A"]; b=ENVIRON["B"] }
    ($2=="cwd" && ($3==a || index($3, a "/")==1 || $3==b || index($3, b "/")==1)) ||
    ($2=="args" && (index($3, a) || index($3, b))) { print $1 " " $2; exit }' "$SNAPSHOT"
}

#------------------------------------------------------------------ helpers
is_git_dir() { [ -d "$1" ] && [ -f "$1/HEAD" ] && [ -d "$1/objects" ] && [ -d "$1/refs" ]; }
mtime() { stat -c %Y "$1" 2>/dev/null || stat -f %m "$1" 2>/dev/null; }

newest_touch() { # newest epoch of last commit, worktree dir, index, HEAD and reflog
  local wt=$1 gitdir=$2 newest t f
  t=$(git -C "$wt" log -1 --format=%ct HEAD 2>/dev/null) || return 1
  newest=$t
  for f in "$wt" "$gitdir/index" "$gitdir/HEAD" "$gitdir/logs/HEAD"; do
    [ -e "$f" ] || continue
    t=$(mtime "$f") || return 1
    [ "$t" -gt "$newest" ] && newest=$t
  done
  echo "$newest"
}

under_a_root() { local p=$1 r; for r in "${PHYS_ROOTS[@]}"; do case "$p/" in "$r"/*) return 0 ;; esac; done; return 1; }

remote_git() { # never prompts, gives up on a dead link
  GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND="ssh -o BatchMode=yes -o ConnectTimeout=20" \
    git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=60 "$@" </dev/null
}

default_branch_ref() { # ask origin itself; a local origin/HEAD can be stale
  local repo=$1 head ref
  head=$(remote_git -C "$repo" ls-remote --symref origin HEAD 2>/dev/null | awk '$1=="ref:" { print $2; exit }')
  [ -n "$head" ] || return 1
  ref="refs/remotes/origin/${head#refs/heads/}"
  git -C "$repo" rev-parse -q --verify "$ref^{commit}" >/dev/null || return 1
  echo "$ref"
}

emit() { # verdict reason path detail
  printf '%s\t%s\t%s\t%s\n' "$1" "$2" "$3" "${4:-}"
  echo "$1 $2" >> "$TALLY"
}

submodule_clone_unpushed() { # <gitdir>/modules: rc 1 and a reason when any clone holds local-only commits
  local head m n list
  list=$(find "$1" -type f -name HEAD) || { echo "clones unreadable"; return 1; }
  while IFS= read -r head; do
    m=${head%/HEAD}
    is_git_dir "$m" || continue
    n=$(git --git-dir="$m" log --oneline --all HEAD --not --remotes 2>/dev/null | wc -l | tr -d ' ') \
      || { echo "${m##*/}: clone unreadable"; return 1; }
    [ "$n" = 0 ] || { echo "${m##*/}: $n commit(s) on no remote"; return 1; }
  done <<EOF
$list
EOF
  return 0
}

#------------------------------------------------------------------ the gate
judge_worktree() { # main common default_ref wt locked
  local nonstd wtconfig main=$1 common=$2 default_ref=$3 wt=$4 locked=$5 phys gitdir out rc count used touched kb unpushed
  local why=eligible idle_hours=$IDLE_HOURS
  [ -d "$wt" ] || { emit KEEP missing "$wt" "registered but absent (see git worktree prune)"; return; }
  phys=$(cd "$wt" && pwd -P) || { emit UNKNOWN cd-failed "$wt"; return; }
  under_a_root "$phys" || { emit KEEP out-of-root "$wt" "not under a configured root"; return; }
  gitdir=$(cd "$wt" && cd "$(git rev-parse --git-dir 2>/dev/null)" 2>/dev/null && pwd -P) \
    || { emit UNKNOWN git-error "$wt" "rev-parse --git-dir failed"; return; }
  [ "$gitdir" != "$common" ] || { emit KEEP main-clone "$wt"; return; }
  # A second git dir inside the worktree (.git-local and the like) is an unknown layout.
  for nonstd in "$phys"/.[!.]*; do
    [ "$nonstd" != "$phys/.git" ] && is_git_dir "$nonstd" && { emit KEEP unknown-layout "$wt" "second git dir ${nonstd##*/}"; return; }
  done
  wtconfig=$(git -C "$wt" config --type=bool --get extensions.worktreeConfig 2>/dev/null); rc=$?
  [ "$rc" -le 1 ] || { emit UNKNOWN git-error "$wt" "config extensions.worktreeConfig rc=$rc"; return; }
  [ -e "$phys/$KEEP_FILE" ] && { emit KEEP keep-marker "$wt" "$KEEP_FILE"; return; }
  [ -n "$locked" ] && { emit KEEP locked "$wt" "git worktree lock"; return; }
  # Removing this one would take any worktree inside it along, uncommitted work and all.
  out=$(printf '%s\n' "$list" | PREFIX="worktree $wt/" awk 'index($0, ENVIRON["PREFIX"]) == 1 { print substr($0, 10) }' \
    | while IFS= read -r nonstd; do [ -d "$nonstd" ] && echo "$nonstd"; done | head -1)
  [ -z "$out" ] || { emit KEEP holds-worktree "$wt" "$out"; return; }
  if [ "$wtconfig" = true ]; then
    out=$(git -C "$wt" config --worktree --type=bool --get "$KEEP_CONFIG" 2>&1); rc=$?
    if [ "$rc" -eq 0 ]; then
      [ "$out" = true ] && { emit KEEP keep-marker "$wt" "git config --worktree $KEEP_CONFIG"; return; }
    elif [ "$rc" -ne 1 ]; then emit UNKNOWN git-error "$wt" "config $KEEP_CONFIG rc=$rc: $out"; return
    fi
  fi
  # No optional locks, so this probe never rewrites the index and resets the idle clock.
  out=$(git --no-optional-locks -C "$wt" status --porcelain --untracked-files=normal --ignore-submodules=none 2>&1) \
    || { emit UNKNOWN git-error "$wt" "status: $(echo "$out" | head -1)"; return; }
  [ -z "$out" ] || { emit KEEP dirty "$wt" "$(echo "$out" | wc -l | tr -d ' ') changed path(s)"; return; }
  count=$(git -C "$wt" rev-list --count HEAD --not --remotes 2>&1) \
    || { emit UNKNOWN git-error "$wt" "rev-list: $(echo "$count" | head -1)"; return; }
  case "$count" in ''|*[!0-9]*) emit UNKNOWN git-error "$wt" "rev-list gave '$count'"; return ;; esac
  [ "$count" -eq 0 ] || { emit KEEP unpushed "$wt" "$count commit(s) on no remote"; return; }
  [ -n "$default_ref" ] || { emit UNKNOWN no-default-branch "$wt" "origin's default branch is unresolvable"; return; }
  git -C "$wt" merge-base --is-ancestor HEAD "$default_ref" 2>/dev/null; rc=$?
  if [ "$rc" -eq 1 ]; then
    [ "$PUSHED_IDLE_HOURS" -gt 0 ] || { emit KEEP unmerged "$wt" "HEAD not in $default_ref"; return; }
    out=$(git -C "$wt" for-each-ref --count=1 --contains HEAD --format='%(refname)' refs/remotes/origin/ 2>&1) \
      || { emit UNKNOWN git-error "$wt" "for-each-ref --contains: $(echo "$out" | head -1)"; return; }
    [ -n "$out" ] || { emit KEEP unmerged "$wt" "HEAD not in $default_ref and on no origin ref"; return; }
    why=pushed-idle; idle_hours=$PUSHED_IDLE_HOURS
  elif [ "$rc" -ne 0 ]; then emit UNKNOWN git-error "$wt" "merge-base rc=$rc"; return
  fi
  used=$(process_using "$wt" "$phys")
  [ -z "$used" ] || { emit KEEP live-process "$wt" "pid $used"; return; }
  used=$(job_naming "$wt" "$phys")
  [ -z "$used" ] || { emit KEEP scheduled-job "$wt" "named by $used"; return; }
  touched=$(newest_touch "$wt" "$gitdir") || { emit UNKNOWN git-error "$wt" "cannot read last touch"; return; }
  if [ $(( NOW - touched )) -lt $(( idle_hours * 3600 )) ]; then
    if [ "$why" = pushed-idle ]; then emit KEEP unmerged "$wt" "on ${out#refs/remotes/}, touched $(( (NOW - touched) / 3600 ))h ago (< ${idle_hours}h)"
    else emit KEEP recent "$wt" "touched $(( (NOW - touched) / 3600 ))h ago (< ${idle_hours}h)"
    fi
    return
  fi
  # Unmerged work needs a local branch to hold it if the origin ref is deleted later.
  if [ "$why" = pushed-idle ]; then
    git -C "$wt" symbolic-ref -q HEAD >/dev/null 2>&1; rc=$?
    case "$rc" in
      0) ;;
      1) emit KEEP detached-pushed "$wt" "on ${out#refs/remotes/}, no local branch holds HEAD"; return ;;
      *) emit UNKNOWN git-error "$wt" "symbolic-ref rc=$rc"; return ;;
    esac
  fi
  if [ -d "$gitdir/modules" ]; then
    if ! unpushed=$(submodule_clone_unpushed "$gitdir/modules"); then
      emit KEEP submodule-unpushed "$wt" "$unpushed"; return
    fi
  fi
  kb=$(du -sk "$wt" 2>/dev/null | awk '{ print $1 }'); kb=${kb:-0}
  if [ "$DRY_RUN" -eq 1 ]; then emit WOULD-REMOVE "$why" "$wt" "$((kb / 1024))MB"; echo "$kb $why" >> "$FREED"; return; fi
  if [ -d "$gitdir/modules" ]; then
    out=$(git -C "$wt" submodule deinit -q -f --all 2>&1) \
      || { emit FAILED submodule-deinit "$wt" "$(echo "$out" | head -1)"; return; }
    rm -rf "$gitdir/modules"
  fi
  out=$(git -C "$main" worktree remove "$wt" 2>&1) \
    || { emit FAILED remove-refused "$wt" "$(echo "$out" | head -1)"; return; }
  emit REMOVED "$why" "$wt" "$((kb / 1024))MB"; echo "$kb $why" >> "$FREED"
}

expire_rescues() { # common dir
  local common=$1 refs out
  local args
  [ "$DRY_RUN" -eq 0 ] && [ "$EXPIRY_DAYS" -gt 0 ] || return 0
  refs=$(git --git-dir="$common" for-each-ref --count=1 --format='%(refname)' refs/rescue/ 2>&1) \
    || { emit UNKNOWN rescue-expiry "$common" "for-each-ref: $(echo "$refs" | head -1)"; return; }
  [ -n "$refs" ] || return 0
  args=(expire --git-dir "$common" --days "$EXPIRY_DAYS")
  [ "$FETCH" -eq 1 ] && [ "$PUSH" -eq 1 ] && args+=(--remote)
  out=$("$PYTHON" "$RESCUE_PY" "${args[@]}" 2>&1) \
    || { emit UNKNOWN rescue-expiry "$common" "$(echo "$out" | tail -1 | cut -c1-200)"; return; }
  echo "RESCUE-EXPIRY $common $out"
}

sweep_repo() { # common dir
  local common=$1 main default_ref line wt="" locked="" first=1 list
  case "$common" in */.git|*.git) ;; *) emit KEEP unknown-layout "$common" "unusual git common dir; its worktrees are not judged"; return ;; esac
  list=$(git --git-dir="$common" worktree list --porcelain 2>&1) \
    || { emit UNKNOWN git-error "$common" "worktree list: $(echo "$list" | head -1)"; return; }
  main=$(echo "$list" | awk '/^worktree /{ print substr($0, 10); exit }')
  echo "$list" | grep -qx bare && main=""
  if [ -z "$main" ] || [ ! -d "$main" ]; then main="$common"; fi
  if [ "$FETCH" -eq 1 ] && git -C "$main" remote get-url origin >/dev/null 2>&1; then
    remote_git -C "$main" fetch --quiet --no-tags origin >/dev/null 2>&1 || echo "WARN fetch failed for $main" >&2
  fi
  default_ref=$(default_branch_ref "$main") || default_ref=""
  expire_rescues "$common"
  while IFS= read -r line; do
    case "$line" in
      "worktree "*) wt=${line#worktree }; locked="" ;;
      locked*) locked=1 ;;
      "")
        if [ -n "$wt" ]; then
          if [ "$first" -eq 1 ]; then first=0; else judge_worktree "$main" "$common" "$default_ref" "$wt" "$locked"; fi
        fi
        wt="" ;;
    esac
  done <<EOF
$list

EOF
}

discover_common_dirs() { # "OK<TAB>common dir" per repo, "BROKEN<TAB>dir<TAB>why" per unreadable .git
  local root dotgit dir common
  for root in "${PHYS_ROOTS[@]}"; do
    find -H "$root" -maxdepth "$SCAN_DEPTH" \( -name node_modules -o -name .venv \) -prune -o -name .git -print 2>/dev/null \
      | while IFS= read -r dotgit; do
          dir=${dotgit%/.git}
          if common=$(cd "$dir" 2>/dev/null && git rev-parse --git-common-dir 2>&1) \
             && common=$(cd "$dir" && cd "$common" 2>/dev/null && pwd -P); then
            printf 'OK\t%s\n' "$common"
          else
            printf 'BROKEN\t%s\t%s\n' "$dir" "$(echo "$common" | head -1)"
          fi
        done
  done | sort -u
}

#------------------------------------------------------------------ main
write_summary() {
  local removed would kept unknown failed skipped freed reasons removed_reasons json
  removed=$(grep -c '^REMOVED ' "$TALLY"); would=$(grep -c '^WOULD-REMOVE ' "$TALLY")
  kept=$(grep -c '^KEEP ' "$TALLY"); unknown=$(grep -c '^UNKNOWN ' "$TALLY"); failed=$(grep -c '^FAILED ' "$TALLY")
  skipped=$(grep -c '^SKIP ' "$TALLY")
  freed=$(awk '{ s += $1 } END { printf "%d", s * 1024 }' "$FREED")
  reasons=$(grep -E '^(KEEP|SKIP|UNKNOWN|FAILED) ' "$TALLY" | sort | uniq -c \
    | awk '{ printf "%s%s:%s=%s", (NR>1?",":""), $2, $3, $1 }')
  removed_reasons=$(grep -E '^(REMOVED|WOULD-REMOVE) ' "$TALLY" | sort | uniq -c \
    | awk '{ printf "%s%s:%s=%s", (NR>1?",":""), $2, $3, $1 }')
  json=$(jq -cn --arg ts "$(now_utc)" --arg mode "$([ "$DRY_RUN" -eq 1 ] && echo dry-run || echo live)" \
    --argjson removed "$removed" --argjson would "$would" --argjson kept "$kept" --argjson unknown "$unknown" \
    --argjson failed "$failed" --argjson skipped "$skipped" --argjson freed "$freed" --argjson blind "${BLIND:-0}" \
    --argjson idle "$IDLE_HOURS" --argjson pushed_idle "$PUSHED_IDLE_HOURS" \
    --arg reasons "$reasons" --arg removed_reasons "$removed_reasons" \
    'def tally: if . == "" then {} else split(",") | map(split("=") | {key:.[0], value:(.[1]|tonumber)}) | from_entries end;
     {ts:$ts, mode:$mode, idle_hours:$idle, unmerged_pushed_idle_hours:$pushed_idle,
      removed:$removed, would_remove:$would, kept:$kept, unknown:$unknown, failed:$failed, freed_bytes:$freed,
      removed_by_reason: ($removed_reasons | tally), kept_by_reason: ($reasons | tally),
      unmeasured_coverage: {cwd_unreadable_processes: $blind, unreadable_checkouts: $skipped}}') \
    || die "jq could not build the summary"
  echo "SUMMARY $json"
  if [ "$DRY_RUN" -eq 0 ]; then
    mkdir -p "$STATE_DIR" || die "cannot create $STATE_DIR"
    echo "$json" > "$STATE_DIR/last-run.json.tmp" && mv "$STATE_DIR/last-run.json.tmp" "$STATE_DIR/last-run.json" \
      || die "cannot write $STATE_DIR/last-run.json"
    echo "$json" >> "$STATE_DIR/runs.jsonl"
    echo "$(now_utc) removed=$removed kept=$kept unknown=$unknown failed=$failed freed_bytes=$freed reasons=$reasons removed_reasons=$removed_reasons" \
      >> "$STATE_DIR/sweep.log"
  fi
  [ "$unknown" -eq 0 ] && [ "$failed" -eq 0 ]
}

main() {
  case "${1:-}" in
    keep) [ $# -eq 2 ] || die "usage: keep <worktree>"; keep_worktree "$2"; return ;;
    unkeep) [ $# -eq 2 ] || die "usage: unkeep <worktree>"; unkeep_worktree "$2"; return ;;
  esac
  local config="" idle="" pushed_idle="" state="" settings key value r tool
  while [ $# -gt 0 ]; do
    case "$1" in
      --dry-run) DRY_RUN=1; shift ;;
      --config) config="${2:?--config needs a file}"; shift 2 ;;
      --root) ROOTS+=("${2:?--root needs a directory}"); shift 2 ;;
      --idle-hours) idle="${2:?--idle-hours needs a number}"; shift 2 ;;
      --unmerged-pushed-idle-hours) pushed_idle="${2:?--unmerged-pushed-idle-hours needs a number}"; shift 2 ;;
      --state-dir) state="${2:?--state-dir needs a directory}"; shift 2 ;;
      --no-fetch) FETCH=0; shift ;;
      -h|--help) sed -n '2,7p' "$0"; return 0 ;;
      *) die "unknown argument: $1" ;;
    esac
  done
  for tool in git jq "$PYTHON"; do command -v "$tool" >/dev/null || die "$tool not on PATH"; done
  if [ -n "$config" ]; then settings=$("$PYTHON" "$CONFIG_PY" dump --config "$config") || exit 2
  else settings=$("$PYTHON" "$CONFIG_PY" dump) || exit 2
  fi
  local use_config_roots=0
  [ ${#ROOTS[@]} -eq 0 ] && use_config_roots=1
  while IFS=$'\t' read -r key value; do
    case "$key" in
      root) [ "$use_config_roots" -eq 1 ] && ROOTS+=("$value") ;;
      scan_depth) SCAN_DEPTH=$value ;;
      idle_hours) IDLE_HOURS=$value ;;
      pushed_idle_hours) PUSHED_IDLE_HOURS=$value ;;
      state_dir) STATE_DIR=$value ;;
      expiry_days) EXPIRY_DAYS=$value ;;
      push) PUSH=$value ;;
    esac
  done <<EOF
$settings
EOF
  [ -n "$idle" ] && IDLE_HOURS=$idle
  [ -n "$pushed_idle" ] && PUSHED_IDLE_HOURS=$pushed_idle
  [ -n "$state" ] && STATE_DIR=$state
  case "$IDLE_HOURS" in ''|*[!0-9]*) die "--idle-hours must be a whole number, got '$IDLE_HOURS'" ;; esac
  case "$PUSHED_IDLE_HOURS" in ''|*[!0-9]*) die "--unmerged-pushed-idle-hours must be a whole number, got '$PUSHED_IDLE_HOURS'" ;; esac
  [ ${#ROOTS[@]} -gt 0 ] || die "no roots: pass --root DIR or set [sweep] roots in the config file"
  PHYS_ROOTS=()
  for r in "${ROOTS[@]}"; do
    if [ -d "$r" ]; then PHYS_ROOTS+=("$(cd "$r" && pwd -P)"); else echo "WARN root does not exist: $r" >&2; fi
  done
  [ ${#PHYS_ROOTS[@]} -gt 0 ] || die "no configured root exists: ${ROOTS[*]}"
  cd / || die "cannot cd /"
  WORK=$(mktemp -d "${TMPDIR:-/tmp}/worktree-sweep.XXXXXX") || die "mktemp failed"
  trap 'rm -rf "$WORK"' EXIT
  SNAPSHOT="$WORK/procs"; JOBS="$WORK/jobs"; TALLY="$WORK/tally"; FREED="$WORK/freed"; : > "$TALLY"; : > "$FREED"
  NOW=$(date +%s)
  take_process_snapshot || die "UNKNOWN: process liveness cannot be measured, removing nothing"
  take_job_snapshot || die "UNKNOWN: scheduled job definitions cannot be read, removing nothing"
  echo "START $(now_utc) mode=$([ "$DRY_RUN" -eq 1 ] && echo dry-run || echo live) idle_hours=$IDLE_HOURS unmerged_pushed_idle_hours=$PUSHED_IDLE_HOURS roots=${PHYS_ROOTS[*]}"
  [ "${BLIND:-0}" -eq 0 ] || echo "UNKNOWN-COVERAGE cwd of $BLIND process(es) unreadable; their arguments are still checked"
  local kind first second
  while IFS=$'\t' read -r kind first second; do
    case "$kind" in
      OK) sweep_repo "$first" ;;
      BROKEN) emit SKIP unreadable-checkout "$first" "$second" ;;
      "") ;;
      *) emit UNKNOWN discovery "$first" "unexpected discovery row '$kind'" ;;
    esac
  done <<EOF
$(discover_common_dirs)
EOF
  write_summary || { echo "[ERROR] run finished with UNKNOWN or FAILED verdicts; see lines above" >&2; return 3; }
}

main "$@"
