package utils_test

import (
	"context"
	"encoding/json"
	"errors"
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
	withoutTermination := event{"MODIFIED", pod("first", "collector", "", "", false, 2)}
	wrongContainer := event{"MODIFIED", pod("first", "sidecar", "Completed", "expected message", true, 2)}
	wrongMessage := event{"MODIFIED", pod("first", "collector", "Completed", "different message", true, 2)}
	historical := event{"MODIFIED", baseline.Items[0]}
	completed := event{"MODIFIED", pod("first", "collector", "Completed", "prefix expected message suffix", true, 2)}
	for _, test := range []struct {
		name, message string
		events        []event
		wantErr       bool
	}{
		{"no termination", "expected message", []event{withoutTermination}, true},
		{"wrong container", "expected message", []event{wrongContainer}, true},
		{"wrong message", "expected message", []event{wrongMessage}, true},
		{"added event", "expected message", []event{{"ADDED", completed.Object}}, true},
		{"historical termination", "expected message", []event{historical}, true},
		{"historical termination with empty message", "", []event{historical}, true},
		{"oom killed with matching message", "expected message", []event{{"MODIFIED", pod("first", "collector", "OOMKilled", "expected message", true, 2)}}, true},
		{"oom killed with empty message", "", []event{{"MODIFIED", pod("first", "collector", "OOMKilled", "", true, 2)}}, true},
		{"unknown pod", "expected message", []event{{"MODIFIED", pod("replacement", "collector", "Completed", "expected message", true, 9)}}, true},
		{"completed termination", "expected message", []event{completed}, false},
		{"later matching termination", "expected message", []event{withoutTermination, wrongContainer, wrongMessage, historical, completed}, false},
		{"other replica", "expected message", []event{{"MODIFIED", pod("second", "collector", "Completed", "expected message", true, 5)}}, false},
		{"empty message", "", []event{{"MODIFIED", pod("first", "collector", "Error", "", true, 2)}}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			var listed, acted atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/api/v1/namespaces/kube-system/pods" ||
					r.URL.Query().Get("labelSelector") != "rsName=ama-metrics" {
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
			err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 10, "collector", test.message, func(context.Context) error {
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

func TestWatchForPodRestartDoesNotActWithoutBaseline(t *testing.T) {
	for _, list := range []corev1.PodList{
		{ListMeta: metav1.ListMeta{ResourceVersion: "42"}},
		{ListMeta: metav1.ListMeta{ResourceVersion: "42"}, Items: []corev1.Pod{{Status: corev1.PodStatus{
			ContainerStatuses: []corev1.ContainerStatus{{Name: "collector"}},
		}}}},
		{ListMeta: metav1.ListMeta{ResourceVersion: "42"}, Items: []corev1.Pod{{ObjectMeta: metav1.ObjectMeta{UID: "first"}}}},
		{Items: []corev1.Pod{{ObjectMeta: metav1.ObjectMeta{UID: "first"}, Status: corev1.PodStatus{
			ContainerStatuses: []corev1.ContainerStatus{{Name: "collector"}},
		}}}},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			if err := json.NewEncoder(w).Encode(list); err != nil {
				t.Error(err)
			}
		}))
		client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
		if err != nil {
			t.Fatal(err)
		}
		acted := false
		err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 10, "collector", "", func(context.Context) error {
			acted = true
			return errors.New("unexpected action")
		})
		server.Close()
		if err == nil || acted {
			t.Fatalf("got error %v, acted %t; want baseline error without action", err, acted)
		}
	}
}

func TestWatchForPodRestartPropagatesActionError(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Query().Get("watch") == "true" {
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			<-r.Context().Done()
			return
		}
		w.Header().Set("Content-Type", "application/json")
		if err := json.NewEncoder(w).Encode(corev1.PodList{
			ListMeta: metav1.ListMeta{ResourceVersion: "42"},
			Items: []corev1.Pod{{ObjectMeta: metav1.ObjectMeta{UID: "first"}, Status: corev1.PodStatus{
				ContainerStatuses: []corev1.ContainerStatus{{Name: "collector"}},
			}}},
		}); err != nil {
			t.Error(err)
		}
	}))
	defer server.Close()
	client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	actionErr := errors.New("action failed")
	err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 10, "collector", "", func(context.Context) error {
		return actionErr
	})
	if !errors.Is(err, actionErr) {
		t.Fatalf("got error %v, want %v", err, actionErr)
	}
}

func TestWatchForPodRestartDoesNotWaitForHungAction(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		pod := corev1.Pod{TypeMeta: metav1.TypeMeta{APIVersion: "v1", Kind: "Pod"}, ObjectMeta: metav1.ObjectMeta{UID: "first"},
			Status: corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{{Name: "collector"}}}}
		if r.URL.Query().Get("watch") != "true" {
			_ = json.NewEncoder(w).Encode(corev1.PodList{ListMeta: metav1.ListMeta{ResourceVersion: "42"}, Items: []corev1.Pod{pod}})
			return
		}
		pod.Status.ContainerStatuses[0].RestartCount = 1
		pod.Status.ContainerStatuses[0].LastTerminationState.Terminated = &corev1.ContainerStateTerminated{Reason: "Error", Message: "expected"}
		_ = json.NewEncoder(w).Encode(map[string]any{"type": "MODIFIED", "object": pod})
		w.(http.Flusher).Flush()
		<-r.Context().Done()
	}))
	defer server.Close()
	client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 2, "collector", "expected", func(ctx context.Context) error {
		<-ctx.Done()
		return ctx.Err()
	})
	if err != nil {
		t.Fatalf("restart during a hung action was not accepted: %v", err)
	}
}
