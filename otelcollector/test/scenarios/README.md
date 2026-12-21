# Cluster scenarios

`run-scenario.py` deploys the Build-stage ama-metrics image tags to retained AKS
clusters and runs the Ginkgo suites through TestKube. Pipeline 440 calls it once per
selected scenario when queued with `runScenarios=true`, and for every scenario on `sre/*` pushes and same-repo PRs, through the [stages template](../../../.pipelines/pr-e2e/templates/azure-template-e2e-stages.yml);
the proxy scenarios run on private agent pools ([setup](../../../.pipelines/pr-e2e/private-pools.md)).

| Path | Purpose |
|---|---|
| `matrix.json` | Scenario rows, build image inputs, container roles and runtime requirements. |
| `clusters/` | Bicep for the AKS host (`aks.bicep`, `pools.bicep`, `proxy.bicep`) and one `.bicepparam` per scenario. |
| `settings/` | Settings fixtures; `catalog.json` lists each variant's ConfigMaps, custom resources and Ginkgo labels. |

Settings variants run one at a time on the scenario's cluster; the runner snapshots and
restores the cluster-wide ConfigMaps around each one, and fixture namespaces are run-scoped.
Clusters are never deleted. Private API and AMPLS scenarios require their
existing lock-protected fixtures.

## Run

Requires Python 3.11+, Azure CLI with Bicep, kubectl, Helm and the TestKube CLI.

```powershell
python -m pip install -r otelcollector\test\scenarios\requirements.txt
python otelcollector\test\scenarios\run-scenario.py validate --evidence <dir>
```

`validate` is offline.

## Add a scenario or variant

1. Copy the closest `clusters/*.bicepparam` and change only the dimension you need.
2. Add a row to `matrix.json` with its location, features, settings variants and Ginkgo labels.
   For a settings variant, add its fixtures under `settings/` and an entry in `catalog.json`.
3. Add its ID to the `scenarios` parameter in the [stages template](../../../.pipelines/pr-e2e/templates/azure-template-e2e-stages.yml).
4. Create and authorize its `Prometheus-Collector-<scenario>` environment for pipeline 440 with an exclusive lock check.
5. Run `validate`, then a real `run` before relying on it.
