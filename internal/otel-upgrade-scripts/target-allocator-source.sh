#!/bin/bash
set -euo pipefail

# The allocator is copied from the operator, not required as a versioned Go module.
# Bind the release tag to the vendored Go sources after applying Azure's edits.
cd "$1"
tag=$2
test -f main.go
digest=$({
    printf '%s\n' "$tag"
    find . -type f -name '*.go' ! -name '*_test.go' ! -path '*/testdata/*' ! -path './integrationtest/*' -print0 |
        LC_ALL=C sort -z | xargs -0 sha256sum -b
} | sha256sum -b | cut -d' ' -f1)
printf '%s %s\n' "$tag" "$digest"
