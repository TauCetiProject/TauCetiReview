#!/usr/bin/env bash
# Release check for a Claude Code version, before the pin in .github/workflows/review.yml and
# shadow-review.yml (and TauCetiWorker's Docker image) may move to it. Runs the native fixture
# against a local fake API, with no paid calls, for both transports, with the CLI's tool-turn
# breakpoint flag off and on, and with a fake model that acknowledges as asked, adds prose, or
# calls a tool first, and with an acknowledgement request the API refuses; and once with Sonnet
# launched at an effort it lacks.
#
# Usage: tests/claude_release_check.sh /path/to/claude [python]
set -euo pipefail
claude=${1:?usage: $0 /path/to/claude [python]}
python=${2:-python3}
here=$(cd "$(dirname "$0")" && pwd)
report=$(mktemp -d)
trap 'rm -rf "$report"' EXIT
status=0
run() {
    local name=$1; shift
    if "$python" "$here/native_cache_breakpoints.py" --claude "$claude" --report "$report/$name.json" "$@" >/dev/null 2>"$report/$name.err"; then
        echo "pass  $name"
    else
        echo "FAIL  $name"; tail -3 "$report/$name.err"; status=1
    fi
}
for flag in off on; do
    pin=(); [ "$flag" = on ] && pin=(--fork-cache-pin)
    for ack in obey prose tool fail; do
        run "two-turn-$ack-flag-$flag" --transport two-turn --acknowledgement "$ack" "${pin[@]}"
    done
    run "single-turn-flag-$flag" --transport single-turn "${pin[@]}"
    run "two-turn-subscription-flag-$flag" --transport two-turn --auth-mode subscription "${pin[@]}"
done
# A level the model lacks: 2.1.332 takes it and sends `high`, saying nothing, so the published
# label must say only what was requested. The report's sent_effort shows what reached the API.
run "sonnet-xhigh" --transport two-turn --model claude-sonnet-4-6 --effort xhigh
exit $status
