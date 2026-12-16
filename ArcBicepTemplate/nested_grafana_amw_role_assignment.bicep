param grafanaPrincipalId string
param azureMonitorWorkspaceSubscriptionId string
param azureMonitorWorkspaceResourceId string

@description('A new GUID used to identify the role assignment for Grafana')
param roleNameGuid string = newGuid()

resource azureMonitorWorkspace 'Microsoft.Monitor/accounts@2023-04-03' existing = {
  name: split(azureMonitorWorkspaceResourceId, '/')[8]
}

resource roleAssignmentLocal 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: roleNameGuid
  scope: azureMonitorWorkspace
  properties: {
    roleDefinitionId: '/subscriptions/${azureMonitorWorkspaceSubscriptionId}/providers/Microsoft.Authorization/roleDefinitions/b0d8363b-8ddd-447d-831f-62ca05bff136'
    principalId: grafanaPrincipalId
  }
}
