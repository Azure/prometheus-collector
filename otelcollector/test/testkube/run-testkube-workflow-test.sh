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
            elif [[ "$MOCK_CASE" == aks-* ]]; then
                [[ "$MOCK_CASE" != aks-monitor-apply-failure || "$3" != *-monitors.yaml ]]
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
                run) [[ "$MOCK_CASE" != workflow-start-failure ]] ;;
                watch) return 0 ;;
                get)
                    if [[ "$3" == testworkflows ]]; then
                        if [[ "$MOCK_CASE" == aks-missing-querymetrics ]]; then
                            echo '[{"workflow":{"name":"operator"}}]'
                        else
                            echo '[{"workflow":{"name":"querymetrics"}}]'
                        fi
                    elif [[ $# -eq 3 && "$MOCK_CASE" == aks-* ]]; then
                        echo 'query-execution querymetrics'
                    elif [[ $# -eq 3 ]]; then
                        printf '%s\n' 'common-execution configprocessingcommon' 'error-execution customconfigmaperror'
                    else
                        case "$MOCK_CASE" in
                            workflow-failed|workflow-aborted|workflow-running)
                                printf '{"result":{"status":"%s"}}\n' "${MOCK_CASE#workflow-}"
                                ;;
                            workflow-missing-status) echo '{"result":{}}' ;;
                            workflow-running-then-passed)
                                local polls
                                polls=$(cat "$MOCK_DIR/status-polls" 2>/dev/null || echo 0)
                                echo $((polls + 1)) > "$MOCK_DIR/status-polls"
                                if [[ "$polls" -lt 2 ]]; then
                                    echo '{"result":{"status":"running"}}'
                                else
                                    echo '{"result":{"status":"passed"}}'
                                fi
                                ;;
                            *) echo '{"result":{"status":"passed"}}' ;;
                        esac
                    fi
                    ;;
                *) return 1 ;;
            esac
            ;;
        *) echo "Unexpected kubectl command: $*" >&2; return 1 ;;
    esac
}

sleep() { :; }
wget() { :; }
sudo() { :; }
export -f kubectl sleep wget sudo

for scenario in existing-workflows new-workflows workflow-running-then-passed permissions-failure list-failure annotation-failure apply-failure generation-failure workflow-start-failure workflow-failed workflow-aborted workflow-running workflow-missing-status; do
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

    if [[ "$scenario" == existing-workflows || "$scenario" == new-workflows || "$scenario" == workflow-running-then-passed ]]; then
        if [[ "$status" -ne 0 ]] || ! jq -e '.status == "passed"' "$MOCK_DIR/results/testkube-results-ConfigTests.json" > /dev/null; then
            cat "$MOCK_DIR/output"
            echo "FAIL: $scenario did not complete successfully" >&2
            exit 1
        fi
        if [[ "$scenario" == workflow-running-then-passed && $(cat "$MOCK_DIR/status-polls") -lt 3 ]]; then
            echo "FAIL: $scenario did not poll until the execution status was final" >&2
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
        if [[ "$scenario" != workflow-* && -f "$MOCK_DIR/commands" ]] && grep -q 'testkube run' "$MOCK_DIR/commands"; then
            echo "FAIL: $scenario executed a stale workflow" >&2
            exit 1
        fi
    fi
    echo "PASS: $scenario"
done

for scenario in aks-success aks-monitor-apply-failure aks-missing-querymetrics; do
    export MOCK_CASE="$scenario"
    export MOCK_DIR="$test_dir/$scenario"
    export BUILD_ARTIFACTSTAGINGDIRECTORY="$MOCK_DIR/results"
    mkdir -p "$MOCK_DIR/testkube" "$MOCK_DIR/test-cluster-yamls/customresources"
    cp "$script_dir/testkube-test-crs.yaml" "$MOCK_DIR/testkube/"
    cp "$script_dir/../test-cluster-yamls/customresources/prometheus-reference-app.yaml" "$MOCK_DIR/test-cluster-yamls/customresources/"

    status=0
    (
        cd "$MOCK_DIR"
        bash "$workflow_script" https://example.invalid test-client \
            testkube-test-crs.yaml generated.yaml false 0 AKS
    ) > "$MOCK_DIR/output" 2>&1 || status=$?

    if [[ "$scenario" == aks-success ]]; then
        if [[ "$status" -ne 0 ]] || ! jq -e '.status == "passed"' "$MOCK_DIR/results/testkube-results-AKS.json" > /dev/null; then
            cat "$MOCK_DIR/output"
            echo "FAIL: AKS workflow did not complete successfully" >&2
            exit 1
        fi
        run_id=$(grep -A1 'name: CRD_TEST_RUN_ID' "$MOCK_DIR/testkube/generated.yaml" | sed -n 's/.*value: "\(.*\)"/\1/p')
        [[ -n "$run_id" && "$run_id" != *'${'* ]]
        [[ $(grep -c "replacement: $run_id" "$MOCK_DIR/testkube/generated-monitors.yaml") -eq 2 ]]
        grep -Fq 'replacement: $$1' "$MOCK_DIR/testkube/generated-monitors.yaml"
        grep -Fq 'replacement: $1' "$MOCK_DIR/testkube/generated-monitors.yaml"
        grep -q 'testkube run testworkflow querymetrics' "$MOCK_DIR/commands"
    else
        if [[ "$status" -eq 0 ]] || ! jq -e '.status == "failed"' "$MOCK_DIR/results/testkube-results-AKS.json" > /dev/null; then
            cat "$MOCK_DIR/output"
            echo "FAIL: $scenario was not reported as failed" >&2
            exit 1
        fi
        if grep -q 'testkube run' "$MOCK_DIR/commands"; then
            echo "FAIL: $scenario executed a stale workflow" >&2
            exit 1
        fi
    fi
    echo "PASS: $scenario"
done
