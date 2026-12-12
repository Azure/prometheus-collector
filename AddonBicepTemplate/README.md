You can deploy the templates using a command like :

```az deployment group create -g <resource_group> -n <deployment_name> --template-file ./FullAzureMonitorMetricsProfile.bicep --parameters ./FullAzureMonitorMetricsProfileParameters.json```


In order to deploy recommended metric alerts through template, deploy using command like:

```az deployment group create -g <resource_group> -n <deployment_name> --template-file .\recommendedMetricAlerts.bicep --parameters .\recommendedMetricAlertsProfileParameters.json```

**NOTE**

- Please download all files under AddonBicepTemplate folder before running the Bicep template.
- Please edit the FullAzureMonitorMetricsProfileParameters.json file appropriately before running the Bicep template
- To collect Azure Monitor managed Prometheus **control plane** metrics (controlplane-apiserver and controlplane-etcd targets by default), set the `enableControlPlaneMetrics` parameter to `true` (default: `false`). This sets `azureMonitorProfile.metrics.controlPlane.enabled` on the cluster and requires Azure Monitor metrics to be enabled.
- Users with 'User Access Administrator' role in the subscription  of the AKS cluster can be able to enable 'Monitoring Data Reader' role directly by deploying the template.
- Please add in any existing azureMonitorWorkspaceIntegrations values to the grafana resource before running the template otherwise the older values will get deleted and replaced with what is there in the template at the time of deployment
- Please edit the grafanaSku parameter if you are using a non standard SKU.
- Please run this template in the Grafana Resources RG.

Grafana's managed identity receives **Monitoring Data Reader** only on the Azure Monitor workspace identified by `azureMonitorWorkspaceResourceId`, including when the workspace is in a different resource group or subscription.

**Existing deployments:** an incremental redeployment does not remove a resource-group-scoped assignment created by an older template. Use a new role-assignment GUID when changing scope; Azure does not allow an existing assignment to be moved. After verifying the new workspace-scoped assignment and Grafana queries, review and remove only the legacy assignment for that Grafana identity if it is no longer needed. Do not remove assignments belonging to other principals or required for other workspaces.

Run the offline RBAC regression checks from the repository root with PowerShell and Azure CLI/Bicep installed: `.\AddonBicepTemplate\tests\Test-GrafanaRoleScope.ps1`. These compile both RBAC modules and both complete profiles without deploying resources.
