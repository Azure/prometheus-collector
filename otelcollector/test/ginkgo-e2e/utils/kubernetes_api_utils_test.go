package utils

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
)

func TestCheckContainerLogsForErrors(t *testing.T) {
	startedAt := time.Date(2026, 12, 10, 21, 37, 5, 0, time.UTC)
	connectionError := `Get "https://ama-metrics-operator-targets.kube-system.svc.cluster.local:443/scrape_configs": dial tcp 10.0.139.152:443: connect: connection refused`
	logLine := func(offset time.Duration, message, detail string) string {
		fields := map[string]string{"level": "error", "msg": message}
		if detail != "" {
			fields["error"] = detail
		}
		entry, err := json.Marshal(fields)
		if err != nil {
			t.Fatal(err)
		}
		return startedAt.Add(offset).Format(time.RFC3339Nano) + " " + string(entry)
	}
	startupError := logLine(103*time.Second, "Failed to retrieve job list", connectionError)
	runtimeError := logLine(5*time.Minute+time.Nanosecond, "Failed to retrieve job list", connectionError)
	startupMessageError := logLine(103*time.Second, connectionError, "")
	runtimeMessageError := logLine(5*time.Minute+time.Nanosecond, connectionError, "")

	for _, tt := range []struct {
		name           string
		logs           string
		container      string
		notReady       bool
		missingStart   bool
		missingStatus  bool
		missingRunning bool
		wantError      bool
	}{
		{name: "allocator startup race", logs: startupError},
		{name: "allocator startup race in message", logs: startupMessageError},
		{name: "runtime allocator failure in message", logs: runtimeMessageError, wantError: true},
		{name: "startup message followed by runtime failure", logs: startupMessageError + "\n" + runtimeMessageError, wantError: true},
		{name: "message error in container not ready", logs: startupMessageError, notReady: true, wantError: true},
		{name: "message error in other container", logs: startupMessageError, container: "addon-token-adapter", wantError: true},
		{name: "different endpoint in message", logs: logLine(time.Minute, strings.ReplaceAll(connectionError, "ama-metrics-operator-targets", "other-service"), ""), wantError: true},
		{name: "different connection failure in message", logs: logLine(time.Minute, strings.ReplaceAll(connectionError, "connect: connection refused", "i/o timeout"), ""), wantError: true},
		{name: "runtime allocator failure", logs: runtimeError, wantError: true},
		{name: "startup followed by runtime failure", logs: startupError + "\n" + runtimeError, wantError: true},
		{name: "unrelated startup error", logs: logLine(time.Minute, "Failed to export metrics", connectionError), wantError: true},
		{name: "different endpoint", logs: logLine(time.Minute, "Failed to retrieve job list", strings.ReplaceAll(connectionError, "ama-metrics-operator-targets", "other-service")), wantError: true},
		{name: "different connection failure", logs: logLine(time.Minute, "Failed to retrieve job list", strings.ReplaceAll(connectionError, "connect: connection refused", "i/o timeout")), wantError: true},
		{name: "other container", logs: startupError, container: "addon-token-adapter", wantError: true},
		{name: "container not ready", logs: startupError, notReady: true, wantError: true},
		{name: "missing start time", logs: startupError, missingStart: true, wantError: true},
		{name: "missing container status", logs: startupError, missingStatus: true, wantError: true},
		{name: "container not running", logs: startupError, missingRunning: true, wantError: true},
		{name: "earlier container instance", logs: logLine(-time.Second, "Failed to retrieve job list", connectionError), wantError: true},
		{name: "missing log timestamp", logs: strings.SplitN(startupError, " ", 2)[1], wantError: true},
		{name: "malformed log payload", logs: startedAt.Format(time.RFC3339Nano) + ` {"error":`, wantError: true},
		{name: "existing exclusion", logs: "Error: client connection lost"},
	} {
		t.Run(tt.name, func(t *testing.T) {
			container := tt.container
			if container == "" {
				container = "prometheus-collector"
			}
			pod := corev1.Pod{
				ObjectMeta: metav1.ObjectMeta{Name: "collector", Namespace: "kube-system"},
				Spec:       corev1.PodSpec{Containers: []corev1.Container{{Name: container}}},
				Status: corev1.PodStatus{ContainerStatuses: []corev1.ContainerStatus{{
					Name:  container,
					Ready: !tt.notReady,
					State: corev1.ContainerState{Running: &corev1.ContainerStateRunning{StartedAt: metav1.NewTime(startedAt)}},
				}}},
			}
			if tt.missingStart {
				pod.Status.ContainerStatuses[0].State.Running.StartedAt = metav1.Time{}
			}
			if tt.missingRunning {
				pod.Status.ContainerStatuses[0].State.Running = nil
			}
			if tt.missingStatus {
				pod.Status.ContainerStatuses = nil
			}
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				switch r.URL.Path {
				case "/api/v1/namespaces/kube-system/pods":
					w.Header().Set("Content-Type", "application/json")
					json.NewEncoder(w).Encode(corev1.PodList{Items: []corev1.Pod{pod}})
				case "/api/v1/namespaces/kube-system/pods/collector/log":
					fmt.Fprint(w, tt.logs)
				default:
					http.NotFound(w, r)
				}
			}))
			defer server.Close()
			client, err := kubernetes.NewForConfig(&rest.Config{Host: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			err = CheckContainerLogsForErrors(client, "kube-system", "rsName", "ama-metrics")
			if (err != nil) != tt.wantError {
				t.Fatalf("CheckContainerLogsForErrors() = %v, wantError %v", err, tt.wantError)
			}
			if tt.name == "startup followed by runtime failure" && !strings.Contains(err.Error(), runtimeError) {
				t.Fatalf("expected the runtime error, got %v", err)
			}
			if tt.name == "startup message followed by runtime failure" && !strings.Contains(err.Error(), runtimeMessageError) {
				t.Fatalf("expected the runtime error, got %v", err)
			}
		})
	}
}
