<#
.SYNOPSIS
    Generates a Kubernetes List with independent PodMonitor and ServiceMonitor scrape targets for scale testing.

.DESCRIPTION
    Each monitor selects its own one-replica Linux reference-app Deployment. ServiceMonitors also have a Service.
    The default 50 monitors of each kind produce 100 targets and about 320,000 application series, plus runtime and
    scrape metrics. This is an alternative to perf-load.yaml, not additional load. Nothing is applied to a cluster.

.EXAMPLE
    ./new-monitor-load.ps1 -ImageTag '<tag>' -OutFile .\monitor-load.json
#>
#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string]$ImageTag,
    [Parameter(Mandatory)] [string]$OutFile,
    [ValidateRange(0, 10000)] [int]$PodMonitorCount = 50,
    [ValidateRange(0, 10000)] [int]$ServiceMonitorCount = 50,
    [ValidateRange(1, 100000)] [int]$MetricCount = 400
)
$ErrorActionPreference = 'Stop'
if ($PodMonitorCount + $ServiceMonitorCount -eq 0) { throw 'At least one monitor is required.' }

$items = [System.Collections.Generic.List[object]]::new()
$items.Add(@{ apiVersion = 'v1'; kind = 'Namespace'; metadata = @{ name = 'perf-test' } })
foreach ($type in @('pod', 'service')) {
    $count = if ($type -eq 'pod') { $PodMonitorCount } else { $ServiceMonitorCount }
    for ($i = 0; $i -lt $count; $i++) {
        $name = "perf-${type}monitor-$i"
        $labels = @{ app = 'perf-monitor-refapp'; 'monitor-target' = $name }
        $metadata = @{ name = $name; namespace = 'perf-test'; labels = $labels }
        $items.Add(@{
                apiVersion = 'apps/v1'; kind = 'Deployment'; metadata = $metadata
                spec = @{
                    replicas = 1; selector = @{ matchLabels = $labels }
                    template = @{
                        metadata = @{ labels = $labels }
                        spec = @{
                            nodeSelector = @{ 'kubernetes.io/os' = 'linux' }
                            containers = @(@{
                                    name = 'refapp'
                                    image = "mcr.microsoft.com/azuremonitor/containerinsights/cidev/prometheus-collector/images:${ImageTag}-ref-app-golang"
                                    env = @(
                                        @{ name = 'RUN_PERF_TEST'; value = 'true' }
                                        @{ name = 'SCRAPE_INTERVAL'; value = '30' }
                                        @{ name = 'METRIC_COUNT'; value = "$MetricCount" }
                                    )
                                    ports = @(@{ name = 'metrics'; containerPort = 2112; protocol = 'TCP' })
                                    readinessProbe = @{ httpGet = @{ path = '/metrics'; port = 'metrics' }; periodSeconds = 10; timeoutSeconds = 5 }
                                    resources = @{ requests = @{ cpu = '50m'; memory = '64Mi' }; limits = @{ cpu = '1'; memory = '256Mi' } }
                                })
                        }
                    }
                }
            })
        if ($type -eq 'service') {
            $items.Add(@{
                    apiVersion = 'v1'; kind = 'Service'; metadata = $metadata
                    spec = @{ selector = $labels; ports = @(@{ name = 'metrics'; port = 2112; targetPort = 'metrics'; protocol = 'TCP' }) }
                })
        }
        $endpoint = @{
            port = 'metrics'; interval = '30s'; scrapeTimeout = '20s'
            relabelings = @(@{ targetLabel = 'job'; replacement = "perf-${type}monitor" })
        }
        $spec = @{
            selector = @{ matchLabels = $labels }
            namespaceSelector = @{ matchNames = @('perf-test') }
            labelLimit = 63; labelNameLengthLimit = 511; labelValueLengthLimit = 1023
        }
        $kind = if ($type -eq 'pod') {
            $spec.podMetricsEndpoints = @($endpoint)
            'PodMonitor'
        }
        else {
            $spec.endpoints = @($endpoint)
            'ServiceMonitor'
        }
        $items.Add(@{ apiVersion = 'azmonitoring.coreos.com/v1'; kind = $kind; metadata = $metadata; spec = $spec })
    }
}
@{ apiVersion = 'v1'; kind = 'List'; items = $items.ToArray() } |
    ConvertTo-Json -Depth 20 | Set-Content -Path $OutFile -Encoding utf8
Write-Host "Wrote $PodMonitorCount PodMonitors and $ServiceMonitorCount ServiceMonitors to $OutFile."
Write-Host "Application series: $(($PodMonitorCount + $ServiceMonitorCount) * $MetricCount * 8); samples/minute: $(($PodMonitorCount + $ServiceMonitorCount) * $MetricCount * 16), plus runtime/scrape/default targets."
