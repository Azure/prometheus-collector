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

if [[ ${1-} == login ]]; then
  # A session refresh login can change the default subscription; restore it for the running scenario.
  subscription="$(timeout --kill-after=10s 120s "$real_az" account show --query id -o tsv 2>/dev/null || true)"
  timeout --kill-after=10s 120s "$real_az" "$@"
  if [[ -n "$subscription" ]]; then
    timeout --kill-after=10s 120s "$real_az" account set --subscription "$subscription" --only-show-errors
  fi
  exit
fi

if [[ -n "${SCENARIO_AZ_COMMAND_DIR:-}" ]]; then
  copy="$SCENARIO_AZ_COMMAND_DIR"
  copy_name="${copy##*/}"
  if [[ "$copy" != "$AGENT_TEMPDIRECTORY/$copy_name" || "$copy_name" != .az-command-* ||
        ! -d "$copy" || -L "$copy" ]]; then
    echo "Azure CLI command profile is not isolated" >&2
    exit 1
  fi
  cp -a -- "$profile/." "$copy/"
  flock -u 9
  exec 9>&-
  AZURE_CONFIG_DIR="$copy" exec "$real_az" "$@"
fi

exec "$real_az" "$@"
