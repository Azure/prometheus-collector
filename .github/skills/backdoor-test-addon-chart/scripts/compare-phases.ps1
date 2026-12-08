<#
.SYNOPSIS
    Compares two measure-window.ps1 result folders (baseline and candidate) and prints a Markdown report.

.DESCRIPTION
    Reports, for each phase: data completeness (MetricsExtension processed vs sent, MetricsExtension drop counters,
    workspace drops, per-series sample counts, scrape target health, restarts), the samples each ReplicaSet pod
    processes (the target split), the MetricsExtension upload payload and its per-minute peaks, resource usage per
    component and container from `kubectl top`, per-process CPU cores and RSS from the window start/end snapshots, and
    runtime versions. Resource means that grow by more than RegressionThresholdPercent (and by more than a small
    absolute floor) are listed for review; compare them with the run-to-run noise of two baseline windows before you
    call them a regression.

.EXAMPLE
    ./compare-phases.ps1 -BaselineDir .\scale\baseline -CandidateDir .\scale\candidate -OutFile .\scale\report.md
#>
#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string]$BaselineDir,
    [Parameter(Mandatory)] [string]$CandidateDir,
    [double]$RegressionThresholdPercent = 10,
    # Ingestion volume difference allowed between the phases, in percent; both phases should run the same load.
    [double]$VolumeTolerancePercent = 5,
    [string]$OutFile
)
$ErrorActionPreference = 'Stop'

function Get-Component([string]$Pod) {
    switch -Regex ($Pod) {
        '^ama-metrics-win-node-' { return 'windows-daemonset' }
        '^ama-metrics-node-' { return 'linux-daemonset' }
        '^ama-metrics-ksm-' { return 'kube-state-metrics' }
        '^ama-metrics-operator-targets-' { return 'target-allocator' }
        '^ama-metrics-[0-9a-z]+-[0-9a-z]{5}$' { return 'replicaset' }
        default { return 'other' }
    }
}

function Read-PhaseCsv([string]$Dir, [string]$Name) {
    $path = Join-Path $Dir $Name
    if (Test-Path $path) { @(Import-Csv $path) } else { Write-Warning "Missing $path"; @() }
}

function Get-Percentile([double[]]$Values, [double]$Percent) {
    if (-not $Values -or -not $Values.Count) { return $null }
    $sorted = [double[]]($Values | Sort-Object)
    $sorted[[Math]::Max(0, [int][Math]::Ceiling($Percent / 100 * $sorted.Count) - 1)]
}

function Read-Phase([string]$Dir) {
    $window = if (Test-Path (Join-Path $Dir 'window.json')) { Get-Content (Join-Path $Dir 'window.json') -Raw | ConvertFrom-Json } else { $null }
    $amw = if (Test-Path (Join-Path $Dir 'amw.json')) { (Get-Content (Join-Path $Dir 'amw.json') -Raw | ConvertFrom-Json).summary } else { $null }
    $minutes = if ($window) { [double]$window.windowMinutes } elseif ($amw) { $amw.windowSeconds / 60 } else { $null }

    $top = foreach ($g in (Read-PhaseCsv $Dir 'top.csv') | Where-Object container -NotLike 'procsnap*' | Group-Object { "$(Get-Component $_.pod)|$($_.container)" }) {
        $cpu = [double[]]@($g.Group | ForEach-Object { [double]$_.cpu_m })
        $mem = [double[]]@($g.Group | ForEach-Object { [double]$_.mem_mi })
        [pscustomobject]@{
            Key = $g.Name; Pods = @($g.Group.pod | Sort-Object -Unique).Count
            CpuMean = ($cpu | Measure-Object -Average).Average; CpuP95 = Get-Percentile $cpu 95
            MemMean = ($mem | Measure-Object -Average).Average; MemMax = ($mem | Measure-Object -Maximum).Maximum
        }
    }

    # CPU cores and RSS per process, summed per pod, then averaged over the pods of each component.
    # Windows container system processes are left out.
    $systemProcesses = @('svchost', 'csrss', 'lsass', 'smss', 'wininit', 'services', 'CExecSvc', 'conhost', 'System', 'Idle', 'Registry', 'WmiPrvSE')
    $proc = Read-PhaseCsv $Dir 'proc.csv' | Where-Object { $_.comm -notin $systemProcesses }
    $start = @{}
    foreach ($r in $proc | Where-Object label -EQ 't0') { $start["$($r.pod)|$($r.pid)|$($r.comm)"] = $r }
    $perProcess = foreach ($r in $proc | Where-Object label -EQ 't1') {
        $s = $start["$($r.pod)|$($r.pid)|$($r.comm)"]
        if (-not $s) { continue }
        $seconds = ([datetime]$r.ts - [datetime]$s.ts).TotalSeconds
        if ($seconds -le 0) { continue }
        [pscustomobject]@{ Pod = $r.pod; Comm = $r.comm; Cores = ([double]$r.cpu_sec - [double]$s.cpu_sec) / $seconds; RssMiB = [double]$r.rss_kb / 1024 }
    }
    $perPod = foreach ($g in $perProcess | Group-Object Pod, Comm) {
        [pscustomobject]@{
            Key = "$(Get-Component $g.Group[0].Pod)|$($g.Group[0].Comm)"
            Cores = ($g.Group | Measure-Object Cores -Sum).Sum; RssMiB = ($g.Group | Measure-Object RssMiB -Sum).Sum
        }
    }
    $processes = foreach ($g in $perPod | Group-Object Key) {
        [pscustomobject]@{ Key = $g.Name; Pods = $g.Count; Cores = ($g.Group | Measure-Object Cores -Average).Average; RssMiB = ($g.Group | Measure-Object RssMiB -Average).Average }
    }

    $me = Read-PhaseCsv $Dir 'me.csv'
    # The target allocator spreads targets over the ReplicaSet pods by consistent hashing of their names, so the split can change after a rollout.
    $rsPerMin = @(if ($minutes) { $me | Where-Object { (Get-Component $_.pod) -eq 'replicaset' } | ForEach-Object { [double]$_.processed_count / $minutes } | Sort-Object })
    $meSum = { param($field) [double](($me | ForEach-Object { [double]$_.$field } | Measure-Object -Sum).Sum) }
    $meMax = { param($fields) [double](($me | ForEach-Object { $row = $_; $fields | ForEach-Object { [double]$row.$_ } } | Measure-Object -Maximum).Maximum) }

    # Upload columns exist only in results from versions of measure-window.ps1 that parse the upload lines.
    $hasUploads = $me.Count -gt 0 -and ($me[0].PSObject.Properties.Name -contains 'upload_bytes')
    $uploadPeak = $null
    $uploadFile = Join-Path $Dir 'uploads.csv'
    if ($hasUploads -and $minutes -and (Test-Path $uploadFile)) {
        $sums = @(Import-Csv $uploadFile | Group-Object minute | ForEach-Object { [double](($_.Group | Measure-Object samples -Sum).Sum) })
        $all = [double[]]($sums + @(0) * [Math]::Max(0, [int]$minutes - $sums.Count))
        $avg = ($all | Measure-Object -Average).Average
        $sd = [Math]::Sqrt((($all | ForEach-Object { ($_ - $avg) * ($_ - $avg) }) | Measure-Object -Average).Average)
        $uploadPeak = [pscustomobject]@{ Max = ($all | Measure-Object -Maximum).Maximum; CvPercent = $(if ($avg) { $sd / $avg * 100 } else { $null }) }
    }

    $pods = Read-PhaseCsv $Dir 'pods.csv'
    $restarts = 0; $reasons = @()
    foreach ($r in $pods | Where-Object label -EQ 't1') {
        $before = $pods | Where-Object { $_.label -eq 't0' -and $_.pod -eq $r.pod -and $_.container -eq $r.container } | Select-Object -First 1
        $delta = if ($before) { [int]$r.restarts - [int]$before.restarts } else { [int]$r.restarts }
        if ($delta -gt 0) { $restarts += $delta; if ($r.last_terminated_reason) { $reasons += "$($r.pod)/$($r.container): $($r.last_terminated_reason)" } }
    }
    $images = @($pods | Where-Object { $_.label -eq 't1' -and $_.container -like 'prometheus-collector*' } | ForEach-Object { ($_.image -split ':')[-1] } | Sort-Object -Unique)

    $versions = Read-PhaseCsv $Dir 'versions.csv' | Group-Object component | ForEach-Object {
        [pscustomobject]@{ Component = $_.Name; Versions = (@($_.Group.version | Where-Object { $_ } | Sort-Object -Unique) -join ', ') }
    }

    $platform = @{}
    if ($amw) { foreach ($p in $amw.platform) { $platform[$p.metric] = $p } }

    [pscustomobject]@{
        Dir = $Dir; Window = $window; Minutes = $minutes; Amw = $amw; Platform = $platform
        Top = @($top); Processes = @($processes); Images = $images; Versions = @($versions)
        MePods = $me.Count; MeProcessed = & $meSum 'processed_count'; MeSent = & $meSum 'sent_count'; RsPerMin = $rsPerMin
        MeUploadSamples = $(if ($hasUploads) { & $meSum 'upload_samples' } else { $null })
        MeUploadBytes = $(if ($hasUploads) { & $meSum 'upload_bytes' } else { $null }); UploadPeak = $uploadPeak
        MeHeartbeats = & $meSum 'heartbeats'; MeWarn = & $meSum 'warn_lines'; MeErr = & $meSum 'err_lines'
        MeMaxDrop = & $meMax @('max_etw_dropped', 'max_etw_lost', 'max_agg_dropped'); MeMaxNear = & $meMax @('max_near_etw', 'max_near_agg')
        Restarts = $restarts; RestartReasons = $reasons
    }
}

function Format-Number($Value, [int]$Decimals = 0) { if ($null -eq $Value) { 'n/a' } else { ([double]$Value).ToString("N$Decimals", [Globalization.CultureInfo]::InvariantCulture) } }
function Format-Delta($Before, $After) {
    if ($null -eq $Before -or $null -eq $After) { return 'n/a' }
    if ([double]$Before -eq 0) { return $(if ([double]$After -eq 0) { '0%' } else { 'new' }) }
    $pct = ([double]$After - [double]$Before) / [double]$Before * 100
    '{0}{1}%' -f $(if ($pct -ge 0) { '+' } else { '' }), $pct.ToString('N1', [Globalization.CultureInfo]::InvariantCulture)
}
function Format-Peak($Peak) { if ($null -eq $Peak) { 'n/a' } else { "$(Format-Number $Peak.Max) / $(Format-Number $Peak.CvPercent 1)%" } }
function Get-PlatformSum($Phase, [string]$Metric) {
    $p = $Phase.Platform[$Metric]
    if (-not $p) { return $null }
    if ([int]$p.points -eq 0) { return 0 }
    [double]$p.sum
}
function Format-Drops($Phase) {
    $text = "$(Format-Number (Get-PlatformSum $Phase 'EventsDropped')) / $(Format-Number (Get-PlatformSum $Phase 'TimeSeriesSamplesDropped'))"
    # amwplat.csv from older runs has no reasons column.
    $reasons = @(foreach ($m in @{ EventsDropped = 'events'; TimeSeriesSamplesDropped = 'samples' }.GetEnumerator() | Sort-Object Key) {
            $r = $Phase.Platform[$m.Key].reasons
            if ($r) { "$($m.Value): $r" }
        })
    if ($reasons) { $text += " ($($reasons -join '; '))" }
    $text
}
function Get-Completeness($Phase) {
    if (-not $Phase.Amw) { return $null }
    $rows = @($Phase.Amw.completeness)
    $series = ($rows | Measure-Object series -Sum).Sum
    $short = ($rows | Measure-Object short -Sum).Sum
    [pscustomobject]@{ Series = [int]$series; Full = [int]($series - $short); Expected = $Phase.Amw.expectedSamples }
}
function Test-Phase($Phase) {
    $c = Get-Completeness $Phase
    $evDrop = Get-PlatformSum $Phase 'EventsDropped'; $tsDrop = Get-PlatformSum $Phase 'TimeSeriesSamplesDropped'
    [ordered]@{
        'No MetricsExtension drop counters or queue-limit flags' = ($Phase.MePods -gt 0 -and $Phase.MeHeartbeats -gt 0 -and $Phase.MeMaxDrop -eq 0 -and $Phase.MeMaxNear -eq 0)
        'MetricsExtension sent every processed sample'            = ($Phase.MeProcessed -gt 0 -and $Phase.MeProcessed -eq $Phase.MeSent)
        'No workspace drops (EventsDropped, TimeSeriesSamplesDropped)' = ($null -ne $evDrop -and $null -ne $tsDrop -and $evDrop -eq 0 -and $tsDrop -eq 0)
        'Every checked series has every sample'                   = ($null -ne $c -and $c.Series -gt 0 -and $c.Full -eq $c.Series)
        'Every scrape target stayed up'                           = ($null -ne $Phase.Amw -and $Phase.Amw.targets -gt 0 -and $Phase.Amw.upMin -eq 1)
        'Every requested job has its expected targets and samples' = $(if ($null -eq $Phase.Amw.jobTargets) { $null } else { @($Phase.Amw.jobTargets).Count -gt 0 -and @($Phase.Amw.jobTargets | Where-Object { -not $_.passed }).Count -eq 0 })
        'No container restarts in the window'                     = ($Phase.Restarts -eq 0)
    }
}

function Format-Time($Value) {
    if ($null -eq $Value) { return 'n/a' }
    if ($Value -is [datetime]) { return $Value.ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ssZ') }
    [string]$Value
}

$b = Read-Phase $BaselineDir
$c = Read-Phase $CandidateDir
$sb = [System.Text.StringBuilder]::new()
function Add-Line([string]$Text = '') { [void]$sb.AppendLine($Text) }

Add-Line '| | Baseline | Candidate |'
Add-Line '|---|---|---|'
Add-Line "| Window (UTC) | $(Format-Time $b.Window.start) to $(Format-Time $b.Window.end) | $(Format-Time $c.Window.start) to $(Format-Time $c.Window.end) |"
Add-Line "| Collector image tag | $($b.Images -join ', ') | $($c.Images -join ', ') |"
foreach ($name in @($b.Versions.Component + $c.Versions.Component | Sort-Object -Unique)) {
    Add-Line "| $name | $(($b.Versions | Where-Object Component -EQ $name).Versions) | $(($c.Versions | Where-Object Component -EQ $name).Versions) |"
}
Add-Line

Add-Line '#### Data completeness'
Add-Line
Add-Line '| Check | Baseline | Candidate |'
Add-Line '|---|---|---|'
$bPerMin = if ($b.Minutes) { $b.MeProcessed / $b.Minutes } else { $null }
$cPerMin = if ($c.Minutes) { $c.MeProcessed / $c.Minutes } else { $null }
Add-Line "| MetricsExtension samples processed per minute (all pods) | $(Format-Number $bPerMin) | $(Format-Number $cPerMin) ($(Format-Delta $bPerMin $cPerMin)) |"
Add-Line "| MetricsExtension samples processed per minute per ReplicaSet pod | $(($b.RsPerMin | ForEach-Object { Format-Number $_ }) -join ' / ') | $(($c.RsPerMin | ForEach-Object { Format-Number $_ }) -join ' / ') |"
Add-Line "| MetricsExtension samples processed minus sent | $(Format-Number ($b.MeProcessed - $b.MeSent)) | $(Format-Number ($c.MeProcessed - $c.MeSent)) |"
$bUpload = if ($b.Minutes -and $null -ne $b.MeUploadBytes) { $b.MeUploadBytes / $b.Minutes / 1MB } else { $null }
$cUpload = if ($c.Minutes -and $null -ne $c.MeUploadBytes) { $c.MeUploadBytes / $c.Minutes / 1MB } else { $null }
Add-Line "| MetricsExtension upload payload MiB per minute (all pods) | $(Format-Number $bUpload 2) | $(Format-Number $cUpload 2) ($(Format-Delta $bUpload $cUpload)) |"
$bPerSample = if ($b.MeUploadSamples) { $b.MeUploadBytes / $b.MeUploadSamples } else { $null }
$cPerSample = if ($c.MeUploadSamples) { $c.MeUploadBytes / $c.MeUploadSamples } else { $null }
Add-Line "| MetricsExtension upload bytes per sample | $(Format-Number $bPerSample 2) | $(Format-Number $cPerSample 2) ($(Format-Delta $bPerSample $cPerSample)) |"
Add-Line "| MetricsExtension samples uploaded per minute, all pods (max / coefficient of variation) | $(Format-Peak $b.UploadPeak) | $(Format-Peak $c.UploadPeak) |"
Add-Line "| MetricsExtension max EtwEventsDropped / EtwEventsLost / AggregatedMetricsDropped | $(Format-Number $b.MeMaxDrop) | $(Format-Number $c.MeMaxDrop) |"
Add-Line "| MetricsExtension queue-limit flags | $(Format-Number $b.MeMaxNear) | $(Format-Number $c.MeMaxNear) |"
Add-Line "| MetricsExtension warning / error log lines | $(Format-Number $b.MeWarn) / $(Format-Number $b.MeErr) | $(Format-Number $c.MeWarn) / $(Format-Number $c.MeErr) |"
Add-Line "| Workspace EventsDropped / TimeSeriesSamplesDropped | $(Format-Drops $b) | $(Format-Drops $c) |"
$bEv = $b.Platform['EventsPerMinuteIngested']; $cEv = $c.Platform['EventsPerMinuteIngested']
Add-Line "| Workspace events ingested per minute (avg / max) | $(Format-Number $bEv.avg) / $(Format-Number $bEv.max) | $(Format-Number $cEv.avg) / $(Format-Number $cEv.max) |"
$bAts = $b.Platform['ActiveTimeSeries']; $cAts = $c.Platform['ActiveTimeSeries']
Add-Line "| Workspace active time series (max) | $(Format-Number $bAts.max) | $(Format-Number $cAts.max) |"
$bc = Get-Completeness $b; $cc = Get-Completeness $c
Add-Line "| Checked series with all $($bc.Expected) samples | $($bc.Full)/$($bc.Series) | $($cc.Full)/$($cc.Series) |"
Add-Line "| Scrape targets / minimum up | $($b.Amw.targets) / $($b.Amw.upMin) | $($c.Amw.targets) / $($c.Amw.upMin) |"
foreach ($job in @(@($b.Amw.jobTargets.job) + @($c.Amw.jobTargets.job) | Sort-Object -Unique)) {
    $x = $b.Amw.jobTargets | Where-Object job -EQ $job
    $y = $c.Amw.jobTargets | Where-Object job -EQ $job
    Add-Line "| $job targets (actual / expected) | $($x.actual) / $($x.expected) | $($y.actual) / $($y.expected) |"
}
Add-Line "| Container restarts in the window | $($b.Restarts) | $($c.Restarts) $($c.RestartReasons -join '; ') |"
Add-Line

Add-Line '#### Resource usage per pod (kubectl top)'
Add-Line
Add-Line '| Component | Container | Pods | CPU mean (m) | CPU p95 (m) | Memory mean (Mi) | Memory max (Mi) |'
Add-Line '|---|---|---|---|---|---|---|'
$review = @()
foreach ($key in @($b.Top.Key + $c.Top.Key | Sort-Object -Unique)) {
    $x = $b.Top | Where-Object Key -EQ $key; $y = $c.Top | Where-Object Key -EQ $key
    $parts = $key -split '\|'
    Add-Line ("| {0} | {1} | {2} → {3} | {4} → {5} ({6}) | {7} → {8} ({9}) | {10} → {11} ({12}) | {13} → {14} ({15}) |" -f $parts[0], $parts[1], $x.Pods, $y.Pods,
        (Format-Number $x.CpuMean), (Format-Number $y.CpuMean), (Format-Delta $x.CpuMean $y.CpuMean),
        (Format-Number $x.CpuP95), (Format-Number $y.CpuP95), (Format-Delta $x.CpuP95 $y.CpuP95),
        (Format-Number $x.MemMean), (Format-Number $y.MemMean), (Format-Delta $x.MemMean $y.MemMean),
        (Format-Number $x.MemMax), (Format-Number $y.MemMax), (Format-Delta $x.MemMax $y.MemMax))
    if ($x -and $y) {
        if ($y.CpuMean -gt $x.CpuMean * (1 + $RegressionThresholdPercent / 100) -and ($y.CpuMean - $x.CpuMean) -ge 5) { $review += "$($parts[0])/$($parts[1]) CPU mean $(Format-Delta $x.CpuMean $y.CpuMean)" }
        if ($y.MemMean -gt $x.MemMean * (1 + $RegressionThresholdPercent / 100) -and ($y.MemMean - $x.MemMean) -ge 10) { $review += "$($parts[0])/$($parts[1]) memory mean $(Format-Delta $x.MemMean $y.MemMean)" }
    }
}
Add-Line

Add-Line '#### Process usage per pod (window start to end)'
Add-Line
Add-Line '| Component | Process | CPU cores | RSS at end (MiB) |'
Add-Line '|---|---|---|---|'
foreach ($key in @($b.Processes.Key + $c.Processes.Key | Sort-Object -Unique)) {
    $x = $b.Processes | Where-Object Key -EQ $key; $y = $c.Processes | Where-Object Key -EQ $key
    if ([Math]::Max([double]$x.Cores, [double]$y.Cores) -lt 0.01 -and [Math]::Max([double]$x.RssMiB, [double]$y.RssMiB) -lt 20) { continue }
    $parts = $key -split '\|'
    Add-Line ("| {0} | {1} | {2} → {3} ({4}) | {5} → {6} ({7}) |" -f $parts[0], $parts[1],
        (Format-Number $x.Cores 3), (Format-Number $y.Cores 3), (Format-Delta $x.Cores $y.Cores),
        (Format-Number $x.RssMiB), (Format-Number $y.RssMiB), (Format-Delta $x.RssMiB $y.RssMiB))
}
Add-Line

Add-Line '#### Checks'
Add-Line
Add-Line '| Check | Baseline | Candidate |'
Add-Line '|---|---|---|'
$bt = Test-Phase $b; $ct = Test-Phase $c
foreach ($name in $ct.Keys) {
    $before = if ($null -eq $bt[$name]) { 'N/A: rerun workspace query' } elseif ($bt[$name]) { 'PASS' } else { 'FAIL' }
    $after = if ($null -eq $ct[$name]) { 'N/A: rerun workspace query' } elseif ($ct[$name]) { 'PASS' } else { 'FAIL' }
    Add-Line "| $name | $before | $after |"
}
$volumeOk = $bPerMin -and $cPerMin -and ([Math]::Abs($cPerMin - $bPerMin) / $bPerMin * 100 -le $VolumeTolerancePercent)
Add-Line "| Same ingestion volume as baseline (within $VolumeTolerancePercent%) | | $(if ($volumeOk) { 'PASS' } else { 'FAIL' }) |"
$splitOk = $b.RsPerMin.Count -gt 0 -and $b.RsPerMin.Count -eq $c.RsPerMin.Count
for ($i = 0; $splitOk -and $i -lt $b.RsPerMin.Count; $i++) {
    if ($b.RsPerMin[$i] -le 0 -or [Math]::Abs($c.RsPerMin[$i] - $b.RsPerMin[$i]) / $b.RsPerMin[$i] * 100 -gt $RegressionThresholdPercent) { $splitOk = $false }
}
Add-Line "| Same load per ReplicaSet pod as baseline (within $RegressionThresholdPercent%) | | $(if ($splitOk) { 'PASS' } else { 'REVIEW: the target split differs, so compare component totals, not per-pod numbers' }) |"
Add-Line "| CPU and memory means within $RegressionThresholdPercent% of baseline | | $(if ($review.Count) { 'REVIEW: ' + ($review -join '; ') } else { 'PASS' }) |"

$report = $sb.ToString()
if ($OutFile) { Set-Content -Path $OutFile -Value $report -Encoding utf8 }
$report
