#!/bin/bash
# 1080p60 at the stream's MAX_KBPS with a keyframe every 2 s, without B-frames so WebRTC can also play it.
# Pass a publish URL as the first argument (or PUBLISH_URL) when the media server requires a publisher login,
# so the forwarder's SOURCE_URL can stay read-only.
set -euo pipefail
shopt -s inherit_errexit
target=${1:-${PUBLISH_URL:-${SOURCE_URL:?pass a publish URL or set PUBLISH_URL/SOURCE_URL}}}
rate=${MAX_KBPS:-6000}k
# The URL can hold a password. secret-args.so puts it in once ffmpeg runs, so the process list shows a placeholder,
# and hide takes it out of the error output.
# shellcheck source=hide.sh
. /usr/local/lib/hide.sh
trap 'trap - TERM INT; kill 0; exit 0' TERM INT
SECRET_TARGET=$target LD_PRELOAD=/usr/local/lib/secret-args.so ffmpeg -nostdin -hide_banner -loglevel error \
  -re -f lavfi -i testsrc2=size=1920x1080:rate=60 \
  -re -f lavfi -i sine=frequency=440:sample_rate=48000:beep_factor=4 \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p -bf 0 -g 120 -keyint_min 120 -sc_threshold 0 \
  -b:v "$rate" -maxrate "$rate" -bufsize "$rate" \
  -c:a aac -b:a 160k \
  -f flv @@SECRET_TARGET@@ 2>&1 | hide "$target" &
wait $!
