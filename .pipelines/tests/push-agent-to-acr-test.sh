#!/bin/bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
script=${1:-"$script_dir/../deployment/ServiceGroupRoot/Scripts/pushAgentToAcr.sh"}
test_dir=$(mktemp -d)
trap 'rm -rf "$test_dir"' EXIT

az() {
    case "$*" in
        "login --identity") return 0 ;;
        "acr login -n prod.example --expose-token") echo '{"accessToken":"test-token"}' ;;
        *) echo "Unexpected az command: $*" >&2; return 1 ;;
    esac
}

jq() {
    [[ "$*" == "-r .accessToken" ]] || return 1
    cat > /dev/null
    echo test-token
}

oras() {
    [[ "$1" != version ]] || return 0
    local phase
    case "$*" in
        "copy -v mcr.example/dev/images:release prod.example/prod/images:release --to-password test-token")
            phase=graph
            ;;
        "copy -r -v mcr.example/dev/images:release prod.example/prod/images:release --to-password test-token")
            phase=referrers
            ;;
        *) echo "Unexpected oras command: $*" >&2; return 1 ;;
    esac
    echo "$phase" >> "$CASE_DIR/commands"
    local count=0
    if [[ -f "$CASE_DIR/$phase-count" ]]; then
        read -r count < "$CASE_DIR/$phase-count"
    fi
    count=$((count + 1))
    echo "$count" > "$CASE_DIR/$phase-count"
    if [[ "$SCENARIO" == "$phase-failure" ||
          ("$SCENARIO" == "$phase-retry" && "$count" -eq 1) ]]; then
        echo "Simulated $phase copy failure" >&2
        return 1
    fi
    if [[ "$phase" == graph ]]; then
        touch "$CASE_DIR/graph-ready"
    elif [[ ! -f "$CASE_DIR/graph-ready" ]]; then
        echo "mismatch Content-Length: image graph was not copied first" >&2
        return 1
    fi
}

sleep() { echo "sleep $*" >> "$CASE_DIR/commands"; }
export -f az jq oras sleep
export STEP_NAME=PushTargetAllocatorImage
export ONLY_CCP_RELASE=false
export IMAGE_TAG=release
export MCR_REGISTRY=mcr.example
export DEV_MCR_REPOSITORY=/dev/images
export PROD_MCR_REPOSITORY=/prod/images
export ACR_REGISTRY=prod.example
export PROD_ACR_REPOSITORY=/prod/images

for scenario in success graph-retry referrers-retry graph-failure referrers-failure; do
    export SCENARIO="$scenario"
    export CASE_DIR="$test_dir/$scenario"
    mkdir -p "$CASE_DIR"
    status=0
    bash "$script" > "$CASE_DIR/output" 2>&1 || status=$?
    if [[ "$scenario" == *-failure ]]; then
        if [[ "$status" -eq 0 ]] || grep -q 'Retagged and pushed image successfully' "$CASE_DIR/output"; then
            cat "$CASE_DIR/output"
            echo "FAIL: $scenario reported success" >&2
            exit 1
        fi
        [[ $(cat "$CASE_DIR/graph-count") -eq 5 ]]
        [[ $(grep -c '^sleep 60$' "$CASE_DIR/commands") -eq 4 ]]
        if [[ "$scenario" == graph-failure ]]; then
            [[ ! -f "$CASE_DIR/referrers-count" ]]
        else
            [[ $(cat "$CASE_DIR/referrers-count") -eq 5 ]]
        fi
    else
        if [[ "$status" -ne 0 ]]; then
            cat "$CASE_DIR/output"
            echo "FAIL: $scenario failed" >&2
            exit 1
        fi
        grep -q 'Retagged and pushed image successfully' "$CASE_DIR/output"
        if [[ "$scenario" == success ]]; then
            [[ $(cat "$CASE_DIR/graph-count") -eq 1 ]]
            [[ $(cat "$CASE_DIR/referrers-count") -eq 1 ]]
            [[ $(cat "$CASE_DIR/commands") == $'graph\nreferrers' ]]
        else
            [[ $(cat "$CASE_DIR/graph-count") -eq 2 ]]
            [[ $(grep -c '^sleep 60$' "$CASE_DIR/commands") -eq 1 ]]
            if [[ "$scenario" == graph-retry ]]; then
                [[ $(cat "$CASE_DIR/referrers-count") -eq 1 ]]
            else
                [[ $(cat "$CASE_DIR/referrers-count") -eq 2 ]]
            fi
        fi
    fi
    echo "PASS: $scenario"
done
