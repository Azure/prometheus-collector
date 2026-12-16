. (Join-Path $PSScriptRoot 'Test-MicrosoftSignature.ps1')

Write-Host ('Creating folder structure')
New-Item -Type Directory -Path /installation/ME/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /installation/fluent-bit/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/metricextension/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/fluent-bit/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/telegraf/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/otelcollector/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/certificate/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/state/ -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/ruby -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/microsoft/liveness -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/genevamonitoringagent -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /opt/genevamonitoringagent/datadirectory -ErrorAction SilentlyContinue
New-Item -Type Directory -Path /etc/genevamonitoringagent
New-Item -Type Directory -Path /static/react-app -Force -ErrorAction SilentlyContinue
############################################################################################
Write-Host ('Installing Metrics Extension');
try {
    $nugetPath = '\installation\nuget.exe'
    $nugetConfigPath = '\installation\NuGet.Config'
    Invoke-WebRequest -Uri 'https://dist.nuget.org/win-x86-commandline/v6.14.3/nuget.exe' -OutFile $nugetPath -ErrorAction Stop
    Set-Content -LiteralPath $nugetConfigPath -Value '<configuration />' -Encoding UTF8 -ErrorAction Stop
    $metricsExtensionPackage = '\installation\ME\mdmmetricsextension.2.2026.1127.1615.nupkg'
    Invoke-WebRequest -Uri "https://github.com/Azure/prometheus-collector/releases/download/Prometheus-ME-Windows-2-2026-1127-1615/MdmMetricsExtension.2.2026.1127.1615.nupkg" -OutFile $metricsExtensionPackage -ErrorAction Stop
    Test-MicrosoftNuGetSignature -LiteralPath $metricsExtensionPackage -NuGetPath $nugetPath -ConfigPath $nugetConfigPath
    Move-Item -LiteralPath $metricsExtensionPackage -Destination '\installation\ME\mdmmetricsextension.2.2026.1127.1615.zip' -ErrorAction Stop
    Expand-Archive -Path /installation/ME/mdmmetricsextension.2.2026.1127.1615.zip -Destination /installation/ME/ -ErrorAction Stop
    Move-Item /installation/ME/MetricsExtension /opt/metricextension/ -ErrorAction Stop
}
catch {
    $e = $_.Exception
    Write-Host "exception when installing Metrics Extension"
    Write-Host $e
    exit 1
}
Write-Host ('Finished installing Metrics Extension')
############################################################################################
Write-Host ('Installing Fluent Bit');
try {
    # Keep version in sync with linux in setup.sh file
    # $fluentBitUri = 'https://github.com/microsoft/OMS-docker/releases/download/winakslogagent/td-agent-bit-1.4.0-win64.zip'
    $fluentBitUri = 'https://packages.fluentbit.io/windows/fluent-bit-3.0.7-win64.zip'
    Invoke-WebRequest -Uri $fluentBitUri -OutFile /installation/fluent-bit.zip
    Expand-Archive -Path /installation/fluent-bit.zip -Destination /installation/fluent-bit
    Move-Item -Path /installation/fluent-bit/*/bin/* -Destination /opt/fluent-bit/bin/ -ErrorAction SilentlyContinue
}
catch {
    $e = $_.Exception
    Write-Host "exception when installing fluentbit"
    Write-Host $e
    exit 1
}
Write-Host ('Finished installing fluentbit')
############################################################################################
Write-Host ('Installing Visual C++ Redistributable Package')
$vcRedistLocation = 'https://aka.ms/vc14/vc_redist.x64.exe'
$vcInstallerLocation = "\installation\vc_redist.x64.exe"
$vcArgs = "/install /quiet /norestart"
$ProgressPreference = 'SilentlyContinue'
try {
    Invoke-WebRequest -Uri $vcRedistLocation -OutFile $vcInstallerLocation -ErrorAction Stop
    Test-MicrosoftCodeSignature -LiteralPath $vcInstallerLocation
    $installerVersion = (Get-Item -LiteralPath $vcInstallerLocation -ErrorAction Stop).VersionInfo
    if ([version]::new($installerVersion.FileMajorPart, $installerVersion.FileMinorPart, $installerVersion.FileBuildPart, $installerVersion.FilePrivatePart) -lt [version]'14.40.33816.0') {
        throw "Visual C++ installer version $($installerVersion.FileVersion) is below 14.40.33816.0"
    }
    $vcProcess = Start-Process $vcInstallerLocation -ArgumentList $vcArgs -NoNewWindow -Wait -PassThru -ErrorAction Stop
    if ($vcProcess.ExitCode -notin @(0, 3010)) {
        throw "Visual C++ installation failed with exit code $($vcProcess.ExitCode)"
    }
    $runtimeVersion = (Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\VisualStudio\14.0\VC\Runtimes\X64' -ErrorAction Stop).Version
    if ([version]$runtimeVersion.TrimStart('v') -lt [version]'14.40.33816.0') {
        throw "Installed Visual C++ runtime version $runtimeVersion is below 14.40.33816.0"
    }
    foreach ($dll in @('msvcp140.dll', 'vccorlib140.dll', 'vcruntime140.dll')) {
        Copy-Item -Path "/Windows/System32/$dll" -Destination /opt/fluent-bit/bin -ErrorAction Stop
        Write-Host "$dll version: $((Get-Item -LiteralPath "/opt/fluent-bit/bin/$dll" -ErrorAction Stop).VersionInfo.FileVersion)"
    }
}
catch {
    Write-Host "exception while installing Visual C++ Redistributable"
    Write-Host $_.Exception
    exit 1
}
Write-Host ('Finished Installing Visual C++ Redistributable Package')
############################################################################################
Write-Host ('Installing Telegraf');
try {
    $telegrafUri = 'https://dl.influxdata.com/telegraf/releases/telegraf-1.40.4_windows_amd64.zip'
    # SHA256 published in the telegraf v1.40.4 release notes
    $telegrafSha256 = '6d0432c641f68caae2b8af416accbcbc62497c85e534dffbca82652dd336e8be'
    Invoke-WebRequest -Uri $telegrafUri -OutFile /installation/telegraf.zip
    $telegrafHash = (Get-FileHash -Path /installation/telegraf.zip -Algorithm SHA256).Hash
    if ($telegrafHash -ne $telegrafSha256) {
        throw "telegraf.zip SHA256 mismatch: expected $telegrafSha256, got $telegrafHash"
    }
    Expand-Archive -Path /installation/telegraf.zip -Destination /installation/telegraf
    Move-Item -Path /installation/telegraf/*/* -Destination /opt/telegraf/ -ErrorAction SilentlyContinue
}
catch {
    $ex = $_.Exception
    Write-Host "exception while downloading telegraf for windows"
    Write-Host $ex
    exit 1
}
Write-Host ('Finished downloading Telegraf')
############################################################################################
Write-Host ('Installing GenevaMonitoringAgent');
try {
    $genevamonitoringagentUri = 'https://github.com/Azure/prometheus-collector/releases/download/Prometheus-MA-Windows-47-15-1/genevamonitoringagent.47.15.1.zip'
    Invoke-WebRequest -Uri $genevamonitoringagentUri -OutFile /installation/genevamonitoringagent.zip -ErrorAction Stop
    Expand-Archive -Path /installation/genevamonitoringagent.zip -Destination /installation/genevamonitoringagent -ErrorAction Stop
    $troubleshooterPath = '\installation\genevamonitoringagent\Monitoring\Agent\Troubleshooter'
    if (Test-Path -LiteralPath $troubleshooterPath -ErrorAction Stop) {
        Remove-Item -LiteralPath $troubleshooterPath -Recurse -Force -ErrorAction Stop
    }
    # This archive is not NuGet-signed; these checks cover the Microsoft executables we launch, not the entire archive.
    foreach ($relativePath in @('MonAgentLauncher.exe', 'MonAgentCore.exe', 'Extensions\AMACoreAgent\AgentLauncher.exe', 'Extensions\AMACoreAgent\AMACoreAgent.exe')) {
        Test-MicrosoftCodeSignature -LiteralPath (Join-Path '\installation\genevamonitoringagent\Monitoring\Agent' $relativePath)
    }
    Move-Item -Path /installation/genevamonitoringagent -Destination /opt/genevamonitoringagent/ -ErrorAction Stop
}
catch {
    $ex = $_.Exception
    Write-Host "exception while downloading genevamonitoringagent for windows"
    Write-Host $ex
    exit 1
}
Write-Host ('Finished downloading GenevaMonitoringAgent')
############################################################################################
Write-Host ("Removing Install folder")
Remove-Item /installation -Recurse
