<#
.SYNOPSIS
    Measures one load window of a backdoor-installed ama-metrics deployment and writes the results to OutDir/Phase.

.DESCRIPTION
    - At the window start and end: CPU time and RSS of every process in every collector pod (proc.csv), the
      collector health metrics from port 2234 (health.csv), and container restarts (pods.csv).
    - During the window: `kubectl top` for every ama-metrics container (top.csv) and HPA/pod state (state.log).
    - After the window: runtime versions (versions.csv), a MetricsExtension debug log summary for the window
      (me.csv: publications, processed vs sent, upload requests and payload bytes, heartbeat drop counters,
      warnings, errors; uploads.csv: uploads per pod and minute), and error lines from the container logs
      (logsummary.csv, loghits.txt).
    - After IngestDelayMinutes: query-amw-window.ps1 for sample completeness and workspace drops (amw.json, amwplat.csv).

    Linux collector images are distroless, so the script adds an ephemeral busybox container (procsnap-*) that
    shares the prometheus-collector process namespace. The ephemeral container stays until the pod is replaced.
    Health metrics are read from the probe pod that probe.yaml creates.

.EXAMPLE
    ./measure-window.ps1 -Phase baseline -OutDir .\scale -AmwResourceId $amwId -Start 2026-12-07T23:26:00Z
#>
#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string]$Phase,
    [Parameter(Mandatory)] [string]$OutDir,
    [Parameter(Mandatory)] [string]$AmwResourceId,
    [string]$Kubeconfig,
    # UTC start time, for example 2026-12-07T23:26:00Z. Defaults to the first full minute that is at least one minute away.
    [string]$Start,
    [int]$WindowMinutes = 30,
    [int]$SampleIntervalSeconds = 30,
    [ValidateRange(3, 120)] [int]$IngestDelayMinutes = 5,
    [string]$LoadNamespace = 'perf-test',
    [string]$ProbePod = 'probe',
    [string[]]$Jobs = @('perf-refapp', 'perf-refapp-win'),
    [string[]]$CompletenessMetrics = @('myapp_temperature_0', 'myapp_temperature_1249', 'myapp_temperature_2499'),
    [hashtable]$ExpectedTargets = @{},
    [string]$DebugImage = 'mcr.microsoft.com/azurelinux/busybox:1.36.1-azl3.0.20261128',
    [switch]$SkipAmw
)
$ErrorActionPreference = 'Continue'
$fmt = 'yyyy-MM-ddTHH:mm:ssZ'
if ($Start) {
    $styles = [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal
    $windowStart = [datetime]::Parse($Start, [Globalization.CultureInfo]::InvariantCulture, $styles)
}
else {
    $now = [datetime]::UtcNow.AddMinutes(1)
    $windowStart = [datetime]::new($now.Year, $now.Month, $now.Day, $now.Hour, $now.Minute, 0, [DateTimeKind]::Utc).AddMinutes(1)
}
$windowEnd = $windowStart.AddMinutes($WindowMinutes)
$dir = Join-Path $OutDir $Phase
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$kubeconfigArgs = if ($Kubeconfig) { @('--kubeconfig', $Kubeconfig) } else { @() }

function Write-Step([string]$Message) { '[{0}] {1}' -f [datetime]::UtcNow.ToString('HH:mm:ss'), $Message }
function Get-UtcStamp { [datetime]::UtcNow.ToString($fmt) }

function Invoke-Kubectl([string[]]$Arguments, [int]$Attempts = 3) {
    for ($i = 1; $i -le $Attempts; $i++) {
        $out = & kubectl @kubeconfigArgs @Arguments 2>$null
        if ($LASTEXITCODE -eq 0) { return $out }
        if ($i -lt $Attempts) { Start-Sleep -Seconds (5 * $i) }
    }
    Write-Warning "kubectl $($Arguments -join ' ') failed after $Attempts attempts"
}

function Get-KubeJson([string[]]$Arguments) {
    $out = Invoke-Kubectl ($Arguments + @('-o', 'json'))
    if ($out) { ($out -join "`n") | ConvertFrom-Json }
}

function Get-CollectorPods {
    $pods = Get-KubeJson @('get', 'pods', '-n', 'kube-system')
    foreach ($p in $pods.items) {
        $kind = if ($p.metadata.labels.rsName -eq 'ama-metrics') { 'replicaset' }
        elseif ($p.metadata.labels.dsName -eq 'ama-metrics-node') { 'linux-daemonset' }
        elseif ($p.metadata.labels.dsName -eq 'ama-metrics-win-node') { 'windows-daemonset' }
        if ($kind -and $p.status.phase -eq 'Running') {
            [pscustomobject]@{ Name = $p.metadata.name; Kind = $kind; IP = $p.status.podIP; IsWindows = $kind -eq 'windows-daemonset' }
        }
    }
}

# Returns a running procsnap-* ephemeral container in the pod, adding one if needed.
function Get-DebugContainer([string]$PodName) {
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        $pod = Get-KubeJson @('get', 'pod', '-n', 'kube-system', $PodName)
        $running = @($pod.status.ephemeralContainerStatuses | Where-Object { $_.name -like 'procsnap*' -and $_.state.running })
        if ($running) { return $running[0].name }
        if ($attempt -eq 0) {
            $name = 'procsnap-' + [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
            Invoke-Kubectl @('debug', '-n', 'kube-system', $PodName, "--image=$DebugImage", '--target=prometheus-collector', "--container=$name", '--profile=general', '--', 'sleep', '86400') | Out-Null
            for ($w = 0; $w -lt 24; $w++) {
                Start-Sleep -Seconds 5
                $pod = Get-KubeJson @('get', 'pod', '-n', 'kube-system', $PodName)
                if (@($pod.status.ephemeralContainerStatuses | Where-Object { $_.name -eq $name -and $_.state.running }).Count) { return $name }
            }
        }
    }
    Write-Warning "No running debug container in $PodName"
}

$linuxProcScript = @'
for p in /proc/[0-9]*; do
  st=$(cat $p/stat 2>/dev/null) || continue
  comm=$(cat $p/comm 2>/dev/null)
  rest=$(echo "$st" | sed 's/^.*) //')
  set -- $rest
  rss=$(awk '/^VmRSS/{print $2}' $p/status 2>/dev/null)
  echo "${p#/proc/}|$comm|$(( ${12} + ${13} ))|${rss:-0}"
done
'@ -replace "`r", ''
$windowsProcScript = '$ProgressPreference = "SilentlyContinue"; Get-Process | ForEach-Object { "{0}|{1}|{2}|{3}" -f $_.Id, $_.ProcessName, [math]::Round($_.TotalProcessorTime.TotalSeconds, 2), [math]::Round($_.WorkingSet64 / 1KB) }'
$windowsVersionScript = '$ProgressPreference = "SilentlyContinue"; Get-Process MetricsExtension*, MonAgentCore, MonAgentHost -ErrorAction SilentlyContinue | ForEach-Object { "{0}|{1}" -f $_.ProcessName, $_.MainModule.FileVersionInfo.FileVersion }'
$linuxVersionScript = @'
v=$(grep -m1 -o 'Metric Extension is started. Version: "[^"]*"' /proc/1/root/MetricsExtensionConsoleDebugLog.log | sed 's/.*Version: "//; s/"$//')
echo "MetricsExtension|$v"
echo "mdsd|$(chroot /proc/1/root /usr/sbin/mdsd -V 2>&1 | head -1)"
'@ -replace "`r", ''

function Invoke-InCollector([pscustomobject]$Pod, [string]$LinuxScript, [string]$WindowsScript) {
    if ($Pod.IsWindows) {
        $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($WindowsScript))
        Invoke-Kubectl @('exec', '-n', 'kube-system', $Pod.Name, '-c', 'prometheus-collector', '--', 'powershell', '-NoProfile', '-NonInteractive', '-EncodedCommand', $encoded)
    }
    else {
        $container = Get-DebugContainer $Pod.Name
        if ($container) { Invoke-Kubectl @('exec', '-n', 'kube-system', $Pod.Name, '-c', $container, '--', 'sh', '-c', $LinuxScript) }
    }
}

function Save-ProcSnapshot([string]$Label) {
    $file = Join-Path $dir 'proc.csv'
    if (-not (Test-Path $file)) { 'ts,phase,label,pod,pid,comm,cpu_sec,rss_kb' | Set-Content -Path $file -Encoding utf8 }
    foreach ($pod in Get-CollectorPods) {
        $ts = Get-UtcStamp
        foreach ($line in @(Invoke-InCollector $pod $linuxProcScript $windowsProcScript)) {
            $f = "$line" -split '\|'
            if ($f.Count -ne 4 -or $f[0] -notmatch '^\d+$') { continue }
            if (-not $pod.IsWindows -and $f[1] -in 'sh', 'sleep', 'cat', 'sed', 'awk') { continue }
            $cpu = if ($pod.IsWindows) { [double]$f[2] } else { [Math]::Round([double]$f[2] / 100, 2) }
            "$ts,$Phase,$Label,$($pod.Name),$($f[0]),$($f[1]),$cpu,$($f[3])" | Add-Content -Path $file
        }
    }
    Write-Step "proc snapshot $Label"
}

function Save-HealthSnapshot([string]$Label) {
    $file = Join-Path $dir 'health.csv'
    if (-not (Test-Path $file)) { 'ts,phase,label,pod,metric,value' | Set-Content -Path $file -Encoding utf8 }
    if (-not (Invoke-Kubectl @('get', 'pod', $ProbePod, '-n', $LoadNamespace, '-o', 'name'))) {
        Write-Warning "Pod $LoadNamespace/$ProbePod not found, so health metrics are skipped. Apply probe.yaml."
        return
    }
    foreach ($pod in Get-CollectorPods) {
        if (-not $pod.IP) { continue }
        $ts = Get-UtcStamp
        $lines = Invoke-Kubectl @('exec', '-n', $LoadNamespace, $ProbePod, '--', 'sh', '-c', "wget -T 10 -qO- http://$($pod.IP):2234/metrics | grep -v '^#' | grep -Ev '^(go|process|promhttp)_'")
        foreach ($l in @($lines)) {
            if ("$l" -match '^([a-zA-Z_:][a-zA-Z0-9_:]*)(\{[^}]*\})?\s+(\S+)$') { "$ts,$Phase,$Label,$($pod.Name),$($Matches[1]),$($Matches[3])" | Add-Content -Path $file }
        }
    }
    Write-Step "health snapshot $Label"
}

function Save-PodState([string]$Label) {
    $file = Join-Path $dir 'pods.csv'
    if (-not (Test-Path $file)) { 'ts,phase,label,pod,container,image,ready,restarts,last_terminated_reason' | Set-Content -Path $file -Encoding utf8 }
    $ts = Get-UtcStamp
    $pods = Get-KubeJson @('get', 'pods', '-n', 'kube-system')
    foreach ($p in $pods.items | Where-Object { $_.metadata.name -like 'ama-metrics*' }) {
        foreach ($cs in $p.status.containerStatuses) {
            "$ts,$Phase,$Label,$($p.metadata.name),$($cs.name),$($cs.image),$($cs.ready),$($cs.restartCount),$($cs.lastState.terminated.reason)" | Add-Content -Path $file
        }
    }
    Write-Step "pod state $Label"
}

function Save-TopSample {
    $file = Join-Path $dir 'top.csv'
    if (-not (Test-Path $file)) { 'ts,phase,pod,container,cpu_m,mem_mi' | Set-Content -Path $file -Encoding utf8 }
    $ts = Get-UtcStamp
    foreach ($row in @(Invoke-Kubectl @('top', 'pods', '-n', 'kube-system', '--containers', '--no-headers') 1)) {
        if ("$row" -notmatch '^ama-metrics') { continue }
        $p = "$row".Trim() -split '\s+'
        if ($p.Count -ge 4) { "$ts,$Phase,$($p[0]),$($p[1]),$($p[2] -replace 'm$', ''),$($p[3] -replace 'Mi$', '')" | Add-Content -Path $file }
    }
}

function Save-ClusterState {
    $file = Join-Path $dir 'state.log'
    "### $(Get-UtcStamp)" | Add-Content -Path $file
    Invoke-Kubectl @('get', 'hpa', '-n', 'kube-system', '--no-headers') 1 | Add-Content -Path $file
    Invoke-Kubectl @('get', 'pods', '-n', 'kube-system', '-o', 'wide', '--no-headers') 1 | Where-Object { $_ -match '^ama-metrics' } | Add-Content -Path $file
}

function Save-Versions {
    $file = Join-Path $dir 'versions.csv'
    'phase,pod,component,version' | Set-Content -Path $file -Encoding utf8
    foreach ($pod in Get-CollectorPods) {
        foreach ($line in @(Invoke-InCollector $pod $linuxVersionScript $windowsVersionScript)) {
            $f = "$line" -split '\|'
            if ($f.Count -eq 2) { "$Phase,$($pod.Name),$($f[0]),$($f[1].Trim())" | Add-Content -Path $file }
        }
    }
    Write-Step 'versions'
    Import-Csv $file | Group-Object component, version | ForEach-Object { '  {0} ({1} pods)' -f $_.Name, $_.Count }
}

function Save-MetricsExtensionSummary {
    $file = Join-Path $dir 'me.csv'
    'phase,pod,pubs,processed_count,sent_count,sent_bytes,heartbeats,max_etw_dropped,max_etw_lost,max_agg_dropped,max_near_etw,max_near_agg,warn_lines,err_lines,uploads,upload_samples,upload_bytes' | Set-Content -Path $file -Encoding utf8
    $uploadFile = Join-Path $dir 'uploads.csv'
    'phase,pod,minute,uploads,samples,bytes' | Set-Content -Path $uploadFile -Encoding utf8
    $logDir = Join-Path $dir 'melog'
    New-Item -ItemType Directory -Force -Path $logDir | Out-Null
    $t0 = $windowStart.ToString('yyyy-MM-ddTHH:mm:ss')
    $t1 = $windowEnd.ToString('yyyy-MM-ddTHH:mm:ss')
    foreach ($pod in Get-CollectorPods) {
        $raw = Join-Path $logDir "$($pod.Name).log"
        if ($pod.IsWindows) {
            Invoke-Kubectl @('exec', '-n', 'kube-system', $pod.Name, '-c', 'prometheus-collector', '--', 'cmd', '/c', 'type', 'C:\MetricsExtensionConsoleDebugLog.log') | Set-Content -Path $raw -Encoding utf8
        }
        else {
            $container = Get-DebugContainer $pod.Name
            if (-not $container) { continue }
            Invoke-Kubectl @('exec', '-n', 'kube-system', $pod.Name, '-c', $container, '--', 'cat', '/proc/1/root/MetricsExtensionConsoleDebugLog.log') | Set-Content -Path $raw -Encoding utf8
        }
        $pubs = 0; $processed = 0.0; $sent = 0.0; $bytes = 0.0; $heartbeats = 0; $warn = 0; $err = 0
        $uploads = 0; $uploadSamples = 0.0; $uploadBytes = 0.0
        $perMinute = [ordered]@{}
        $max = @{ dropped = 0.0; lost = 0.0; agg = 0.0; nearEtw = 0.0; nearAgg = 0.0 }
        foreach ($line in [IO.File]::ReadLines($raw)) {
            if ($line.Length -lt 19) { continue }
            $ts = $line.Substring(0, 19)
            if ($ts -notmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$') { continue }
            if ([string]::CompareOrdinal($ts, $t0) -lt 0 -or [string]::CompareOrdinal($ts, $t1) -ge 0) { continue }
            $level = ($line -split "`t")[1]
            if ($level -match '^Warn') { $warn++ } elseif ($level -match '^(Error|Fatal|Critical)') { $err++ }
            if ($line -match 'ProcessedCount: (\d+).*SentToPublicationCount: (\d+), SentToPublicationBytes: (\d+)') {
                $pubs++; $processed += [double]$Matches[1]; $sent += [double]$Matches[2]; $bytes += [double]$Matches[3]
            }
            # One line per request to the ingestion endpoint; SentPacketSize is the request payload size.
            elseif ($line -match 'Published metrics data\..*SentMetricCount: (\d+), SentPacketSize\(bytes\): (\d+)') {
                $uploads++; $uploadSamples += [double]$Matches[1]; $uploadBytes += [double]$Matches[2]
                $minute = $ts.Substring(0, 16)
                if (-not $perMinute.Contains($minute)) { $perMinute[$minute] = [double[]]@(0, 0, 0) }
                $perMinute[$minute][0]++; $perMinute[$minute][1] += [double]$Matches[1]; $perMinute[$minute][2] += [double]$Matches[2]
            }
            elseif ($line -match 'EtwEventsDropped: (\d+), EtwEventsLost: (\d+), AggregatedMetricsDropped: (\d+), IsNearingEtwQueueLimit: (\d+), IsNearingAggregationQueueLimit: (\d+)') {
                $heartbeats++
                $max.dropped = [Math]::Max($max.dropped, [double]$Matches[1]); $max.lost = [Math]::Max($max.lost, [double]$Matches[2])
                $max.agg = [Math]::Max($max.agg, [double]$Matches[3]); $max.nearEtw = [Math]::Max($max.nearEtw, [double]$Matches[4])
                $max.nearAgg = [Math]::Max($max.nearAgg, [double]$Matches[5])
            }
        }
        "$Phase,$($pod.Name),$pubs,$processed,$sent,$bytes,$heartbeats,$($max.dropped),$($max.lost),$($max.agg),$($max.nearEtw),$($max.nearAgg),$warn,$err,$uploads,$uploadSamples,$uploadBytes" | Add-Content -Path $file
        foreach ($m in $perMinute.Keys) {
            "$Phase,$($pod.Name),$m,$($perMinute[$m][0]),$($perMinute[$m][1]),$($perMinute[$m][2])" | Add-Content -Path $uploadFile
        }
    }
    Write-Step 'MetricsExtension log summary'
    Import-Csv $file | Format-Table -AutoSize | Out-String -Width 250
}

function Save-ContainerLogErrors {
    $summaryFile = Join-Path $dir 'logsummary.csv'
    $hitsFile = Join-Path $dir 'loghits.txt'
    $pattern = 'Exporting failed|dropp|throttl|\b429\b|\b503\b|panic|OOM|fatal|level=error|\berror\b'
    $rows = foreach ($p in (Get-KubeJson @('get', 'pods', '-n', 'kube-system')).items | Where-Object { $_.metadata.name -like 'ama-metrics*' }) {
        foreach ($c in $p.spec.containers) {
            $lines = @(Invoke-Kubectl @('logs', '-n', 'kube-system', $p.metadata.name, '-c', $c.name, "--since-time=$($windowStart.ToString($fmt))") 1)
            $hits = @($lines | Select-String -Pattern $pattern)
            $hits | Select-Object -First 20 | ForEach-Object { "$($p.metadata.name)/$($c.name): $($_.Line)" } | Add-Content -Path $hitsFile
            [pscustomobject]@{ pod = $p.metadata.name; container = $c.name; lines = $lines.Count; hits = $hits.Count }
        }
    }
    $rows | Export-Csv $summaryFile -NoTypeInformation
    Write-Step "container logs: $(($rows | Measure-Object -Property hits -Sum).Sum) matching lines (see loghits.txt)"
}

function Wait-Until([datetime]$When) {
    $seconds = ($When - [datetime]::UtcNow).TotalSeconds
    if ($seconds -gt 0) { Start-Sleep -Seconds ([int][Math]::Ceiling($seconds)) }
}

Write-Step "phase=$Phase window $($windowStart.ToString($fmt)) - $($windowEnd.ToString($fmt)), output $dir"
[ordered]@{ phase = $Phase; start = $windowStart.ToString($fmt); end = $windowEnd.ToString($fmt); windowMinutes = $WindowMinutes; scrapeJobs = $Jobs; expectedTargets = $ExpectedTargets } |
    ConvertTo-Json | Set-Content -Path (Join-Path $dir 'window.json') -Encoding utf8
Wait-Until $windowStart
Save-PodState 't0'
Save-ProcSnapshot 't0'
Save-HealthSnapshot 't0'

$sample = 0
while ([datetime]::UtcNow -lt $windowEnd) {
    Save-TopSample
    if ($sample % 10 -eq 0) { Save-ClusterState }
    $sample++
    $next = [datetime]::UtcNow.AddSeconds($SampleIntervalSeconds)
    Wait-Until ($(if ($next -lt $windowEnd) { $next } else { $windowEnd }))
}
Write-Step "top samples: $sample"

Save-ProcSnapshot 't1'
Save-HealthSnapshot 't1'
Save-PodState 't1'
Save-Versions
Save-MetricsExtensionSummary
Save-ContainerLogErrors

if (-not $SkipAmw) {
    Wait-Until $windowEnd.AddMinutes($IngestDelayMinutes)
    & (Join-Path $PSScriptRoot 'query-amw-window.ps1') -AmwResourceId $AmwResourceId -Start $windowStart.ToString($fmt) -End $windowEnd.ToString($fmt) -OutDir $dir -Jobs $Jobs -CompletenessMetrics $CompletenessMetrics -ExpectedTargets $ExpectedTargets
}
Write-Step "done phase=$Phase"
