#!/usr/bin/env bash
set -euo pipefail

# The telemetry uploader can recreate disposable profiles after the CLI exits.
export AZURE_CORE_COLLECT_TELEMETRY=false

dir="$(cd -- "$(dirname -- "$0")" && pwd)"
exec 9>"$dir/.az.lock"
flock -x 9
real_az="$(<"$dir/az.real")"
if [[ ${1-} == --version || ${1-} == version ]]; then
  exec "$real_az" "$@"
fi

profile="${AZURE_CONFIG_DIR:-}"
name="${profile##*/}"
if [[ -z "${AGENT_TEMPDIRECTORY:-}" || "$profile" != "$AGENT_TEMPDIRECTORY/$name" ||
      "$name" != .azclitask-* || ! -d "$profile" ]]; then
  echo "Azure CLI requires the isolated task profile" >&2
  exit 1
fi
subscription="$dir/.az-subscription-$name"
stopped="$dir/.az-stopped-$name"
failed="$dir/.az-failed-$name"
expiry="$dir/.az-expiry-$name"

refresh_stale() {
  [[ -e "$subscription" ]] || return 1
  local expires
  [[ -s "$expiry" ]] && read -r expires < "$expiry" && [[ "$expires" =~ ^[0-9]+$ ]] || return 0
  (( $(date +%s) + 60 >= expires ))
}

case "${1-}" in
  --scenario-start)
    [[ $# == 2 && -n "$2" && ! -e "$stopped" ]]
    printf '%s\n' "$2" > "$subscription"
    if refresh_stale; then
      echo "Azure CLI session refresh became stale" >&2
      exit 1
    fi
    exit
    ;;
  --scenario-stop)
    : > "$stopped"
    if [[ -e "$failed" ]] || refresh_stale; then
      echo "Azure CLI session refresh failed or became stale" >&2
      exit 1
    fi
    exit
    ;;
esac

if [[ -e "$stopped" && ! ( ${1-} == account && ${2-} == clear ) ]]; then
  echo "Azure CLI scenario session has stopped" >&2
  exit 1
fi
if [[ -e "$failed" && ${1-} != login && ! ( ${1-} == account && ${2-} == clear ) ]]; then
  echo "Azure CLI session refresh failed" >&2
  exit 1
fi
if [[ ${1-} != login && ! ( ${1-} == account && ${2-} == clear ) ]] && refresh_stale; then
  echo "Azure CLI session refresh became stale" >&2
  exit 1
fi

if [[ ${1-} == login ]]; then
  args=("$@")
  assertion=
  for ((i=0; i<${#args[@]}; i++)); do
    if [[ ${args[i]} == --federated-token ]]; then assertion="${args[i+1]:-}"; break; fi
  done
  expires="$(printf '%s' "$assertion" | python3 -c '
import base64, binascii, json, sys, time
try:
    payload = sys.stdin.read().split(".")[1]
    expires = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"]
    if type(expires) is not int or expires <= int(time.time()) + 60:
        raise ValueError()
    print(expires)
except (binascii.Error, IndexError, KeyError, TypeError, ValueError):
    sys.exit(1)
')" || {
    : > "$failed"
    echo "Azure CLI federated assertion is invalid or expired" >&2
    exit 1
  }
  if timeout --kill-after=10s 120s "$real_az" "$@" &&
     { [[ ! -e "$subscription" ]] ||
       timeout --kill-after=10s 120s "$real_az" account set --subscription "$(<"$subscription")" --only-show-errors; }; then
    printf '%s\n' "$expires" > "$expiry"
    rm -f "$failed"
    exit
  fi
  : > "$failed"
  echo "Azure CLI session refresh failed" >&2
  exit 1
fi

if [[ -n "${SCENARIO_AZ_COMMAND_DIR:-}" ]]; then
  copy="$SCENARIO_AZ_COMMAND_DIR"
  copy_name="${copy##*/}"
  if [[ ! -e "$subscription" || "$copy" != "$AGENT_TEMPDIRECTORY/$copy_name" ||
        "$copy_name" != .az-command-* || ! -d "$copy" || -L "$copy" ]]; then
    echo "Azure CLI command profile is not isolated" >&2
    exit 1
  fi
  cp -a -- "$profile/." "$copy/"
  flock -u 9
  exec 9>&-
  AZURE_CONFIG_DIR="$copy" exec "$real_az" "$@"
fi

if [[ -e "$subscription" && ${1-} != login && ! ( ${1-} == account &&
      ( ${2-} == set || ${2-} == clear ) ) ]]; then
  echo "Azure CLI scenario command requires an isolated profile" >&2
  exit 1
fi
exec "$real_az" "$@"
