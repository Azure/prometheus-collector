# Private scenario agent pools

The proxy scenarios use private-API AKS clusters, so their test jobs must run
inside each cluster's VNet. Each has a 1ES Hosted Pool injected into that VNet.
Values below were read from Azure Resource Manager and the ADO REST API on
2026-11-24 unless marked *unverified*.

## Pool selection

[`azure-template-e2e-stages.yml`](templates/azure-template-e2e-stages.yml) selects
the pool per scenario in the `ScenarioTestkube` job:

| Scenario | Pool | Location |
|---|---|---|
| `proxy`, `proxy-custom-ca`, `ampls-proxy` | `ama-e2e-private-<scenario>` | westcentralus |
| all others, including `ampls` | `Azure-Pipelines-CI-Test-EO` | public 1ES pool |

All jobs request `image: ci-1es-managed-ubuntu-2204`, `os: linux`.
`LockScenarioEnvironment` and `Aggregate` always run on `Azure-Pipelines-CI-Test-EO`.
`ampls` has a public API server and only private ingestion, so it needs no
in-VNet agent.

## ADO pools (github-private org, project `azure`)

| Pool | Pool ID | Queue ID | Authorized pipelines |
|---|---|---|---|
| `ama-e2e-private-proxy` | 145 | 729 | 440 only |
| `ama-e2e-private-proxy-custom-ca` | 146 | 730 | 440 only |
| `ama-e2e-private-ampls-proxy` | 147 | 731 | 440 only |

All three: `poolType: automation`, `isHosted: false`, `autoProvision: false`,
`autoUpdate: true`, size 1, owned by "1ES Resource Management PROD". 1ES manages
them; edit the Azure resource, not the ADO pool.

## Azure resources

The hosted pools are `Microsoft.CloudTest/hostedpools` in subscription
`ContainerInsights_Build_Subscription` (`9b96ebbd-c57a-42d1-bbe9-b69296e4c7fb`),
resource group `ama-e2e-devops-agents`, location westcentralus. All three have:

| Setting | Value |
|---|---|
| SKU | `Standard_E2ads_v5`, `maxPoolSize: 1` |
| Agent | Stateless |
| Image | `ci-1es-managed-ubuntu-2204` (RG `ci-1es-hosted-pools`), a Shared Image Gallery reference to 1ES `MMSUbuntu22.04-1ESPT/versions/latest` |
| Organization | `https://dev.azure.com/github-private`, project `azure`, parallelism 1, `openAccess: false` |
| Identity | none on the pool resource |
| Stamp | `ncus-default`; VMs run in 1ES subscription `806895bb-…` (tenant `975f013f-…`), not ours |

### Network

Each pool's `networkProfile.subnetId` points to the `pipeline-agents` subnet of
its persistent cluster's VNet. There is no peering; the agents sit in the
cluster VNet itself.

| Pool | Resource group | VNet |
|---|---|---|
| `ama-e2e-private-proxy` | `ama-e2e-persistent-proxy` | `sc-uqp4hggbhjlqq-vnet` |
| `ama-e2e-private-proxy-custom-ca` | `ama-e2e-persistent-proxy-custom-ca` | `sc-zcr7gctkvi74i-vnet` |
| `ama-e2e-private-ampls-proxy` | `ama-e2e-persistent-ampls-proxy` | `sc-3i2gz2vaab4c4-vnet` |

Each VNet is `10.224.0.0/12` with these subnets: `nodes` (`10.224.0.0/16`),
`endpoints` (`10.225.0.0/24`), `proxy` (`10.226.0.0/24`), `orchestrator`
(`10.227.0.0/24`) and `pipeline-agents` (`10.228.0.0/27`). `pipeline-agents` is
delegated to `Microsoft.CloudTest/hostedPools`, has no NSG and
`defaultOutboundAccess: false`, and egresses through the proxy NAT gateway
`<cluster>-proxy-nat` (checked on the proxy VNet).

API server name resolution uses the AKS-managed private DNS zone
(`privateDNSZone: system`), which AKS links to the cluster VNet.

### Identity and RBAC

Scenario steps authenticate with the
`ContainerInsights_Build_Subscription(9b96ebbd-…)` service connection
([stages template](templates/azure-template-e2e-stages.yml)), not with a pool
identity. `aks.bicep` grants the 1ES first-party principals `DevOpsInfrastructure`
and `1ES Resource Management` Reader on the VNet and Network Contributor on
`pipeline-agents`, matching the live grants.

## Environment locks

Every scenario stage first runs a `deployment` job against
`Prometheus-Collector-<scenario>`. Each environment has an `ExclusiveLock` check
and is authorized only for pipeline 440. Combined with
`lockBehavior: sequential`, this serializes runs on each fixture while builds
run in parallel.

| ID | Environment | ID | Environment |
|---|---|---|---|
| 32 | `-default` | 37 | `-ampls-proxy` |
| 33 | `-operator-secret-watch` | 38 | `-acns` |
| 34 | `-ampls` | 39 | `-acns-cilium` |
| 35 | `-proxy` | 40 | `-otlp` |
| 36 | `-proxy-custom-ca` | | |

## Recreate from scratch

The runner never creates private fixtures
(`run-scenario.py`: "Private or AMPLS scenario requires an existing protected
fixture"), so do this by hand:

1. Deploy the scenario cluster from `otelcollector/test/scenarios/clusters/<scenario>.bicepparam`
   into `ama-e2e-persistent-<scenario>`. `aks.bicep` adds the `pipeline-agents`
   subnet (delegated to `Microsoft.CloudTest/hostedPools`), the proxy NSGs and the
   1ES subnet grants whenever the API is private. For `proxy-custom-ca`, deploy
   twice as `run-scenario.py` does: first with `SCENARIO_PROXY_BOOTSTRAP_ONLY=true`,
   then with `SCENARIO_PROXY_TRUST_CERTIFICATE` set to the trimmed
   `instanceView.output` of the proxy VM's `proxy-bootstrap` run-command (base64
   PEM; `az vm run-command show ... --expand instanceView`). Don't redeploy
   over a live fixture: it strips the policy NRMS NSG rules, and the 1ES grants
   conflict (`RoleAssignmentExists`) with the existing hand-made assignments.
2. Add `scenario-retain` CanNotDelete locks, either one on the resource group or
   one on each resource `protect_private_host` checks in `run-scenario.py`. Live
   fixtures use per-resource locks; bicep doesn't create them.
3. Through the 1ES Hosted Pools portal or ARM, create
   `Microsoft.CloudTest/hostedpools/ama-e2e-private-<scenario>` in
   `ama-e2e-devops-agents` using the settings above, `networkProfile.subnetId` set
   to the new subnet, and organization `github-private`/project `azure`.
4. Authorize the generated ADO queue for pipeline 440 only.
5. Create the `Prometheus-Collector-<scenario>` environment, authorize it for
   pipeline 440, and add an Exclusive Lock check.
6. Run `run-scenario.py preflight --scenario <scenario>`, then a single-scenario
   pipeline 440 run.

To repair a stuck pool, check the pool's `provisioningState` and recent agent
requests in the 1ES portal first; deleting and recreating the pool requires the
subnet to be free.

`ama-e2e-devcenter` and project `ama-e2e-agents` (Microsoft.DevCenter) also exist
in `ama-e2e-devops-agents`, but no `Microsoft.DevOpsInfrastructure/pools` exist,
so pipeline 440 doesn't use them.
