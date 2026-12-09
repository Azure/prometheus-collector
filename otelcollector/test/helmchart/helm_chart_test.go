package helmchart_test

import (
	"bytes"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"
	"text/template"

	sprig "github.com/go-task/slim-sprig/v3"
	"github.com/google/go-cmp/cmp"
	k8syaml "k8s.io/apimachinery/pkg/util/yaml"
	"sigs.k8s.io/yaml"
)

func chartDirectory() string {
	_, file, _, _ := runtime.Caller(0)
	return filepath.Join(filepath.Dir(file), "..", "..", "deploy", "addon-chart", "azure-monitor-metrics-addon")
}

func TestResourceQuantityScalars(t *testing.T) {
	chart := t.TempDir()
	if err := os.Mkdir(filepath.Join(chart, "templates"), 0700); err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{
		"_ama-metrics-helpers.tpl", "_arc-extension-helpers.tpl",
		"ama-metrics-daemonset.yaml", "ama-metrics-deployment.yaml",
		"ama-metrics-targetallocator.yaml", "ama-metrics-ksm-deployment.yaml",
	} {
		data, err := os.ReadFile(filepath.Join(chartDirectory(), "templates", name))
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(chart, "templates", name), data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	if err := os.WriteFile(filepath.Join(chart, "Chart.yaml"), []byte("apiVersion: v2\nname: chart-resource-tests\nversion: 0.1.0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	defaults, err := os.ReadFile(filepath.Join(chartDirectory(), "values-template.yaml"))
	if err != nil {
		t.Fatal(err)
	}
	var replaceQuantities func(interface{}, interface{})
	replaceQuantities = func(node, value interface{}) {
		switch node := node.(type) {
		case map[string]interface{}:
			for key, child := range node {
				lower := strings.ToLower(key)
				if strings.Contains(lower, "cpulimit") || strings.Contains(lower, "cpurequest") ||
					strings.Contains(lower, "memorylimit") || strings.Contains(lower, "memoryrequest") {
					node[key] = value
				} else {
					replaceQuantities(child, value)
				}
			}
		case []interface{}:
			for _, child := range node {
				replaceQuantities(child, value)
			}
		}
	}
	render := func(t *testing.T, mode string, quantity interface{}, onlyDaemonSetCPU bool) []byte {
		t.Helper()
		var values map[string]interface{}
		if err := yaml.Unmarshal(defaults, &values); err != nil {
			t.Fatal(err)
		}
		values["AzureMonitorMetrics"].(map[string]interface{})["IncludeDependentCharts"] = false
		if mode != "arc" {
			globals := values["global"].(map[string]interface{})["commonGlobals"].(map[string]interface{})
			globals["Customer"].(map[string]interface{})["AzureResourceID"] = "/subscriptions/test/resourceGroups/test/providers/Microsoft.ContainerService/managedClusters/test"
		}
		if mode == "automatic" {
			values["Azure"].(map[string]interface{})["Cluster"].(map[string]interface{})["Kind"] = "automatic"
		}
		if onlyDaemonSetCPU {
			values["AzureMonitorMetrics"].(map[string]interface{})["DsCPULimitLinux"] = quantity
		} else if quantity != nil {
			replaceQuantities(values, quantity)
		}
		data, err := yaml.Marshal(values)
		if err != nil {
			t.Fatal(err)
		}
		path := filepath.Join(t.TempDir(), "values.yaml")
		if err := os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
		rendered, err := exec.Command("helm", "template", "ama-metrics", chart, "--values", path).CombinedOutput()
		if err != nil {
			t.Fatalf("helm template: %v\n%s", err, rendered)
		}
		return rendered
	}
	decode := func(t *testing.T, data []byte) []map[string]interface{} {
		t.Helper()
		decoder := k8syaml.NewYAMLOrJSONDecoder(bytes.NewReader(data), 4096)
		var workloads []map[string]interface{}
		for {
			var workload map[string]interface{}
			if err := decoder.Decode(&workload); err == io.EOF {
				return workloads
			} else if err != nil {
				t.Fatal(err)
			}
			if len(workload) != 0 {
				workloads = append(workloads, workload)
			}
		}
	}
	for _, mode := range []string{"arc", "aks", "automatic"} {
		t.Run(mode, func(t *testing.T) {
			baseline := render(t, mode, nil, false)
			for _, tt := range []struct {
				name             string
				value            interface{}
				onlyDaemonSetCPU bool
			}{
				{name: "numeric", value: 1},
				{name: "fractional", value: "0.5"},
				{name: "newline", value: "1\n              chartResourceMarker: true"},
				{name: "CRLF and punctuation", value: "1\r\n              chartResourceMarker: \"quoted\"\\path"},
				{name: "single daemonset CPU override", value: "200m\n              chartResourceMarker: true", onlyDaemonSetCPU: true},
			} {
				t.Run(tt.name, func(t *testing.T) {
					want := decode(t, baseline)
					changed := 0
					for _, workload := range want {
						spec := workload["spec"].(map[string]interface{})["template"].(map[string]interface{})["spec"].(map[string]interface{})
						for _, item := range spec["containers"].([]interface{}) {
							container := item.(map[string]interface{})
							name := container["name"].(string)
							if tt.onlyDaemonSetCPU {
								workloadName := workload["metadata"].(map[string]interface{})["name"].(string)
								if name != "prometheus-collector" || !strings.HasPrefix(workloadName, "ama-metrics-node") {
									continue
								}
							}
							switch name {
							case "prometheus-collector", "targetallocator", "config-reader", "ama-metrics-ksm", "addon-token-adapter", "addon-token-adapter-win":
								resources := container["resources"].(map[string]interface{})
								for group, fields := range resources {
									if (name == "ama-metrics-ksm" || tt.onlyDaemonSetCPU) && group == "requests" {
										continue
									}
									for resource := range fields.(map[string]interface{}) {
										if tt.onlyDaemonSetCPU && resource != "cpu" {
											continue
										}
										fields.(map[string]interface{})[resource] = fmt.Sprint(tt.value)
										changed++
									}
								}
							}
						}
					}
					if changed == 0 {
						t.Fatal("no configurable resource quantities found")
					}
					got := decode(t, render(t, mode, tt.value, tt.onlyDaemonSetCPU))
					if diff := cmp.Diff(want, got); diff != "" {
						t.Fatalf("resource values must remain strings without changing other workload fields (-want +got):\n%s", diff)
					}
				})
			}
		})
	}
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
