#!/bin/bash
set -euo pipefail

# The collector (opentelemetry-collector-contrib) and target allocator (opentelemetry-operator)
# must be upgraded together. See internal/docs/UpgradeotelCol.md.

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${1:-"$script_dir/../.."}

otel=$(tr -d '\r' < "$root/OPENTELEMETRY_VERSION")
ta=$(tr -d '\r' < "$root/TARGETALLOCATOR_VERSION")

fail() {
    echo "Error: $1" >&2
    echo "Wait for matching collector and operator releases, then run internal/otel-upgrade-scripts/upgrade.sh with both tags. Do not edit the version files alone. See internal/docs/UpgradeotelCol.md." >&2
    exit 1
}

version='^v[0-9]+\.[0-9]+\.[0-9]+$'
if [[ ! $otel =~ $version || ! $ta =~ $version || ${otel%.*} != "${ta%.*}" ]]; then
    fail "OPENTELEMETRY_VERSION is $otel but TARGETALLOCATOR_VERSION is $ta."
fi

# Make sure OPENTELEMETRY_VERSION matches the collector code that actually gets built.
builder_gomod="$root/otelcollector/opentelemetry-collector-builder/go.mod"
builder_versions=$(awk '$1 ~ /^github\.com\/open-telemetry\/opentelemetry-collector-contrib\// && $2 ~ /^v0\./ {print $2}' "$builder_gomod" | sort -u)
if [ "$builder_versions" != "$otel" ]; then
    fail "$builder_gomod uses opentelemetry-collector-contrib $builder_versions but OPENTELEMETRY_VERSION is $otel."
fi

allocator="$root/otelcollector/otel-allocator"
if [[ ! -f "$allocator/main.go" || ! -f "$allocator/UPSTREAM" ]]; then
    fail "Missing target allocator source or UPSTREAM record in $allocator."
fi
record=$(cat "$allocator/UPSTREAM")
actual=$(bash "$script_dir/../../internal/otel-upgrade-scripts/target-allocator-source.sh" "$allocator" "$ta")
if [[ "$record" != "$actual" ]]; then
    fail "The vendored target allocator (recorded tag: ${record%% *}) does not match $ta or its recorded Go sources."
fi

echo "Collector $otel and target allocator $ta are on the same minor version."
