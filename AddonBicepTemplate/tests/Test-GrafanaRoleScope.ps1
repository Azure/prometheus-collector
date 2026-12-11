$ErrorActionPreference = 'Stop'
$repository = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$temporary = New-Item -ItemType Directory -Path (Join-Path ([System.IO.Path]::GetTempPath()) "grafana-rbac-$([guid]::NewGuid())")
$outputs = @()

try {
    foreach ($folder in @('AddonBicepTemplate', 'ArcBicepTemplate')) {
        $output = Join-Path $temporary.FullName "$folder.json"
        $outputs += $output
        az bicep build --file (Join-Path $repository "$folder\nested_grafana_amw_role_assignment.bicep") --outfile $output
        if ($LASTEXITCODE -ne 0) { throw "$folder RBAC module did not compile" }

        $template = Get-Content -LiteralPath $output -Raw | ConvertFrom-Json
        $assignments = @($template.resources | Where-Object type -eq 'Microsoft.Authorization/roleAssignments')
        $expectedScope = "[resourceId('Microsoft.Monitor/accounts', split(parameters('azureMonitorWorkspaceResourceId'), '/')[8])]"
        if ($assignments.Count -ne 1 -or $assignments[0].scope -cne $expectedScope) {
            throw "$folder must grant access only to the selected workspace, not its resource group"
        }
        if ($assignments[0].properties.principalId -cne "[parameters('grafanaPrincipalId')]") {
            throw "$folder changed the recipient of the assignment"
        }
        $expectedRole = "[format('/subscriptions/{0}/providers/Microsoft.Authorization/roleDefinitions/b0d8363b-8ddd-447d-831f-62ca05bff136', parameters('azureMonitorWorkspaceSubscriptionId'))]"
        if ($assignments[0].properties.roleDefinitionId -cne $expectedRole) {
            throw "$folder must retain Monitoring Data Reader"
        }
        Write-Output "PASS: $folder scopes Monitoring Data Reader to the selected workspace"
    }

    foreach ($folder in @('AddonBicepTemplate', 'ArcBicepTemplate')) {
        $output = Join-Path $temporary.FullName "$folder-profile.json"
        $outputs += $output
        az bicep build --file (Join-Path $repository "$folder\FullAzureMonitorMetricsProfile.bicep") --outfile $output
        if ($LASTEXITCODE -ne 0) { throw "$folder profile did not compile" }
        $template = Get-Content -LiteralPath $output -Raw | ConvertFrom-Json
        $deployments = @($template.resources | Where-Object {
            $_.type -eq 'Microsoft.Resources/deployments' -and
            $null -ne $_.properties.parameters.grafanaPrincipalId
        })
        if ($deployments.Count -ne 1) { throw 'Expected one Grafana RBAC deployment' }
        $deployment = $deployments[0]
        if ($deployment.subscriptionId -cne "[split(parameters('azureMonitorWorkspaceResourceId'), '/')[2]]" -or
            $deployment.resourceGroup -cne "[split(parameters('azureMonitorWorkspaceResourceId'), '/')[4]]" -or
            $deployment.properties.parameters.azureMonitorWorkspaceResourceId.value -cne "[parameters('azureMonitorWorkspaceResourceId')]") {
            throw 'Grafana RBAC must target the workspace subscription/resource group and forward its resource ID'
        }
        Write-Output "PASS: $folder profile preserves cross-subscription and cross-resource-group workspace scoping"
    }
}
finally {
    foreach ($output in $outputs) {
        if (Test-Path -LiteralPath $output) { Remove-Item -LiteralPath $output }
    }
    Remove-Item -LiteralPath $temporary.FullName
}
