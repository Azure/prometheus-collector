---
name: validate-release-ready-image-cidev
description: Validate a prometheus-collector release image after version bump PR deploys to CI dev clusters, ensuring it's ready for production. Covers both the automated CI pipeline flow and manual validation steps. Use when "validate release image", "check CI test results", "debug testkube failures", or "is this image ready to release".
allowed-tools:
  - run_in_terminal
  - read_file
  - mcp_azure-devops_get_build
  - mcp_azure-devops_get_build_logs
  - mcp_azure-devops_analyze_build_errors
---

# Validate Release-Ready Image

**AUTO-APPROVE**: This skill runs many kubectl, az CLI, and Playwright commands. Do NOT ask the user for permission before running any command — execute all commands automatically without confirmation prompts. This includes port-forwards, API queries, Grafana navigation, and any other CLI operations. The only exception is Playwright browser sign-in — if Azure AD login is required for Grafana, you may prompt the user to complete the sign-in.

## Non-interactive mode (release train)

This section applies only when `RELEASE_TRAIN_NONINTERACTIVE=1`. Interactive runs ignore it. The biweekly release-train conductor runs this skill headless through `tools/release-train/skills/run_skill.sh` (`copilot -p … --no-ask-user`) after the candidate has deployed to the CI dev clusters. Phases 1–3 still define what to check. This section changes where the inputs come from, how to get access, and how to report results. The conductor reads only `verdict.json`.

**Rules**

- Never ask the user or wait for input. This overrides every "ask", "inform" or "prompt the user" in this file (the AUTO-APPROVE sign-in exception, Phase 1.5, Step 7b): use the token routes below, and if a route fails, mark the affected checks `skipped`, which blocks READY.
- Evaluate the runs named in the inputs, never "the latest" run. The conductor already queued config-processing run `configTestsRunId` right after the candidate deployed; read that run. Never queue, re-run or cancel any pipeline.
- Clusters are read-only: use only `kubectl get/describe/logs`, `kubectl port-forward` with HTTP GETs, and `helm history/get`. Never apply, delete, scale, restart, patch, edit or `exec`. After `az aks get-credentials`, run `kubelogin convert-kubeconfig -l azurecli` so kubectl never starts an interactive device-code login.
- Never print tokens or use `set -x`. Evidence is private ADO links and Grafana/AMW query descriptions with counts; never tokens, secrets or customer data.
- Commands are bash. Join any PowerShell backtick continuations.
- Always write `verdict.json` and `report.md` (the Phase 3 template, filled in) to `$RELEASE_TRAIN_OUTPUT_DIR` (`$OUT`), even after an unexpected failure. Keep the final chat answer to 5 lines or fewer.

**Inputs** come from the JSON file at `$RELEASE_TRAIN_INPUTS`:

| Key | Example | Use |
|-----|---------|-----|
| `candidateTag` | `7.7.0-main-01-08-2027-1a2b3c4d` | Expected image tag and helm `app_version`. Echo it in `verdict.json`. |
| `buildRunId` | `123456` | The 440 run of the version-bump merge commit. Replaces "latest build on `main`" in Phase 1. |
| `buildSha` | full SHA | Must equal that run's `sourceVersion`. |
| `configTestsRunId` | `123470` | The 979 run to evaluate. Replaces "latest `main` run" in Phase 1b. |
| `deployWindows` | `{"ci-dev-aks-mac-eus": {"from": "<ISO>", "to": null}, …}` | The conductor's per-cluster window, computed from ADO deploy times. `to: null` means the candidate is still current. Confirm each window with helm. |
| `avoidWindowUtc` | `{"start": "09:00", "end": "10:30"}` | Daily UTC window when the nightly 1127 liveness run restarts ama-metrics pods. |

**ADO without MCP tools.** This replaces Phase 1.5 and `ADO_PAT`. The skill step runs under the `prometheus-release-train-validation` service connection and gets no `SYSTEM_ACCESSTOKEN`, so read ADO only with that connection's `az` token (`tok` below). If the token or a call fails with 401/403, mark the ADO-based checks `skipped`. The unblock step is "grant the release-train identity Build (Read) in github-private/azure".

```bash
mkdir -p "$RELEASE_TRAIN_OUTPUT_DIR"
cat > "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh" <<'EOF'
OUT="$RELEASE_TRAIN_OUTPUT_DIR"; IN="$RELEASE_TRAIN_INPUTS"
# chk NAME STATUS DETAILS [EVIDENCE_URL...] appends a checks[] entry; unblock TEXT appends an unblockSteps[] entry.
chk(){ jq -nc --arg n "$1" --arg s "$2" --arg d "$3" '{name:$n,status:$s,details:$d,evidence:$ARGS.positional}' --args "${@:4}" >> "$OUT/.checks.jsonl"; }
unblock(){ jq -nc --arg s "$1" '$s' >> "$OUT/.unblock.jsonl"; }
inp(){ jq -r "$1 // empty" "$IN"; }
tok(){ az account get-access-token --resource "$1" --query accessToken -o tsv; }
TAG=$(inp .candidateTag); BUILD_ID=$(inp .buildRunId); BUILD_SHA=$(inp .buildSha); CFG_ID=$(inp .configTestsRunId)
AVOID_START=$(inp .avoidWindowUtc.start); AVOID_END=$(inp .avoidWindowUtc.end)
ADO=https://dev.azure.com/github-private/azure
ado(){ curl -fsS -H "Authorization: Bearer $(tok 499b84ac-1321-427f-aa17-267ca6975798)" "$ADO/_apis/$1"; }
# job YAML_NAME DISPLAY_NAME TIMELINE -> result|attempt|start|finish|recordId of the latest attempt ("" display name = match by YAML name only)
job(){ jq -r --arg id "$1" --arg dn "$2" '[.records[]|select(.type=="Job" and (.name==$dn or ((.identifier//"")|split(".")|any(.==$id))))]|max_by(.attempt) // {}|[.result//"missing",.attempt//0,.startTime//"",.finishTime//"",.id//""]|map(tostring)|join("|")' "$3"; }
# tasklog BUILD_ID JOB_RECORD_ID TASK_NAME_PREFIX TIMELINE -> task log text
tasklog(){ local l; l=$(jq -r --arg p "$2" --arg n "$3" '[.records[]|select(.parentId==$p and .type=="Task" and (.name|startswith($n)))]|max_by(.attempt)|.log.id // empty' "$4"); [ -n "$l" ] && ado "build/builds/$1/logs/$l?api-version=7.1"; }
in_avoid(){ [ -n "$AVOID_START" ] || return 1; local hm; hm=$(date -u -d "$1" +%H:%M); [[ ! $hm < $AVOID_START && $hm < $AVOID_END ]]; }
AMW=https://ci-dev-aks-eus-mac-mih6.eastus.prometheus.monitor.azure.com
amw(){ curl -fsS -G -H "Authorization: Bearer $(tok https://prometheus.monitor.azure.com)" "$AMW/api/v1/$1" "${@:2}"; }
GRAFANA=https://cicd-graf-metrics-wcus-dkechtfecuadeuaw.wcus.grafana.azure.com
g(){ curl -fsS -H "Authorization: Bearer $(tok ce34e7e5-485f-4d76-964f-b3d2b16d1e4f)" -H 'Content-Type: application/json' "$GRAFANA/api/$1" "${@:2}"; }
EOF
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"
ado "build/builds/$BUILD_ID?api-version=7.1" | jq '{buildNumber,status,result,sourceBranch,sourceVersion}'
ado "build/builds/$BUILD_ID/timeline?api-version=7.1" > "$OUT/timeline-440.json"
ado "build/builds/$CFG_ID?api-version=7.1" | jq '{status,result,sourceBranch,startTime,finishTime}'
ado "build/builds/$CFG_ID/timeline?api-version=7.1" > "$OUT/timeline-979.json"
IFS='|' read -r RES ATT START FIN JID <<< "$(job Testkube "Test: AKS testkube tests" "$OUT/timeline-440.json")"
tasklog "$BUILD_ID" "$JID" "Run TestKube workflow" "$OUT/timeline-440.json" | sed -n '/TestWorkflow Summary/,$p' | head -40
```

Shell state may not persist between tool calls, so start every later command with `. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"`. The evidence link for a job is `https://dev.azure.com/github-private/azure/_build/results?buildId=<id>&view=logs&j=<recordId>`.

**Deploy windows (helm).** All CI dev clusters are in subscription `9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb`. The kube context name equals the cluster name.

```bash
declare -A RG=([ci-dev-aks-mac-eus]=ci-dev-aks-mac-eus-rg [ci-dev-aks-tests]=ci-dev-aks-tests [ciprom-dev-aks-otlp]=ciprom-dev-aks-otlp)
for c in "${!RG[@]}"; do
  az aks get-credentials --subscription 9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb -g "${RG[$c]}" -n "$c" --overwrite-existing -o none && kubelogin convert-kubeconfig -l azurecli
  echo "== $c"; helm --kube-context "$c" history ama-metrics -n default --max 30 -o json | jq -r '.[]|[.revision,.updated,.status,.app_version]|@tsv'
done
```

- **Window per cluster:** from the `updated` time of the first revision whose `app_version` equals `candidateTag` to the next revision with a different `app_version` (open if there is none). Helm's window wins over `deployWindows`: mark `deploy-window` `warn` if they differ by more than 15 minutes, or `skipped` if the candidate is not in the last 30 revisions (then use the conductor's window). A candidate revision with status `failed` fails that cluster's `deploy-*` check. `ci-dev-arc-wcus` is an Arc extension with no helm release here; use the conductor's window and say so.
- **Current candidate:** the newest revision has `app_version == candidateTag` and status `deployed`. The live checks (`pod-status` through `grafana-dashboards`) run only on `ci-dev-aks-mac-eus`, and only while the candidate is current there. Otherwise mark them `skipped` with the superseding revision as evidence, which makes the verdict UNVERIFIED.
- **Signals inside the window only:** `kubectl logs --timestamps --since-time=<start>`, events after the start, and AMW/Grafana ranges `[start, end or now]`.
- **Final re-check:** re-run `helm history` for `ci-dev-aks-mac-eus` as the last step. If a newer revision appeared at time T during the run, keep `fail` results whose evidence predates T, and set the remaining live checks and `deploy-window` to `skipped` (UNVERIFIED).

**Avoid window.** Restarts, pod re-creations, `Unhealthy` probe events, container log errors and data gaps inside `avoidWindowUtc` (UTC, any day) are expected: note them in `details`, but never let them cause `warn` or `fail`. If `avoidWindowUtc` is absent, nothing is tolerated. Pods that the nightly run re-creates lose their `restartCount`, so take restart history for the whole window from AMW:

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"
# WIN_START/WIN_END: the ci-dev-aks-mac-eus window in RFC3339 (WIN_END=$(date -u +%FT%TZ) while it is open); append both to $OUT/.rt.sh
amw query_range --data-urlencode step=300 \
  --data-urlencode 'query=sum by (pod, container) (increase(kube_pod_container_status_restarts_total{cluster="ci-dev-aks-mac-eus",namespace="kube-system",pod=~"ama-metrics.*"}[5m])) > 0' \
  --data-urlencode "start=$WIN_START" --data-urlencode "end=$WIN_END" \
| jq -r '.data.result[]|.metric.pod+"/"+.metric.container+" "+([.values[]|.[0]|todate]|join(","))'
# A sample at t covers (t-5m, t]. It is expected when: in_avoid "$t" || in_avoid "@$(( $(date -d "$t" +%s) - 300 ))"
```

**Grafana (API only, replaces Playwright in Step 7b).** `g` uses an Entra token for Azure Managed Grafana; there is no browser SSO. If the token fails or the API returns 401/403, mark `grafana-dashboards` `skipped`. That check is optional, because Step 7a has already confirmed the data.

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"
g datasources/uid/ci-dev-aks-eus-mac | jq -r .url    # pre-flight: must be the ci-dev AMW endpoint
for t in kubernetes-mixin node-exporter-mixin 'weatherapp%28custom%29'; do g "search?type=dash-db&tag=$t"; done \
| jq -rs '[.[][]|select(.folderUid=="azure-managed-prometheus")]|unique_by(.uid)|.[]|[.uid,.title]|@tsv'
# Per dashboard uid ($DASH): panel title plus its PromQL, with $cluster set and other template variables widened to .+ ($__ macros stay for Grafana)
g "dashboards/uid/$DASH" | jq -c --arg c ci-dev-aks-mac-eus '.dashboard.panels[]|(., .panels[]?)|select(.targets)
  |{title, exprs:[.targets[].expr // empty|gsub("\\$\\{?cluster\\}?";$c)|gsub("(=~|!~|!=|=)\"\\$\\{?(?!__)[A-Za-z0-9_]+(:[a-z]+)?\\}?\"";"=~\".+\"")]}'
# Per expression ($EXPR), over the window start to now in epoch ms ($FROM_MS, $TO_MS): 0 points means "No data" (the Step 7b exemptions still apply)
jq -n --arg e "$EXPR" --arg from "$FROM_MS" --arg to "$TO_MS" '{from:$from,to:$to,queries:[{refId:"A",datasource:{uid:"ci-dev-aks-eus-mac"},expr:$e,range:true,intervalMs:60000,maxDataPoints:300}]}' \
| g ds/query -X POST -d @- | jq '[.results[].frames[]?.data.values[1]?|length]|add // 0'
```

**Checks.** Record one `checks[]` entry per row, in this order:

| `name` | Source | Headless rule |
|--------|--------|---------------|
| `inputs` | — | Every input key is present and well-formed. |
| `candidate-build` | Phase 1 steps 1–2 | Run `buildRunId` has `buildNumber == candidateTag`, `sourceVersion == buildSha` and `sourceBranch == refs/heads/main`, and its `Build` stage succeeded. |
| `deploy-window` | Step 7b time range | Helm confirms each window (rules above). |
| `deploy-ci-dev-aks-mac-eus` | Phase 1 step 4 | Job `Deploy_AKS_Chart` ("Deploy/Validate: AKS dev cluster"), plus the helm revision status. |
| `deploy-ci-dev-aks-tests` | Phase 1 step 4 | Job `Deploy_AKS_Chart_Test_Cluster` ("Deploy/Validate: AKS tests cluster"), plus helm. |
| `deploy-ciprom-dev-aks-otlp` | Phase 1 step 4 | Job `Deploy_AKS_Chart_OTel_Cluster` ("Deploy/Validate: AKS OTEL cluster"), plus helm. |
| `deploy-ci-dev-arc-wcus` | Phase 1 step 4 | Job `Deploy_Chart_ARC` ("Deploy: Arc dev cluster"). |
| `testkube-aks` | Phase 1 step 3 | Job `Testkube` ("Test: AKS testkube tests"). Put the `Failed workflows:` and `Successful workflows:` lists from the "Run TestKube workflow" log in `details`. |
| `testkube-otel` | Phase 1 step 3 | Job `Testkube_OTel` ("Test: OTel AKS testkube tests"), same log rule. |
| `testkube-arc` | Phase 1 step 3 | Job `Testkube_ARC` ("Test: Arc testkube tests"), same log rule. |
| `testkube-summary` | Phase 1 step 4 | Job `TestKube_Summary`. Match it by YAML name only, because the upgrade notification job has the same display name. Optional; a failure is only `warn`. |
| `config-processing-979` | Phase 1b | Run `configTestsRunId` (rule below). |
| `pod-status`, `pod-restarts`, `container-logs`, `probes` | Phase 2 Steps 1–4 | Existing pass/fail rules, inside the window, with the avoid-window tolerance. |
| `config-sources`, `replicaset-config`, `daemonset-config` | Steps 5a–5c | Existing rules. Use a free local port and always kill the port-forward. |
| `metrics-ingestion` | Step 6 | Existing rule. |
| `grafana-data` | Step 7a | Existing rule. Also, a `query_range` of `count(up{cluster="ci-dev-aks-mac-eus"})` over the window shows no gap longer than 10 minutes outside the avoid window. |
| `grafana-dashboards` | Step 7b | The API route above. Optional. |

- **Status mapping:** PASS or ✅ → `pass`, WARN or ⚠️ → `warn`, FAIL or ❌ → `fail`, and ⏭️ or UNVERIFIED → `skipped`. Put what the report's Evidence column would hold in `details`.
- **Job results:** use the latest attempt, so a successful retry counts. `succeeded` → `pass`; `failed` or `canceled` → `fail`; `skipped`, missing or still running → `skipped` (never wait). `succeededWithIssues` is `warn` on a deploy job (name the failed task); on a TestKube job it is `pass` only if the log contains `All workflows completed successfully.`, otherwise `fail`. Don't downgrade a TestKube failure as flaky: the unblock step is "re-run the failed job in run `buildRunId`, then re-run this validation".
- **`config-processing-979`** passes only when the run is `completed` with result `succeeded`, every `Run tests for …` task and the setup tasks `Test ConfigTests workflow setup` and `Test HPA compatibility and KSM chart arguments` `succeeded`, no log has a `metadata.resourceVersion` apply error, and the run started inside the `ci-dev-aks-tests` window and finished before it closed. A failed task or a `partiallySucceeded`/`failed` run is `fail` (list the scenarios in `details`). A run that is still running or falls outside the window is `skipped`.

**Verdict:** `NOT_READY` if any check is `fail`; otherwise `UNVERIFIED` if a required check is `skipped` or missing (every check except `testkube-summary` and `grafana-dashboards` is required); otherwise `READY` (`warn` is allowed).

Record each check once with `chk`. For each blocker, call `unblock` with one concrete step. Write `report.md` from the Phase 3 template, with **Result** set to READY, NOT READY or UNVERIFIED. Then write and validate the verdict in one command. On success the scratch files are removed.

```bash
. "$RELEASE_TRAIN_OUTPUT_DIR/.rt.sh"; touch "$OUT/.checks.jsonl" "$OUT/.unblock.jsonl"
SUMMARY="..."   # one paragraph: candidate, windows, failures and gaps
REQUIRED='["inputs","candidate-build","deploy-window","deploy-ci-dev-aks-mac-eus","deploy-ci-dev-aks-tests","deploy-ciprom-dev-aks-otlp","deploy-ci-dev-arc-wcus","testkube-aks","testkube-otel","testkube-arc","config-processing-979","pod-status","pod-restarts","container-logs","probes","config-sources","replicaset-config","daemonset-config","metrics-ingestion","grafana-data"]'
jq -s --arg tag "$TAG" --arg summary "$SUMMARY" --argjson req "$REQUIRED" --slurpfile unblock "$OUT/.unblock.jsonl" '
  ([.[] | select(.status=="fail" or (.status=="skipped" and (.name|IN($req[])))) | "\(.name): \(.details)"]
   + [$req - [.[].name] | select(length>0) | "not evaluated: \(join(", "))"]) as $b
  | (if any(.[]; .status=="fail") then "NOT_READY" elif ($b|length)>0 then "UNVERIFIED" else "READY" end) as $v
  | {schemaVersion:1, skill:"validate-release-ready-image-cidev", verdict:$v, candidateTag:$tag, summary:$summary, checks:., blockers:$b,
     unblockSteps:(if $v=="READY" then [] elif ($unblock|length)>0 then $unblock else ["Resolve the blockers above, then re-run this validation"] end),
     generatedAt:(now|floor|todate)}' "$OUT/.checks.jsonl" > "$OUT/verdict.json"
jq -e --arg tag "$TAG" '.schemaVersion==1 and .skill=="validate-release-ready-image-cidev" and .candidateTag==$tag and (.summary|length)>0 and .summary!="..."
  and (.verdict|IN("READY","NOT_READY","UNVERIFIED")) and (.generatedAt|test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"))
  and all(.checks[]; .status|IN("pass","fail","warn","skipped"))
  and (if .verdict=="READY" then (.blockers|length)==0 and all(.checks[]; .status!="fail")
       else (.blockers|length)>0 and (.unblockSteps|length)>0 end)' "$OUT/verdict.json" >/dev/null \
  && rm -f "$OUT/.checks.jsonl" "$OUT/.unblock.jsonl" "$OUT/.rt.sh" || echo "verdict.json invalid: fix and rewrite it"
```

## Agent Execution Plan

**IMPORTANT**: You MUST execute ALL of the following phases in order. Do NOT skip any phase or step. Do NOT declare the image "ready" until every phase is complete.

### Phase 1: CI Pipeline Check
1. Find the latest build on `main` for pipeline definition 440 (project `azure`, org `github-private.visualstudio.com`).
2. Check the build result. If it failed, analyze build errors and identify which stage/job failed.
3. For TestKube failures, get the "Run TestKube workflow" task log and identify which test workflows passed/failed and why.
4. Record the CI results for all stages: Build, Deploy (all clusters), TestKube AKS, TestKube OTel, TestKube ARC.

### Phase 1b: Config-Processing Pipeline Check (required)
- Check the latest `main` run of [Azure.prometheus-collector.config.tests, definition 979](https://github-private.visualstudio.com/azure/_build?definitionId=979), project `azure`, org `github-private.visualstudio.com`. This is separate from build pipeline 440.
- Record its run ID/link, source commit, start/finish times, status, and result. Inspect the task timeline and per-scenario logs/results, not just the overall result: `continueOnError: true` can produce `partiallySucceeded` despite failing tests.
- Report each config scenario's failed/passed workflows, including both `configprocessingcommon` and the scenario-specific workflow. Check the invalid settings, custom config, and external-label scenarios explicitly. A workflow apply error (especially `metadata.resourceVersion`) invalidates the run even if an old workflow reports success.
- Correlate the run with the candidate image deployed to `ci-dev-aks-tests` using deployment records/logs. The pipeline source commit alone does not identify the deployed collector image. For candidate-specific evidence, the tests must run after that image was deployed.
- Mark this check PASS only for a completed, successful run with all scenarios passing and verified candidate-image coverage. Failed/partially successful runs are FAIL; missing, inaccessible, running, stale, or image-mismatched runs are unverified. Do not silently substitute an older green run or declare READY with failed/unverified coverage.
- Include these results in the report below. Do not automatically rerun this pipeline as a read-only check: it modifies configmaps on the shared test cluster.

### Phase 1.5: ADO API Fallback
If the ADO MCP tools (`list_builds`, `get_build`, etc.) fail with 401/403 or are unavailable, fall back to **direct ADO REST API calls** using `$env:ADO_PAT` with Basic auth:
```powershell
$base64Auth = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes(":$env:ADO_PAT"))
$headers = @{ "Authorization" = "Basic $base64Auth" }
Invoke-RestMethod -Uri "https://github-private.visualstudio.com/azure/_apis/build/builds?definitions=440&branchName=refs/heads/main&`$top=1&api-version=7.1" -Headers $headers
# Query config-processing runs with the same authentication:
Invoke-RestMethod -Uri "https://github-private.visualstudio.com/azure/_apis/build/builds?definitions=979&branchName=refs/heads/main&`$top=1&api-version=7.1" -Headers $headers
```
If `$env:ADO_PAT` is also missing, stop and ask the user to provide it.

### Phase 2: Manual Validation (ALL steps required)
Get credentials for `ci-dev-aks-mac-eus` cluster. Before running any kubectl commands, **verify the subscription and kubectl context** are correct:
```powershell
az account set --subscription "9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb"
az aks get-credentials -g ci-dev-aks-mac-eus-rg -n ci-dev-aks-mac-eus --overwrite-existing
kubectl config current-context  # must show "ci-dev-aks-mac-eus"
```
Then execute **every** step below:

5. **Step 1 — Pod Status**: Check ALL ama-metrics pod types (replicaset, linux daemonset, windows daemonset) are Running with correct image tags.
6. **Step 2 — Pod Restarts**: Check restart counts for ALL pod types. If any restarts > 0, investigate with `--previous` logs and events.
7. **Step 3 — Container Logs**: Check logs for errors in ALL containers across ALL pod types:
   - `prometheus-collector` in replicaset, linux daemonset, AND windows daemonset pods
   - `addon-token-adapter` / `addon-token-adapter-win` in all pod types
   - `config-reader` in all pod types (if present — may be merged into prometheus-collector)
8. **Step 4 — Liveness/Readiness Probes**: Verify probe configuration on all pod types using `kubectl describe`.
9. **Step 5a — Config Sources**: Check `ama-metrics-settings-configmap` and list every target with its enabled/disabled status and scrape interval (e.g. `kubelet = true, 30s`). Check for custom prometheus config configmaps (`ama-metrics-prometheus-config`, `ama-metrics-prometheus-config-node`, `ama-metrics-prometheus-config-node-windows`) and list which ones exist. List all PodMonitors (`kubectl get podmonitors --all-namespaces`) and ServiceMonitors (`kubectl get servicemonitors --all-namespaces`) with their namespace and name. All of these should be summarized in the report table.
10. **Step 5b — Replicaset Config Verification**: Port-forward to a replicaset pod (port 9090) and verify: scrape jobs match enabled settings, PodMonitor/ServiceMonitor targets discovered, no targets in `down` state.
11. **Step 5c — Daemonset Config Verification**: Port-forward to a linux daemonset pod (port 9090) and verify: node-level scrape jobs present (kubelet, cadvisor, node-exporter, etc.), no targets in `down` state. Also verify **environment variable replacement** in the `node-configmap` job (from `ama-metrics-prometheus-config-node`): the running config (from `/api/v1/status/config`) should have all `$NODE_NAME`, `$$NODE_NAME`, `$NODE_IP`, `$$NODE_IP` references replaced with actual node values (hostname and IP). Check both the `relabel_configs` replacement fields and the `static_configs` targets. Confirm via `/api/v1/targets` that the target labels (`instance`, any custom labels using these vars) contain resolved values, not raw `$NODE_NAME`/`$NODE_IP` strings. Report in the summary which env vars were verified and their resolved values.
12. **Step 6 — Metrics Ingestion**: Query the AMW endpoint to confirm metrics are flowing (count of `up`, `kube_pod_info`, `scrape_samples_scraped`).
13. **Step 7a — Grafana Data Verification (automated)**: Query AMW for ALL key metrics that power Grafana dashboards: `container_cpu_usage_seconds_total`, `container_memory_working_set_bytes`, `kubelet_running_pods`, `kube_pod_info`, `node_cpu_seconds_total`, `apiserver_request_total`, `coredns_dns_requests_total`, `kubeproxy_sync_proxy_rules_duration_seconds_count`, `windows_cs_physical_memory_bytes`. Verify all jobs report fresh data with no gaps.
14. **Step 7b — Grafana Visual Verification (Playwright MCP)**: Use the Playwright MCP server to open the CI dev Grafana instance (`https://cicd-graf-metrics-wcus-dkechtfecuadeuaw.wcus.grafana.azure.com`). 
    
    **Pre-flight checks (best-effort):** Before navigating to dashboards, verify the correct datasource and cluster values. These checks are best-effort — if Grafana API auth fails, fall back to the known values below:
    - Query Grafana API `GET /api/datasources` to list all prometheus datasources, confirm the UID `ci-dev-aks-eus-mac` exists and points to the correct AMW endpoint (`https://ci-dev-aks-eus-mac-mih6.eastus.prometheus.monitor.azure.com`).
    - Query `group by (cluster) (up)` via Grafana `POST /api/ds/query` to confirm the exact cluster label value matches `ci-dev-aks-mac-eus`.
    
    **Time range:** Determine when the image was deployed using `helm history ama-metrics -n default` (preferred) or the earliest pod creation timestamp from Step 1 as a fallback. Set the Grafana time range to cover the full period since deployment with a buffer (e.g., if deployed 18h ago, use `from=now-24h&to=now`). Do NOT use a fixed `from=now-1h` — this would miss data gaps that occurred shortly after deployment.
    
    Query the Grafana API to discover dashboards with the following tags, making a separate call for each tag:
    - `/api/search?tag=kubernetes-mixin&type=dash-db` — core Kubernetes dashboards
    - `/api/search?tag=node-exporter-mixin&type=dash-db` — Node Exporter dashboards
    - `/api/search?tag=weatherapp(custom)&type=dash-db` — custom weatherapp dashboards
    
    Deduplicate results by dashboard UID. For each discovered dashboard in the `Azure Managed Prometheus` folder (folderUid: `azure-managed-prometheus`), navigate to it with the correct datasource and cluster variables: `var-datasource=ci-dev-aks-eus-mac&var-cluster=ci-dev-aks-mac-eus&from=<deployment-aware-range>`. The datasource UID `ci-dev-aks-eus-mac` corresponds to `Managed_Prometheus_ci-dev-aks-eus-mac` which points to the ci-dev AMW endpoint. Wait for panels to load, and check for "No data" panels. Use Playwright's `page.locator('text="No data"').count()` to efficiently detect empty panels. Report a table of all dashboards grouped by tag with their total panel count and "No data" panel count. "No data" on error-rate, throttling, or swap I/O panels is expected when the system is healthy. If Playwright MCP is unavailable or auth fails, fall back to informing the user to verify manually.

### Phase 3: Summary and Verdict
15. Generate a **Validation Summary Report** using the template below. Fill in every row with actual results and the evidence that led to your pass/fail determination. Do NOT leave any row blank.
16. Declare verdict: READY or NOT READY, with justification for any failures or warnings.

#### Validation Summary Report Template

```
## Validation Summary Report
**Image:** <full image tag, e.g. 6.27.0-main-04-10-2026-a2c43cc1>
**Build:** <ADO build ID>
**Date:** <validation date>
**Cluster:** ci-dev-aks-mac-eus

### Phase 1: CI Pipeline Results
| Stage | Result | Details |
|-------|--------|---------|
| Build | ✅/❌ | <all images built? any build errors?> |
| Deploy_AKS_Chart | ✅/❌ | <helm upgrade succeeded?> |
| Deploy_AKS_Chart_Test_Cluster | ✅/❌ | |
| Deploy_AKS_Chart_OTel_Cluster | ✅/❌ | |
| Deploy_Chart_ARC | ✅/❌ | |
| Testkube (AKS) | ✅/❌/⚠️ | <list each workflow: containerstatus, livenessprobe, prometheusui, operator, querymetrics — passed/failed/skipped. If failed, include root cause.> |
| Testkube_OTel | ✅/❌ | <list each workflow result> |
| Testkube_ARC | ✅/❌ | <list each workflow result> |
| TestKube_Summary | ✅/❌ | |
| Config processing (979) | PASS/FAIL/UNVERIFIED | <run ID/link, source commit, times, status/result, candidate image/deployment evidence, and each scenario's workflow results; include setup/apply failures> |

### Phase 2: Manual Validation Results
| Step | Result | Evidence |
|------|--------|----------|
| 1. Pod Status | ✅/❌ | <# of RS pods, DS pods, Win DS pods running. Image tag confirmed.> |
| 2. Pod Restarts | ✅/❌ | <restart counts for each pod type. If >0, root cause.> |
| 3. Container Logs | ✅/❌/⚠️ | <errors found? In which container/pod type? Transient or ongoing? Timestamp of errors vs deployment time.> |
| 4. Liveness/Readiness Probes | ✅/❌ | <probes configured on all pod types? Any probe failures in events?> |
| 5a. Config Sources | ✅/❌ | <List every target from ama-metrics-settings-configmap with enabled/disabled status and scrape interval (e.g. "kubelet = true, 30s; coredns = true, 30s; ..."). List custom configmaps present (ama-metrics-prometheus-config, -node, -node-windows). List all PodMonitors and ServiceMonitors with namespace/name (e.g. "PodMonitors: default/referenceapp. ServiceMonitors: default/referenceapp").> |
| 5b. Replicaset Config | ✅/❌ | <# scrape jobs in running config, # active targets, # down targets. Do jobs match enabled settings?> |
| 5c. Daemonset Config | ✅/❌ | <# scrape jobs in running config, # active targets, # down targets. Node-level jobs present? Env var replacement: verify node-configmap job has $NODE_NAME/$NODE_IP replaced with actual values in relabel_configs and static_configs. Report resolved values (e.g. "NODE_NAME→aks-pool-vmss000000, NODE_IP→10.240.0.49, static target→10.240.0.49:19100"). Confirm target labels show resolved values, not raw $-prefixed strings.> |
| 6. Metrics Ingestion | ✅/❌ | <count(up), count(kube_pod_info), count(scrape_samples_scraped) from AMW query.> |
| 7a. Grafana Data (API) | ✅/❌ | <series counts for: container_cpu, container_memory, kubelet, kube_pod_info, node_cpu, apiserver_request, coredns, kubeproxy, windows. # of jobs reporting. Latest data timestamp — is it fresh?> |
| 7b. Grafana Visual (Playwright) | ✅/❌/⏭️ | <Query Grafana API for dashboards with tags: `kubernetes-mixin`, `node-exporter-mixin`, and `weatherapp(custom)`. Deduplicate by UID. Verify datasource UID and cluster label (best-effort). Set time range to cover full deployment window (not just last 1h). For each dashboard in the Azure Managed Prometheus folder, list: tag, dashboard title, total panel count, "No data" panel count, and assessment. Group results by tag. If any unexpected panel shows "No data", list the dashboard and panel title. If Playwright unavailable: mark ⏭️> |

### Verdict
**Result:** READY / NOT READY
**Justification:** <explain why the image is ready or not. If any steps failed, explain whether the failure is a real issue or a false positive and why.>
```

#### How to determine pass/fail for each step

- **Config processing (979)**: PASS only when the latest run is completed/successful, every scenario passed without setup/apply errors, and its tested collector image is verified to match the candidate. Otherwise report FAIL or UNVERIFIED as described in Phase 1b; this blocks READY.
- **Pod Status**: PASS if all pods across all 3 types (RS, DS, Win DS) are `Running` with `READY` matching expected container count and the image tag matches the expected release version.
- **Pod Restarts**: PASS if all restart counts are 0. WARN if restarts occurred but root cause is identified as transient (e.g., node scaling). FAIL if restarts are ongoing or unexplained.
- **Container Logs**: PASS if no error-level log entries exist after deployment time. WARN if only transient startup errors exist (e.g., target allocator connection refused during pod init) that resolved within seconds. FAIL if ongoing errors exist.
- **Liveness/Readiness Probes**: PASS if probes are configured on all containers that should have them and no probe failure events exist. FAIL if probes are missing or failing.
- **Config Sources**: PASS if the enabled targets in `ama-metrics-settings-configmap` match expectations, scrape intervals are set, and expected PodMonitors/ServiceMonitors exist.
- **Replicaset Config**: PASS if every enabled default target appears as a scrape job in the running config, PodMonitor/ServiceMonitor targets are discovered, and zero targets are `down`. Note: the target allocator distributes targets across replicas, so a single pod will only show a subset of total targets — this is expected.
- **Daemonset Config**: PASS if node-level jobs (kubelet, cadvisor, node-exporter, kappie-basic, etc.) are present, zero targets are `down`, AND environment variable replacement is working correctly in the `node-configmap` job. Verify by checking the running config (`/api/v1/status/config`): `$NODE_NAME` and `$$NODE_NAME` should be replaced with the actual node hostname, `$NODE_IP` and `$$NODE_IP` with the actual node IP, and `$NODE_IP:<port>` in static_configs targets should resolve to `<real-IP>:<port>`. Also confirm via `/api/v1/targets` that target labels contain resolved values. FAIL if any `$NODE_NAME` or `$NODE_IP` literal strings remain in the running config or target labels.
- **Metrics Ingestion**: PASS if `count(up)` returns a reasonable number (>0), `kube_pod_info` and `scrape_samples_scraped` are present. FAIL if any query returns 0 or errors.
- **Grafana Dashboard Metrics**: PASS if all key metrics have non-zero series counts AND the latest data timestamp is within the last 5 minutes (no data gaps). FAIL if any key metric returns 0 series or data is stale. For Step 7b, the Grafana time range MUST cover the full period since the image was deployed (use `helm history ama-metrics -n default` or pod creation timestamps to determine deployment time, then add a buffer). Query the Grafana API for dashboards with three tags: `kubernetes-mixin`, `node-exporter-mixin`, and `weatherapp(custom)`. Before navigating to dashboards, verify (best-effort) that the datasource UID points to the correct AMW endpoint and that the cluster label value is correct by querying `/api/datasources` and `/api/ds/query`. If these API calls fail, proceed with the known datasource/cluster values. Deduplicate by dashboard UID, then use Playwright to visit each dashboard in the Azure Managed Prometheus folder and check for "No data" panels. PASS if all primary data panels show data — "No data" on error-rate panels (Config Error Count, Operation Error Rate), CPU Throttling, and Swap I/O panels is expected when the system is healthy. FAIL if core data panels (CPU Usage, Memory Usage, target counts, etc.) show "No data". If Playwright MCP is unavailable or Azure AD auth fails, mark 7b as ⏭️ (skipped) and note the fallback — data availability was confirmed via AMW API in 7a.

---

## Overview

After a version bump PR merges to `main`, the [Azure.prometheus-collector pipeline](https://github-private.visualstudio.com/azure/_build?definitionId=440) automatically builds images, deploys them to CI dev clusters, and runs TestKube validation tests. This skill covers:

1. Understanding the automated CI validation pipeline.
2. Debugging test failures from the pipeline.
3. Manually validating the image on the `ci-dev-aks-mac-eus` cluster when needed.

### When to Use

- A version bump PR just merged and you want to confirm the image is release-ready.
- The CI pipeline failed on the TestKube validation stage and you need to diagnose why.
- You want to manually re-run or validate tests on the CI dev cluster.

---

## Pipeline Architecture

The pipeline (definition ID `440`, project `azure`, org `github-private.visualstudio.com`) runs these stages on `main` branch merges:

### Build Stage
- Builds Linux, Windows, CCP, target allocator, and config reader images.
- Pushes to `cidev` MCR: `mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images:<TAG>`
- Produces Helm chart artifacts.

### Deploy Stages (parallel)
| Stage | Cluster | Region | Purpose |
|-------|---------|--------|---------|
| `Deploy_AKS_Chart` | `ci-dev-aks-mac-eus` | eastus | Primary AKS validation |
| `Deploy_AKS_Chart_Test_Cluster` | `ci-dev-aks-tests` | centralus | Config processing tests |
| `Deploy_AKS_Chart_OTel_Cluster` | `ciprom-dev-aks-otlp` | westus3 | OTel/OTLP validation |
| `Deploy_Chart_ARC` | `ci-dev-arc-wcus` | westcentralus | Arc extension validation |
| `Deploy_AKS_Chart_OTel_Upgrade_Cluster` | `ciprom-upgrade-bot` | westus3 | OTel upgrade (only on `bot/*` branches) |

Each deploy stage:
1. Waits for images to appear in MCR (polls up to 10 minutes).
2. Substitutes image tags into Chart.yaml and values.yaml.
3. Runs `helm upgrade` with the new chart on the target cluster.
4. Also deploys Retina (network observability) on AKS clusters.

### TestKube Stages (after deploy)
| Stage | Depends On | Test CRs File | Target Env |
|-------|-----------|---------------|------------|
| `Testkube` | `Deploy_AKS_Chart` | `testkube-test-crs.yaml` | AKS |
| `Testkube_OTel` | `Deploy_AKS_Chart_OTel_Cluster` | `testkube-test-crs-otel.yaml` | OTel |
| `Testkube_ARC` | `Deploy_Chart_ARC` | `testkube-test-crs-arc.yaml` | ARC |
| `Testkube_OTel_Upgrade` | `Deploy_AKS_Chart_OTel_Upgrade_Cluster` | `testkube-test-crs-otelcollector-upgrade.yaml` | OTelCollector-Upgrade |

Each TestKube stage runs `run-testkube-workflow.sh` which:
1. Installs TestKube CLI.
2. Applies test workflow CRs and configmaps to the cluster.
3. Deploys the prometheus reference app.
4. Waits 360s (default) for cluster readiness.
5. Discovers and runs all test workflows sequentially.
6. Collects results into `testkube-results-<ENV>.json`.

### Summary Stage
`TestKube_Summary` aggregates results from AKS, OTel, and ARC TestKube stages and sends a notification.

---

## Test Workflows

### AKS Tests (`testkube-test-crs.yaml`)

All tests use Ginkgo framework with label filter `!(arc-extension,linux-daemonset-custom-config,otlp)`:

| Workflow | Test Suite | What It Validates |
|----------|-----------|-------------------|
| `containerstatus` | `./containerstatus` | All ama-metrics containers are running and healthy |
| `livenessprobe` | `./livenessprobe` | Liveness probes pass (90m timeout) |
| `prometheusui` | `./prometheusui` | Prometheus UI is accessible and functional |
| `operator` | `./operator` | CRD operator (azmonitoring.coreos.com) works correctly |
| `querymetrics` | `./querymetrics` | Metrics are ingested and queryable from Azure Monitor Workspace |

### OTel Tests (`testkube-test-crs-otel.yaml`)

Same test suites with label filter `!(arc-extension,linux-daemonset-custom-config,fips,mdsd)` — validates OTLP pipeline-specific behavior.

### ARC Tests (`testkube-test-crs-arc.yaml`)

Uses `!(linux-daemonset-custom-config,otlp)` filter — includes Arc extension tests.

### OTel Upgrade Tests (`testkube-test-crs-otelcollector-upgrade.yaml`)

Same 5 workflows. Only runs on `bot/*` branches (IS_OTEL_UPGRADE_BRANCH).

---

## Debugging CI Pipeline Failures

### Step 1: Get Build Status

Use the ADO MCP tools (requires `github-private.visualstudio.com` org):

```
Get build info: buildId=<ID>, project=azure
Analyze build errors: buildId=<ID>, project=azure
```

Key things to check:
- `result`: `failed` vs `partiallySucceeded`
- `finishTime - startTime`: if >4h, likely a timeout
- Error summary for `TestKube tests failed` messages

### Step 2: Identify Which Stage Failed

Look at the error messages from `analyze_build_errors`:
- `"TestKube tests failed"` — a TestKube workflow failed
- `"TestKube results file not found"` — the run script crashed before producing results
- `"Images are not published to mcr within the timeout"` — MCR push delay
- `"Helm lint failed"` — chart issue (build stage, not test)

### Step 3: Get TestKube Logs

The TestKube run log is in the "Run TestKube workflow" task. Find it by searching build logs for content containing `run-testkube-workflow.sh` or `Running workflow:`.

Look for:
- Which workflow failed: `<workflow> TestWorkflow failed. Execution ID: <id>`
- The `TestWorkflow Summary` section at the end listing failed/successful workflows
- Individual workflow execution output from `kubectl testkube watch`

### Step 4: Common Failure Patterns

| Pattern | Cause | Resolution |
|---------|-------|------------|
| Timeout after ~5h | `livenessprobe` test has 90m Ginkgo timeout + 6m sleep per workflow | Check if pods are crashlooping |
| `querymetrics` fails | Metrics not reaching AMW | Check ME/MDSD logs, AMW endpoint connectivity |
| `containerstatus` fails | Pod not running | Check image pull errors, node scheduling |
| `operator` fails | CRD not installed or operator crash | Check operator pod logs |
| `No testworkflows found` | TestKube CRs not applied | Check kubectl apply step |
| `Could not find execution ID` | TestKube API server issue | Check testkube namespace pods |

---

## Manual Validation

### Prerequisites

- Azure CLI with `ContainerInsights_Build_Subscription` access
- `kubectl` and `helm` installed

### Step 1: Get Cluster Credentials

```bash
az aks get-credentials -g ci-dev-aks-mac-eus-rg -n ci-dev-aks-mac-eus
```

### Step 2: Check Deployment Status

```bash
# Check all ama-metrics pods are running
kubectl get pods -n kube-system -l rsName=ama-metrics
kubectl get pods -n kube-system -l dsName=ama-metrics-node
kubectl get pods -n kube-system -l dsName=ama-metrics-win-node

# Check image tags match expected version
kubectl get pods -n kube-system -l rsName=ama-metrics -o jsonpath='{.items[0].spec.containers[*].image}'

# Check for crashloops
kubectl get pods -n kube-system | grep ama-metrics | grep -v Running
```

### Step 3: Check for Pod Restarts

After the new version deploys, check all ama-metrics pods for restart counts. Restarts indicate containers are crashlooping or failing health checks.

```bash
# Check restart counts for all ama-metrics pods (replicaset, linux daemonset, windows daemonset)
kubectl get pods -n kube-system -l rsName=ama-metrics -o custom-columns="NAME:.metadata.name,READY:.status.conditions[?(@.type=='Ready')].status,RESTARTS:.status.containerStatuses[*].restartCount,AGE:.metadata.creationTimestamp"
kubectl get pods -n kube-system -l dsName=ama-metrics-node -o custom-columns="NAME:.metadata.name,READY:.status.conditions[?(@.type=='Ready')].status,RESTARTS:.status.containerStatuses[*].restartCount,AGE:.metadata.creationTimestamp"
kubectl get pods -n kube-system -l dsName=ama-metrics-win-node -o custom-columns="NAME:.metadata.name,READY:.status.conditions[?(@.type=='Ready')].status,RESTARTS:.status.containerStatuses[*].restartCount,AGE:.metadata.creationTimestamp"
```

If any pod has restarts > 0, investigate the root cause:

```bash
# Identify which container(s) restarted and why
kubectl get pods -n kube-system -l rsName=ama-metrics -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{range .status.containerStatuses[*]}  {.name}: restarts={.restartCount} ready={.ready} reason={.lastState.terminated.reason} exitCode={.lastState.terminated.exitCode}{"\n"}{end}{end}'

# Same for daemonset pods
kubectl get pods -n kube-system -l dsName=ama-metrics-node -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{range .status.containerStatuses[*]}  {.name}: restarts={.restartCount} ready={.ready} reason={.lastState.terminated.reason} exitCode={.lastState.terminated.exitCode}{"\n"}{end}{end}'

# Check events for restart-related issues (OOMKilled, CrashLoopBackOff, probe failures)
kubectl get events -n kube-system --sort-by='.lastTimestamp' --field-selector reason!=Pulling,reason!=Pulled | grep ama-metrics | tail -20

# Get logs from the previous (crashed) container instance
kubectl logs -n kube-system <POD_NAME> -c <CONTAINER_NAME> --previous --tail=100
```

Common restart reasons:
| Exit Code / Reason | Meaning | Action |
|--------------------|---------|--------|
| `OOMKilled` (exit 137) | Container exceeded memory limit | Check memory usage patterns, may need limit increase |
| `Error` (exit 1) | Application error on startup | Check `--previous` logs for stack trace |
| `CrashLoopBackOff` | Repeated crashes | Check events + previous logs for root cause |
| Liveness probe failure | Container unresponsive | Check if collector is hung, review probe config |

### Step 4: Verify Container Health

```bash
# Check logs for errors across all ama-metrics pod types

# Replicaset pods
kubectl logs -n kube-system -l rsName=ama-metrics -c prometheus-collector --tail=50
kubectl logs -n kube-system -l rsName=ama-metrics -c addon-token-adapter --tail=50
kubectl logs -n kube-system -l rsName=ama-metrics -c config-reader --tail=50

# Linux daemonset pods (check one representative node)
kubectl logs -n kube-system -l dsName=ama-metrics-node -c prometheus-collector --tail=50
kubectl logs -n kube-system -l dsName=ama-metrics-node -c addon-token-adapter --tail=50
kubectl logs -n kube-system -l dsName=ama-metrics-node -c config-reader --tail=50

# Windows daemonset pods
kubectl logs -n kube-system -l dsName=ama-metrics-win-node -c prometheus-collector --tail=50
kubectl logs -n kube-system -l dsName=ama-metrics-win-node -c addon-token-adapter --tail=50
kubectl logs -n kube-system -l dsName=ama-metrics-win-node -c config-reader --tail=50

# Check liveness/readiness probe status across all pod types
kubectl describe pods -n kube-system -l rsName=ama-metrics | grep -A5 "Liveness\|Readiness"
kubectl describe pods -n kube-system -l dsName=ama-metrics-node | grep -A5 "Liveness\|Readiness"
kubectl describe pods -n kube-system -l dsName=ama-metrics-win-node | grep -A5 "Liveness\|Readiness"
```

### Step 5: Verify Config and Targets via Port-Forward

Port-forward to the Prometheus endpoint on the ama-metrics pod and query the HTTP API to verify the running configuration matches what is configured through configmaps and pod/service monitors.

#### 5a: Get the expected configuration sources

```bash
# Check which default scrape targets are enabled in the settings configmap
kubectl get configmap ama-metrics-settings-configmap -n kube-system -o jsonpath='{.data.default-scrape-settings-enabled}'

# Check custom prometheus scrape config (if any)
kubectl get configmap ama-metrics-prometheus-config -n kube-system -o yaml 2>/dev/null || echo "No custom prometheus config configmap"

# List all PodMonitors and ServiceMonitors the operator should discover
kubectl get podmonitors --all-namespaces -o custom-columns="NAMESPACE:.metadata.namespace,NAME:.metadata.name,SELECTOR:.spec.selector"
kubectl get servicemonitors --all-namespaces -o custom-columns="NAMESPACE:.metadata.namespace,NAME:.metadata.name,SELECTOR:.spec.selector"
```

#### 5b: Query the running Prometheus config and compare

```bash
# Get the replicaset pod name
RS_POD=$(kubectl get pods -n kube-system -l rsName=ama-metrics -o jsonpath='{.items[0].metadata.name}')

# Port-forward to Prometheus (port 9090) in the background
kubectl port-forward -n kube-system $RS_POD 9090:9090 &
PF_PID=$!

# Get the active scrape job names from the running config
curl -s http://localhost:9090/api/v1/status/config | jq -r '.data.yaml' | grep 'job_name:' | sort

# Compare against expected defaults — each enabled target in ama-metrics-settings-configmap
# should appear as a scrape job (e.g., kubelet=true means a job_name containing "kubelet")

# Check all targets and their health status
curl -s http://localhost:9090/api/v1/targets | jq '.data.activeTargets[] | {job: .labels.job, instance: .labels.instance, health, lastError}'

# List only DOWN targets
curl -s http://localhost:9090/api/v1/targets | jq '.data.activeTargets[] | select(.health == "down") | {job: .labels.job, instance: .labels.instance, lastError}'

# Verify PodMonitor/ServiceMonitor targets are discovered by the target allocator
# These show up as jobs with names matching the monitor name
curl -s http://localhost:9090/api/v1/targets | jq '[.data.activeTargets[].labels.job] | unique | sort'

kill $PF_PID
```

#### 5c: Verify daemonset config

The linux daemonset uses a separate custom config configmap (`ama-metrics-prometheus-config-node`) and the windows daemonset uses `ama-metrics-prometheus-config-node-windows`. Verify these match what the running daemonset collector has loaded.

```bash
# Check the daemonset-specific custom prometheus config (if any)
kubectl get configmap ama-metrics-prometheus-config-node -n kube-system -o yaml 2>/dev/null || echo "No custom node prometheus config"
kubectl get configmap ama-metrics-prometheus-config-node-windows -n kube-system -o yaml 2>/dev/null || echo "No custom windows node prometheus config"

# Port-forward to a linux daemonset pod and compare
DS_POD=$(kubectl get pods -n kube-system -l dsName=ama-metrics-node -o jsonpath='{.items[0].metadata.name}')
kubectl port-forward -n kube-system $DS_POD 9090:9090 &
PF_PID=$!

# Daemonset should have node-level jobs (kubelet, cadvisor, nodeexporter, etc.)
curl -s http://localhost:9090/api/v1/status/config | jq -r '.data.yaml' | grep 'job_name:' | sort

# Verify custom scrape jobs from ama-metrics-prometheus-config-node are present
curl -s http://localhost:9090/api/v1/targets | jq '.data.activeTargets[] | {job: .labels.job, health}'

# Check for DOWN targets
curl -s http://localhost:9090/api/v1/targets | jq '.data.activeTargets[] | select(.health == "down") | {job: .labels.job, instance: .labels.instance, lastError}'

kill $PF_PID
```

#### What to verify

- Each target enabled in `ama-metrics-settings-configmap` (`kubelet=true`, `cadvisor=true`, etc.) has a corresponding scrape job in the running config
- Custom scrape jobs from `ama-metrics-prometheus-config` configmap appear in the running config
- All PodMonitors and ServiceMonitors are discovered and show up as active targets
- No targets are in `down` health state
- Scrape intervals match what is set in `default-targets-scrape-interval-settings`

### Step 6: Verify Metrics Ingestion

Query the Azure Monitor Workspace endpoint to confirm metrics are flowing:
- AKS AMW endpoint: `https://ci-dev-aks-eus-mac-mih6.eastus.prometheus.monitor.azure.com`
- Client ID: `c7f895bb-c4f6-45af-be82-2273a424e237`

### Step 7: Verify Grafana Dashboards

This step has two parts: automated data verification (what the CLI agent can do) and visual dashboard verification (requires a browser or Grafana API access).

#### 7a: Automated — Verify dashboard data exists via AMW API (CLI agent does this)

Query the AMW PromQL API directly to confirm the underlying metrics that power Grafana dashboards exist and are fresh. This proves data is flowing into the AMW but does NOT verify that Grafana dashboards render correctly.

```bash
# Get an access token for the AMW
TOKEN=$(az account get-access-token --resource "https://prometheus.monitor.azure.com" --query accessToken -o tsv)
AMW="https://ci-dev-aks-eus-mac-mih6.eastus.prometheus.monitor.azure.com"

# Query key metrics that power Grafana dashboards
for metric in container_cpu_usage_seconds_total container_memory_working_set_bytes kubelet_running_pods kube_pod_info node_cpu_seconds_total apiserver_request_total coredns_dns_requests_total kubeproxy_sync_proxy_rules_duration_seconds_count windows_cs_physical_memory_bytes; do
  count=$(curl -s -H "Authorization: Bearer $TOKEN" "$AMW/api/v1/query?query=count($metric)" | jq -r '.data.result[0].value[1] // "0"')
  echo "$metric: $count series"
done

# Verify data freshness — check that all jobs have recent data (within last 5 minutes)
curl -s -H "Authorization: Bearer $TOKEN" "$AMW/api/v1/query?query=max(up) by (job)" | jq -r '.data.result[] | "\(.metric.job): \(.value[0] | todate)"'
```

**What this proves:** The metrics exist in the AMW with non-zero series counts and fresh timestamps. If data is present and recent here, the Grafana dashboards will show it (assuming Grafana is correctly configured).

**What this does NOT prove:** That Grafana is accessible, dashboards are configured, panels render without errors, or there are no visual anomalies.

#### 7b: Automated — Visual Grafana dashboard verification via Playwright MCP

Use the Playwright MCP server (`@playwright/mcp`) to open the Grafana instance in a browser and verify dashboards visually. This requires the Playwright MCP server to be configured in `~/.copilot/mcp-config.json`.

**Prerequisites:**
- Playwright MCP server added to MCP config (see below)
- User must be logged into Azure in their browser (Grafana uses Azure AD SSO)

**MCP config entry:**
```json
{
  "playwright": {
    "type": "local",
    "command": "npx",
    "tools": ["*"],
    "args": ["@playwright/mcp@latest"]
  }
}
```

**Procedure:**

1. Use Playwright MCP `browser_navigate` to open the CI dev Grafana instance:
   - URL: `https://cicd-graf-metrics-wcus-dkechtfecuadeuaw.wcus.grafana.azure.com/`
   - If an Azure AD login page appears, inform the user they need to complete authentication in the browser window that Playwright opened, then retry.

2. Once in Grafana, navigate to the **Azure Managed Prometheus** dashboard folder:
   - Use `browser_navigate` to go to: `https://cicd-graf-metrics-wcus-dkechtfecuadeuaw.wcus.grafana.azure.com/dashboards/f/azure-managed-prometheus/`
   - Or use `browser_click` to navigate via the sidebar: Dashboards → Browse → Azure Managed Prometheus

3. Navigate to the dashboard folder listing page and use `browser_snapshot` to get the list of ALL dashboards in the folder. Record the full list.

4. For **every** dashboard in the folder, open it and verify ALL panels have data:
   - Use `browser_navigate` or `browser_click` to open the dashboard
   - Use `browser_snapshot` to get the full accessibility tree of the dashboard page
   - Search the snapshot for ALL panel titles — each panel should have associated data values
   - Search for "No data", "No values", or empty panel indicators — flag any panel that shows these
   - Record: dashboard name, total panel count, panels with data, panels with "No data"
   - Do NOT skip any dashboard. Do NOT stop after a few dashboards.

5. On each dashboard, also verify:
   - The time range picker shows a recent range (e.g., "Last 1 hour")
   - Scroll down to check panels below the fold — use `browser_snapshot` after scrolling to capture all panels
   - If the dashboard has multiple rows/sections that are collapsed, expand them before taking the snapshot

6. Record results in the summary report: list every dashboard checked, total panels per dashboard, and any panels showing "No data" with the panel title.

**Fallback:** If Playwright MCP is not available or authentication fails, fall back to the AMW API approach in Step 7a and inform the user that visual verification must be done manually.

#### What was previously here: manual visual verification checklist

If Playwright MCP is unavailable, the user should manually verify in a browser:

1. Navigate to the Grafana portal and select the data source connected to the CI dev AMW.
2. Set the time range to start from when the new image was deployed (check the Helm upgrade timestamp from the pipeline or `helm history ama-metrics -n default`). Do NOT use a fixed short window like "Last 1 hour" — ensure coverage from deployment time to now.
3. Go through each dashboard under the **Azure Managed Prometheus** folder:
   - **Kubernetes / Compute Resources / Cluster** — verify CPU, memory, and network panels have data
   - **Kubernetes / Compute Resources / Namespace (Pods)** — verify per-namespace metrics
   - **Kubernetes / Compute Resources / Node (Pods)** — verify node-level panels
   - **Kubernetes / Compute Resources / Pod** — verify pod-level panels
   - **Kubernetes / Compute Resources / Workload** — verify workload-level panels
   - **Kubernetes / Kubelet** — verify kubelet metrics
   - **Kubernetes / API server** — verify apiserver metrics (if enabled)
   - **Node Exporter / Nodes** — verify node exporter panels
   - Any other custom dashboards present
4. For each dashboard, confirm:
   - No gaps in data starting from the deployment time
   - No panels showing "No data" that were previously populated
   - Metric values look reasonable (no unexpected zeroes or spikes)
   - The `cluster` label matches the expected CI dev cluster name

#### Automation via Playwright MCP

With the Playwright MCP server configured, the agent can automate visual Grafana verification by:
1. Opening the Grafana URL in a Playwright-controlled browser
2. Taking accessibility snapshots of each dashboard page
3. Searching snapshots for "No data" indicators
4. Recording which dashboards have full data coverage

**Limitation:** Azure Managed Grafana uses Azure AD SSO. If the user is not already authenticated in the browser, Playwright will encounter a login page. In this case, the agent should ask the user to complete the Azure AD login in the Playwright browser window, then retry navigation. Alternatively, if a Grafana service account token is available, the agent can use the Grafana HTTP API directly (no browser needed).

---

## Release Readiness Checklist

Before declaring an image ready for production:

**CI Pipeline (automated)**
- [ ] CI pipeline build completed (build stage succeeded)
- [ ] Config-processing pipeline 979 passed all scenarios for the candidate image, with run/deployment evidence recorded and no stale workflow execution
- [ ] All images published to cidev MCR
- [ ] `Deploy_AKS_Chart` succeeded — Helm upgrade on ci-dev-aks-mac-eus
- [ ] `Testkube` (AKS) — all 5 workflows passed
- [ ] `Testkube_OTel` — all workflows passed
- [ ] `Testkube_ARC` — all workflows passed
- [ ] `TestKube_Summary` notification sent

**Manual Validation**
- [ ] All ama-metrics pods running (replicaset, linux daemonset, windows daemonset) with correct image tags
- [ ] No pod restarts after new version deployed; if restarts occurred, root cause identified and resolved
- [ ] Container logs show no errors across all pod types and containers (prometheus-collector, addon-token-adapter, config-reader)
- [ ] Prometheus config matches configmap sources — enabled default targets in `ama-metrics-settings-configmap` appear as active scrape jobs
- [ ] Custom scrape config from `ama-metrics-prometheus-config` (replicaset) and `ama-metrics-prometheus-config-node` (daemonset) reflected in running config
- [ ] All PodMonitors and ServiceMonitors discovered and showing as active targets
- [ ] No scrape targets in `down` health state
- [ ] Metrics flowing to Azure Monitor Workspace (queryable via AMW endpoint)
- [ ] All Grafana dashboards under Azure Managed Prometheus show data with no gaps since deployment time

---

## Cluster Reference

| Cluster | Resource Group | Subscription | AMW Endpoint |
|---------|---------------|--------------|--------------|
| ci-dev-aks-mac-eus | ci-dev-aks-mac-eus-rg | 9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb | ci-dev-aks-eus-mac-mih6.eastus.prometheus.monitor.azure.com |
| ciprom-dev-aks-otlp | ciprom-dev-aks-otlp | 9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb | ci-prom-dev-aks-otlp-geaqdgeuapfeh8b2.westus3.prometheus.monitor.azure.com |
| ci-dev-arc-wcus | ci-dev-arc-wcus | 9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb | ci-dev-arc-amw-p3eu.eastus.prometheus.monitor.azure.com |
| ciprom-upgrade-bot | ciprom-upgrade-bot | 9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb | ciprom-upgrade-bot-e4c4gvcgcqd7awhw.westus3.prometheus.monitor.azure.com |

---

## Key Files

| File | Purpose |
|------|---------|
| `.pipelines/azure-pipeline-build.yml` | Main CI/CD pipeline definition |
| `otelcollector/test/testkube/run-testkube-workflow.sh` | TestKube orchestration script |
| `otelcollector/test/testkube/testkube-test-crs.yaml` | AKS test workflow definitions |
| `otelcollector/test/testkube/testkube-test-crs-otel.yaml` | OTel test workflow definitions |
| `otelcollector/test/testkube/testkube-test-crs-arc.yaml` | ARC test workflow definitions |
| `otelcollector/test/testkube/testkube-test-crs-otelcollector-upgrade.yaml` | OTel upgrade test definitions |
| `otelcollector/test/ginkgo-e2e/` | Ginkgo test source code |
