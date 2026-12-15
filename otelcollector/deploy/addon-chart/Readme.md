### **Step 1: Enable and Disable Azure Monitor Metrics addon**
Use cli to enable the addon and then disable the addon.  
**Enable addon** - 
```
az aks update --enable-azure-monitor-metrics -n <cluster-name> -g <cluster-resource-group>
```

**Disable addon** - 
```
az aks update --disable-azure-monitor-metrics -n <cluster-name> -g <cluster-resource-group>
```
We need this step because we need to get the secret created for the addon-token-adapter to serve, which is only created when the addon is enabled.

Disabling the addon keeps the `aad-msi-auth-token` secret in `kube-system`, but it also deletes the data collection endpoint (DCE), data collection rule (DCR), and DCR association (DCRA) that enabling created. Step 2 recreates them; without them, metrics are not ingested.

Before you disable the addon, record the values you need later:
- The addon-token-adapter image tag that AKS currently deploys: `kubectl get ds ama-metrics-node -n kube-system -o jsonpath="{.spec.template.spec.containers[?(@.name=='addon-token-adapter')].image}"`
- The cluster Kubernetes version: `az aks show -n <cluster-name> -g <cluster-resource-group> --query currentKubernetesVersion -o tsv`


### **Step 2: Deploy ARM templates for configuration** 
Instructions on how to deploy ARM template(JSON) -
https://learn.microsoft.com/en-us/azure/azure-monitor/containers/kubernetes-monitoring-enable?tabs=arm#download-and-edit-template-and-parameter-file

In the ARM template, comment out the section that enables the addon (with name - **"azuremonitormetrics-profile-"**(Lines 160 to 200), please comment the section acccordingly if template is updated)

### **Step 3: Go to addon-chart directory**
```
cd prometheus-collector\otelcollector\deploy\addon-chart
```
### **Step 4: Update the chart/values file accordingly based on what needs to be tested with your backdoor deployment**

Run local_testing_aks.ps1 in the azure-monitor-metrics-addon/ folder to generate Chart.yaml and values.yaml from the template files:
```
.\azure-monitor-metrics-addon\local_testing_aks.ps1 -ImageTag <image-tag> -AKSRegion <cluster-region> -AKSResourceId <cluster-resource-id> -AddonTokenAdapterImageTag <token-adapter-tag> -KubernetesVersion <cluster-kubernetes-version>
```
- `-ImageTag` is the Linux image tag, for example `7.5.0-main-12-07-2026-de2cb36c`. The `-win`, `-cfg`, and `-targetallocator` images use the same tag with a suffix.
- `-AddonTokenAdapterImageTag` and `-KubernetesVersion` are optional; use the values you recorded in Step 1. The token-adapter image is hard-coded in the `AADMsiTokenAdapterLinuxYaml` and `AADMsiTokenAdapterWindowsYaml` values, and the `AzureMonitorMetrics.AddonTokenAdapter.*` values are not used by the templates. The Kubernetes version decides whether the HPA, PodDisruptionBudget, and parts of the ClusterRole are rendered.
- `-McrRepository` defaults to the cidev repository, `/azuremonitor/containerinsights/cidev/prometheus-collector/images`.

The script works in Windows PowerShell 5.1 and PowerShell 7, removes the chart dependencies, writes UTF-8 files, and fails if any `${...}` placeholder is left.

If you do not run the script and manually generate the Chart, Values yaml files then please do the following :

Values.yaml has some settings that need to be replaced, that are specific to your cluster. Please replace them before installing the helm chart.
 - global.commonGlobals.Region
 - global.commonGlobals.Customer.AzureResourceID
 - The image tags and repository placeholders, and the `${ARC_*}` and `${INCLUDE_DEPENDENT_CHARTS}` placeholders.

 Additionally, update the addon-token-adapter image in `Azure.Identity.AADMsiTokenAdapterLinuxYaml` and `Azure.Identity.AADMsiTokenAdapterWindowsYaml` to the latest from the
 AKS-RP repo so that the backdoor deployment gets the latest image that is deployed by the AKS-RP

Repository: https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/ccp/charts/addon-charts/azure-monitor-metrics-addon/templates/ama-metrics-daemonset.yaml&version=GBrashmi/prom-addon-arm64&line=136&lineEnd=136&lineStartColumn=56&lineEndColumn=85&lineStyle=plain&_a=contents
ImageTag: https://msazure.visualstudio.com/CloudNativeCompute/_git/aks-rp?path=/ccp/charts/kube-control-plane/templates/_images.tpl&version=GBrashmi/prom-addon-arm64&line=530&lineEnd=530&lineStartColumn=28&lineEndColumn=53&lineStyle=plain&_a=contents

### **Step 5: Install Helm chart**
```
helm upgrade --install ama-metrics azure-monitor-metrics-addon/ --values azure-monitor-metrics-addon/values.yaml
```

### **Step 6: Uninstall helm chart**
```
helm uninstall ama-metrics
```

# Azure Container Linux on AKS

The AKS delivery adapter must supply `global.commonGlobals.AzureContainerLinux`
when an Azure Container Linux pool exists. Leave it unset or null on clusters
without ACL pools and on Arc. For example:

```yaml
global:
  commonGlobals:
    AzureContainerLinux:
      useForSystemAddons: true
```

This emits separate native and ACL Linux node DaemonSets, including each sizing
variant. Required OS-SKU affinity keeps them disjoint. Only the ACL variants
request `spc_t` for `prometheus-collector` and `addon-token-adapter`; existing
capabilities, privilege settings and discovery labels are preserved.

Set `useForSystemAddons` to true only when the eligible running system pools
are ACL. The shared `ama-metrics` Deployment then requests `spc_t` for both
containers and requires ACL placement. When a non-ACL system pool is also
eligible, use false to retain native shared-Deployment placement and security.
The chart does not discover pool topology or enable host/containerd SELinux.

Release validation must cover the supplying RP adapter as well as this chart.
Run `go test ./test/helmchart` from `otelcollector`, then validate the exact
candidate package on ACL with host SELinux Enforcing and CRI SELinux enabled,
without manually patching the rendered workloads. A local render is not proof
that the managed AKS release has adopted this chart.

# Arc Extension Values
There are a couple Arc-specific settings that customers can use when installing the ama-metrics extension.
- `ClusterDistribution` and `CloudEnvironment` are by default the values that are provided by the Arc infrastructure. These values in our chart allow customers to override them if needed.
- We do not know what Linux distribution the nodes will be using, so we mount both common CA cert directories. Certain node restrictions do not allow directories that do not exist to be created like AKS Edge clusters. In these cases `MountCATrustAnchorsDirectory` and `MountUbuntuCACertDirectory` can be used to set one to `false`.

| Parameter | Description | Default Value | Upstream Arc Cluster Setting |
|-----------|-------------|---------------|---------------|
| `ClusterDistribution` | The distribution of the cluster | `Azure.Cluster.Distribution` | yes |
| `CloudEnvironment` | The cloud environment for the cluster | `Azure.Cluster.Cloud` | yes |
| `MountCATrustAnchorsDirectory` | Whether to mount CA trust anchors directory | `true` | no |
| `MountUbuntuCACertDirectory` | Whether to mount Ubuntu CA certificate directory | `true` unless an `aks_edge` distro | no |
