#!/usr/bin/env bash
# Updates this checkout of ROS F.A.I.R.y and the installed package, then
# restarts the watchdog so it runs the new code.
#
# What it moves to depends on the branch checked out:
#   main (or a release tag)  the newest release: the newest tag on origin/main
#   any other branch         the newest commit of that branch (e.g. devel)
#
# It refuses a checkout with uncommitted changes, shows what will change and
# asks first. It never installs or restarts while the watchdog is capturing a
# recording (it waits until that is done): an open mission between
# recordings is fine, as everything captured so far is already on disk.
#
# Usage: ./update.sh [--yes] [--check]
#   --yes     don't ask before updating
#   --check   only say whether an update is available (exit 0: up to date,
#             10: an update is available)
set -euo pipefail

SERVICE="ros-fairy-watchdog"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# Everything is in main(), called on the last line: the update replaces this
# file, and bash reads a script as it runs, so the whole of it must be read
# before anything changes.
main() {
    local yes=no check=no
    for arg in "$@"; do
        case "$arg" in
            -y|--yes) yes=yes ;;
            --check) check=yes ;;
            -h|--help) sed -n '14,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
            *) echo "Unknown option: $arg (see --help)" >&2; exit 2 ;;
        esac
    done

    cd "$REPO_DIR"
    command -v git >/dev/null 2>&1 || die "git is required."
    git rev-parse --git-dir >/dev/null 2>&1 \
        || die "$REPO_DIR isn't a git checkout: update it by cloning again."

    local changed
    changed="$(git status --porcelain --untracked-files=no)"
    if [ -n "$changed" ]; then
        echo "This checkout has changes that aren't committed:" >&2
        echo "$changed" >&2
        die "Commit or discard them first (git stash keeps them aside)."
    fi

    # What to move to.
    local branch mode target remote
    branch="$(git symbolic-ref --short -q HEAD || true)"
    remote="$(git config "branch.${branch:-main}.remote" || echo origin)"
    echo "Fetching from $remote..."
    git fetch --quiet --tags "$remote" \
        || die "Couldn't fetch from $remote (no network?). Nothing was changed."
    if [ -z "$branch" ] || [ "$branch" = main ]; then
        mode=release
        target="$(git describe --tags --abbrev=0 "$remote/main" 2>/dev/null)" \
            || die "No release tag found on $remote/main."
        # Never back: a checkout already past the newest release (main with
        # local commits, or a detached commit after it) stays where it is.
        if ! git merge-base --is-ancestor HEAD "$target"; then
            git merge-base --is-ancestor "$target" HEAD \
                && { already "the release $target, or newer"; return; }
            die "${branch:-This checkout} has commits that aren't in the release $target; update it by hand."
        fi
    else
        mode=branch
        target="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null)" \
            || die "The branch $branch follows no remote branch: git branch -u $remote/$branch"
        git merge-base --is-ancestor HEAD "$target" \
            || die "$branch has commits that aren't in $target (or they diverged); update it by hand."
    fi

    local old new
    old="$(git rev-parse HEAD)"
    new="$(git rev-parse "$target^{commit}")"
    local installed
    installed="$(installed_commit)"

    if [ "$old" = "$new" ]; then
        if [ "$installed" = "$new" ]; then
            already "$(label "$new" "$mode")"
            return
        fi
        # The checkout moved but the install didn't finish (or never ran).
        echo "The checkout is at $(label "$new" "$mode"), but the installed"
        echo "package is ${installed:+from ${installed:0:7}}${installed:-from elsewhere}: installing it."
        [ "$check" = yes ] && exit 10
    else
        echo ""
        echo "Update: $(version_at "$old") ($(label "$old" "$mode")) -> $(version_at "$new") ($(label "$new" "$mode"))"
        local count
        count="$(git rev-list --count "$old..$new")"
        echo "$count new commit(s):"
        git log --oneline --no-decorate -n 15 "$old..$new" | sed 's/^/  /'
        [ "$count" -gt 15 ] && echo "  ... and $((count - 15)) more"
        [ "$check" = yes ] && exit 10
        if [ "$yes" != yes ]; then
            [ -t 0 ] || die "There's no terminal to ask on: run it with --yes."
            read -r -p "Update now? [Y/n] " answer || answer=n
            case "${answer:-y}" in
                [Yy]*) ;;
                *) echo "Nothing was changed."; return ;;
            esac
        fi
    fi

    wait_until_idle

    if [ "$old" != "$new" ]; then
        if [ "$mode" = release ] && [ -z "$branch" ]; then
            git checkout --quiet --detach "$new"
        else
            git merge --quiet --ff-only "$new"
        fi
        echo "The checkout is now at $(label "$new" "$mode")."
    fi

    # --no-deps: the optional tools were offered at the first install; doctor
    # lists any still missing.
    "$REPO_DIR/install.sh" --no-deps

    restart_watchdog

    echo ""
    if command -v ros2 >/dev/null 2>&1; then
        echo "Checking the robot with ros2 fairy doctor:"
        ros2 fairy doctor || true
    else
        echo "Source your ROS 2 setup.bash, then check with: ros2 fairy doctor"
    fi
}

die() { echo "$*" >&2; exit 1; }

already() {
    echo "Already up to date: $1, installed."
    [ "${check:-no}" = yes ] && exit 0
    return 0
}

# "0.1.0" for a release tag; "devel at ee9509d" for a commit.
label() {
    local commit="$1" mode="$2" tag
    tag="$(git describe --tags --exact-match "$commit" 2>/dev/null || true)"
    if [ "$mode" = release ] && [ -n "$tag" ]; then
        echo "$tag"
    else
        echo "${branch:-detached} at $(git rev-parse --short "$commit")"
    fi
}

version_at() {
    git show "$1:fairy/__init__.py" 2>/dev/null \
        | sed -n 's/^__version__ = "\(.*\)"/\1/p'
}

# The commit the installed package was built from (setup.py writes it into
# fairy/_build_info.py), or nothing. Run from / so this checkout isn't
# imported instead.
installed_commit() {
    (cd / && python3 -c 'from fairy import build_info
print(build_info.build_info().get("commit") or "")' 2>/dev/null) || true
}

service_active() {
    command -v systemctl >/dev/null 2>&1 \
        && systemctl is-active --quiet "$SERVICE" 2>/dev/null
}

# RECORDING or FINALISING from the running watchdog's status file; nothing
# when it is idle, stopped, or the file is stale.
watchdog_busy() {
    service_active || return 0
    (cd / && python3 - <<'EOF' 2>/dev/null) || true
import json
from fairy.utils import paths
from fairy.watchdog.recorder_scan import pid_alive
try:
    state = json.loads(paths.watchdog_state_path().read_text())
except (OSError, ValueError):
    raise SystemExit
# Read from /proc, not os.kill(): the watchdog runs as root, and signalling
# root's process from this account fails even while it runs. With the start
# time, a later process given the same pid isn't taken for it.
if not pid_alive(int(state.get("pid") or 0), state.get("proc_start")):
    raise SystemExit
if state.get("state") in ("RECORDING", "FINALISING"):
    print(state["state"])
EOF
}

# Installing replaces the files the watchdog loads, and a restart would cut a
# capture short: wait while it is busy. Between recordings everything it has
# captured is on disk, so the restart is safe then.
wait_until_idle() {
    local busy said=no
    while busy="$(watchdog_busy)" && [ -n "$busy" ]; do
        if [ "$said" = no ]; then
            if [ "$busy" = RECORDING ]; then
                echo "A recording is in progress: the update waits until it has"
                echo "ended and its capture is finished (Ctrl-C to stop; nothing"
                echo "has been changed yet)."
            else
                echo "The watchdog is finishing the capture of a recording: the"
                echo "update waits for it (at most 4 minutes; Ctrl-C to stop)."
            fi
            said=yes
        fi
        sleep 5
    done
    [ "$said" = yes ] && echo "Done: updating now."
    return 0
}

restart_watchdog() {
    if ! command -v systemctl >/dev/null 2>&1 \
            || ! systemctl cat "$SERVICE" >/dev/null 2>&1; then
        echo "(No watchdog service on this machine: nothing to restart.)"
        return 0
    fi
    if ! systemctl is-enabled --quiet "$SERVICE" 2>/dev/null \
            && ! service_active; then
        echo "(The watchdog service isn't enabled: not starting it.)"
        return 0
    fi
    echo "Restarting the watchdog so it runs the new code..."
    if [ "$(id -u)" -eq 0 ]; then
        systemctl restart "$SERVICE"
    elif command -v sudo >/dev/null 2>&1; then
        sudo systemctl restart "$SERVICE"
    else
        echo "Restart it as root: systemctl restart $SERVICE" >&2
        return 0
    fi
}

main "$@"
exit
