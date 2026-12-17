$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$scanScript = Join-Path $PSScriptRoot '..\scripts\Invoke-CoMETScan.ps1'
$temporaryDirectory = Join-Path ([IO.Path]::GetTempPath()) ('comet-tests-' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $temporaryDirectory | Out-Null
$environmentNames = @('SYSTEM_ACCESSTOKEN', 'SYSTEM_COLLECTIONURI', 'SYSTEM_TEAMPROJECTID',
    'SYSTEM_PLANID', 'SYSTEM_JOBID', 'ACR_USERNAME', 'ACR_PASSWORD')
$savedEnvironment = @{}
foreach ($name in $environmentNames) {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name)
    [Environment]::SetEnvironmentVariable($name, 'test-value')
}
$env:SYSTEM_COLLECTIONURI = 'https://dev.azure.com/test/'
$cometTestState = @{ passed = 0 }

function docker {
    [CmdletBinding(PositionalBinding = $false)]
    param(
        [Parameter(ValueFromRemainingArguments)][string[]]$Arguments,
        [Parameter(ValueFromPipeline)][string]$InputObject
    )

    $cometTestState.commands.Add($Arguments)
    $global:LASTEXITCODE = 0
    switch ($Arguments[0]) {
        'info' { @{ OSType = $cometTestState.daemonOS; Driver = $cometTestState.driver } | ConvertTo-Json -Compress }
        'login' {
            if ($InputObject -ne 'test-value') { throw 'Registry password was not passed through stdin.' }
            if ($cometTestState.failure -eq 'login') { $global:LASTEXITCODE = 1 }
        }
        'pull' {
            if ($cometTestState.failure -eq 'pull') { $global:LASTEXITCODE = 1 }
        }
        'image' {
            $os, $arch = $cometTestState.platform.Split('/')
            if ($cometTestState.failure -eq 'platform') { $arch = 'wrong' }
            @{ Os = $os; Architecture = $arch; Id = 'sha256:test-id'; RepoDigests = @('test@sha256:digest') } |
                ConvertTo-Json -Compress
        }
        'run' {
            if ($cometTestState.failure -ne 'missing-json') {
                Set-Content -LiteralPath (Join-Path $cometTestState.results 'vulnerabilities.json') -Value '[]'
            }
            if ($cometTestState.failure -ne 'missing-xml') {
                Set-Content -LiteralPath (Join-Path $cometTestState.results 'vulnerabilities.xml') -Value '<results />'
            }
            $global:LASTEXITCODE = $cometTestState.scanExitCode
        }
        default { throw "Unexpected docker command: $($Arguments[0])" }
    }
}

function Invoke-RestMethod {
    param($Uri, $Method, $Body, $ContentType, $Headers)

    if ($Uri -ne 'https://dev.azure.com/test/test-value/_apis/distributedtask/hubs/build/plans/test-value/jobs/test-value/oidctoken?api-version=7.1-preview.1' -or
        $Method -ne 'Post' -or $Body -ne '{}' -or $ContentType -ne 'application/json' -or
        $Headers.Authorization -ne 'Bearer test-value') {
        throw 'Unexpected OIDC request.'
    }
    if ($cometTestState.failure -eq 'oidc') { throw 'OIDC authentication failed.' }
    @{ oidcToken = if ($cometTestState.failure -eq 'empty-token') { '' } else { 'test-oidc-token' } }
}

function Test-Scan {
    param(
        [string]$Name,
        [string]$Platform = 'linux/amd64',
        [int]$ExitCode = 0,
        [string]$Failure = '',
        [string]$ExpectedError = ''
    )

    $cometTestState.platform = $Platform
    $cometTestState.daemonOS = $Platform.Split('/')[0]
    if ($Failure -eq 'daemon') { $cometTestState.daemonOS = 'wrong' }
    $cometTestState.driver = if ($Failure -eq 'driver') { 'overlayfs' } else { 'overlay2' }
    $cometTestState.scanExitCode = $ExitCode
    $cometTestState.failure = $Failure
    $cometTestState.commands = [Collections.Generic.List[object]]::new()
    $cometTestState.results = Join-Path $temporaryDirectory $Name
    $message = ''
    try {
        & $scanScript -Image 'registry.example.test/collector:build' -Platform $Platform -ResultsDirectory $cometTestState.results
    } catch {
        $message = $_.Exception.Message
    }
    if (($ExpectedError -eq '' -and $message -ne '') -or
        ($ExpectedError -ne '' -and $message -notmatch $ExpectedError)) {
        throw "Test '$Name': expected '$ExpectedError', received '$message'."
    }
    $scanCommands = @($cometTestState.commands | Where-Object { $_[0] -eq 'run' })
    $metadata = Get-Content -LiteralPath (Join-Path $cometTestState.results 'scan-metadata.json') -Raw | ConvertFrom-Json
    if ($Failure -in @('login', 'pull', 'platform', 'oidc', 'empty-token', 'daemon', 'driver')) {
        if ($scanCommands.Count -ne 0) { throw "Scan ran after prerequisite failure in '$Name'." }
    } else {
        if ($scanCommands.Count -ne 1 -or $metadata.scanExitCode -ne $ExitCode) {
            throw "Scan exit code was not recorded in '$Name'."
        }
    }
    if ($ExpectedError -eq '') {
        if ($LASTEXITCODE -ne 0) { throw 'Advisory findings would fail PowerShell@2.' }
        $pull = @($cometTestState.commands | Where-Object { $_[0] -eq 'pull' })[0]
        if (($pull -join ' ') -ne "pull --platform $Platform registry.example.test/collector:build") {
            throw 'Target platform was not explicitly pulled.'
        }
        $scan = $scanCommands[0] -join ' '
        foreach ($required in @('--oidc-token test-oidc-token', '--scan-result-path',
                '--force-manifest-download', '--min-severity-results 1.0', 'Ruby')) {
            if (-not $scan.Contains($required)) { throw "Missing scan argument '$required'." }
        }
        if ($Platform -eq 'windows/amd64') {
            foreach ($required in @('--isolation=hyperv', 'type=npipe', 'scanutilitywin:C:\internal',
                    'qualys_binaries_volume:C:\qualys_binaries', 'target=C:\results')) {
                if (-not $scan.Contains($required)) { throw "Missing Windows argument '$required'." }
            }
        } elseif (-not $scan.Contains('/var/run/docker.sock:/var/run/docker.sock') -or
            -not $scan.Contains('scanutility:/internal') -or -not $scan.Contains('target=/results')) {
            throw 'Missing Linux mounts.'
        }
        if ($metadata.imageId -ne 'sha256:test-id' -or $metadata.platform -ne $Platform) {
            throw 'Image identity was not recorded.'
        }
    }
    $login = @($cometTestState.commands | Where-Object { $_[0] -eq 'login' })
    if ($login.Count -gt 0 -and ($login[0] -join ' ') -ne 'login registry.example.test --username test-value --password-stdin') {
        throw 'Registry login did not use password-stdin.'
    }
    $cometTestState.passed++
    Write-Host "PASS: $Name"
}

try {
    Test-Scan 'linux-amd64'
    Test-Scan 'linux-arm64' -Platform 'linux/arm64'
    Test-Scan 'windows' -Platform 'windows/amd64'
    Test-Scan 'advisory-findings' -ExitCode 1
    foreach ($code in @(-1, -2, -3, 125)) {
        Test-Scan "scanner-error-$code" -ExitCode $code -ExpectedError "exit code $code"
    }
    Test-Scan 'registry-failure' -Failure 'login' -ExpectedError 'registry login failed'
    Test-Scan 'pull-failure' -Failure 'pull' -ExpectedError 'Docker pull failed'
    Test-Scan 'wrong-platform' -Failure 'platform' -ExpectedError 'does not match'
    Test-Scan 'oidc-failure' -Failure 'oidc' -ExpectedError 'OIDC authentication failed'
    Test-Scan 'empty-token' -Failure 'empty-token' -ExpectedError 'empty CoMET OIDC token'
    Test-Scan 'wrong-daemon' -Failure 'daemon' -ExpectedError 'requires a linux Docker daemon'
    Test-Scan 'limited-language-coverage' -Failure 'driver' -ExpectedError 'requires Docker overlay2'
    Test-Scan 'missing-json-report' -Failure 'missing-json' -ExpectedError 'did not produce both'
    Test-Scan 'missing-xml-report' -Failure 'missing-xml' -ExpectedError 'did not produce both'
    Write-Host "Passed $($cometTestState.passed) CoMET orchestration tests."
} finally {
    foreach ($name in $environmentNames) {
        [Environment]::SetEnvironmentVariable($name, $savedEnvironment[$name])
    }
    Remove-Item -LiteralPath $temporaryDirectory -Recurse -Force
}
