[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$SourceRoot,
    [Parameter(Mandatory = $true)][string]$ToolDirectory,
    [Parameter(Mandatory = $true)][string]$OutputDirectory
)

$ErrorActionPreference = 'Stop'
$moduleDirectory = Join-Path $ToolDirectory 'PSScriptAnalyzer-1.25.0'
$archive = Join-Path $ToolDirectory 'PSScriptAnalyzer-1.25.0.zip'
New-Item -ItemType Directory -Path $ToolDirectory, $moduleDirectory, $OutputDirectory -Force | Out-Null
Invoke-WebRequest -Uri 'https://github.com/PowerShell/PSScriptAnalyzer/releases/download/1.25.0/PSScriptAnalyzer.1.25.0.nupkg' -OutFile $archive
if ((Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash -ne '14e634c828eb98efb9f40b2918ba90f139ed5eccdf663a2a747736d996995d60') {
    throw 'PSScriptAnalyzer package SHA256 mismatch'
}
Expand-Archive -LiteralPath $archive -DestinationPath $moduleDirectory -Force
Import-Module (Join-Path $moduleDirectory 'PSScriptAnalyzer.psd1') -Force

Push-Location -LiteralPath $SourceRoot
try {
    $files = @(& git -c core.quotepath=false ls-files -- '*.ps1' '*.psm1' '*.psd1')
    if ($LASTEXITCODE -ne 0) { throw 'Cannot enumerate tracked PowerShell source files' }
    if ($files.Count -eq 0) { throw 'No tracked PowerShell source files found' }
    $diagnostics = @(
        foreach ($file in $files) {
            Invoke-ScriptAnalyzer -Path (Join-Path $SourceRoot $file) |
                ForEach-Object {
                    [ordered]@{
                        path = $file
                        rule = $_.RuleName
                        severity = $_.Severity.ToString()
                        line = $_.Line
                        column = $_.Column
                        message = $_.Message
                    }
                }
        }
    )
}
finally {
    Pop-Location
}

ConvertTo-Json -InputObject $diagnostics -Depth 4 |
    Set-Content -LiteralPath (Join-Path $OutputDirectory 'psscriptanalyzer.json') -Encoding utf8
[ordered]@{
    scanner = 'PSScriptAnalyzer'
    version = '1.25.0'
    files = $files
    findingCount = $diagnostics.Count
} | ConvertTo-Json -Depth 4 |
    Set-Content -LiteralPath (Join-Path $OutputDirectory 'coverage.json') -Encoding utf8
Write-Output "PSScriptAnalyzer completed: $($files.Count) tracked files; $($diagnostics.Count) diagnostics retained for triage."
