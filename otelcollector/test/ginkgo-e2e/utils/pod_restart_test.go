package utils_test

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"prometheus-collector/otelcollector/test/utils"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestWatchForPodRestart(t *testing.T) {
	pod := func(uid, name, reason, message string, terminated bool, count int32) corev1.Pod {
		status := corev1.ContainerStatus{Name: name, RestartCount: count}
		if terminated {
			status.LastTerminationState.Terminated = &corev1.ContainerStateTerminated{
				Reason: reason, Message: message,
			}
		}
		return corev1.Pod{
			TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Pod"},
			ObjectMeta: metav1.ObjectMeta{UID: types.UID(uid)},
			Status:     corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{status}},
		}
	}
	type event struct {
		Type   string     `json:"type"`
		Object corev1.Pod `json:"object"`
	}
	baseline := corev1.PodList{
		TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "PodList"},
		ListMeta: metav1.ListMeta{ResourceVersion: "42"},
		Items: []corev1.Pod{
			pod("first", "collector", "Completed", "expected message", true, 1),
			pod("second", "collector", "", "", false, 4),
		},
	}
	historical := event{"MODIFIED", baseline.Items[0]}
	completed := event{"MODIFIED", pod("first", "collector", "Completed", "prefix expected message suffix", true, 2)}
	for _, test := range []struct {
		name, message string
		events        []event
		wantErr       bool
		windows       bool
	}{
		{"historical termination", "expected message", []event{historical}, true, false},
		{"completed termination", "expected message", []event{completed}, false, false},
		{"Windows restart without termination state", "expected message", []event{{"MODIFIED", pod("first", "collector", "", "", false, 2)}}, false, true},
		{"Windows unchanged count without termination state", "expected message", []event{{"MODIFIED", pod("first", "collector", "", "", false, 1)}}, true, true},
		{"Windows termination message mismatch", "different message", []event{completed}, true, true},
	} {
		t.Run(test.name, func(t *testing.T) {
			labelName, labelValue := "rsName", "ama-metrics"
			if test.windows {
				labelName, labelValue = "dsName", "ama-metrics-win-node"
			}
			var listed, acted atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/namespaces/kube-system/pods" ||
					r.URL.Query().Get("labelSelector") != labelName+"="+labelValue {
					t.Errorf("unexpected request: %s", r.URL.String())
				}
				w.Header().Set("Content-Type", "application/json")
				if r.URL.Query().Get("watch") != "true" {
					if acted.Load() {
						t.Error("baseline requested after action")
					}
					listed.Store(true)
					if err := json.NewEncoder(w).Encode(baseline); err != nil {
						t.Error(err)
					}
					return
				}
				if r.URL.Query().Get("resourceVersion") != "42" ||
					r.URL.Query().Get("timeoutSeconds") != "10" {
					t.Errorf("unexpected watch request: %s", r.URL.String())
				}
				for _, e := range test.events {
					if err := json.NewEncoder(w).Encode(e); err != nil {
						t.Error(err)
						return
					}
				}
			}))
			defer server.Close()
			client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			err = utils.WatchForPodRestart(client, "kube-system", labelName, labelValue, 10, "collector", test.message, func(context.Context) error {
				if !listed.Load() {
					t.Error("action ran before baseline")
				}
				acted.Store(true)
				return nil
			})
			if (err != nil) != test.wantErr {
				t.Fatalf("got error %v, want error %t", err, test.wantErr)
			}
		})
	}
}
