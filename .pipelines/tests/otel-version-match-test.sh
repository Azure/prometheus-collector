#!/bin/bash
set -euo pipefail

# The collector (opentelemetry-collector-contrib) and target allocator (opentelemetry-operator)
# must be upgraded together. See internal/docs/UpgradeotelCol.md.

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
root=${1:-"$script_dir/../.."}

minor() { echo "$1" | cut -d. -f1,2; }

otel=$(tr -d '[:space:]' < "$root/OPENTELEMETRY_VERSION")
ta=$(tr -d '[:space:]' < "$root/TARGETALLOCATOR_VERSION")

if [ "$(minor "$otel")" != "$(minor "$ta")" ]; then
    echo "Error: OPENTELEMETRY_VERSION is $otel but TARGETALLOCATOR_VERSION is $ta." >&2
    echo "Upgrade the collector and target allocator together once opentelemetry-operator releases $(minor "$otel").x, using internal/otel-upgrade-scripts/check-otel-version.sh. See internal/docs/UpgradeotelCol.md." >&2
    exit 1
fi

# Make sure OPENTELEMETRY_VERSION matches the collector code that actually gets built.
builder_gomod="$root/otelcollector/opentelemetry-collector-builder/go.mod"
builder_versions=$(grep -oE '^[[:space:]]*github\.com/open-telemetry/opentelemetry-collector-contrib/[^[:space:]]+ v0\.[0-9]+\.[0-9]+' "$builder_gomod" | awk '{print $2}' | sort -u)
if [ "$builder_versions" != "$otel" ]; then
    echo "Error: $builder_gomod uses opentelemetry-collector-contrib $(echo $builder_versions) but OPENTELEMETRY_VERSION is $otel." >&2
    exit 1
fi

echo "Collector $otel and target allocator $ta are on the same minor version."
