# shellcheck shell=bash
# hide URL [VALUE...]: copies its input to its output with *** in place of the URL, its query, the password values in
# there (decoded too), the password before the @, and every further VALUE. Run it in a pipeline, so the exports below
# end with it.
hide() {
  local secrets=("$1") query pair key value n=0
  if [[ $1 == *\?* ]]; then
    query=${1#*\?}
    secrets+=("$query")
    IFS='&' read -ra query <<< "$query"
    for pair in "${query[@]}"; do
      key=${pair%%=*}
      [[ ${key,,} =~ pass|key|token|secret|auth|streamid ]] || continue
      value=${pair#*=}
      secrets+=("$value" "$(printf '%b' "${value//%/\\x}")")
    done
  fi
  [[ $1 =~ ://[^/@?]*:([^/@?]*)@ ]] && secrets+=("${BASH_REMATCH[1]}")
  secrets+=("${@:2}")
  for value in "${secrets[@]}"; do
    [ -n "$value" ] && export "HIDE_$((++n))=$value"
  done
  # Literal matches, the longest first, so no character in a value has a meaning of its own.
  HIDE_COUNT=$n LC_ALL=C awk '
    BEGIN {
      n = ENVIRON["HIDE_COUNT"]
      for (i = 1; i <= n; i++) secret[i] = ENVIRON["HIDE_" i]
      for (i = 2; i <= n; i++)
        for (j = i; j > 1 && length(secret[j]) > length(secret[j - 1]); j--) {
          t = secret[j]; secret[j] = secret[j - 1]; secret[j - 1] = t
        }
    }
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
