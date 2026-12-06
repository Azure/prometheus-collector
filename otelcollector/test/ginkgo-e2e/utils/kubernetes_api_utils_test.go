package utils_test

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"prometheus-collector/otelcollector/test/utils"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestSpecializedNodeSchedulingUsesMatchingOS(t *testing.T) {
	const fips = "kubernetes.azure.com/fips_enabled"
	nodes := corev1.NodeList{Items: []corev1.Node{
		{ObjectMeta: metav1.ObjectMeta{Name: "linux-fips", Labels: map[string]string{
			corev1.LabelOSStable: "linux", corev1.LabelArchStable: "amd64", fips: "true",
		}}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "linux"}}},
		{ObjectMeta: metav1.ObjectMeta{Name: "linux-arm", Labels: map[string]string{
			corev1.LabelOSStable: "linux", corev1.LabelArchStable: "arm64", fips: "true",
		}}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "linux"}}},
		{ObjectMeta: metav1.ObjectMeta{Name: "windows-fips", Labels: map[string]string{
			corev1.LabelOSStable: "windows", corev1.LabelArchStable: "amd64", fips: "true",
		}}, Status: corev1.NodeStatus{NodeInfo: corev1.NodeSystemInfo{OperatingSystem: "windows"}}},
	}}
	for _, test := range []struct {
		name, os, workload, label, value, missing, missingOS, mislabel string
		scenario, wantErr                                              bool
	}{
		{"linux fips", "linux", "ama-metrics-node", fips, "true", "", "", "", true, false},
		{"windows fips", "windows", "ama-metrics-win-node", fips, "true", "", "", "", true, false},
		{"linux arm64", "linux", "ama-metrics-node", corev1.LabelArchStable, "arm64", "", "", "", true, false},
		{"missing linux fips pod", "linux", "ama-metrics-node", fips, "true", "linux-arm", "", "", true, true},
		{"missing windows fips pod", "windows", "ama-metrics-win-node", fips, "true", "windows-fips", "", "", true, true},
		{"missing scenario node", "linux", "ama-metrics-node", fips, "absent", "", "", "", true, true},
		{"no matching legacy node", "linux", "ama-metrics-node", fips, "absent", "", "", "", false, false},
		{"missing node OS", "linux", "ama-metrics-node", fips, "true", "", "linux-arm", "", true, true},
		{"misleading OS label", "linux", "ama-metrics-node", fips, "true", "linux-arm", "", "linux-arm", true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			fixtureNodes := nodes.DeepCopy()
			for i := range fixtureNodes.Items {
				node := &fixtureNodes.Items[i]
				if node.Name == test.missingOS {
					node.Status.NodeInfo.OperatingSystem = ""
				}
				if node.Name == test.mislabel {
					node.Labels[corev1.LabelOSStable] = "windows"
				}
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch r.URL.Path {
				case "/api/v1/nodes":
					if err := json.NewEncoder(w).Encode(fixtureNodes); err != nil {
						t.Error(err)
					}
				case "/api/v1/namespaces/kube-system/pods":
					node := strings.TrimPrefix(r.URL.Query().Get("fieldSelector"), "spec.nodeName=")
					workload := strings.TrimPrefix(r.URL.Query().Get("labelSelector"), "dsName=")
					pods := corev1.PodList{}
					if node != test.missing && ((strings.HasPrefix(node, "linux-") && workload == "ama-metrics-node") ||
						(node == "windows-fips" && workload == "ama-metrics-win-node")) {
						pods.Items = []corev1.Pod{{Status: corev1.PodStatus{
							Phase: corev1.PodRunning,
							ContainerStatuses: []corev1.ContainerStatus{{State: corev1.ContainerState{
								Running: &corev1.ContainerStateRunning{},
							}}},
						}}}
					}
					if err := json.NewEncoder(w).Encode(pods); err != nil {
						t.Error(err)
					}
				default:
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			err = utils.CheckIfAllPodsScheduleOnSpecificNodesLabels(
				client, "kube-system", "dsName", test.workload, test.label, test.value, test.os, test.scenario)
			if (err != nil) != test.wantErr {
				t.Fatalf("got error %v, want error %t", err, test.wantErr)
			}
		})
	}
}
