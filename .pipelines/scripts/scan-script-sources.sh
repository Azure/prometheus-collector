#!/usr/bin/env bash
set -euo pipefail

source_root="$1"
tool_dir="$2/semgrep"
report_dir="$3/semgrep"
mkdir -p "$tool_dir/rules" "$report_dir"
curl --fail --show-error --silent --location \
  https://github.com/semgrep/semgrep-rules/archive/311ca4e9ba59d700624539bf658e3d29b134ee77.tar.gz \
  --output "$tool_dir/rules.tar.gz"
echo "cf2f8d7276a4de7490ef668ea07f6bcbd76b23bb20e2321730973829cf0af69f  $tool_dir/rules.tar.gz" | sha256sum --check
tar --extract --gzip --file "$tool_dir/rules.tar.gz" --directory "$tool_dir/rules" --strip-components=1

docker run --rm --network none --read-only \
  --cap-drop ALL --security-opt no-new-privileges \
  --user "$(id -u):$(id -g)" \
  --tmpfs /tmp:rw,noexec,nosuid,size=1g \
  --env HOME=/tmp \
  --env XDG_CACHE_HOME=/tmp/cache \
  --env SEMGREP_SETTINGS_FILE=/tmp/semgrep-settings.yml \
  --env SEMGREP_ENABLE_VERSION_CHECK=0 \
  --volume "$source_root:/src:ro" \
  --volume "$tool_dir/rules:/rules:ro" \
  --volume "$report_dir:/out:rw" \
  --workdir /src --entrypoint semgrep \
  semgrep/semgrep@sha256:2408c330d17e5454690bb878ecbe48161ca20dca131c763128f0dc4b01e27d40 \
  scan --config /rules/bash --config /rules/terraform --config /rules/dockerfile \
  --metrics=off --disable-version-check \
  --sarif --output /out/semgrep.sarif --json-output /out/semgrep.json /src

if jq -e '.errors | length > 0' "$report_dir/semgrep.json" >/dev/null; then
  echo "##vso[task.logissue type=warning;]Semgrep reported analysis diagnostics; review semgrep.json for coverage limitations."
fi
