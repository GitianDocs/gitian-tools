#!/bin/sh
# preload.sh -- what the gitian-docs skill and /gitian-docs:instrument know before the model reads
# them: whether the repo is instrumented, and which files changed.
#
# Not a hook. Both run it from a `!` line, whose output Claude Code puts in the line's place. There
# is one script for the two, and it asks the probe the hooks ask (lib-instrumented.sh), so the hook
# that sends the model to the skill and the skill it then reads cannot disagree.
#
# Usage: preload.sh SESSION_ID [full]
#   full -- for the command, which goes over every file: longer lists, and the project's config
#
# The project folder is deliberately not an argument. Claude Code would paste it into the `!` line
# as text, and the shell reads a folder name with a `$` or a quote in it as code. The hooks noted
# the folder with this session's verdict, so the session id is enough to find it.
#
# A `!` line that fails cancels the whole skill, so this always exits 0 and writes nothing to
# stderr. What git cannot tell is printed as `not known`, never as an empty list or a `no`.
set -u

# shellcheck disable=SC1007 # "CDPATH= cd" is a deliberate prefix assignment, not a typo.
d=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) || d=""
if [ -z "$d" ] || [ ! -f "$d/lib-instrumented.sh" ]; then
  echo "- Instrumented: not known, a file of this plugin is missing"
  exit 0
fi
# shellcheck disable=SC1091 # lib-instrumented.sh resolves at runtime beside this script.
. "$d/lib-instrumented.sh"

max=20
[ "${2:-}" = full ] && max=200

repo_of() {
  git -C "$1" rev-parse --show-toplevel 2>/dev/null
}

# entry TITLE LINES -- `- TITLE:` with the lines indented under it. A long list is cut, and says
# how much is missing, so that it never passes for all of it.
entry() {
  if [ -z "$2" ]; then
    printf '%s\n' "- $1: none"
    return 0
  fi
  printf '%s\n' "- $1:"
  printf '%s\n' "$2" | awk -v max="$max" '
    NR <= max { gsub(/\t/, " "); print "    " $0 }
    END { if (NR > max) print "    (" (NR - max) " more)" }'
}

sid=""
[ -n "${1:-}" ] && sid="$(gd_session_id "{\"session_id\":\"$1\"}")"

# Both branches drop the session id: that way the verdict is worked out for the folder named here,
# and the one stored for the hooks is neither used nor replaced.
here="$(repo_of .)"
project="$(gd_session_project "$sid")"
where=""
if [ ! -d "$project" ]; then
  # No hook has run, so there is none to agree with. Take the place the shell stands in.
  project="${here:-$PWD}"
  sid=""
elif [ -n "$here" ] && [ "$(repo_of "$project")" != "$here" ]; then
  # The shell stands in another repo than the session's own: one of several checkouts in a plain
  # folder, or a worktree. The work is there, so that repo is the one meant, and is named.
  project="$here"
  where=" in $here"
  sid=""
fi

verdict="$(gd_instrumented "$project" "$sid" again)"

unread=""
if ! changed="$(git --no-optional-locks -C "$project" -c core.quotePath=false \
  status --porcelain --untracked-files=normal 2>/dev/null)"; then
  # The whole phrase: git's shorter "not a git repository:" is about a checkout that has lost its
  # repository, such as a worktree.
  if LC_ALL=C git -C "$project" rev-parse --git-dir 2>&1 |
    grep -q 'not a git repository (or any'; then
    unread="this folder is not a git repository"
  else
    unread="git could not read this folder"
    [ -n "$verdict" ] || verdict="unknown"
  fi
fi

case "$verdict" in
  gitian-dir) answer="yes (\`.gitian/\` present)" ;;
  annotations) answer="yes (\`@gitian\` annotations present)" ;;
  unknown) answer="not known, $unread" ;;
  *) answer="no" ;;
esac
printf '%s\n' "- Instrumented$where: $answer"

if [ -n "$unread" ]; then
  printf '%s\n' "- Changed files: not known, $unread. Go by the files you changed yourself."
else
  entry "Changed files, not committed yet" "$changed"
  # The hook also fires on a commit, and then the files are here and no longer above.
  if ! git -C "$project" rev-parse -q --verify HEAD >/dev/null 2>&1; then
    printf '%s\n' "- Last commit: none"
  elif [ "$(git -C "$project" rev-parse --is-shallow-repository 2>/dev/null)" = true ] &&
    ! git -C "$project" rev-parse -q --verify 'HEAD^' >/dev/null 2>&1; then
    # Cut off from its parent, it would look as if it had added every file in the repo.
    printf '%s\n' "- Last commit: not known, this shallow clone begins with it"
  elif commit="$(git -C "$project" -c log.showSignature=false log -1 --format='%h, %cr' \
    2>/dev/null)" && files="$(git -C "$project" -c core.quotePath=false \
    diff-tree --no-commit-id --name-status --root -r -c HEAD 2>/dev/null)"; then
    entry "Last commit ($commit)" "$files"
  else
    printf '%s\n' "- Last commit: not known, git could not read it"
  fi
fi

if [ "${2:-}" = full ]; then
  config="$project/.gitian/config.yaml"
  if [ ! -e "$config" ]; then
    printf '%s\n' "- Project config (\`.gitian/config.yaml\`): none"
  elif lines="$(head -n 40 "$config" 2>/dev/null)"; then
    entry "Project config (\`.gitian/config.yaml\`), first 40 lines" "$lines"
  else
    printf '%s\n' "- Project config (\`.gitian/config.yaml\`): not known, it could not be read"
  fi
fi
exit 0
