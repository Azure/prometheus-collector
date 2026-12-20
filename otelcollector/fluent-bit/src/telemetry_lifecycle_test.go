package main

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/microsoft/ApplicationInsights-Go/appinsights"
)

type shutdownTelemetryChannel struct {
	appinsights.TelemetryChannel
	closeStarted chan struct{}
	complete     chan struct{}
}

func (c *shutdownTelemetryChannel) Close(...time.Duration) <-chan struct{} {
	close(c.closeStarted)
	return c.complete
}

type shutdownTelemetryClient struct {
	recordingTelemetryClient
	channel *shutdownTelemetryChannel
}

func (c *shutdownTelemetryClient) Channel() appinsights.TelemetryChannel {
	return c.channel
}

func setupTelemetryShutdownTest(t *testing.T) (*telemetryLifecycle, *shutdownTelemetryClient) {
	t.Helper()
	originalClient, originalAggregator := TelemetryClient, exportFailureTraces
	t.Cleanup(func() {
		TelemetryClient, exportFailureTraces = originalClient, originalAggregator
	})
	client := &shutdownTelemetryClient{channel: &shutdownTelemetryChannel{
		closeStarted: make(chan struct{}),
		complete:     make(chan struct{}),
	}}
	TelemetryClient = client
	exportFailureTraces = &exportFailureTraceAggregator{}
	return newTelemetryLifecycle(), client
}

func awaitTelemetrySignal(t *testing.T, signal <-chan struct{}) {
	t.Helper()
	select {
	case <-signal:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for telemetry worker")
	}
}

func TestTelemetryShutdownJoinsProducersAndDrainsSummaries(t *testing.T) {
	lifecycle, client := setupTelemetryShutdownTest(t)
	failure := exportFailureMessage(t, "otlp", "connection refused")
	PushLogErrorsToAppInsightsTraces([]map[interface{}]interface{}{
		{"log": []byte(failure), "filepath": []byte("pod.log")},
		{"log": []byte(failure), "filepath": []byte("pod.log")},
	}, appinsights.Information, fluentbitContainerLogsTag)

	canceled, releaseWorker := make(chan struct{}), make(chan struct{})
	lifecycle.start(func(ctx context.Context) {
		<-ctx.Done()
		close(canceled)
		<-releaseWorker
		TelemetryClient.Track(appinsights.NewMetricTelemetry("final-worker-metric", 1))
	})
	lifecycle.start(pushExportFailureTraceSummaries)
	// Model an in-flight Fluent Bit flush, which must finish before the SDK is closed.
	lifecycle.flushMu.RLock()
	done := make(chan bool, 1)
	go func() { done <- lifecycle.shutdown(time.Second) }()
	awaitTelemetrySignal(t, canceled)
	select {
	case <-client.channel.closeStarted:
		t.Fatal("SDK closed before the producer and Fluent Bit flush finished")
	default:
	}
	close(releaseWorker)
	lifecycle.flushMu.RUnlock()
	awaitTelemetrySignal(t, client.channel.closeStarted)
	if len(client.items) != 3 {
		t.Fatalf("got %d items, want first, final worker metric, and summary", len(client.items))
	}
	assertTelemetryProperty(t, client.items[2].(*appinsights.TraceTelemetry).Properties, "occurrenceCount", "1")
	select {
	case <-done:
		t.Fatal("shutdown returned before SDK submission completed")
	default:
	}
	close(client.channel.complete)
	if !<-done {
		t.Fatal("shutdown timed out after submission completed")
	}
	if !lifecycle.shutdown(time.Second) {
		t.Fatal("repeated shutdown did not complete")
	}
}

func TestTelemetryShutdownTimeoutDoesNotCloseUnderActiveProducer(t *testing.T) {
	for _, blocked := range []string{"producer", "submission"} {
		t.Run(blocked, func(t *testing.T) {
			lifecycle, client := setupTelemetryShutdownTest(t)
			releaseWorker := make(chan struct{})
			lifecycle.start(func(ctx context.Context) {
				<-ctx.Done()
				<-releaseWorker
			})
			if blocked == "submission" {
				close(releaseWorker)
			}
			start := time.Now()
			if lifecycle.shutdown(20 * time.Millisecond) {
				t.Fatal("shutdown completed despite a blocked stage")
			}
			if time.Since(start) > time.Second {
				t.Fatal("shutdown did not respect its timeout")
			}
			if blocked == "producer" {
				select {
				case <-client.channel.closeStarted:
					t.Fatal("SDK closed while a producer was still active")
				default:
				}
				close(releaseWorker)
			}
			awaitTelemetrySignal(t, client.channel.closeStarted)
			close(client.channel.complete)
			awaitTelemetrySignal(t, lifecycle.done)
		})
	}
}

func TestTelemetryWorkersStopOnCancellation(t *testing.T) {
	lifecycle, client := setupTelemetryShutdownTest(t)
	processes := &ProcessAggregations{processMap: make(map[string]*Process)}
	lifecycle.start(processes.CollectStats)
	lifecycle.start(processes.SendToAppInsights)
	lifecycle.start(PushMEProcessedAndReceivedCountToAppInsightsMetrics)
	lifecycle.start(pushExportFailureTraceSummaries)
	close(client.channel.complete)
	if !lifecycle.shutdown(time.Second) {
		t.Fatal("idle periodic workers did not stop on cancellation")
	}
}

func TestTargetAllocatorRequestStopsOnCancellation(t *testing.T) {
	requestStarted := make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		close(requestStarted)
		<-r.Context().Done()
	}))
	defer server.Close()
	t.Setenv("AZMON_OPERATOR_HTTPS_ENABLED", "false")
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	done := make(chan struct{})
	go func() {
		defer close(done)
		if response := getTargetAllocatorResponse(ctx, server.URL); response != nil {
			t.Error("canceled request unexpectedly returned a response")
		}
	}()
	awaitTelemetrySignal(t, requestStarted)
	cancel()
	awaitTelemetrySignal(t, done)
}
