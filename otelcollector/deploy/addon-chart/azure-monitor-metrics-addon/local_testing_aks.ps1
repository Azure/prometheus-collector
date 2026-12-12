<#
.SYNOPSIS
    Generates Chart.yaml and values.yaml from the templates for a backdoor (Helm) install of the
    azure-monitor-metrics addon chart on an AKS cluster.

.DESCRIPTION
    Replaces every ${...} placeholder in Chart-template.yaml and values-template.yaml, removes the
    Chart dependencies (the prometheus-node-exporter dependency is only bundled for the Arc extension),
    and writes Chart.yaml and values.yaml next to the templates. Install the result with:

        helm upgrade --install ama-metrics <this folder> --values <this folder>/values.yaml

    This script is only for AKS cluster testing. See ../Readme.md for the full backdoor flow.

.EXAMPLE
    ./local_testing_aks.ps1 -ImageTag 7.5.0-main-12-07-2026-de2cb36c -AKSRegion eastus2 `
        -AKSResourceId /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ContainerService/managedClusters/<cluster> `
        -AddonTokenAdapterImageTag master.261118.3 -KubernetesVersion 1.36.5
#>
param(
    [Parameter(Mandatory)] [string]$ImageTag,
    [Parameter(Mandatory)] [string]$AKSRegion,
    [Parameter(Mandatory)] [string]$AKSResourceId,
    # Tag of the addon-token-adapter image that AKS RP currently deploys (read it from the managed addon before
    # disabling it). Leave empty to keep the tag hard-coded in values-template.yaml.
    [string]$AddonTokenAdapterImageTag = '',
    # Cluster Kubernetes version (for example 1.36.5). It gates the HPA, PDB and ClusterRole templates.
    # Leave empty to keep the default in values-template.yaml.
    [string]$KubernetesVersion = '',
    [string]$McrRepository = '/azuremonitor/containerinsights/cidev/prometheus-collector/images',
    [string]$HelmSemver = '0.0.0-backdoor'
)
$ErrorActionPreference = 'Stop'

$chartContent = Get-Content -Path (Join-Path $PSScriptRoot 'Chart-template.yaml') -Raw
$valuesContent = Get-Content -Path (Join-Path $PSScriptRoot 'values-template.yaml') -Raw

# Chart-template.yaml
$chartContent = $chartContent.Replace('${HELM_CHART_NAME}', 'ama-metrics').Replace('${IMAGE_TAG}', $ImageTag).Replace('${HELM_SEMVER}', $HelmSemver)
$chartLines = New-Object System.Collections.Generic.List[string]
$inDependencies = $false
foreach ($line in ($chartContent -split '\r?\n')) {
    if ($line -match '^dependencies:') { $inDependencies = $true; continue }
    if ($inDependencies -and $line -match '^[^\s#-]') { $inDependencies = $false }
    if (-not $inDependencies) { $chartLines.Add($line) }
}
$chartContent = $chartLines -join "`n"

# values-template.yaml
$replacements = [ordered]@{
    '${IMAGE_TAG}'                = $ImageTag
    '${MCR_REPOSITORY}'           = $McrRepository
    '${ARC_EXTENSION}'            = 'false'
    '${INCLUDE_DEPENDENT_CHARTS}' = 'false'
    '${AKS_REGION}'               = $AKSRegion
    '${AKS_RESOURCE_ID}'          = $AKSResourceId
    '${ARC_RESOURCE_ID}'          = ''
    '${ARC_REGION}'               = ''
}
foreach ($key in $replacements.Keys) { $valuesContent = $valuesContent.Replace($key, $replacements[$key]) }
if ($AddonTokenAdapterImageTag) {
    # The token-adapter images are hard-coded in the AADMsiTokenAdapter*Yaml blocks; AddonTokenAdapter.ImageTag is not used by the templates.
    $valuesContent = [regex]::Replace($valuesContent, '(/aks/msi/addon-token-adapter:)[^"\s]+', "`${1}$AddonTokenAdapterImageTag")
}
if ($KubernetesVersion) {
    $valuesContent = [regex]::Replace($valuesContent, '(?m)^(\s+Kubernetes:\s*)"[^"]*"', "`${1}`"$KubernetesVersion`"")
}

$leftover = ($chartContent + "`n" + $valuesContent) -split '\r?\n' | Where-Object { $_ -match '\$\{[A-Z_]+\}' -and $_ -notmatch '^\s*#' }
if ($leftover) { throw "Unreplaced placeholders:`n$($leftover -join "`n")" }

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'Chart.yaml'), $chartContent, $utf8NoBom)
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'values.yaml'), $valuesContent, $utf8NoBom)
Write-Host "Generated Chart.yaml and values.yaml in $PSScriptRoot for image tag $ImageTag"
