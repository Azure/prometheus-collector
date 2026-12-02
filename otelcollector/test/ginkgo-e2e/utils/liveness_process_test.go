package utils

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"sync/atomic"
	"testing"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestCheckLivenessProbeRestartForProcessTargetsPod(t *testing.T) {
	pod := func(name string, uid types.UID, restarted bool) corev1.Pod {
		status := corev1.ContainerStatus{Name: "collector", RestartCount: 1}
		if restarted {
			status.RestartCount++
			status.LastTerminationState.Terminated = &corev1.ContainerStateTerminated{
				Reason: "Completed", Message: "expected",
			}
		}
		return corev1.Pod{
			TypeMeta:   metav1.TypeMeta{APIVersion: "v1", Kind: "Pod"},
			ObjectMeta: metav1.ObjectMeta{Name: name, UID: uid},
			Status:     corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{status}},
		}
	}
	for _, test := range []struct {
		name          string
		unrelatedOnly bool
		missingUID    bool
		missingTarget bool
		wantErr       bool
		wantActions   []string
	}{
		{name: "unrelated restart cannot satisfy target", unrelatedOnly: true, wantErr: true, wantActions: []string{"first"}},
		{name: "waits for each targeted restart", wantActions: []string{"first", "second"}},
		{name: "missing UID", missingUID: true, wantErr: true},
		{name: "target replaced before baseline", missingTarget: true, wantErr: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			firstUID := types.UID("first-uid")
			if test.missingUID {
				firstUID = ""
			}
			var lists atomic.Int32
			var mu sync.Mutex
			var actions []string
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				enc := json.NewEncoder(w)
				if r.URL.Query().Get("watch") != "true" {
					items := []corev1.Pod{pod("first", firstUID, false), pod("second", "second-uid", false)}
					if lists.Add(1) > 1 && test.missingTarget {
						items = items[1:]
					}
					if err := enc.Encode(corev1.PodList{ListMeta: metav1.ListMeta{ResourceVersion: "42"}, Items: items}); err != nil {
						t.Error(err)
					}
					return
				}
				mu.Lock()
				if len(actions) == 0 {
					mu.Unlock()
					t.Error("watch started before action")
					return
				}
				target := actions[len(actions)-1]
				mu.Unlock()
				events := []corev1.Pod{pod("second", "second-uid", true)}
				if target == "first" && !test.unrelatedOnly {
					events = append(events, pod("first", firstUID, true))
				}
				for _, event := range events {
					if err := enc.Encode(struct {
						Type   string     `json:"type"`
						Object corev1.Pod `json:"object"`
					}{"MODIFIED", event}); err != nil {
						t.Error(err)
					}
				}
			}))
			defer server.Close()
			client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			err = checkLivenessProbeRestartForProcess(client, "rsName", "ama-metrics", "kube-system", "collector", "expected", 10, func(_ context.Context, p corev1.Pod) error {
				mu.Lock()
				defer mu.Unlock()
				actions = append(actions, p.Name)
				return nil
			})
			if (err != nil) != test.wantErr {
				t.Fatalf("got error %v, want error %t", err, test.wantErr)
			}
			mu.Lock()
			defer mu.Unlock()
			if !reflect.DeepEqual(actions, test.wantActions) {
				t.Fatalf("got actions %v, want %v", actions, test.wantActions)
			}
		})
	}
}
