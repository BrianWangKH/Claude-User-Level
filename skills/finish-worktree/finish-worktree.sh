#!/usr/bin/env bash
# Check that a feature worktree can be removed: merged into the integration branch (base-ref.sh:
# origin's default branch, or the local main in local mode) and clean (scripts/clean_worktree.py, the one clean rule).
# Without --remove it only checks. The sandbox can't remove a worktree (its plans/ is a sandbox
# mount), so the finish-worktree hook re-runs this script outside the sandbox with --remove,
# which repeats every check before removing the worktree. The branch is kept: deleting it writes
# .git/config, which fails while any sandboxed command runs (the sandbox leaves a read-only
# .git/config.lock placeholder on the host). Merged branches are deleted in a batch later (command printed below).
# Run from the main checkout, after a fresh fetch (done by the fetch-origin hook).
# Usage: bash finish-worktree.sh <topic | type/scope/topic> [--remove]
# Exit: 0 ready / removed, 1 not ready or removal failed, 2 usage error.
set -u

target=${1:-}
remove=${2:-}
if [ -z "${target}" ] || { [ -n "${remove}" ] && [ "${remove}" != "--remove" ]; }; then
	echo "usage: bash finish-worktree.sh <topic | type/scope/topic> [--remove]" >&2;
	exit 2;
fi

fail() {
	echo "FAIL: $*" >&2;
	exit 1;
}

gitDir=$(git rev-parse --absolute-git-dir 2>/dev/null) || fail "not inside a git repo";
commonDir=$(git rev-parse --path-format=absolute --git-common-dir);
[ "${gitDir}" = "${commonDir}" ] || fail "run this from the main checkout, not a worktree";
mainRoot=$(dirname "${commonDir}");

path="";
branch="";
current="";
while IFS= read -r line; do
	case "${line}" in
		"worktree "*) current=${line#worktree };;
		"branch refs/heads/"*)
			candidate=${line#branch refs/heads/};
			if [ "${candidate}" = "${target}" ] || [ "${candidate##*/}" = "${target}" ]; then
				path=${current};
				branch=${candidate};
			fi;;
	esac
done < <(git worktree list --porcelain);
[ -n "${path}" ] || fail "no worktree for ${target}";
[ "${path}" != "${mainRoot}" ] || fail "${target} is the main checkout";

# The topic's flow mode (homeconfig.py flow-mode of its worktree: its record, written at launch, else the
# main checkout's) decides, not the current `wt local`. Local mode compares with the local default
# branch: no fetch needed.
here=$(dirname "$(readlink -f "$0")");
mode=$(python3 "${here}/../../config/homeconfig.py" flow-mode "${path}") || fail "no valid flow mode (homeconfig.py flow-mode ${path})";
if [ "${mode}" != "local" ]; then
	statusFile="${commonDir}/claude-fetch-status";
	[ -f "${statusFile}" ] || fail "no fetch status; invoke the skill again so the fetch hook runs";
	read -r fetchedAt fetchResult fetchDetail < "${statusFile}";
	[ "${fetchResult}" = "ok" ] || fail "last fetch failed: ${fetchDetail:-unknown}";
	[ $(( $(date +%s) - fetchedAt )) -le 600 ] || fail "last fetch is older than 10 minutes; invoke the skill again";
fi

base=$(bash ~/.claude/skills/feature-flow/base-ref.sh "${path}") || fail "cannot find the integration branch (base-ref.sh)";
git merge-base --is-ancestor "${branch}" "${base}" || fail "${branch} is not merged into ${base} yet";

# Anything uncommitted would be lost with the worktree. Whether the worktree is clean is decided by the one clean
# rule, scripts/clean_worktree.py (untracked PR descriptions and sandbox placeholders are not changes; every other
# entry is), and by nothing in this script. Both passes run it the same way: exit 0 continues; exit 1 is not clean
# (the rule printed the entries); any other code means it couldn't tell or couldn't run, and the pass refuses,
# naming the rule's file (fails closed): nothing is removed.
cleanRule="${here}/../../scripts/clean_worktree.py";
python3 "${cleanRule}" "${path}";
ruleStatus=$?;
[ "${ruleStatus}" -ne 1 ] || fail "${path} has uncommitted changes or untracked files";
[ "${ruleStatus}" -eq 0 ] || fail "cannot run the clean rule (${cleanRule}): exit ${ruleStatus}; ${path} is not removed";

if [ -z "${remove}" ]; then
	echo "OK: ${branch} is merged into ${base} and ${path} is clean.";
	echo "The finish-worktree hook removes it next. If no hook result follows, run in your terminal:";
	echo "git -C ${mainRoot} worktree remove --force ${path}";
	exit 0;
fi

# Inside the sandbox, plans/ (and similar) are mount points that can't be deleted, and a failed
# `git worktree remove` still unregisters the worktree, leaving a half-removed directory.
# Refuse before touching anything if any mount point sits inside the worktree.
if awk -v prefix="${path}/" 'index($5, prefix) == 1 { found = 1 } END { exit !found }' /proc/self/mountinfo 2>/dev/null; then
	fail "${path} contains sandbox mount points; removal must run outside the sandbox (the finish-worktree hook does this)";
fi

git -C "${mainRoot}" worktree remove --force "${path}" || fail "git worktree remove failed for ${path}";
# git deletes .git/worktrees when its last worktree is removed. A session that is still running then
# sees that path as an empty read-only sandbox mount and can't create a worktree until the directory
# exists again, so keep it.
mkdir -p "$(git -C "${mainRoot}" rev-parse --path-format=absolute --git-common-dir)/worktrees" || fail "worktree removed, but recreating .git/worktrees failed";
echo "REMOVED: worktree ${path} (branch ${branch} kept)";
# -D, not -d: the list holds only branches merged into the integration branch, and -d compares with
# the local main (or the branch's upstream), which refuses branches the local main doesn't have yet.
echo "Delete merged branches whenever convenient, in your terminal (only branches merged into ${base} are listed):";
echo "git -C ${mainRoot} branch --merged ${base} --format='%(refname:short) %(worktreepath)' | awk '\$1!=\"${base#origin/}\" && \$2==\"\"{print \$1}' | xargs -r git -C ${mainRoot} branch -D";
