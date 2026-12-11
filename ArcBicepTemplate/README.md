You can deploy the templates using a command like :

```az deployment group create -g <resource_group> -n <deployment_name> --template-file ./FullAzureMonitorMetricsProfile.bicep --parameters ./FullAzureMonitorMetricsProfileParameters.json```


In order to deploy community alerts and ci recommended alerts through template, deploy using command like:

```az deployment group create -g <resource_group> -n <deployment_name> --template-file .\AzureMonitorAlertsProfileParameters.json --parameters .\AzureMonitorAlertsProfileParameters.json```

**NOTE**

- Please download all files under AddonBicepTemplate folder before running the Bicep template.
- Please edit the FullAzureMonitorMetricsProfileParameters.json file appropriately before running the Bicep template
- Users with 'User Access Administrator' role in the subscription  of the AKS cluster can be able to enable 'Monitoring Data Reader' role directly by deploying the template.
- Please add in any existing azureMonitorWorkspaceIntegrations values to the grafana resource before running the template otherwise the older values will get deleted and replaced with what is there in the template at the time of deployment
- Please edit the grafanaSku parameter if you are using a non standard SKU.
- Please run this template in the Grafana Resources RG.

Grafana's managed identity receives **Monitoring Data Reader** only on the Azure Monitor workspace identified by `azureMonitorWorkspaceResourceId`, including when the workspace is in a different resource group or subscription.

**Existing deployments:** an incremental redeployment does not remove a resource-group-scoped assignment created by an older template. Use a new role-assignment GUID when changing scope; Azure does not allow an existing assignment to be moved. After verifying the new workspace-scoped assignment and Grafana queries, review and remove only the legacy assignment for that Grafana identity if it is no longer needed. Do not remove assignments belonging to other principals or required for other workspaces.
