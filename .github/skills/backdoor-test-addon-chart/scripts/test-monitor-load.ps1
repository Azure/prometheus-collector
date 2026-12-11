#Requires -Version 7.0
$ErrorActionPreference = 'Stop'
$dir = Join-Path ([System.IO.Path]::GetTempPath()) "monitor-load-test-$([guid]::NewGuid().ToString('N'))"
New-Item -ItemType Directory -Path $dir | Out-Null
function Assert($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}
try {
    $manifest = Join-Path $dir 'load.json'
    & "$PSScriptRoot/new-monitor-load.ps1" -ImageTag test -OutFile $manifest
    $load = Get-Content $manifest -Raw | ConvertFrom-Json
    $deployments = @($load.items | Where-Object kind -EQ Deployment)
    $services = @($load.items | Where-Object kind -EQ Service)
    $monitors = @($load.items | Where-Object kind -In PodMonitor, ServiceMonitor)
    Assert ($deployments.Count -eq 100 -and $services.Count -eq 50 -and $monitors.Count -eq 100) 'Default scale counts differ.'
    foreach ($monitor in $monitors) {
        Assert ($monitor.apiVersion -eq 'azmonitoring.coreos.com/v1') 'Wrong monitor API group.'
        $target = $monitor.spec.selector.matchLabels.'monitor-target'
        $selected = @($deployments | Where-Object { $_.spec.template.metadata.labels.'monitor-target' -eq $target })
        Assert ($selected.Count -eq 1) 'A monitor must select exactly one independent target.'
        $container = $selected[0].spec.template.spec.containers[0]
        Assert ($container.image -like '*:test-ref-app-golang') 'Reference-app image tag was lost.'
        Assert (($container.env | Where-Object name -EQ METRIC_COUNT).value -eq '400') 'Wrong default cardinality.'
        Assert ($selected[0].spec.template.metadata.labels.app -ne 'perf-refapp') 'Direct scrape job would select monitor load.'
        if ($monitor.kind -eq 'ServiceMonitor') {
            $service = @($services | Where-Object { $_.metadata.labels.'monitor-target' -eq $target })
            Assert ($service.Count -eq 1 -and $service[0].spec.selector.'monitor-target' -eq $target) 'Service does not select its monitor target.'
            $endpoint = $monitor.spec.endpoints[0]
            Assert ($service[0].spec.ports[0].name -eq $endpoint.port) 'Service port does not match monitor.'
            $job = 'perf-servicemonitor'
        }
        else {
            $endpoint = $monitor.spec.podMetricsEndpoints[0]
            $job = 'perf-podmonitor'
        }
        Assert ($endpoint.port -eq $container.ports[0].name -and $endpoint.interval -eq '30s') 'Wrong monitor port or interval.'
        Assert ($endpoint.relabelings[0].replacement -eq $job) 'Wrong measurement job label.'
    }
    & "$PSScriptRoot/new-monitor-load.ps1" -ImageTag alternate -OutFile $manifest -PodMonitorCount 0 -ServiceMonitorCount 2 -MetricCount 200
    $load = Get-Content $manifest -Raw | ConvertFrom-Json
    Assert (@($load.items | Where-Object kind -EQ PodMonitor).Count -eq 0) 'Zero PodMonitor count was ignored.'
    Assert (@($load.items | Where-Object kind -EQ ServiceMonitor).Count -eq 2) 'Custom ServiceMonitor count was ignored.'
    Assert (($load.items | Where-Object kind -EQ Deployment)[0].spec.template.spec.containers[0].env[2].value -eq '200') 'Custom cardinality was ignored.'
    $rejected = $false
    try { & "$PSScriptRoot/new-monitor-load.ps1" -ImageTag test -OutFile $manifest -PodMonitorCount 0 -ServiceMonitorCount 0 }
    catch { $rejected = $true }
    Assert $rejected 'An empty monitor load must be rejected.'

    $mockState = @{ OmitJob = ''; TargetCount = 2; OmitMetric = ''; UpSamples = 60; UpValue = 1; MetricSamples = 60 }
    function az {
        if ($args -contains 'get-access-token') { 'test-token' }
        elseif ($args -contains '--metrics') { '{"value":[]}' }
        else { throw "Unexpected az call: $args" }
    }
    function Invoke-RestMethod {
        param($Method, $Uri, $Headers, $Body, $ContentType)
        $query = $Body.query
        $rows = @(
            foreach ($job in @('perf-podmonitor', 'perf-servicemonitor')) {
                if ($job -eq $mockState.OmitJob) { continue }
                if ($query -like 'count_values*') {
                    if ($mockState.OmitMetric -and $query.Contains($mockState.OmitMetric)) { continue }
                    @{ metric = @{ job = $job; samples = "$($mockState.MetricSamples)" }; value = @(0, "$($mockState.TargetCount * 8)") }
                }
                elseif ($query -match '^(min|count)_over_time\(up') {
                    for ($i = 0; $i -lt $mockState.TargetCount; $i++) {
                        $value = if ($query.StartsWith('min_')) { $mockState.UpValue } else { $mockState.UpSamples }
                        @{ metric = @{ job = $job; instance = "target-$i" }; value = @(0, "$value") }
                    }
                }
            }
        )
        @{ data = @{ result = $rows } } | ConvertTo-Json -Depth 8 | ConvertFrom-Json
    }
    $queryArgs = @{
        AmwResourceId = 'test-workspace'; QueryEndpoint = 'https://unused.invalid'
        Start = [datetime]::UtcNow.AddHours(-2).ToString('yyyy-MM-ddTHH:mm:ssZ')
        End = [datetime]::UtcNow.AddMinutes(-90).ToString('yyyy-MM-ddTHH:mm:ssZ')
        OutDir = $dir
        Jobs = @('perf-podmonitor', 'perf-servicemonitor')
        CompletenessMetrics = @('myapp_temperature_0', 'myapp_temperature_399')
        ExpectedTargets = @{ 'perf-podmonitor' = 2; 'perf-servicemonitor' = 2 }
    }
    function Read-QuerySummary {
        & "$PSScriptRoot/query-amw-window.ps1" @queryArgs | Out-Null
        (Get-Content (Join-Path $dir 'amw.json') -Raw | ConvertFrom-Json).summary
    }
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object { -not $_.passed }).Count -eq 0) "Healthy monitor jobs should pass: $($summary | ConvertTo-Json -Depth 6 -Compress)"
    Assert ($summary.targets -eq 4) 'Wrong observed target count.'
    $mockState.OmitJob = 'perf-servicemonitor'
    $summary = Read-QuerySummary
    Assert (-not ($summary.jobTargets | Where-Object job -EQ 'perf-servicemonitor').passed) 'A completely absent monitor job passed.'
    $mockState.OmitJob = ''
    $mockState.TargetCount = 1
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object passed).Count -eq 0) 'Missing expected targets passed.'
    $mockState.TargetCount = 2
    $mockState.OmitMetric = 'myapp_temperature_399'
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object passed).Count -eq 0) 'An absent completeness metric passed.'
    $mockState.OmitMetric = ''
    $mockState.MetricSamples = 10
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object passed).Count -eq 0) 'Incomplete metric samples passed.'
    $mockState.MetricSamples = 60
    $mockState.UpSamples = 10
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object passed).Count -eq 0) 'Part-window discovery passed.'
    $mockState.UpSamples = 60
    $mockState.UpValue = 0
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object passed).Count -eq 0) 'Down monitor targets passed.'
    $mockState.UpValue = 1
    $queryArgs.ExpectedTargets = @{}
    $summary = Read-QuerySummary
    Assert (@($summary.jobTargets | Where-Object { -not $_.passed }).Count -eq 0) 'Existing runs without exact target counts should pass.'

    $baselineDir = Join-Path $dir 'baseline'
    $candidateDir = Join-Path $dir 'candidate'
    foreach ($phaseDir in @($baselineDir, $candidateDir)) {
        New-Item -ItemType Directory -Path $phaseDir | Out-Null
        Copy-Item (Join-Path $dir 'amw.json') (Join-Path $phaseDir 'amw.json')
        @{ start = $queryArgs.Start; end = $queryArgs.End; windowMinutes = 30 } |
            ConvertTo-Json | Set-Content (Join-Path $phaseDir 'window.json')
        'ts,pod,container,cpu_m,mem_mi' | Set-Content (Join-Path $phaseDir 'top.csv')
        'label,ts,pod,pid,comm,cpu_sec,rss_kb' | Set-Content (Join-Path $phaseDir 'proc.csv')
        'label,pod,container,restarts,image,last_terminated_reason' | Set-Content (Join-Path $phaseDir 'pods.csv')
        'component,version' | Set-Content (Join-Path $phaseDir 'versions.csv')
        [pscustomobject]@{
            pod = 'ama-metrics-test-abcde'; processed_count = 100; sent_count = 100; heartbeats = 1
            max_etw_dropped = 0; max_etw_lost = 0; max_agg_dropped = 0; max_near_etw = 0; max_near_agg = 0
        } | Export-Csv (Join-Path $phaseDir 'me.csv') -NoTypeInformation
    }
    $report = & "$PSScriptRoot/compare-phases.ps1" -BaselineDir $baselineDir -CandidateDir $candidateDir
    Assert ($report.Contains('| Every requested job has its expected targets and samples | PASS | PASS |')) 'Healthy target checks were not included in the comparison.'
    $mockState.OmitJob = 'perf-servicemonitor'
    $queryArgs.OutDir = $candidateDir
    & "$PSScriptRoot/query-amw-window.ps1" @queryArgs | Out-Null
    $report = & "$PSScriptRoot/compare-phases.ps1" -BaselineDir $baselineDir -CandidateDir $candidateDir
    Assert ($report.Contains('| Every requested job has its expected targets and samples | PASS | FAIL |')) 'The comparison silently passed a missing monitor job.'
    Assert ($report.Contains('| perf-servicemonitor targets (actual / expected) | 2 /  | 0 /  |')) 'The report did not display per-job target counts.'
    $legacy = Get-Content (Join-Path $baselineDir 'amw.json') -Raw | ConvertFrom-Json
    $legacy.summary.PSObject.Properties.Remove('jobTargets')
    $legacy | ConvertTo-Json -Depth 12 | Set-Content (Join-Path $baselineDir 'amw.json')
    $report = & "$PSScriptRoot/compare-phases.ps1" -BaselineDir $baselineDir -CandidateDir $candidateDir
    Assert ($report.Contains('| Every requested job has its expected targets and samples | N/A: rerun workspace query | FAIL |')) 'Legacy measurements should explicitly report unavailable target checks.'

    'PASS: monitor manifests, workspace expected-target checks, and comparison reports (mocked; no cluster or Azure calls).'
}
finally {
    Remove-Item -LiteralPath $dir -Recurse -Force
}
