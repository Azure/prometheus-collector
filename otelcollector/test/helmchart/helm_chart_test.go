package helmchart_test

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"runtime"
	"slices"
	"strings"
	"testing"
	"text/template"

	sprig "github.com/go-task/slim-sprig/v3"
	rbacv1 "k8s.io/api/rbac/v1"
	yamlutil "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/yaml"
)

func chartDirectory() string {
	_, file, _, _ := runtime.Caller(0)
	return filepath.Join(filepath.Dir(file), "..", "..", "deploy", "addon-chart", "azure-monitor-metrics-addon")
}

type apiVersions []string

func (versions apiVersions) Has(version string) bool {
	return slices.Contains(versions, version)
}

func TestHPALookupCompatibility(t *testing.T) {
	for _, tt := range []struct {
		name        string
		apiVersions apiVersions
		existingHPA map[string]interface{}
		wantMin     int
		wantMax     int
	}{
		{name: "autoscaling v2 unavailable", wantMin: 2, wantMax: 50},
		{name: "autoscaling v2 available without existing HPA", apiVersions: apiVersions{"autoscaling/v2"}, wantMin: 2, wantMax: 50},
		{
			name:        "preserve customized HPA",
			apiVersions: apiVersions{"autoscaling/v2"},
			existingHPA: map[string]interface{}{"spec": map[string]interface{}{"minReplicas": 3, "maxReplicas": 20}},
			wantMin:     3,
			wantMax:     20,
		},
	} {
		t.Run(tt.name, func(t *testing.T) {
			lookupCalls := 0
			funcs := sprig.TxtFuncMap()
			// Unlike helm template's offline lookup, fail if the unavailable API is queried.
			funcs["lookup"] = func(apiVersion, kind, namespace, name string) (map[string]interface{}, error) {
				lookupCalls++
				if !tt.apiVersions.Has(apiVersion) {
					return nil, fmt.Errorf("API %s is unavailable", apiVersion)
				}
				if kind != "HorizontalPodAutoscaler" || namespace != "kube-system" || name != "ama-metrics-hpa" {
					return nil, fmt.Errorf("unexpected lookup: %s %s %s", kind, namespace, name)
				}
				return tt.existingHPA, nil
			}
			helper, err := template.New("helpers").Funcs(funcs).ParseFiles(filepath.Join(chartDirectory(), "templates", "_ama-metrics-helpers.tpl"))
			if err != nil {
				t.Fatal(err)
			}
			var rendered bytes.Buffer
			err = helper.ExecuteTemplate(&rendered, "ama-metrics-merge-custom-hpa", map[string]interface{}{
				"Values":       map[string]interface{}{"AzureMonitorMetrics": map[string]interface{}{}},
				"Capabilities": map[string]interface{}{"APIVersions": tt.apiVersions},
			})
			if err != nil {
				t.Fatal(err)
			}
			wantCalls := 0
			if tt.apiVersions.Has("autoscaling/v2") {
				wantCalls = 1
			}
			if lookupCalls != wantCalls {
				t.Fatalf("lookup called %d times, want %d", lookupCalls, wantCalls)
			}
			var values struct {
				Min int `json:"amaMetricsMinReplicasFromHelper"`
				Max int `json:"amaMetricsMaxReplicasFromHelper"`
			}
			if err := yaml.Unmarshal(rendered.Bytes(), &values); err != nil {
				t.Fatal(err)
			}
			if values.Min != tt.wantMin || values.Max != tt.wantMax {
				t.Fatalf("HPA replicas = %d..%d, want %d..%d", values.Min, values.Max, tt.wantMin, tt.wantMax)
			}
		})
	}
}

func TestOperatorTLSSecretPermissions(t *testing.T) {
	chart := t.TempDir()
	if err := os.Mkdir(filepath.Join(chart, "templates"), 0700); err != nil {
		t.Fatal(err)
	}
	entries, err := os.ReadDir(filepath.Join(chartDirectory(), "templates"))
	if err != nil {
		t.Fatal(err)
	}
	for _, entry := range entries {
		name := entry.Name()
		if !strings.HasSuffix(name, ".tpl") && !strings.Contains(strings.ToLower(name), "role") {
			continue
		}
		data, err := os.ReadFile(filepath.Join(chartDirectory(), "templates", name))
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(chart, "templates", name), data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(chart, "Chart.yaml"), []byte("apiVersion: v2\nname: chart-regression-tests\nversion: 0.1.0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	defaults, err := os.ReadFile(filepath.Join(chartDirectory(), "values-template.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(chart, "values.yaml"), defaults, 0600); err != nil {
		t.Fatal(err)
	}

	type manifest struct {
		Kind     string `json:"kind"`
		Metadata struct {
			Name      string `json:"name"`
			Namespace string `json:"namespace"`
		} `json:"metadata"`
		Rules    []rbacv1.PolicyRule `json:"rules"`
		Subjects []rbacv1.Subject    `json:"subjects"`
		RoleRef  rbacv1.RoleRef      `json:"roleRef"`
	}
	tlsNames := []string{"ama-metrics-operator-targets-client-tls-secret", "ama-metrics-operator-targets-server-tls-secret"}
	for _, platform := range []string{"aks", "arc"} {
		resourceID := "/subscriptions/test/resourceGroups/test/providers/Microsoft.ContainerService/managedClusters/test"
		if platform == "arc" {
			resourceID = "/subscriptions/test/resourceGroups/test/providers/Microsoft.Kubernetes/connectedClusters/test"
		}
		for _, version := range []string{"1.36.5", "1.37.0"} {
			for _, https := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/https=%t", platform, version, https), func(t *testing.T) {
					cmd := exec.Command("helm", "template", "ama-metrics", chart, "--namespace", "custom-release",
						"--set", "AzureMonitorMetrics.IncludeDependentCharts=false",
						"--set", fmt.Sprintf("AzureMonitorMetrics.OperatorTargetsHttpsEnabled=%t", https),
						"--set-string", "global.commonGlobals.Customer.AzureResourceID="+resourceID,
						"--set-string", "global.commonGlobals.Versions.Kubernetes="+version)
					rendered, err := cmd.CombinedOutput()
					if err != nil {
						t.Fatalf("helm template: %v\n%s", err, rendered)
					}
					var role, binding *manifest
					readerFound, legacySecretReads := false, false
					decoder := yamlutil.NewYAMLOrJSONDecoder(bytes.NewReader(rendered), 4096)
					for {
						resource := new(manifest)
						if err := decoder.Decode(resource); err == io.EOF {
							break
						} else if err != nil {
							t.Fatal(err)
						}
						switch resource.Kind {
						case "ClusterRole":
							if resource.Metadata.Name != "ama-metrics-reader" {
								continue
							}
							readerFound = true
							for _, rule := range resource.Rules {
								if !slices.Contains(rule.Resources, "secrets") {
									continue
								}
								if slices.Contains(rule.Verbs, "create") || slices.Contains(rule.Verbs, "update") {
									t.Errorf("TLS Secret writes must not be cluster-wide: %+v", rule)
								}
								if len(rule.ResourceNames) == 0 && slices.Contains(rule.Verbs, "list") {
									legacySecretReads = true
								}
							}
						case "Role", "RoleBinding":
							if resource.Metadata.Name != "ama-metrics-operator-targets-tls" {
								continue
							}
							if resource.Metadata.Namespace != "kube-system" {
								t.Errorf("%s namespace = %q, want kube-system", resource.Kind, resource.Metadata.Namespace)
							}
							if resource.Kind == "Role" {
								role = resource
							} else {
								binding = resource
							}
						}
					}
					if !readerFound || legacySecretReads != (version == "1.36.5") {
						t.Errorf("discovery permissions changed: reader=%t, legacy Secret reads=%t", readerFound, legacySecretReads)
					}
					if !https {
						if role != nil || binding != nil {
							t.Fatal("HTTPS disabled but TLS Secret Role/RoleBinding rendered")
						}
						return
					}
					if role == nil || binding == nil {
						t.Fatal("HTTPS requires a kube-system TLS Secret Role and RoleBinding")
					}
					wantRules := []rbacv1.PolicyRule{
						{APIGroups: []string{""}, Resources: []string{"secrets"}, ResourceNames: tlsNames, Verbs: []string{"get", "update"}},
						{APIGroups: []string{""}, Resources: []string{"secrets"}, Verbs: []string{"create"}},
					}
					if !reflect.DeepEqual(role.Rules, wantRules) {
						t.Errorf("TLS Secret rules = %+v, want %+v", role.Rules, wantRules)
					}
					wantRef := rbacv1.RoleRef{APIGroup: "rbac.authorization.k8s.io", Kind: "Role", Name: role.Metadata.Name}
					wantSubjects := []rbacv1.Subject{{Kind: "ServiceAccount", Name: "ama-metrics-serviceaccount", Namespace: "kube-system"}}
					if binding.RoleRef != wantRef || !reflect.DeepEqual(binding.Subjects, wantSubjects) {
						t.Errorf("TLS RoleBinding does not bind the collector service account to the namespaced Role: %+v", binding)
					}
				})
			}
		}
	}
}

func TestKSMArguments(t *testing.T) {
	for _, tt := range []struct {
		name   string
		values map[string][]string
	}{
		{name: "defaults"},
		{
			name: "ordinary lists",
			values: map[string][]string{
				"Collectors":                 {"pods", "nodes"},
				"MetricLabelsAllowList":      {"pods=[app]", "nodes=[zone]"},
				"MetricAnnotationsAllowList": {"pods=[annotation]"},
				"MetricAllowList":            {"kube_pod_info", "kube_node_info"},
			},
		},
		{name: "resources with YAML punctuation", values: map[string][]string{"Collectors": {`pods: selected`}}},
		{name: "labels with YAML punctuation", values: map[string][]string{"MetricLabelsAllowList": {`pods=[app: foo,"quoted",path\value]`}}},
		{name: "annotations with YAML punctuation", values: map[string][]string{"MetricAnnotationsAllowList": {`pods=[annotation: foo,"quoted",path\value]`}}},
		{name: "metrics with YAML punctuation", values: map[string][]string{"MetricAllowList": {`kube_pod_info: sample`}}},
	} {
		t.Run(tt.name, func(t *testing.T) {
			chart := t.TempDir()
			if err := os.Mkdir(filepath.Join(chart, "templates"), 0700); err != nil {
				t.Fatal(err)
			}
			for _, name := range []string{"_ama-metrics-helpers.tpl", "_arc-extension-helpers.tpl", "ama-metrics-ksm-deployment.yaml"} {
				data, err := os.ReadFile(filepath.Join(chartDirectory(), "templates", name))
				if err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(chart, "templates", name), data, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if err := os.WriteFile(filepath.Join(chart, "Chart.yaml"), []byte("apiVersion: v2\nname: chart-regression-tests\nversion: 0.1.0\n"), 0600); err != nil {
				t.Fatal(err)
			}
			defaults, err := os.ReadFile(filepath.Join(chartDirectory(), "values-template.yaml"))
			if err != nil {
				t.Fatal(err)
			}
			var values map[string]interface{}
			if err := yaml.Unmarshal(defaults, &values); err != nil {
				t.Fatal(err)
			}
			metrics := values["AzureMonitorMetrics"].(map[string]interface{})
			metrics["IncludeDependentCharts"] = false
			ksm := metrics["KubeStateMetrics"].(map[string]interface{})
			expected := map[string][]string{}
			for _, collector := range ksm["Collectors"].([]interface{}) {
				expected["Collectors"] = append(expected["Collectors"], collector.(string))
			}
			for key, value := range tt.values {
				ksm[key] = value
				expected[key] = value
			}
			data, err := yaml.Marshal(values)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(filepath.Join(chart, "values.yaml"), data, 0600); err != nil {
				t.Fatal(err)
			}
			cmd := exec.Command("helm", "template", "ama-metrics", chart, "--show-only", "templates/ama-metrics-ksm-deployment.yaml")
			rendered, err := cmd.CombinedOutput()
			if err != nil {
				t.Fatalf("helm template: %v\n%s", err, rendered)
			}
			var deployment struct {
				Spec struct {
					Template struct {
						Spec struct {
							Containers []struct {
								Name string   `json:"name"`
								Args []string `json:"args"`
							} `json:"containers"`
						} `json:"spec"`
					} `json:"template"`
				} `json:"spec"`
			}
			if err := yaml.Unmarshal(rendered, &deployment); err != nil {
				t.Fatalf("deployment args must decode as strings: %v\n%s", err, rendered)
			}
			containers := deployment.Spec.Template.Spec.Containers
			if len(containers) != 1 || containers[0].Name != "ama-metrics-ksm" {
				t.Fatalf("unexpected KSM containers: %+v", containers)
			}
			for key, flag := range map[string]string{
				"Collectors":                 "--resources",
				"MetricLabelsAllowList":      "--metric-labels-allowlist",
				"MetricAnnotationsAllowList": "--metric-annotations-allowlist",
				"MetricAllowList":            "--metric-allowlist",
			} {
				if items, ok := expected[key]; ok {
					want := flag + "=" + strings.Join(items, ",")
					if !slices.Contains(containers[0].Args, want) {
						t.Errorf("args %q do not contain unchanged argument %q", containers[0].Args, want)
					}
				} else {
					for _, arg := range containers[0].Args {
						if strings.HasPrefix(arg, flag+"=") {
							t.Errorf("unset option %s produced argument %q", key, arg)
						}
					}
				}
			}
		})
	}
}
