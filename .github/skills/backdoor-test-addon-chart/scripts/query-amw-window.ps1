<#
.SYNOPSIS
    Checks sample completeness and ingestion drops in an Azure Monitor workspace (AMW) for one measurement window.

.DESCRIPTION
    Runs PromQL instant queries at the window end over the whole window, and reads the workspace platform metrics
    (EventsPerMinuteIngested, EventsDropped, TimeSeriesSamplesDropped, ActiveTimeSeries) for the window, with the
    drops split by reason.
    Writes amw.json and amwplat.csv to OutDir and prints a summary. Query data stays in the workspace, so you can
    rerun this later for a past window.

    The AMW query API needs exactly one metric name in each selector; regex matchers on labels such as job are fine.

.EXAMPLE
    ./query-amw-window.ps1 -AmwResourceId $amwId -Start 2026-12-07T23:26:00Z -End 2026-12-07T23:56:00Z -OutDir .\scale\baseline
#>
#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string]$AmwResourceId,
    [Parameter(Mandatory)] [string]$Start,
    [Parameter(Mandatory)] [string]$End,
    [Parameter(Mandatory)] [string]$OutDir,
    [string[]]$Jobs = @('perf-refapp', 'perf-refapp-win'),
    # Metric names exposed by every scraped target; the defaults exist when the reference app METRIC_COUNT is 2500 or more.
    [string[]]$CompletenessMetrics = @('myapp_temperature_0', 'myapp_temperature_1249', 'myapp_temperature_2499'),
    # Exact expected target counts per job, for example @{ 'perf-podmonitor' = 50; 'perf-servicemonitor' = 50 }.
    [hashtable]$ExpectedTargets = @{},
    [int]$ScrapeIntervalSeconds = 30,
    # Defaults to the workspace Prometheus query endpoint.
    [string]$QueryEndpoint
)
$ErrorActionPreference = 'Stop'
foreach ($job in $ExpectedTargets.Keys) {
    if ($job -notin $Jobs -or [int]$ExpectedTargets[$job] -le 0) {
        throw "ExpectedTargets must contain positive counts for jobs included in Jobs: $job"
    }
}
$styles = [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal
$windowStart = [datetime]::Parse($Start, [Globalization.CultureInfo]::InvariantCulture, $styles)
$windowEnd = [datetime]::Parse($End, [Globalization.CultureInfo]::InvariantCulture, $styles)
$windowSeconds = [int]($windowEnd - $windowStart).TotalSeconds
if ($windowSeconds -le 0) { throw "End must be after Start" }
# Samples reach the workspace a few minutes after they are scraped; an earlier query reports false gaps.
if ([datetime]::UtcNow -lt $windowEnd.ToUniversalTime().AddMinutes(3)) {
    throw "The window ends at $End. Query it at least 3 minutes (5 recommended) after it ends."
}
$expected = [int][Math]::Floor($windowSeconds / $ScrapeIntervalSeconds)
$fmt = 'yyyy-MM-ddTHH:mm:ssZ'
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

if (-not $QueryEndpoint) {
    $QueryEndpoint = az resource show --ids $AmwResourceId --query properties.metrics.prometheusQueryEndpoint -o tsv
    if ($LASTEXITCODE -ne 0 -or -not $QueryEndpoint) { throw "Could not read the workspace query endpoint; pass -QueryEndpoint." }
}
$token = az account get-access-token --resource https://prometheus.monitor.azure.com --query accessToken -o tsv
if ($LASTEXITCODE -ne 0) { throw "Could not get a token for https://prometheus.monitor.azure.com" }

function Invoke-PromQuery([string]$Query) {
    $body = @{ query = $Query; time = $windowEnd.ToString($fmt) }
    for ($attempt = 1; $attempt -le 3; $attempt++) {
        try {
            $r = Invoke-RestMethod -Method Post -Uri "$QueryEndpoint/api/v1/query" -Headers @{ Authorization = "Bearer $token" } -Body $body -ContentType 'application/x-www-form-urlencoded'
            return @($r.data.result | ForEach-Object {
                    $labels = [ordered]@{}
                    foreach ($p in $_.metric.PSObject.Properties) { $labels[$p.Name] = $p.Value }
                    [pscustomobject]@{ labels = $labels; value = [double]$_.value[1] }
                })
        }
        catch {
            if ($attempt -eq 3) { Write-Warning "Query failed: $Query`n$($_.ErrorDetails.Message)$($_.Exception.Message)"; return }
            Start-Sleep -Seconds (5 * $attempt)
        }
    }
}

$jobRegex = ($Jobs | ForEach-Object { [regex]::Escape($_) }) -join '|'
$sel = "job=~`"$jobRegex`""
$w = "${windowSeconds}s"
$queries = [ordered]@{}
foreach ($m in $CompletenessMetrics) { $queries["completeness:$m"] = "count_values by (job) (`"samples`", count_over_time($m{$sel}[$w]))" }
$queries['up_count'] = "count_over_time(up{$sel}[$w])"
$queries['up_min'] = "min_over_time(up{$sel}[$w])"
$queries['scrape_samples_min'] = "min_over_time(scrape_samples_scraped{$sel}[$w])"
$queries['scrape_samples_max'] = "max_over_time(scrape_samples_scraped{$sel}[$w])"
$queries['scrape_duration_avg'] = "avg_over_time(scrape_duration_seconds{$sel}[$w])"
$queries['scrape_duration_max'] = "max_over_time(scrape_duration_seconds{$sel}[$w])"
$queries['health_received_avg'] = "avg_over_time(timeseries_received_per_minute[$w])"
$queries['health_sent_avg'] = "avg_over_time(timeseries_sent_per_minute[$w])"
$queries['health_bytes_avg'] = "avg_over_time(bytes_sent_per_minute[$w])"
$queries['cadvisor_cpu_cores'] = "sum by (pod, container) (rate(container_cpu_usage_seconds_total{namespace=`"kube-system`", pod=~`"ama-metrics.*`", container!=`"`"}[$w]))"
$queries['cadvisor_mem_avg'] = "avg_over_time(container_memory_working_set_bytes{namespace=`"kube-system`", pod=~`"ama-metrics.*`", container!=`"`"}[$w])"
$queries['cadvisor_mem_max'] = "max_over_time(container_memory_working_set_bytes{namespace=`"kube-system`", pod=~`"ama-metrics.*`", container!=`"`"}[$w])"

$results = [ordered]@{}
foreach ($k in $queries.Keys) { $results[$k] = [pscustomobject]@{ query = $queries[$k]; result = @(Invoke-PromQuery $queries[$k]) } }

# Series sample counts within one scrape of the expected count are scrape-timing jitter at the window edges.
$completeness = foreach ($k in $results.Keys | Where-Object { $_ -like 'completeness:*' }) {
    foreach ($group in @($results[$k].result) | Where-Object { $_ } | Group-Object { $_.labels['job'] }) {
        $series = ($group.Group | Measure-Object -Property value -Sum).Sum
        $short = ($group.Group | Where-Object { [int]$_.labels['samples'] -lt ($expected - 1) } | Measure-Object -Property value -Sum).Sum
        [pscustomobject]@{
            metric    = $k.Substring('completeness:'.Length)
            job       = $group.Name
            series    = [int]$series
            short     = [int]$short
            histogram = ($group.Group | Sort-Object { [int]$_.labels['samples'] } | ForEach-Object { "$($_.labels['samples'])x$([int]$_.value)" }) -join ' '
        }
    }
}
$upMin = @($results['up_min'].result | ForEach-Object { $_.value })
$upCount = @($results['up_count'].result | ForEach-Object { $_.value })
$jobTargets = foreach ($job in $Jobs) {
    $targets = @($results['up_min'].result | Where-Object { $_.labels['job'] -eq $job })
    $counts = @($results['up_count'].result | Where-Object { $_.labels['job'] -eq $job })
    $incompleteMetrics = @($CompletenessMetrics | Where-Object {
            $metric = $_
            -not @($completeness | Where-Object { $_.job -eq $job -and $_.metric -eq $metric -and $_.series -gt 0 -and $_.short -eq 0 }).Count
        })
    [pscustomobject]@{
        job = $job
        expected = if ($ExpectedTargets.ContainsKey($job)) { [int]$ExpectedTargets[$job] } else { $null }
        actual = $targets.Count
        passed = ($targets.Count -gt 0 -and
            (-not $ExpectedTargets.ContainsKey($job) -or $targets.Count -eq [int]$ExpectedTargets[$job]) -and
            @($targets | Where-Object value -NE 1).Count -eq 0 -and
            $counts.Count -eq $targets.Count -and @($counts | Where-Object { $_.value -lt ($expected - 1) }).Count -eq 0 -and
            $incompleteMetrics.Count -eq 0)
    }
}

function Get-PlatformMetrics([string[]]$Metrics, [string]$Filter) {
    $filterArgs = if ($Filter) { @('--filter', $Filter) } else { @() }
    $json = az monitor metrics list --resource $AmwResourceId --metrics @Metrics @filterArgs --interval PT1M --aggregation Maximum --start-time $windowStart.ToString($fmt) --end-time $windowEnd.ToString($fmt) -o json
    if ($LASTEXITCODE -ne 0 -or -not $json) { Write-Warning "Could not read the workspace platform metrics $($Metrics -join ', ')."; return }
    foreach ($m in (($json -join "`n") | ConvertFrom-Json).value) {
        $v = @($m.timeseries | ForEach-Object { $_.data } | Where-Object { $null -ne $_.maximum } | ForEach-Object { [double]$_.maximum })
        $s = if ($v.Count) { $v | Measure-Object -Sum -Average -Maximum -Minimum } else { $null }
        # The drop metrics are split by their Reason dimension, for example Duplicate=150.
        $reasons = foreach ($ts in $m.timeseries | Where-Object { $_.metadatavalues }) {
            $total = ($ts.data | Where-Object { $null -ne $_.maximum } | Measure-Object maximum -Sum).Sum
            if ($total) { '{0}={1}' -f (($ts.metadatavalues | ForEach-Object { $_.value }) -join ','), $total }
        }
        [pscustomobject]@{ metric = $m.name.value; points = $v.Count; sum = $s.Sum; avg = $s.Average; min = $s.Minimum; max = $s.Maximum; reasons = (@($reasons) -join '; ') }
    }
}
$platform = @(Get-PlatformMetrics @('EventsPerMinuteIngested', 'ActiveTimeSeries')) + @(Get-PlatformMetrics @('EventsDropped', 'TimeSeriesSamplesDropped') "Reason eq '*'")
$platform | Export-Csv (Join-Path $OutDir 'amwplat.csv') -NoTypeInformation

$summary = [ordered]@{
    start            = $windowStart.ToString($fmt)
    end              = $windowEnd.ToString($fmt)
    windowSeconds    = $windowSeconds
    expectedSamples  = $expected
    completeness     = @($completeness)
    targets          = $upMin.Count
    jobTargets       = @($jobTargets)
    upMin            = if ($upMin.Count) { ($upMin | Measure-Object -Minimum).Minimum } else { $null }
    upSamplesMin     = if ($upCount.Count) { ($upCount | Measure-Object -Minimum).Minimum } else { $null }
    platform         = @($platform)
}
[ordered]@{ summary = $summary; queries = $results } | ConvertTo-Json -Depth 12 | Set-Content -Path (Join-Path $OutDir 'amw.json') -Encoding utf8

"AMW window $($summary.start) - $($summary.end): expected $expected samples per series"
$completeness | Format-Table -AutoSize | Out-String -Width 250
"targets=$($summary.targets) up_min=$($summary.upMin) up_samples_min=$($summary.upSamplesMin)"
$jobTargets | Format-Table -AutoSize | Out-String -Width 250
$platform | Format-Table -AutoSize | Out-String -Width 250
