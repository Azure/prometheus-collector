<#
.SYNOPSIS
    Recreates the data collection endpoint (DCE), data collection rule (DCR), and DCR association (DCRA) that the
    managed azure-monitor-metrics addon uses, after the addon was disabled for a backdoor Helm install.

.DESCRIPTION
    `az aks update --disable-azure-monitor-metrics` deletes the DCE, DCR, and DCRA that enabling the addon created.
    The backdoor chart still needs them: MetricsExtension downloads its ingestion settings through the DCRA on the
    cluster. This script recreates them with the same shape and names that AKS uses (MSProm-<location>-<cluster>
    and ContainerInsightsMetricsExtension).

.EXAMPLE
    ./recreate-dcr.ps1 -ClusterResourceId $clusterId -AzureMonitorWorkspaceId $amwId
#>
#Requires -Version 7.0
param(
    [Parameter(Mandatory)] [string]$ClusterResourceId,
    [Parameter(Mandatory)] [string]$AzureMonitorWorkspaceId,
    # Defaults to the cluster location.
    [string]$Location,
    # Defaults to the cluster resource group.
    [string]$ResourceGroup,
    # Defaults to MSProm-<location>-<cluster>. DCE names are cut to 44 characters and DCR names to 64.
    [string]$Name
)
$ErrorActionPreference = 'Stop'
$apiVersion = '2022-06-01'

if ($ClusterResourceId -notmatch '^/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/Microsoft\.ContainerService/managedClusters/([^/]+)$') {
    throw "ClusterResourceId must look like /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.ContainerService/managedClusters/<name>"
}
$subscriptionId = $Matches[1]
$clusterResourceGroup = $Matches[2]
$clusterName = $Matches[3]
if (-not $ResourceGroup) { $ResourceGroup = $clusterResourceGroup }
if (-not $Location) {
    $Location = az aks show --subscription $subscriptionId --resource-group $clusterResourceGroup --name $clusterName --query location -o tsv
    if ($LASTEXITCODE -ne 0 -or -not $Location) { throw "Could not read the cluster location; pass -Location." }
}
if (-not $Name) { $Name = "MSProm-$Location-$clusterName" }
$dceName = $Name.Substring(0, [Math]::Min(44, $Name.Length)).TrimEnd('-')
$dcrName = $Name.Substring(0, [Math]::Min(64, $Name.Length)).TrimEnd('-')

$insights = "/subscriptions/$subscriptionId/resourceGroups/$ResourceGroup/providers/Microsoft.Insights"
$dceId = "$insights/dataCollectionEndpoints/$dceName"
$dcrId = "$insights/dataCollectionRules/$dcrName"
$dcraId = "$ClusterResourceId/providers/Microsoft.Insights/dataCollectionRuleAssociations/ContainerInsightsMetricsExtension"

function Invoke-ArmPut([string]$ResourceId, [hashtable]$Body) {
    $file = New-TemporaryFile
    try {
        [IO.File]::WriteAllText($file.FullName, ($Body | ConvertTo-Json -Depth 20), (New-Object System.Text.UTF8Encoding($false)))
        $url = 'https://management.azure.com{0}?api-version={1}' -f $ResourceId, $apiVersion
        az rest --method put --url $url --body "@$($file.FullName)" --output none
        if ($LASTEXITCODE -ne 0) { throw "PUT $ResourceId failed" }
        Write-Host "PUT $ResourceId"
    }
    finally { Remove-Item $file.FullName -Force }
}

Invoke-ArmPut $dceId @{ location = $Location; kind = 'Linux'; properties = @{} }

Invoke-ArmPut $dcrId @{
    location   = $Location
    kind       = 'Linux'
    properties = @{
        dataCollectionEndpointId = $dceId
        dataSources              = @{
            prometheusForwarder = @(@{ name = 'PrometheusDataSource'; streams = @('Microsoft-PrometheusMetrics'); labelIncludeFilter = @{} })
        }
        destinations             = @{
            monitoringAccounts = @(@{ name = 'MonitoringAccount1'; accountResourceId = $AzureMonitorWorkspaceId })
        }
        dataFlows                = @(@{ destinations = @('MonitoringAccount1'); streams = @('Microsoft-PrometheusMetrics') })
    }
}

Invoke-ArmPut $dcraId @{
    properties = @{
        dataCollectionRuleId = $dcrId
        description          = 'Association of data collection rule. Deleting this association will break the data collection for this AKS Cluster.'
    }
}

[pscustomobject]@{ DataCollectionEndpointId = $dceId; DataCollectionRuleId = $dcrId; DataCollectionRuleAssociationId = $dcraId }
