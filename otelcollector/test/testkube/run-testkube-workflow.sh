#!/bin/bash

# Comprehensive TestKube deployment and testing script
# Parameters:
# $1 - AMW_QUERY_ENDPOINT
# $2 - AZURE_CLIENT_ID  
# $3 - Source template file (e.g., testkube-test-crs-arc.yaml)
# $4 - Target output file (e.g., testkube-test-crs-ci-dev-arc-wcus.yaml)
# $5 - Apply settings configmap (optional, defaults to true)
# $6 - Sleep duration in seconds (optional, defaults to 360)
# $7 - Target environment name (e.g., ARC, AKS, OTel)

RUN_EXISTING_WORKFLOW=false
if [[ "${1:-}" == "--run-existing" ]]; then
    if [ $# -ne 3 ]; then
        echo "Usage: $0 --run-existing <RENDERED_WORKFLOW_MANIFEST> <EXECUTION_EVIDENCE_DIRECTORY>" >&2
        exit 2
    fi
    RUN_EXISTING_WORKFLOW=true
    RUN_WORKFLOW_MANIFEST="$2"
    RUN_EXECUTION_DIRECTORY="$3"
    RESULTS_FILE=""
else
    if [ $# -lt 4 ]; then
        echo "Usage: $0 <AMW_QUERY_ENDPOINT> <AZURE_CLIENT_ID> <SOURCE_TEMPLATE> <TARGET_OUTPUT> [APPLY_SETTINGS_CONFIGMAP] [SLEEP_DURATION] [TARGET_ENV]"
        exit 0
    fi

    AMW_QUERY_ENDPOINT="$1"
    AZURE_CLIENT_ID="$2"
    SOURCE_TEMPLATE="$3"
    TARGET_OUTPUT="$4"
    APPLY_SETTINGS_CONFIGMAP="${5:-true}"
    SLEEP_DURATION="${6:-360}"
    TARGET_ENV="${7:-Unknown}"
    BRANCH_NAME="${8:-main}"

    RESULTS_FILE="${BUILD_ARTIFACTSTAGINGDIRECTORY}/testkube-results-${TARGET_ENV}.json"
fi

# Function to initialize or update results file
init_results_file() {
    # Create the artifact staging directory if it doesn't exist
    mkdir -p "$(dirname "$RESULTS_FILE")"

    if [ ! -f "$RESULTS_FILE" ]; then
        echo '{"environment": "'$TARGET_ENV'", "start_time": "'$(date -u '+%Y-%m-%d %H:%M:%S UTC')'", "status": "running"}' > "$RESULTS_FILE"
    fi
}

# Function to add result to file
add_result() {
    local env="$1"
    local status="$2" 
    local message="$3"
    local link="$4"
    
    # Create temporary file with updated results
    local temp_file=$(mktemp)
    jq --arg env "$env" --arg status "$status" --arg message "$message" --arg link "$link" \
       '.status = $status | .message = $message | .link = $link' \
       "$RESULTS_FILE" > "$temp_file" && mv "$temp_file" "$RESULTS_FILE"
    
    echo "Result saved to: $RESULTS_FILE"
    cat "$RESULTS_FILE"
}

fail_setup() {
    echo "Error: $1" >&2
    add_result "$TARGET_ENV" "failed" "$1" ""
    exit 1
}

run_testworkflow() {
    local workflow="$1"
    local evidence_directory="$2"
    local result_file="$3"
    local submission execution_id case_directory="" execution="" status=""

    if ! submission=$(kubectl testkube run testworkflow "$workflow" --output json); then
        echo "Error: Failed to submit TestWorkflow $workflow" >&2
        return 1
    fi
    if ! execution_id=$(jq -er '.id | select(type == "string" and test("^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"))' <<< "$submission"); then
        echo "Error: TestKube submission returned no valid execution ID for $workflow" >&2
        return 1
    fi

    if [[ -n "$evidence_directory" ]]; then
        mkdir -p "$evidence_directory" || {
            echo "Error: Could not create TestKube evidence directory $evidence_directory" >&2
            return 1
        }
        case_directory="$evidence_directory/$execution_id"
        mkdir "$case_directory" || {
            echo "Error: Could not create TestKube execution directory $case_directory" >&2
            return 1
        }
        printf '%s\n' "$submission" > "$case_directory/submission.json" || {
            echo "Error: Could not save TestKube submission evidence for $execution_id" >&2
            return 1
        }
    fi

    kubectl testkube watch testworkflowexecution "$execution_id" || \
        echo "Warning: TestKube watch failed; checking execution $execution_id directly" >&2

    for attempt in {1..13}; do
        if ! execution=$(kubectl testkube get testworkflowexecution "$execution_id" --output json); then
            status=""
        elif ! jq -e --arg id "$execution_id" --arg workflow "$workflow" \
            'type == "object" and .id == $id and .workflow.name == $workflow and
             (.result.status | type == "string")' <<< "$execution" > /dev/null; then
            echo "Error: TestKube returned mismatched execution evidence for $execution_id" >&2
            return 1
        else
            status=$(jq -r '.result.status' <<< "$execution")
            case "$status" in
                passed|failed|aborted|timeout|canceled|cancelled|skipped)
                    break
                    ;;
                queued|running)
                    ;;
                *)
                    echo "Error: Unknown TestKube execution status '$status' for $execution_id" >&2
                    return 1
                    ;;
            esac
        fi

        if [[ "$attempt" -lt 13 ]]; then
            sleep 5
        fi
    done

    if [[ -n "$case_directory" && -n "$execution" ]]; then
        printf '%s\n' "$execution" > "$case_directory/execution.json" || {
            echo "Error: Could not save TestKube execution evidence for $execution_id" >&2
            return 1
        }
    fi
    if [[ -n "$result_file" ]]; then
        printf '%s\n' "$execution" > "$result_file" || {
            echo "Error: Could not save TestKube results for $workflow" >&2
            return 1
        }
        if ! jq empty "$result_file" 2>/dev/null; then
            echo "Error: Failed to save valid JSON results from TestKube for $workflow" >&2
            return 1
        fi
    fi
    if [[ -z "$status" || ! "$status" =~ ^(passed|failed|aborted|timeout|canceled|cancelled|skipped)$ ]]; then
        echo "Error: TestWorkflow $workflow did not reach a terminal status" >&2
        return 1
    fi

    if [[ -n "$case_directory" ]]; then
        local artifact_directory="$case_directory/artifacts"
        mkdir "$artifact_directory" || {
            echo "Error: Could not create TestKube artifact directory for $execution_id" >&2
            return 1
        }
        if ! kubectl testkube download artifacts "$execution_id" --download-dir "$artifact_directory" --format folder; then
            echo "Error: Could not download TestKube artifacts for $execution_id" >&2
            return 1
        fi
    fi

    echo "TestWorkflow $workflow completed with status $status (execution $execution_id)"
    LAST_WORKFLOW_STATUS="$status"
}

load_workflow_names() {
    local manifest="$1"
    local resources names

    if [[ ! -f "$manifest" ]]; then
        echo "Error: Rendered TestWorkflow manifest does not exist: $manifest" >&2
        return 1
    fi

    if ! resources=$(kubectl get -f "$manifest" -o json); then
        echo "Error: Could not read TestWorkflows from $manifest" >&2
        return 1
    fi
    if ! names=$(jq -er '
        [(if .kind == "List" then .items[] else . end)
         | select(.kind == "TestWorkflow")
         | .metadata.name] as $workflows
        | if ($workflows | length) > 0
          and all($workflows[]; type == "string" and test("^[a-z0-9][a-z0-9-]*$"))
          then $workflows[]
          else error("no valid TestWorkflow resources")
          end
    ' <<< "$resources"); then
        echo "Error: No valid TestWorkflow names found in $manifest" >&2
        return 1
    fi
    names=${names//$'\r'/}
    mapfile -t workflows <<< "$names"
}

run_workflows() {
    local evidence_directory="$1"
    local results_prefix="$2"
    local wf result_file

    failed_workflows=()
    successful_workflows=()
    for wf in "${workflows[@]}"; do
        echo "Running workflow: $wf"
        result_file=""
        if [[ -n "$results_prefix" ]]; then
            result_file="${results_prefix}-${wf}.json"
        fi
        if ! run_testworkflow "$wf" "$evidence_directory" "$result_file"; then
            return 1
        fi
        if [[ "$LAST_WORKFLOW_STATUS" == "failed" ]]; then
            failed_workflows+=("$wf")
        else
            successful_workflows+=("$wf")
        fi
    done
}

if [[ "$RUN_EXISTING_WORKFLOW" == true ]]; then
    if ! load_workflow_names "$RUN_WORKFLOW_MANIFEST"; then
        exit 1
    fi
    if ! run_workflows "$RUN_EXECUTION_DIRECTORY" ""; then
        exit 1
    fi
    exit 0
fi

echo "================================================="
echo "Starting TestKube deployment and testing workflow"
echo "================================================="

# Initialize results file
init_results_file

# Step 1: Install TestKube CLI only if not ConfigTests
if [[ "$TARGET_ENV" != "ConfigTests" ]]; then
    echo "Step 1: Installing TestKube CLI..."
    wget -qO - https://repo.testkube.io/key.pub | sudo apt-key add -
    echo "deb https://repo.testkube.io/linux linux main" | sudo tee -a /etc/apt/sources.list
    sudo apt-get update
    sudo apt-get install -y testkube
    echo "✓ TestKube CLI installation completed"
fi

# Step 2: Set up TestKube environment
echo "Step 2: Setting up TestKube environment..."
echo "AMW_QUERY_ENDPOINT: $AMW_QUERY_ENDPOINT"
echo "AZURE_CLIENT_ID: $AZURE_CLIENT_ID"
echo "Source template: $SOURCE_TEMPLATE"
echo "Target output: $TARGET_OUTPUT"
echo "BRANCH_NAME: $BRANCH_NAME"

# Export environment variables for envsubst
export AMW_QUERY_ENDPOINT
export AZURE_CLIENT_ID
export BRANCH_NAME

# Generate the test CRs from template
if [[ "$TARGET_ENV" == "ConfigTests" ]]; then
    envsubst < "./testkube/config-processing-test-crs/$SOURCE_TEMPLATE" > "./testkube/$TARGET_OUTPUT" \
        || fail_setup "Failed to generate ConfigTests workflows"
else
    envsubst < "./testkube/$SOURCE_TEMPLATE" > "./testkube/$TARGET_OUTPUT" \
        || fail_setup "Failed to generate TestKube workflows"
fi

# Apply the generated files
kubectl apply -f ./testkube/api-server-permissions.yaml \
    || fail_setup "Failed to apply TestKube API permissions"

if [[ "$TARGET_ENV" == "ConfigTests" ]]; then
    existing_workflows=$(kubectl get -f "./testkube/$TARGET_OUTPUT" --ignore-not-found -o name) \
        || fail_setup "Failed to list existing ConfigTests workflows"
    # Exported last-applied metadata can make apply try to delete resourceVersion.
    # Reset only the workflows in this scenario, without deleting their history.
    while IFS= read -r workflow; do
        [[ -z "$workflow" ]] && continue
        kubectl annotate --namespace testkube "$workflow" kubectl.kubernetes.io/last-applied-configuration- \
            || fail_setup "Failed to reset last-applied metadata for $workflow"
    done <<< "$existing_workflows"
fi

kubectl apply -f "./testkube/$TARGET_OUTPUT" \
    || fail_setup "Failed to apply TestKube workflows; refusing to run stale definitions"

if [[ "$TARGET_ENV" != "ConfigTests" ]]; then
    # Apply common configmaps
    kubectl apply -f ./test-cluster-yamls/configmaps/ama-metrics-prometheus-config-configmap.yaml
    kubectl apply -f ./test-cluster-yamls/configmaps/ama-metrics-prometheus-config-node-configmap.yaml
    kubectl apply -f ./test-cluster-yamls/configmaps/ama-metrics-prometheus-config-node-windows-configmap.yaml
fi

# Apply settings configmap (unless explicitly disabled)
if [ "$APPLY_SETTINGS_CONFIGMAP" = "true" ]; then
    kubectl apply -f ./test-cluster-yamls/configmaps/ama-metrics-settings-configmap.yaml
    echo "✓ Applied settings configmap"
else
    echo "⚠ Skipped settings configmap (disabled)"
fi

if [[ "$TARGET_ENV" != "ConfigTests" ]]; then
    # Apply reference app
    kubectl apply -f ./test-cluster-yamls/customresources/prometheus-reference-app.yaml
    echo "✓ TestKube environment setup completed"
fi

# Step 3: Wait for cluster to be ready
echo "Step 3: Waiting for cluster to be ready for $SLEEP_DURATION seconds..."
sleep "$SLEEP_DURATION"
echo "✓ Cluster wait period completed"

# Step 4: Run TestKube tests
echo "Step 4: Starting TestKube workflow execution..."

if ! load_workflow_names "./testkube/$TARGET_OUTPUT"; then
    fail_setup "Failed to get TestWorkflows from generated output"
fi
if [[ "$TARGET_ENV" != "ConfigTests" ]]; then
    if [[ "$TARGET_ENV" != *Nightly* ]]; then
        filtered=()
        for wf in "${workflows[@]}"; do
            [[ "$wf" == "livenessprobe" ]] && continue
            filtered+=("$wf")
        done
        workflows=("${filtered[@]}")
    else
        reordered=()
        lp=()
        for wf in "${workflows[@]}"; do
            if [[ "$wf" == "livenessprobe" ]]; then
                lp+=("$wf")
            else
                reordered+=("$wf")
            fi
        done
        workflows=("${reordered[@]}" "${lp[@]}")
    fi
fi
if [[ ${#workflows[@]} -eq 0 ]]; then
    fail_setup "No TestWorkflows remain after filtering"
fi

if ! run_workflows "" "testkube-results-${TARGET_ENV}"; then
    echo "Error: TestKube workflow execution did not complete successfully" >&2
    exit 1
fi

echo "\n========== TestWorkflow Summary =========="
if [[ ${#failed_workflows[@]} -gt 0 ]]; then
    echo "Failed workflows:"
    for wf in "${failed_workflows[@]}"; do
        echo "- $wf"
    done
    if [[ ${#successful_workflows[@]} -gt 0 ]]; then
        echo "Successful workflows:"
        for wf in "${successful_workflows[@]}"; do
            echo "- $wf"
        done
    fi
    pipeline_link=""
    if [ -n "$BUILD_BUILDID" ] && [ -n "$SYSTEM_JOBID" ] && [ -n "$SYSTEM_TASKINSTANCEID" ]; then
        pipeline_link="[View Pipeline Run](https://github-private.visualstudio.com/azure/_build/results?buildId=${BUILD_BUILDID}&view=logs&j=${SYSTEM_JOBID}&t=${SYSTEM_TASKINSTANCEID})"
    elif [ -n "$BUILD_BUILDID" ]; then
        pipeline_link="[View Pipeline Run](https://github-private.visualstudio.com/azure/_build/results?buildId=${BUILD_BUILDID})"
    fi
    
    echo "Failed test processing completed"
    add_result "$TARGET_ENV" "failed" "Tests failed: ${failed_workflows[*]}. Check pipeline logs for details." "${pipeline_link}"
    echo "========================================"
    exit 1
else
    echo "All workflows completed successfully."
    echo "Successful workflows:"
    for wf in "${successful_workflows[@]}"; do
        echo "- $wf"
    done
    add_result "$TARGET_ENV" "passed" "All tests passed" ""
    echo "========================================"
fi

echo "================================================="
echo "TestKube deployment and testing workflow completed"
echo "================================================="