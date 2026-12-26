#!/bin/bash
# Reads one RTMP stream, for example a path of a media server, and sends it on over SRT.
#   MODE=off    does nothing
#   MODE=srt    sends to SRT_URL over one line, not re-encoded
#   MODE=srtla  sends to SRTLA_URL over all lines at once, not re-encoded
#   MODE=adapt  like srtla, but encoded again by belacoder, which lowers the bitrate while the lines are weak
# The main line is the address this container or host sends from anyway. ADDITIONAL_ADDRESSES has one entry per
# further line: its address, optionally a name and a weight.
# MOBLINK=on adds the connections of Moblink relays on the LAN to srtla and adapt while they are there.
set -u
: "${STREAM:?}" "${MODE:=}" "${SOURCE_URL:=}" "${SRTLA_URL:=}" "${SRT_URL:=}" "${MOBLINK:=off}"
: "${ADDITIONAL_ADDRESSES:=}" "${SECOND_ADDRESS:=}"
: "${LATENCY_MS:=2000}" "${SOURCE_TIMEOUT_MS:=5000}" "${LOCAL_PORT:=6000}" "${METRICS_PORT:=9099}"
: "${MAX_KBPS:=6000}" "${MIN_KBPS:=1500}" "${FPS:=60}" "${PRESET:=superfast}"
: "${MOBLINK_PASSWORD:=}" "${MOBLINK_PORT:=7777}" "${MOBLINK_WEIGHT:=1}" "${LAN_GATEWAY:=}"
export LOCAL_PORT METRICS_PORT
# Only the metrics process needs the optional read token.
export -n STREAM_STATUS_TOKEN
latency_field=LATENCY_MS
[ "$MODE" = adapt ] && [ -n "${ADAPT_LATENCY_MS:-}" ] && LATENCY_MS=$ADAPT_LATENCY_MS latency_field=ADAPT_LATENCY_MS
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

# Entries separated by commas, each "address [name] [weight]". An address also starts a new entry, so lists of bare
# addresses separated by spaces still work. SECOND_ADDRESS is the old name and still counts while ADDITIONAL_ADDRESSES
# is empty.
addresses_field=${STREAM}_additional_addresses
list=$ADDITIONAL_ADDRESSES
if [ -z "$list" ] && [ -n "$SECOND_ADDRESS" ]; then
  list=$SECOND_ADDRESS addresses_field=${STREAM}_second_address
fi
[ "${list,,}" = none ] && list=
additional=() names=() weights=()
# wrong_lines: says what is wrong with the list, never what is in it. Fills additional, names and weights.
wrong_lines() {
  local chunk token n=0 field taken=' main second '
  local -a chunks tokens
  # read takes only the first line, so a value over several lines could hide a wrong entry.
  if [[ $list == *$'\n'* ]]; then
    echo "$addresses_field has to be on one line"
    return
  fi
  IFS=, read -ra chunks <<< "$list"
  for chunk in "${chunks[@]}"; do
    read -ra tokens <<< "$chunk"
    field=
    for token in "${tokens[@]}"; do
      if [[ $token =~ $ipv4 ]]; then
        n=$((n + 1)) field=name
        additional+=("$token") names+=("") weights+=(1)
      elif [ -z "$field" ]; then
        echo "entry $((n + 1)) in $addresses_field has to start with an IPv4 address"
        return
      elif [[ $token =~ ^[0-9.+-]+$ ]] && [ "$field" != none ]; then
        if ! [[ $token =~ ^([1-9]|10)$ ]]; then
          echo "the weight of entry $n in $addresses_field has to be a whole number from 1 to 10"
          return
        fi
        weights[-1]=$token field=none
      elif [ "$field" != name ]; then
        echo "entry $n in $addresses_field has to look like: address name weight"
        return
      elif ! [[ $token =~ ^[A-Za-z0-9._-]{1,32}$ && $token == *[A-Za-z]* ]]; then
        echo "the name of entry $n in $addresses_field has to have 1 to 32 letters, digits, dots, underscores or" \
          "hyphens, at least one of them a letter"
        return
      elif [[ $taken == *" ${token,,} "* ]]; then
        echo "the name of entry $n in $addresses_field is taken: every name only once, and not main or second"
        return
      else
        names[-1]=$token field=weight taken+="${token,,} "
      fi
    done
  done
}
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

# whole VALUE MIN MAX: whether it is a whole number in that range, written without a sign or leading zeros
whole() { [[ $1 =~ ^(0|[1-9][0-9]{0,6})$ ]] && [ "$1" -ge "$2" ] && [ "$1" -le "$3" ]; }
# wrong_number FIELD MIN MAX: says what the field has to be, fails if it is that
wrong_number() {
  whole "${!1}" "$2" "$3" && return 1
  echo "$1 has to be a whole number from $2 to $3"
}

# The settings that belong to one host and not to one address: ports, and what Moblink needs. srt opens neither the
# port of srtla_send nor that of the relays, so it only needs the route over the LAN.
wrong_host_setting() {
  if [ "$MODE" != srt ]; then
    wrong_number LOCAL_PORT 1 65535 && return
    if [ "$METRICS_PORT" = "$LOCAL_PORT" ]; then
      echo "LOCAL_PORT and METRICS_PORT have to be different"
      return
    fi
  fi
  if [ "$MOBLINK" = off ]; then
    return
  elif [ "$MOBLINK" != on ]; then
    echo "MOBLINK has to be on or off"
  elif ! [[ $LAN_GATEWAY =~ $ipv4 ]]; then
    echo "MOBLINK=on needs an IPv4 address in LAN_GATEWAY"
  elif [ "$MODE" = srt ]; then
    return
  elif [ -z "$MOBLINK_PASSWORD" ]; then
    echo "MOBLINK=on needs a MOBLINK_PASSWORD"
  elif wrong_number MOBLINK_PORT 1 65535 || wrong_number MOBLINK_WEIGHT 1 10; then
    return
  elif [ "$MOBLINK_PORT" = "$METRICS_PORT" ] || [ "$MOBLINK_PORT" = "$LOCAL_PORT" ]; then
    echo "MOBLINK_PORT has to be different from LOCAL_PORT and METRICS_PORT"
  fi
}

# What adapt gives to belacoder and x264. The limits are those of belacoder.
wrong_encoder_setting() {
  wrong_number MAX_KBPS 300 30000 && return
  wrong_number MIN_KBPS 300 30000 && return
  if [ "$MIN_KBPS" -gt "$MAX_KBPS" ]; then
    echo "MIN_KBPS can't be higher than MAX_KBPS"
  elif wrong_number FPS 1 240; then
    return
  elif ! [[ $PRESET =~ ^(ultrafast|superfast|veryfast|faster|fast|medium|slow|slower|veryslow|placebo)$ ]]; then
    echo "PRESET has to be an x264 preset from ultrafast to placebo"
  fi
}

# Says which setting the mode can't work with, never what is in it. Says nothing if all is well. The names are those of
# the deployment, <stream>_srtla_url is the SRTLA_URL of that stream.
wrong_setting() {
  local scheme=srt form='srt://host:port?options' passphrase wrong
  # SRT counts the bytes of a passphrase, not its characters.
  local LC_ALL=C
  # Also needed in off, for the metrics
  wrong_number METRICS_PORT 1 65535 && return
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
  wrong=$(wrong_host_setting)
  if [ -n "$wrong" ]; then
    echo "$wrong"
    return
  fi
  if [ -z "$url" ] || [ "${url,,}" = none ]; then
    echo "$MODE needs an address in $url_field"
    return
  elif ! [[ $url =~ ^$scheme://[A-Za-z0-9._-]+:[0-9]{1,5}/?(\?.*)?$ ]]; then
    echo "$url_field has to look like $form"
    return
  fi
  local opt name bad_pbkeylen=
  if [[ $url == *[[:cntrl:]]* ]]; then
    # A line break at the end is easily copied along. Programs would send it or cut the value off there.
    echo "$url_field can't contain line breaks, tabs or other control characters"
    return
  elif wrong_host "$url_field" "$url"; then
    return
  elif [[ $url == *\?* && ${url#*\?} =~ (^|\&)[^=\&]+(\&|$) ]]; then
    echo "the options in $url_field have to look like name=value&name=value, and no value can contain a &"
    return
  fi
  if [[ $url == *\?* ]]; then
    local -a _opts
    IFS='&' read -ra _opts <<< "${url#*\?}"
    for opt in "${_opts[@]}"; do
      name=${opt%%=*}
      if [[ ${name,,} =~ ^(passphrase|pbkeylen|(srt_)?streamid)$ && $name != "${name,,}" ]]; then
        # ffmpeg ignores names it doesn't know. The stream would go out without its passphrase.
        echo "${name,,} in $url_field has to be written in lowercase"
        return
      fi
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
        elif [[ $passphrase == [[:space:]]* || $passphrase == *[[:space:]] ]]; then
          echo "the passphrase in $url_field can't start or end with a space"
          return
        fi
        ;;
      streamid=* | srt_streamid=*)
        # %xx is one byte of the ID
        opt=${opt#*=}
        if [[ $opt =~ %([01][0-9A-Fa-f]|7[Ff]) ]]; then
          echo "the stream ID in $url_field can't contain control characters"
          return
        fi
        opt=${opt//%[0-9A-Fa-f][0-9A-Fa-f]/x}
        if [ ${#opt} -gt 512 ]; then
          echo "the stream ID in $url_field can't have more than 512 characters"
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
  fi
  # belacoder takes no other latency, ffmpeg and SRT more than makes sense.
  if [ "$MODE" = adapt ]; then
    whole "$LATENCY_MS" 100 10000 || wrong="$latency_field has to be a whole number from 100 to 10000"
    wrong=${wrong:-$(wrong_encoder_setting)}
  elif ! whole "$LATENCY_MS" 0 120000; then
    wrong="$latency_field has to be a whole number from 0 to 120000"
  else
    wrong=$(wrong_number SOURCE_TIMEOUT_MS 1000 60000)
  fi
  if [ -n "$wrong" ]; then
    echo "$wrong"
  elif [ "$MODE" != srt ]; then
    wrong_lines
  fi
}

wrong=$(wrong_setting)
if [ "${1:-}" = check ]; then
  # So a deployment can ask before it replaces a running container.
  echo -n "${wrong:+$wrong$'\n'}"
  [ -z "$wrong" ] && STREAM_STATUS_TOKEN=${STREAM_STATUS_TOKEN:-} metrics.py check
  exit
fi
[ -n "$wrong" ] && : > /run/forwarder/wrong

# With a wrong setting or in off nothing is sent, so the routes can stay as Docker made them.
if [ "$MOBLINK" = on ] && [ -z "$wrong" ] && [ "$MODE" != off ]; then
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
  STREAM_STATUS_TOKEN=${STREAM_STATUS_TOKEN:-} metrics.py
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

# Docker gives this container a new MAC address whenever it is created. The gateway keeps the old one for a further
# address and answers into the void for about 15 s. A question about the gateway itself, asked from that address, tells
# everyone on the LAN the new one. That needs no rights beyond NET_ADMIN, unlike arping.
announce() {
  ip neigh del "$LAN_GATEWAY" dev eth0
  ip route replace "$LAN_GATEWAY" dev eth0 src "$1"
  echo > "/dev/udp/$LAN_GATEWAY/9"
  ip route del "$LAN_GATEWAY" dev eth0
} 2> /dev/null

# One line per uplink: address and weight. srtla_send skips a line with more, so the names go to a file of their own, for
# metrics.py. srtla_send reads its list last, and only a whole one. A further line that stood in as the main line comes
# last once the main line has an address of its own.
write_lines() {
  local i list="$main 10" given=("" "${line_names[@]}")
  for i in "${!lines[@]}"; do list+=$'\n'"${lines[i]} ${line_weights[i]}"; done
  if [ -n "$main_entry" ] && [ "$main_entry" != "$main" ]; then
    list+=$'\n'"$main_entry $main_weight" given+=("$main_name")
  fi
  printf '%s\n' "${given[@]}" > /run/forwarder/names.new &&
    printf '%s\n' "$list" > /run/forwarder/fixed.new &&
    printf '%s\n' "$list" > /run/forwarder/uplinks.new &&
    mv /run/forwarder/names.new /run/forwarder/names &&
    mv /run/forwarder/fixed.new /run/forwarder/fixed &&
    mv /run/forwarder/uplinks.new /run/forwarder/uplinks
}

# srtla_send keeps the addresses it started with, and leaves out one that isn't there yet. After a power cut DHCP can be
# slower than this container, and it can give the main line another address at any time. So see where the route goes and
# let srtla_send look again while a line is down.
follow_lines() {
  local now held before=$main
  now=$(ip -4 route get "$ip" 2> /dev/null | grep -oP ' src \K\S+')
  # While the main line is down, the route can lead over a further line. And taking away an address that may still work
  # would cut the stream. So it has to be gone from this host, unless it stays as a further line. That goes for the way
  # back to an earlier address too: line_up 0 can be a missing answer, so it doesn't show that an address is dead.
  if [ -n "$now" ] && [ "$now" != "$main" ] && [[ " ${lines[*]} $main_entry " != *" $now "* ]] &&
    held=$(ip -4 -o addr show) &&
    { [ "$main" = "$main_entry" ] || [[ $held != *" inet $main"[/\ ]* ]]; }; then
    main=$now
  fi
  if [ "$main" != "$before" ] || [ -n "$unwritten" ]; then
    unwritten=1
    # srtla_send still has the address before. The next look starts from there again.
    if ! write_lines; then
      main=$before
      return
    fi
    unwritten=
    [ "$main" != "$before" ] || return
    say "the main line has the address $main now"
  elif ! grep -q '^stream_forwarder_line_up.* 0$' /run/forwarder/metrics; then
    return
  fi
  pkill -HUP -x srtla_send
}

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
  # Local progress for suspected-stall reporting only; UDP drops updates instead of blocking ffmpeg.
  [ "$MODE" = srtla ] && progress=(-progress "udp://127.0.0.1:$METRICS_PORT" -stats_period 0.5)
  # Every line has to send to the same address, so look a name up once. Moblink only takes an IPv4 address.
  last=
  until ip=$(getent ahostsv4 "$host" | awk '{ print $1; exit }') && [ -n "$ip" ] &&
    main=$(ip -4 route get "$ip" | grep -oP ' src \K\S+'); do
    [ -n "$last" ] || say "no IPv4 address or no route for the host in $url_field, trying again every 2 s"
    last=1
    sleep 2
  done
  # Each address once, written the way ip writes it (192.0.2.07 is 192.0.2.7), and not the main line again.
  wrong_lines > /dev/null
  lines=() line_names=() line_weights=() skipped=() main_entry='' unwritten=''
  for i in "${!additional[@]}"; do
    IFS=. read -r b1 b2 b3 b4 <<< "${additional[i]}"
    a=$((10#$b1)).$((10#$b2)).$((10#$b3)).$((10#$b4))
    shown="${names[i]:+${names[i]} ($a)}"
    shown=${shown:-$a in $addresses_field}
    if [ "$a" = "$main" ]; then
      say "$shown has the address of the main line, going on without it there"
      [ -n "$main_entry" ] || main_entry=$a main_name=${names[i]} main_weight=${weights[i]}
    elif [[ " ${lines[*]} " == *" $a "* ]]; then
      say "$shown is listed twice, going on with its first entry"
    else
      lines+=("$a") line_names+=("${names[i]}") line_weights+=("${weights[i]}")
    fi
  done
  if [ "$MOBLINK" = on ]; then
    # Docker doesn't know about these addresses. If someone answers there, taking it would cut them off.
    free=() free_names=() free_weights=()
    for i in "${!lines[@]}"; do
      a=${lines[i]}
      for _ in 1 2 3; do
        echo > "/dev/udp/$a/9" || true
        sleep 1
      done 2> /dev/null
      if [[ $(ip neigh show "$a" dev eth0) == *lladdr* ]]; then
        shown="${line_names[i]:+${line_names[i]} ($a)}"
        say "${shown:-$a in $addresses_field} is already in use on the LAN, going on without that line"
        skipped+=("$a ${line_names[i]}")
      else
        ip addr add "$a/32" dev eth0
        announce "$a"
        free+=("$a") free_names+=("${line_names[i]}") free_weights+=("${line_weights[i]}")
      fi
    done
    lines=("${free[@]}") line_names=("${free_names[@]}") line_weights=("${free_weights[@]}")
  fi
  # Lines that were left out still count as down, or monitoring would not miss them
  printf '%s\n' "${skipped[@]}" > /run/forwarder/skipped.new
  mv /run/forwarder/skipped.new /run/forwarder/skipped
  # So the addresses in the messages of srtla_send can be told apart by name
  shown="main $main weight 10"
  for i in "${!lines[@]}"; do
    name=${line_names[i]}
    if [ -z "$name" ]; then
      name="line $((i + 2))"
      [ "$i" = 0 ] && name=second
    fi
    shown+=", $name ${lines[i]} weight ${line_weights[i]}"
  done
  say "lines: $shown"
  # With the usual weights the further lines hardly carry anything until the main line has trouble.
  until write_lines; do sleep 1; done
  if [ "$MOBLINK" = on ]; then
    while :; do
      moblink.sh "$ip" "$port"
      say "moblink.sh ended ($?), starting it again"
      # Its streamer can still be there and would keep the port. Process names are cut to 15 characters.
      pkill -f '/moblink\.sh '
      pkill -x moblink-streame
      sleep 1
    done &
  fi
  while :; do
    srtla_send --mode classic --listen-addr 127.0.0.1 --conn-timeout-ms 15000 --metrics-bind "127.0.0.1:$LOCAL_PORT" \
      "$LOCAL_PORT" "$ip" "$port" /run/forwarder/uplinks
    say "srtla_send ended ($?), starting it again"
    sleep 1
  done &
  # With Moblink the addresses are those Docker and this script gave to the container, and they stay.
  if [ "$MOBLINK" != on ]; then
    while sleep 10; do follow_lines; done &
  fi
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
  printf '%s\n%s\n' "$((MIN_KBPS * 1000))" "$((MAX_KBPS * 1000))" > /run/forwarder/bitrate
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
demux.video ! $queue ! h264parse ! avdec_h264 ! videorate ! video/x-raw,framerate=$FPS/1 ! queue !
x264enc speed-preset=$PRESET key-int-max=$((FPS * 2)) name=venc_kbps ! h264parse config-interval=-1 ! $queue ! mux.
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

# Output can repeat what the placeholders stand for. hide replaces it with *** before it is written anywhere.
# shellcheck source=hide.sh
. /usr/local/lib/hide.sh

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
    # The times of the source fall back at some point, those of OBS to 0 after 24.9 days. With flv, ffmpeg would then
    # send B-frame video without any times until it starts again. With live_flv it goes on where it was. Its threshold
    # is the one of flv here, 30 hours, so that a pause of the sound alone doesn't move the picture.
    SECRET_PASSPHRASE=$passphrase SECRET_STREAMID=$streamid SECRET_SOURCE_URL=$SOURCE_URL \
      LD_PRELOAD=/usr/local/lib/secret-args.so \
      ffmpeg -nostdin -hide_banner -loglevel error -rw_timeout "$((SOURCE_TIMEOUT_MS * 1000))" \
      -analyzeduration 5000000 -f live_flv -dts_delta_threshold 108000 -i @@SECRET_SOURCE_URL@@ \
      -map 0:v:0 -map '0:a?' -c copy -muxdelay 0 -muxpreload 0 \
      -flush_packets 1 -latency "$((LATENCY_MS * 1000))" -pkt_size 1316 "${ffmpeg_streamid[@]}" "${progress[@]}" \
      -f mpegts "$target" |
      while IFS='=' read -r key value; do
        # How much went out, for metrics.py. Read while it is empty, it would look like a new start.
        [ "$key" = total_size ] && echo "$value" > /run/forwarder/sent.new &&
          mv /run/forwarder/sent.new /run/forwarder/sent
      done
  fi
}

# Copies its input to run.log and starts that file again every 1000 lines. ffmpeg can complain about every packet for
# hours, and a full /run/forwarder would end the metrics and keep new relays out.
keep_log() {
  awk -v log_file=/run/forwarder/run.log '
    BEGIN { printf "" > log_file }
    NR % 1000 == 0 { close(log_file); printf "" > log_file }
    { print substr($0, 1, 1000) > log_file; fflush(log_file) }'
}

say "forwarding with $MODE, ${LATENCY_MS} ms SRT latency"
last=
while :; do
  start=$SECONDS
  # Errors go to run.log, the rest to docker logs, both through hide.
  { { run 2>&1 >&3 3>&- | hide "$SOURCE_URL" "$passphrase" "$streamid" "$streamid_raw" | keep_log; } 3>&1 |
    hide "$SOURCE_URL" "$passphrase" "$streamid" "$streamid_raw"; } &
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
