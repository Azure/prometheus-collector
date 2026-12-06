package utils_test

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"prometheus-collector/otelcollector/test/utils"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestLivenessActionsHonorDeadline(t *testing.T) {
	for _, stage := range []string{"config get", "config update", "token list", "token exec", "token exec fallback"} {
		t.Run(stage, func(t *testing.T) {
			t.Parallel()
			var acted atomic.Bool
			var fallbackStarted atomic.Bool
			released := make(chan struct{})
			releaseFallback := make(chan struct{})
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				if stage == "token exec fallback" && strings.HasSuffix(r.URL.Path, "/exec") {
					if strings.EqualFold(r.Header.Get("Upgrade"), "websocket") {
						http.Error(w, "SPDY only", http.StatusBadRequest)
						return
					}
					if !strings.EqualFold(r.Header.Get("Upgrade"), "SPDY/3.1") {
						t.Error("expected SPDY fallback")
						return
					}
					fallbackStarted.Store(true)
					select {
					case <-releaseFallback:
					case <-time.After(4 * time.Second):
					}
					return
				}
				stall := (stage == "config get" && strings.Contains(r.URL.Path, "/configmaps/") && r.Method == "GET") ||
					(stage == "config update" && strings.Contains(r.URL.Path, "/configmaps/") && r.Method == "PUT") ||
					(stage == "token list" && strings.HasSuffix(r.URL.Path, "/pods") && acted.Load()) ||
					(stage == "token exec" && strings.HasSuffix(r.URL.Path, "/exec"))
				if stall {
					_, _ = io.Copy(io.Discard, r.Body) // lets the server notice the client closing
					select {
					case <-r.Context().Done():
						close(released)
					case <-time.After(4 * time.Second):
					}
					return
				}
				if r.URL.Query().Get("watch") == "true" {
					w.WriteHeader(http.StatusOK)
					w.(http.Flusher).Flush()
					<-r.Context().Done()
					return
				}
				if strings.HasSuffix(r.URL.Path, "/pods") {
					err := json.NewEncoder(w).Encode(corev1.PodList{
						ListMeta: metav1.ListMeta{ResourceVersion: "42"},
						Items: []corev1.Pod{{ObjectMeta: metav1.ObjectMeta{Name: "first", UID: "first"}, Status: corev1.PodStatus{
							ContainerStatuses: []corev1.ContainerStatus{{Name: "collector"}},
						}}},
					})
					if err != nil {
						t.Error(err)
					}
				} else {
					err := json.NewEncoder(w).Encode(corev1.ConfigMap{
						ObjectMeta: metav1.ObjectMeta{Name: "config"}, Data: map[string]string{"existing": "value"},
					})
					if err != nil {
						t.Error(err)
					}
				}
			}))
			defer func() {
				close(releaseFallback)
				server.Close()
			}()
			cfg := &rest.Config{Host: server.URL}
			client, err := kubernetes.NewForConfig(cfg)
			if err != nil {
				t.Fatal(err)
			}
			start := time.Now()
			err = utils.WatchForPodRestart(client, "kube-system", "rsName", "ama-metrics", 1, "collector", "expected", func(ctx context.Context) error {
				acted.Store(true)
				if strings.HasPrefix(stage, "token") {
					return utils.GetAndUpdateTokenConfig(ctx, client, cfg, "kube-system", "rsName", "ama-metrics", "collector", []string{"test"})
				}
				return utils.GetAndUpdateConfigMap(ctx, client, "config", "kube-system")
			})
			if !errors.Is(err, context.DeadlineExceeded) || time.Since(start) > 3*time.Second {
				t.Fatalf("got error %v after %v; want deadline", err, time.Since(start))
			}
			if stage == "token exec fallback" {
				if !fallbackStarted.Load() {
					t.Fatal("SPDY fallback did not start")
				}
				return
			}
			select {
			case <-released:
			case <-time.After(time.Second):
				t.Fatal("stalled request was still open after the deadline")
			}
		})
	}
}
