#!/bin/bash
set -euo pipefail

pipeline=${1:-"$(dirname "$0")/../azure-pipeline-build.yml"}
script=$(awk '
  /displayName: "CI\/CD: Import Retina images from GHCR to ACR"/ { found=1 }
  found && /^            inlineScript: \|/ { capture=1; next }
  capture && !/^              / { exit }
  capture { sub(/^              /, ""); print }
  END { if (!capture) exit 1 }
' "$pipeline")
script=${script//'$(RETINA_VERSION)'/v1.3.3}
script=${script//'$(RETINA_ACR_NAME)'/test-acr}
script=${script//'$(RETINA_ACR_REPOSITORY)'/firstparty/retina}
log=$(mktemp)
trap 'rm -f "$log"' EXIT
export log

az() {
  echo "$*" >> "$log"
  case "$1 $2 $3" in
    'acr repository list') printf '%s\n' firstparty/retina/retina-{agent,init,operator} ;;
    'acr repository show-tags') if [[ "$scenario" == existing ]]; then echo v1.3.3; fi ;;
    'acr import --name') [[ "$scenario" != concurrent && "$scenario" != failed-import ]] ;;
    'acr repository show') [[ "$scenario" != failed-import && "$scenario" != failed-verification ]] ;;
    *) return 1 ;;
  esac
}
export -f az

for scenario in existing missing concurrent failed-import failed-verification; do
  export scenario
  : > "$log"
  status=0
  bash -c "$script" > /dev/null 2>&1 || status=$?
  case "$scenario" in
    failed-*) [[ "$status" -ne 0 ]] ;;
    *) [[ "$status" -eq 0 ]] ;;
  esac
  if [[ "$scenario" == existing ]]; then
    ! grep -q '^acr import ' "$log"
  elif [[ "$scenario" == missing || "$scenario" == concurrent ]]; then
    [[ $(grep -c '^acr import ' "$log") == 3 ]]
    [[ $(grep -c '^acr repository show ' "$log") == 3 ]]
  fi
done
echo "Retina import checks passed"
