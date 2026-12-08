# Cluster scenarios

`run-scenario.py` resolves Build-stage ama-metrics image digests, deploys
them to dedicated AKS clusters, and runs existing Ginkgo suites through TestKube. Pipeline 440
calls it once per scenario after its Build stage succeeds on `sre/*` branches.

## Layout

| Path | Purpose |
|---|---|
| `matrix.json` | Scenario rows plus build image inputs, container roles and runtime requirements. |
| `clusters/` | Bicep for the AKS host (`aks.bicep`, `pools.bicep`, `proxy.bicep`) and one `.bicepparam` per profile. |
| `settings/` | Customer settings fixtures; `catalog.json` lists each variant's ConfigMaps, custom resources and Ginkgo labels. |

## Scenarios

| Scenario | What it covers |
|---|---|
| `default` | Mixed Linux/Windows/ARM64 host; settings variants (minus those sharded to `acns`) and health checks. |
| `acns`, `acns-cilium` | Managed ACNS (and Cilium) network metrics; `acns` also runs a shard of default's settings variants. |
| `otlp` | OTLP receiver ingestion into the Azure Monitor workspace. |
| `operator-secret-watch` | Secret-backed monitors and credential transitions on Kubernetes 1.37+. |
| `proxy`, `proxy-custom-ca` | Collector behind an HTTP proxy, with and without a custom CA. |
| `ampls`, `ampls-proxy` | Private ingestion through Azure Monitor Private Link Scope. |

Settings variants that change cluster-wide ConfigMaps run one at a time on the same
host; the runner saves and restores the original ConfigMaps around each one.
Reset ConfigMaps come from `settings/catalog.json`; general health suites are
discovered from `testkube-test-crs.yaml`. Pipeline runs use the active Azure CLI
subscription selected by the service connection.
Settings that only change parser output (target toggles, custom scrape jobs, global
labels, invalid-schema fallback, partial configmaps) are unit-tested in
`otelcollector/shared/configmap/mp/configmapparser_scenarios_test.go` instead.

## Run

Requires Python 3.11+, Azure CLI with Bicep, kubectl, Helm and the TestKube CLI.
The AMPLS-proxy scenario also requires `dig` for its public DNS denial proof.

```powershell
python -m pip install -r otelcollector\test\scenarios\requirements.txt
python otelcollector\test\scenarios\run-scenario.py validate --evidence <dir>
python otelcollector\test\scenarios\run-scenario.py plan --scenario default --evidence <dir>
python otelcollector\test\scenarios\run-scenario.py preflight --scenario default --evidence <dir>
```

`validate` and `plan` are offline; `preflight` reads Azure but creates nothing.
Preflight and run use the scenario's matrix location unless `--location` overrides it.
The [pipeline stages](../../../.pipelines/pr-e2e/README.md) require Build success
and allow concurrent builds; per-fixture environment locks serialize access to
each cluster. Cluster runs require the `Prometheus-Collector-<scenario>` deployment
environment with an exclusive lock check. The runner resolves the Build
image digests, reuses or creates the scenario's resource group, and runs the selected tests.
TestKube clones the pipeline commit to run those tests.
The pipeline supplies the pinned TestKube runner as `TEST_RUNNER_IMAGE`; the
runner passes `SCENARIO_RUN_ID` to the tests for run-scoped monitor cleanup.
TestKube's MinIO image is pinned to the approved ACR mirror; each scenario
cluster's kubelet requires pull access to that registry.
The Linux reference fixture starts its Python container first as a restartable
init sidecar, preventing it from racing the Go container for port 2114. This
requires Kubernetes 1.29+ with the SidecarContainers feature enabled. The runner
waits for the reference deployment to become ready before starting tests.
It restarts the target allocator first and checks its metrics and service access
from the collector pods before restarting collectors. Configuration changes can
still trigger independent kubelet restarts.
The control-plane Istio variant temporarily adds the test endpoint and projected
token mounts, then restores the affected deployment fields.
Querymetrics stops scheduling tests after a failure; evidence identifies missing
metrics from the checked-in querymetrics source. The evidence directory gets
logs, JUnit/Ginkgo results and `result.json`.

Clusters are kept between runs and reused only after ownership checks; the runner
never deletes them. Private API and AMPLS scenarios require existing protected
fixtures. Private API scenarios also require direct network access to the private
API; `aks.bicep` creates the proxy NSGs and 1ES pool subnet grants, but not deletion locks.
`aks.bicep` enables Entra ID (managed AAD + Azure RBAC) on every cluster, as Azure
Policy requires for new deployments. The existing public fixtures were created
without it and keep running that way until a separate rollout.
Each AMPLS run verifies its private-link configuration;
AMPLS-proxy also checks fresh ME configuration after restarting collectors.
Settings fixture namespaces and runner RBAC are unique to each
run. Each settings slot snapshots and restores its resources and refuses to reuse
an existing run-scoped namespace. Only one run may use a cluster at a time
(`kube-system/ama-e2e-workflow-hold`). The runner does not restore fixtures until
TestKube termination is confirmed. The per-cluster pipeline lock already serializes
runs, so a run that finds a hold left by an abandoned run aborts still-running TestKube
executions (failing closed if it cannot confirm they stopped), deletes that run's
run-scoped fixtures, and takes the hold over; setup recreates the fixed-name fixtures.

## Add a scenario

1. Copy the closest `clusters/*.bicepparam` and change only the dimension you need.
2. Add a row to `matrix.json` with its location, features, settings variants and Ginkgo labels.
3. Add its ID to the `scenarios` parameter in the [stages template](../../../.pipelines/pr-e2e/templates/azure-template-e2e-stages.yml).
4. Create and authorize its `Prometheus-Collector-<scenario>` environment for pipeline 440 and add an exclusive lock check.
5. Run `validate`, `plan` and `preflight`, then a real `run` before relying on it.