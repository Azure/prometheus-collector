#!/bin/bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
workflow_script=${1:-"$script_dir/run-testkube-workflow.sh"}
test_dir=$(mktemp -d)
trap 'rm -rf "$test_dir"' EXIT

kubectl() {
    echo "$*" >> "$MOCK_DIR/commands"
    case "$1" in
        apply)
            if [[ "$3" == *api-server-permissions.yaml ]]; then
                [[ "$MOCK_CASE" != permissions-failure ]]
            else
                [[ "$MOCK_CASE" != apply-failure ]] || return 1
                if [[ "$MOCK_CASE" != new-workflows ]]; then
                    [[ -f "$MOCK_DIR/configprocessingcommon-reset" && -f "$MOCK_DIR/customconfigmaperror-reset" ]] || {
                        echo "metadata.resourceVersion: Invalid value: 0: must be specified for an update" >&2
                        return 1
                    }
                fi
                grep -q 'config-processing-common-with-error-config-maps' "$3"
            fi
            ;;
        get)
            [[ "$MOCK_CASE" != list-failure ]] || return 1
            if [[ "$MOCK_CASE" != new-workflows ]]; then
                printf '%s\n' testworkflow.testworkflows.testkube.io/configprocessingcommon testworkflow.testworkflows.testkube.io/customconfigmaperror
            fi
            ;;
        annotate)
            [[ "$MOCK_CASE" != annotation-failure ]] || return 1
            [[ "$2" == --namespace && "$3" == testkube && "$5" == kubectl.kubernetes.io/last-applied-configuration- ]] || return 1
            touch "$MOCK_DIR/${4##*/}-reset"
            ;;
        testkube)
            case "$2" in
                run|watch) return 0 ;;
                get)
                    if [[ $# -eq 3 ]]; then
                        printf '%s\n' 'common-execution configprocessingcommon' 'error-execution customconfigmaperror'
                    else
                        echo '{"result":{"status":"passed"}}'
                    fi
                    ;;
                *) return 1 ;;
            esac
            ;;
        *) echo "Unexpected kubectl command: $*" >&2; return 1 ;;
    esac
}

sleep() { :; }
export -f kubectl sleep

for scenario in existing-workflows new-workflows permissions-failure list-failure annotation-failure apply-failure generation-failure; do
    export MOCK_CASE="$scenario"
    export MOCK_DIR="$test_dir/$scenario"
    export BUILD_ARTIFACTSTAGINGDIRECTORY="$MOCK_DIR/results"
    mkdir -p "$MOCK_DIR/testkube/config-processing-test-crs"
    cp "$script_dir/config-processing-test-crs/testkube-config-test-custom-configmap-error-crs.yaml" "$MOCK_DIR/testkube/config-processing-test-crs/"
    if [[ "$scenario" == generation-failure ]]; then
        rm "$MOCK_DIR/testkube/config-processing-test-crs/testkube-config-test-custom-configmap-error-crs.yaml"
    fi

    status=0
    (
        cd "$MOCK_DIR"
        bash "$workflow_script" https://example.invalid test-client \
            testkube-config-test-custom-configmap-error-crs.yaml generated.yaml false 0 ConfigTests
    ) > "$MOCK_DIR/output" 2>&1 || status=$?

    if [[ "$scenario" == existing-workflows || "$scenario" == new-workflows ]]; then
        if [[ "$status" -ne 0 ]] || ! jq -e '.status == "passed"' "$MOCK_DIR/results/testkube-results-ConfigTests.json" > /dev/null; then
            cat "$MOCK_DIR/output"
            echo "FAIL: $scenario did not complete successfully" >&2
            exit 1
        fi
        grep -q 'testkube run testworkflow configprocessingcommon' "$MOCK_DIR/commands"
        grep -q 'testkube run testworkflow customconfigmaperror' "$MOCK_DIR/commands"
        if [[ "$scenario" == existing-workflows && (! -f "$MOCK_DIR/configprocessingcommon-reset" || ! -f "$MOCK_DIR/customconfigmaperror-reset") ]]; then
            echo "FAIL: polluted last-applied annotations were not reset" >&2
            exit 1
        fi
        if [[ "$scenario" == new-workflows ]] && grep -q '^annotate ' "$MOCK_DIR/commands"; then
            echo "FAIL: tried to annotate workflows that do not exist" >&2
            exit 1
        fi
    else
        if [[ "$status" -eq 0 ]] || ! jq -e '.status == "failed"' "$MOCK_DIR/results/testkube-results-ConfigTests.json" > /dev/null; then
            cat "$MOCK_DIR/output"
            echo "FAIL: $scenario was not reported as failed" >&2
            exit 1
        fi
        if [[ -f "$MOCK_DIR/commands" ]] && grep -q 'testkube run' "$MOCK_DIR/commands"; then
            echo "FAIL: $scenario executed a stale workflow" >&2
            exit 1
        fi
    fi
    echo "PASS: $scenario"
done

# --run-existing (scenario harness) mode uses JSON submissions and per-execution evidence.
kubectl() {
    echo "$*" >> "$MOCK_DIR/commands"
    case "$1 $2" in
        "get -f")
            jq -nc '{kind:"List",items:[{kind:"TestWorkflow",metadata:{name:"renderedcustom"}}]}'
            ;;
        "testkube run")
            printf '{"id":"execution-%s"}\n' "$4"
            ;;
        "testkube watch")
            [[ "$MOCK_CASE" != watch-stuck ]] || /usr/bin/sleep 10
            [[ "$MOCK_CASE" != watch-failure ]]
            ;;
        "testkube get")
            status=passed
            [[ "$MOCK_CASE" != status-unavailable ]] || return 1
            [[ "$MOCK_CASE" != execution-failure ]] || status=failed
            if [[ "$MOCK_CASE" == running-then-passed || "$MOCK_CASE" == status-timeout-then-passed || "$MOCK_CASE" == running-long || "$MOCK_CASE" == intermediate-states ]]; then
                count=$(( $(cat "$MOCK_DIR/get-count" 2>/dev/null || echo 0) + 1 ))
                echo "$count" > "$MOCK_DIR/get-count"
                if [[ "$MOCK_CASE" == status-timeout-then-passed && "$count" -eq 1 ]]; then
                    return 124
                fi
                if [[ "$count" -eq 1 || ( "$MOCK_CASE" == running-long && "$count" -le 14 ) ]]; then
                    status=running
                fi
                if [[ "$MOCK_CASE" == intermediate-states ]]; then
                    states=(assigned starting scheduling pausing paused resuming stopping passed)
                    status="${states[$((count - 1))]}"
                fi
            fi
            printf '{"id":"%s","workflow":{"name":"%s"},"result":{"status":"%s"}}\n' "$4" "${4#execution-}" "$status"
            ;;
        "testkube download")
            [[ "$MOCK_CASE" != artifact-failure ]] || return 1
            touch "$6/artifact"
            ;;
        *) echo "Unexpected kubectl command: $*" >&2; return 1 ;;
    esac
}
export -f kubectl

timeout() {
    duration="$1"
    shift
    if [[ "$1" == kubectl ]]; then
        kubectl "${@:2}"
    else
        command timeout "$duration" "$@"
    fi
}
export -f timeout

for scenario in explicit-workflow running-then-passed execution-failure watch-failure artifact-failure watch-stuck status-timeout-then-passed status-unavailable running-long intermediate-states; do
    export MOCK_CASE="$scenario"
    export MOCK_DIR="$test_dir/$scenario"
    mkdir -p "$MOCK_DIR"
    printf 'kind: TestWorkflow\nmetadata:\n  name: renderedcustom\n' > "$MOCK_DIR/generated.yaml"
    case_dir="$MOCK_DIR/executions/execution-renderedcustom"
    status=0
    limit=3s
    [[ "$scenario" != running-long && "$scenario" != intermediate-states ]] || limit=15s
    timeout "$limit" bash "$workflow_script" --run-existing "$MOCK_DIR/generated.yaml" "$MOCK_DIR/executions" \
        > "$MOCK_DIR/output" 2>&1 || status=$?
    expected=passed
    [[ "$scenario" != execution-failure ]] || expected=failed
    if [[ "$scenario" == artifact-failure ]]; then
        ok=$([[ "$status" -ne 0 && -f "$case_dir/execution.json" ]] && echo yes || true)
    elif [[ "$scenario" == status-unavailable ]]; then
        ok=$([[ "$status" -ne 0 && "$status" -ne 124 && -f "$case_dir/submission.json" ]] && echo yes || true)
    else
        ok=$([[ "$status" -eq 0 && -f "$case_dir/artifacts/artifact" ]] \
            && jq -e '.id == "execution-renderedcustom"' "$case_dir/submission.json" > /dev/null \
            && jq -e --arg s "$expected" '.result.status == $s' "$case_dir/execution.json" > /dev/null \
            && [[ $(grep -c '^testkube run ' "$MOCK_DIR/commands") -eq 1 ]] && echo yes || true)
    fi
    if [[ ( "$scenario" == running-then-passed || "$scenario" == status-timeout-then-passed ) && "$(cat "$MOCK_DIR/get-count")" -ne 2 ]]; then
        ok=""
    fi
    if [[ "$scenario" == running-long && "$(cat "$MOCK_DIR/get-count")" -ne 15 ]]; then
        ok=""
    fi
    if [[ "$scenario" == intermediate-states && "$(cat "$MOCK_DIR/get-count")" -ne 8 ]]; then
        ok=""
    fi
    if [[ "$ok" != yes ]]; then
        cat "$MOCK_DIR/output"
        echo "FAIL: --run-existing $scenario" >&2
        exit 1
    fi
    echo "PASS: run-existing $scenario"
done
