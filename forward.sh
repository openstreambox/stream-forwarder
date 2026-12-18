#!/bin/bash
# Reads one RTMP stream, for example a path of a media server, and sends it on over SRT.
#   MODE=off    does nothing
#   MODE=srt    sends to SRT_URL over one line, not re-encoded
#   MODE=srtla  sends to SRTLA_URL over all lines at once, not re-encoded
#   MODE=adapt  like srtla, but encoded again by belacoder, which lowers the bitrate while the lines are weak
# The main line is the address this container or host sends from anyway. ADDITIONAL_ADDRESSES has one address per
# further line.
# MOBLINK=on adds the connections of Moblink relays on the LAN to srtla and adapt while they are there.
set -u
: "${STREAM:?}" "${MODE:=}" "${SOURCE_URL:=}" "${SRTLA_URL:=}" "${SRT_URL:=}" "${MOBLINK:=off}"
: "${ADDITIONAL_ADDRESSES:=}" "${SECOND_ADDRESS:=}"
: "${LATENCY_MS:=2000}" "${LOCAL_PORT:=6000}" "${METRICS_PORT:=9099}"
export LOCAL_PORT METRICS_PORT
[ "$MODE" = adapt ] && LATENCY_MS=${ADAPT_LATENCY_MS:-$LATENCY_MS}
trap 'trap - TERM INT; kill 0; exit 0' TERM INT
# The files in /run/forwarder can hold the source URL. Only this user reads them.
umask 077
say() { echo "$(date -u +%FT%TZ) $*"; }

if [ "$MODE" = srt ]; then
  url=$SRT_URL url_field=${STREAM}_srt_url
else
  url=$SRTLA_URL url_field=${STREAM}_srtla_url
fi

number='(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])'
ipv4="^$number(\\.$number){3}$"

# Separated by commas or spaces. SECOND_ADDRESS is the old name and still counts while ADDITIONAL_ADDRESSES is empty.
addresses_field=${STREAM}_additional_addresses
list=$ADDITIONAL_ADDRESSES
if [ -z "$list" ] && [ -n "$SECOND_ADDRESS" ]; then
  list=$SECOND_ADDRESS addresses_field=${STREAM}_second_address
fi
[ "${list,,}" = none ] && list=
read -ra additional <<< "${list//,/ }"
bad_address=
for a in "${additional[@]}"; do
  [[ $a =~ $ipv4 ]] || bad_address=1
done

# wrong_host FIELD URL: says what can't be a host or a port in there, fails if both can
wrong_host() {
  [[ $2 =~ ^[a-z]+://([^:/?]+)(:([0-9]+))? ]]
  local host=${BASH_REMATCH[1]} port=$((10#${BASH_REMATCH[3]:-1935}))
  if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
    echo "the port in $1 has to be between 1 and 65535"
  elif [[ $host =~ ^[0-9.]+$ ]] && ! [[ $host =~ $ipv4 ]]; then
    echo "the host in $1 is not an IPv4 address"
  else
    return 1
  fi
}

# Says which setting the mode can't work with, never what is in it. Says nothing if all is well. The names are those of
# the deployment, <stream>_srtla_url is the SRTLA_URL of that stream.
wrong_setting() {
  local scheme=srt form='srt://host:port?options' passphrase
  # Receivers show their SRTLA address as srtla:// or srt://, both mean the same here.
  [ "$MODE" = srt ] || scheme='srt(la)?' form='srtla://host:port?options'
  case $MODE in
  off) return ;;
  srt | srtla | adapt) ;;
  *)
    echo "${STREAM}_mode has to be off, srt, srtla or adapt"
    return
    ;;
  esac
  if [ -z "$url" ] || [ "${url,,}" = none ]; then
    echo "$MODE needs an address in $url_field"
    return
  elif ! [[ $url =~ ^$scheme://[A-Za-z0-9._-]+:[0-9]{1,5}/?(\?.*)?$ ]]; then
    echo "$url_field has to look like $form"
    return
  fi
  # SRT counts the bytes of a passphrase, not its characters.
  local LC_ALL=C
  local opt bad_pbkeylen=
  if wrong_host "$url_field" "$url"; then
    return
  elif [[ $url == *\?* && ${url#*\?} =~ (^|\&)[^=\&]+(\&|$) ]]; then
    echo "the options in $url_field have to look like name=value&name=value, and no value can contain a &"
    return
  fi
  if [[ $url == *\?* ]]; then
    local -a _opts
    IFS='&' read -ra _opts <<< "${url#*\?}"
    for opt in "${_opts[@]}"; do
      case $opt in
      passphrase=*)
        passphrase=${opt#passphrase=}
        if [[ $passphrase == *[+%]* ]]; then
          # ffmpeg reads + as a space and leaves %xx as it is, other programs do it differently.
          echo "the passphrase in $url_field can't contain + or %"
          return
        elif [ ${#passphrase} -lt 10 ] || [ ${#passphrase} -gt 79 ]; then
          echo "the passphrase in $url_field has to have 10 to 79 characters"
          return
        fi
        ;;
      pbkeylen=*)
        [[ $opt =~ ^pbkeylen=(0|16|24|32)$ ]] || bad_pbkeylen=1
        ;;
      esac
    done
  fi
  if [ -n "$bad_pbkeylen" ]; then
    echo "pbkeylen in $url_field has to be 0, 16, 24 or 32"
  elif ! [[ $SOURCE_URL =~ ^rtmps?://[A-Za-z0-9._-]+(:[0-9]{1,5})?/[^[:space:][:cntrl:]]+$ ]]; then
    echo "${STREAM}_source_url has to look like rtmp://host:port/path, without spaces"
  elif wrong_host "${STREAM}_source_url" "$SOURCE_URL"; then
    return
  elif [ "$MODE" != srt ] && [ -n "$bad_address" ]; then
    echo "$addresses_field has to be IPv4 addresses, separated by commas, or none"
  fi
}

wrong=$(wrong_setting)
if [ "${1:-}" = check ]; then
  # So a deployment can ask before it replaces a running container.
  echo -n "${wrong:+$wrong$'\n'}"
  [ -z "$wrong" ]
  exit
fi
[ -n "$wrong" ] && : > /run/forwarder/wrong

if [ "$MOBLINK" = on ]; then
  # This container has two networks: the LAN (eth0) and a bridge to its own host (eth1). Docker publishes the metrics
  # port only if the bridge has the default route, but the stream has to leave over the LAN. So give the route to the
  # LAN and let only the answers of the metrics port take the bridge.
  read -r _ _ bridge _ <<< "$(ip route show default dev eth1)"
  read -r _ _ _ own _ <<< "$(ip -o -4 addr show dev eth1)"
  ip route replace default via "$LAN_GATEWAY" dev eth0
  ip route replace default via "$bridge" dev eth1 table 100
  ip rule add from "${own%/*}" lookup 100
  # The host itself, where the media server may run, is at the other end of the bridge.
  [[ $SOURCE_URL =~ ^([a-z]+://)(127\.0\.0\.1|localhost)([:/].*)$ ]] &&
    SOURCE_URL=${BASH_REMATCH[1]}$bridge${BASH_REMATCH[3]}
fi

while :; do
  metrics.py
  sleep 5
done &

if [ -n "$wrong" ]; then
  # Trying again can't help, the container has to be created again with another value.
  say "wrong setting, nothing is sent: $wrong"
  sleep infinity &
  wait $!
  exit 0
fi

# srt://host:port?options
rest=${url#*://}
address=${rest%%\?*}
address=${address%/}
host=${address%:*} port=${address##*:}
options=
passphrase=
streamid=
streamid_raw=
ffmpeg_streamid=()
belacoder_streamid=()
progress=()
# LATENCY_MS decides in every mode. ffmpeg would prefer a latency from the URL and read 2000 as 2 ms.
# A mode like listener in the URL would make ffmpeg wait for a call, but here the stream always calls the receiver.
# Decode streamid once here and pass it explicitly to ffmpeg (-srt_streamid) and belacoder (-s) so every mode sends the
# same bytes on the wire.
# The passphrase, the stream ID and the source URL stay out of the process list. ffmpeg and belacoder get placeholders
# like @@SECRET_PASSPHRASE@@, and secret-args.so puts the values from their environment in before they start.
if [[ $rest == *\?* ]]; then
  query=${rest#*\?}
  if [[ $query =~ (^|\&)(srt_)?streamid=([^\&]*) ]]; then
    streamid_raw=${BASH_REMATCH[3]}
    printf -v streamid '%b' "$(sed 's/\\/\\\\/g; s/+/ /g; s/%\([0-9A-Fa-f][0-9A-Fa-f]\)/\\x\1/g' <<< "$streamid_raw")"
  fi
  if [ -n "$streamid" ]; then
    ffmpeg_streamid=(-srt_streamid @@SECRET_STREAMID@@)
    belacoder_streamid=(-s @@SECRET_STREAMID@@)
  fi
  query=$(sed -E 's/(^|&)(mode|(rcv|peer)?latency|tsbpddelay|(srt_)?streamid)=[^&]*//g; s/^&//' <<< "$query")
  if [ -n "$query" ]; then
    IFS='&' read -ra _opts <<< "$query"
    for opt in "${_opts[@]}"; do
      if [[ $opt == passphrase=* ]]; then
        passphrase=${opt#passphrase=}
        opt=passphrase=@@SECRET_PASSPHRASE@@
      fi
      options+="&$opt"
    done
    options="?${options#&}"
  fi
fi

case $MODE in
off)
  say "switched off"
  sleep infinity &
  wait $!
  exit 0
  ;;
srt)
  target="srt://$address$options"
  progress=(-progress pipe:1 -stats_period 0.5)
  ;;
srtla | adapt)
  # ffmpeg or belacoder sends to srtla_send on this host, srtla_send splits the stream over the lines.
  target="srt://127.0.0.1:$LOCAL_PORT$options"
  # Every line has to send to the same address, so look a name up once. Moblink only takes an IPv4 address.
  last=
  until ip=$(getent ahostsv4 "$host" | awk '{ print $1; exit }') && [ -n "$ip" ] &&
    main=$(ip -4 route get "$ip" | grep -oP ' src \K\S+'); do
    [ -n "$last" ] || say "no IPv4 address or no route for the host in $url_field, trying again every 2 s"
    last=1
    sleep 2
  done
  # Each address once, written the way ip writes it (192.0.2.07 is 192.0.2.7), and not the main line again.
  lines=()
  for a in "${additional[@]}"; do
    IFS=. read -r b1 b2 b3 b4 <<< "$a"
    a=$((10#$b1)).$((10#$b2)).$((10#$b3)).$((10#$b4))
    if [ "$a" = "$main" ]; then
      say "$addresses_field has the address of the main line, going on without it there"
    elif [[ " ${lines[*]} " != *" $a "* ]]; then
      lines+=("$a")
    fi
  done
  if [ "$MOBLINK" = on ]; then
    # Docker doesn't know about these addresses. If someone answers there, taking it would cut them off.
    free=()
    for a in "${lines[@]}"; do
      for _ in 1 2 3; do
        echo > "/dev/udp/$a/9" || true
        sleep 1
      done 2> /dev/null
      if [[ $(ip neigh show "$a" dev eth0) == *lladdr* ]]; then
        say "$a in $addresses_field is already in use on the LAN, going on without that line"
      else
        ip addr add "$a/32" dev eth0
        free+=("$a")
      fi
    done
    lines=("${free[@]}")
  fi
  # One line per uplink: address and weight. The further lines hardly carry anything until the main line has trouble.
  printf '%s\n' "$main 10" "${lines[@]/%/ 1}" > /run/forwarder/uplinks.new
  cp /run/forwarder/uplinks.new /run/forwarder/fixed.new
  mv /run/forwarder/fixed.new /run/forwarder/fixed
  mv /run/forwarder/uplinks.new /run/forwarder/uplinks
  [ "$MOBLINK" = on ] && moblink.sh "$ip" "$port" &
  while :; do
    srtla_send --mode classic --listen-addr 127.0.0.1 --conn-timeout-ms 15000 --metrics-bind "127.0.0.1:$LOCAL_PORT" \
      "$LOCAL_PORT" "$ip" "$port" /run/forwarder/uplinks
    say "srtla_send ended ($?), starting it again"
    sleep 1
  done &
  # The receiver can move to another address. If it answers on no line and the name no longer leads to the address in
  # use, end the container. Docker starts it again, and all lines and relays go to the new address. Look twice, or a cut
  # of a few seconds would be enough.
  answers() { grep -qE '^stream_forwarder_(line_up.* 1|state 2)$' /run/forwarder/metrics; }
  while sleep 10; do
    answers && continue
    sleep 10
    addresses=$'\n'$(getent ahostsv4 "$host") || continue
    [[ $addresses == *$'\n'"$ip "* ]] && continue
    answers && continue
    say "the host in $url_field has another address now, starting again"
    kill $$
  done &
  ;;
esac

if [ "$MODE" = adapt ]; then
  printf '%s\n%s\n' "$((${MIN_KBPS:=1500} * 1000))" "$((${MAX_KBPS:=6000} * 1000))" > /run/forwarder/bitrate
  # GStreamer wants app/stream. A path of one part needs a slash at the very end, also behind ?user=…&pass=…
  source=$SOURCE_URL
  [[ ${source#*://*/} == */* ]] || source+=/
  # gst_parse_launch unescapes \ and " inside double quotes.
  source=${source//\\/\\\\}
  source=${source//\"/\\\"}
  # The video is encoded again, the sound goes through unchanged. Without sync=false the
  # time spent waiting at the start would stay in the stream as extra delay.
  queue="queue max-size-time=10000000000 max-size-buffers=1000 max-size-bytes=41943040"
  cat > /run/forwarder/pipeline << EOF
rtmp2src location="$source" ! flvdemux name=demux
demux.video ! $queue ! h264parse ! avdec_h264 ! videorate ! video/x-raw,framerate=${FPS:=60}/1 ! queue !
x264enc speed-preset=${PRESET:=superfast} key-int-max=$((FPS * 2)) name=venc_kbps ! h264parse config-interval=-1 ! $queue ! mux.
demux.audio ! $queue ! aacparse ! mux.
mpegtsmux name=mux ! appsink name=appsink sync=false
EOF
fi

# The container can't reach its own host over the LAN. If the source is on the LAN, go there over the bridge. The host
# passes it on if that is another machine.
route_to_source() {
  local ip route
  [[ $SOURCE_URL =~ ://([^:/]+) ]]
  ip=$(getent ahostsv4 "${BASH_REMATCH[1]}" | awk '{ print $1; exit }')
  route=$(ip -4 route get "${ip:-127.0.0.1}")
  [[ $route != *" dev eth0 "* || $route == *" via "* ]] || ip route replace "$ip" via "$bridge" dev eth1
}

# Error output can repeat what the placeholders stand for. hide replaces it with *** before it is written anywhere.
hide() {
  local query=
  [[ $SOURCE_URL == *\?* ]] && query=${SOURCE_URL#*\?}
  SECRET_1=$SOURCE_URL SECRET_2=$query SECRET_3=$passphrase SECRET_4=$streamid SECRET_5=$streamid_raw LC_ALL=C awk '
    BEGIN { for (i = 1; i <= 5; i++) if (ENVIRON["SECRET_" i] != "") secret[++n] = ENVIRON["SECRET_" i] }
    {
      line = $0
      for (i = 1; i <= n; i++) {
        out = ""
        while (at = index(line, secret[i])) {
          out = out substr(line, 1, at - 1) "***"
          line = substr(line, at + length(secret[i]))
        }
        line = out line
      }
      print line
      fflush()
    }'
}

run() {
  [ "$MOBLINK" = on ] && route_to_source
  if [ "$MODE" = adapt ]; then
    # The encoder starts here. belacoder writes every change to the same file, for metrics.py.
    echo "$((MAX_KBPS * 1000))" > /run/forwarder/encoder.new &&
      mv /run/forwarder/encoder.new /run/forwarder/encoder
    # belacoder reads the passphrase from SRT_PASSPHRASE itself. run is a subshell, the export ends with it.
    [ -n "$passphrase" ] && export SRT_PASSPHRASE=$passphrase
    SECRET_STREAMID=$streamid LD_PRELOAD=/usr/local/lib/secret-args.so \
      belacoder /run/forwarder/pipeline 127.0.0.1 "$LOCAL_PORT" -l "$LATENCY_MS" -b /run/forwarder/bitrate \
      "${belacoder_streamid[@]}"
  else
    SECRET_PASSPHRASE=$passphrase SECRET_STREAMID=$streamid SECRET_SOURCE_URL=$SOURCE_URL \
      LD_PRELOAD=/usr/local/lib/secret-args.so \
      ffmpeg -nostdin -hide_banner -loglevel error -rw_timeout 5000000 -analyzeduration 5000000 \
      -i @@SECRET_SOURCE_URL@@ -map 0:v:0 -map '0:a?' -c copy -muxdelay 0 -muxpreload 0 -flush_packets 1 \
      -latency "$((LATENCY_MS * 1000))" -pkt_size 1316 "${ffmpeg_streamid[@]}" "${progress[@]}" -f mpegts "$target" |
      while IFS='=' read -r key value; do
        # How much went out, for metrics.py. Read while it is empty, it would look like a new start.
        [ "$key" = total_size ] && echo "$value" > /run/forwarder/sent.new &&
          mv /run/forwarder/sent.new /run/forwarder/sent
      done
  fi
}

say "forwarding with $MODE, ${LATENCY_MS} ms SRT latency"
last=
while :; do
  start=$SECONDS
  { run 2>&1 >&3 3>&- | hide > /run/forwarder/run.log; } 3>&1 &
  wait $!
  ran=$((SECONDS - start))
  # One line per change. Lines with a URL are left out because a URL can hold a password.
  why=$(grep -v '://' /run/forwarder/run.log | tail -n 1 | sed 's/ @ 0x[0-9a-f]*//' | cut -c1-200)
  if [ "$ran" -ge 10 ] || [ "$why" != "$last" ]; then
    say "stopped after $ran s: ${why:-no stream from the source}. Trying again every 2 s"
  fi
  last=$why
  sleep 2
done
