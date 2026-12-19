#!/bin/bash
# Builds the image from a copy of this checkout made with umask 077, where every file is 0600, and checks that the user
# of the image can still read all of its own files. Without --chmod in the Dockerfile they would keep that mode.
# usage: tests/modes.sh
set -euo pipefail
shopt -s inherit_errexit
here=$(cd "$(dirname "$0")/.." && pwd)
image=stream-forwarder-modes:$$
work=$(mktemp -d)
trap 'docker image rm "$image" > /dev/null 2>&1 || true; rm -rf "$work"' EXIT
fail() { echo "FAIL: $*" >&2 && exit 1; }

(umask 077 && cd "$here" && git ls-files -z --cached --others --exclude-standard |
  xargs -0 cp --parents --no-dereference -t "$work")
[ "$(stat -c %a "$work/reports.py")" = 600 ] || fail "the copy did not get mode 600"
docker build --quiet --tag "$image" "$work" > /dev/null
paths=(/usr/local/bin /usr/local/lib /usr/share/doc/stream-forwarder /etc/dpkg/dpkg.cfg.d/stream-forwarder)
unreadable=$(docker run --rm --network none --entrypoint find "$image" "${paths[@]}" \
  \( -type f ! -perm -o=r \) -o \( -type d ! -perm -o=rx \))
[ -z "$unreadable" ] || fail "not readable for everyone after a build with umask 077: ${unreadable//$'\n'/ }"
echo "ok: modes with umask 077"
