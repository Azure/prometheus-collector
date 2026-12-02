package utils_test

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"
	"time"

	"prometheus-collector/otelcollector/test/utils"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestWatchForPodRestartDeadline(t *testing.T) {
	for _, stage := range []string{"baseline", "action", "watch setup", "watch stream"} {
		t.Run(stage, func(t *testing.T) {
			t.Parallel()
			var acted atomic.Bool
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				watch := r.URL.Query().Get("watch") == "true"
				if (!watch && stage == "baseline") || (watch && stage == "watch setup") || (watch && stage == "watch stream") {
					if stage == "watch stream" {
						w.WriteHeader(http.StatusOK)
						w.(http.Flusher).Flush()
					}
					select {
					case <-r.Context().Done():
					case <-time.After(4 * time.Second):
					}
					return
				}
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
			start := time.Now()
			err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 1, "collector", "expected", func(ctx context.Context) error {
				acted.Store(true)
				if stage == "action" {
					select {
					case <-ctx.Done():
						return ctx.Err()
					case <-time.After(4 * time.Second):
						return errors.New("action deadline not propagated")
					}
				}
				return nil
			})
			if !errors.Is(err, context.DeadlineExceeded) || time.Since(start) > 3*time.Second {
				t.Fatalf("got error %v after %v; want deadline", err, time.Since(start))
			}
			if acted.Load() != (stage != "baseline") {
				t.Fatalf("action ran: %t", acted.Load())
			}
		})
	}
}
