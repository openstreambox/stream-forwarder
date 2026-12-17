#!/bin/bash
# 1080p60 at the stream's MAX_KBPS with a keyframe every 2 s, without B-frames so WebRTC can also play it.
# Pass a publish URL as the first argument (or PUBLISH_URL) when the media server requires a publisher login,
# so the forwarder's SOURCE_URL can stay read-only.
set -euo pipefail
target=${1:-${PUBLISH_URL:-${SOURCE_URL:?pass a publish URL or set PUBLISH_URL/SOURCE_URL}}}
rate=${MAX_KBPS:-6000}k
exec ffmpeg -nostdin -hide_banner -loglevel error \
  -re -f lavfi -i testsrc2=size=1920x1080:rate=60 \
  -re -f lavfi -i sine=frequency=440:sample_rate=48000:beep_factor=4 \
  -c:v libx264 -preset veryfast -pix_fmt yuv420p -bf 0 -g 120 -keyint_min 120 -sc_threshold 0 \
  -b:v "$rate" -maxrate "$rate" -bufsize "$rate" \
  -c:a aac -b:a 160k \
  -f flv "$target"
