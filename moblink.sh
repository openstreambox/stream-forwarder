#!/bin/bash
# Lets Moblink relays on the LAN lend their connections to srtla_send. Started by forward.sh when MOBLINK=on.
# usage: moblink.sh receiver_ip receiver_port
# Needs NET_ADMIN and /dev/net/tun, and a network of its own: every relay gets a tunnel and an `ip rule` in here.
set -u
: "${MOBLINK_PASSWORD:?}" "${MOBLINK_PORT:=7777}" "${MOBLINK_WEIGHT:=1}" "${STREAM:?}"
run=/run/forwarder
say() { echo "$(date -u +%FT%TZ) moblink: $*"; }

while :; do
  # Left behind if the streamer was killed
  ip rule | awk '$2 == "from" && $5 > 300 && $5 < 600 { print $5 }' | while read -r t; do ip rule del lookup "$t"; done
  moblink-streamer --name="$STREAM" --id="$STREAM" --password="$MOBLINK_PASSWORD" --no-log-timestamps \
    --websocket-server-port="$MOBLINK_PORT" --destination-address="$1" --destination-port="$2" 2>&1 |
    grep --line-buffered -E 'Tunnel (created|destroyed)|WebSocket server|rror|wrong' |
    grep --line-buffered -vE 'FIB table|Relay error' |
    sed -uE 's/^\[([A-Z]+) +[a-z_:]+\] //' |
    while read -r l; do say "$l"; done
  say "streamer ended, starting it again"
  sleep 1
done &

# srtla_send reads its address list again on SIGHUP. The fixed lines stay first, the relays follow. The first round
# always writes the list: a helper that ended can have left relays in it whose tunnels went with its streamer.
# Both lists go in whole or not at all: a list cut short, on a full /run for one, would leave srtla_send without its
# lines at its next start. The one in use then stays, and the next round tries again.
write_lists() {
  local fixed a
  fixed=$(cat $run/fixed) || return
  {
    printf '%s\n' "$fixed" || return
    while read -r a _; do
      if [ -n "$a" ]; then printf '%s %s\n' "$a" "$MOBLINK_WEIGHT" || return; fi
    done <<< "$1"
  } > $run/uplinks.new && printf '%s\n' "$1" > $run/relays.new &&
    mv $run/relays.new $run/relays && mv $run/uplinks.new $run/uplinks
}
last=- failed=
while sleep 0.5; do
  rules=$(ip rule)
  relays=$(ip -o -4 addr show up | awk '$2 ~ /^mob[0-9]+-/ { sub("/.*", "", $4); print $4, $2 }' | sort |
    while read -r a n; do [[ $rules == *"from $a lookup"* ]] && echo "$a $n"; done)
  # After a failure one of the two lists can be new and the other old: write them again even if nothing changed since
  [ "$relays" = "$last" ] && [ -z "$failed" ] && continue
  if ! write_lists "$relays"; then
    rm -f $run/uplinks.new $run/relays.new
    [ -n "$failed" ] || say "could not write the relay list, trying again"
    failed=1
    continue
  fi
  failed=
  pkill -HUP -x srtla_send
  say "relays in use: $(tr '\n' ',' <<< "${relays:-none}")"
  last=$relays
done
