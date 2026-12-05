package main

import (
	"encoding/json"
	"fmt"
	"strconv"
	"sync"
	"testing"
	"time"

	"github.com/microsoft/ApplicationInsights-Go/appinsights"
)

func exportFailureMessage(t *testing.T, exporter, failure string) string {
	t.Helper()
	data, err := json.Marshal(map[string]string{
		"msg":                  "Exporting failed. Dropping data.",
		"error":                failure,
		"caller":               "exporterhelper/queue_sender.go:101",
		"otelcol.component.id": exporter,
		"otelcol.signal":       "metrics",
	})
	if err != nil {
		t.Fatal(err)
	}
	return string(data)
}

func TestExportFailureTraceFirstAndSummary(t *testing.T) {
	var a exportFailureTraceAggregator
	firstSeen := time.Date(2026, 12, 4, 12, 0, 0, 0, time.UTC)
	message := exportFailureMessage(t, "otlp", "rpc error: code = Unavailable: connection refused")
	first, handled := a.track(message, "pod-a.log", appinsights.Information, firstSeen)
	if !handled || first == nil || first.Message != message {
		t.Fatalf("first occurrence = %v, %v", first, handled)
	}
	assertTelemetryProperty(t, first.Properties, "occurrenceCount", "1")
	assertTelemetryProperty(t, first.Properties, "aggregationType", "first")
	assertTelemetryProperty(t, first.Properties, "tag", fluentbitContainerLogsTag)
	assertTelemetryProperty(t, first.Properties, "filepath", "pod-a.log")
	assertTelemetryProperty(t, first.Properties, "exportFailureKind", "connection refused")

	for i := 1; i <= 3; i++ {
		trace, handled := a.track(message, "pod-a.log", appinsights.Information, firstSeen.Add(time.Duration(i)*time.Second))
		if !handled || trace != nil {
			t.Fatalf("repeat %d = %v, %v", i, trace, handled)
		}
	}
	summaries := a.flush()
	if len(summaries) != 1 {
		t.Fatalf("summary count = %d, want 1", len(summaries))
	}
	assertTelemetryProperty(t, summaries[0].Properties, "occurrenceCount", "3")
	assertTelemetryProperty(t, summaries[0].Properties, "aggregationType", "summary")
	assertTelemetryProperty(t, summaries[0].Properties, "firstSeen", firstSeen.Format(time.RFC3339Nano))
	assertTelemetryProperty(t, summaries[0].Properties, "lastSeen", firstSeen.Add(3*time.Second).Format(time.RFC3339Nano))
	assertTelemetryProperty(t, first.Properties, "lastSeen", firstSeen.Format(time.RFC3339Nano))
	if len(a.flush()) != 0 {
		t.Fatal("empty window emitted duplicate summaries")
	}
	if trace, handled := a.track(message, "pod-a.log", appinsights.Information, firstSeen.Add(5*time.Minute)); !handled || trace == nil {
		t.Fatal("new window did not emit its first occurrence")
	}
	if len(a.flush()) != 0 {
		t.Fatal("single occurrence emitted a redundant summary")
	}
}

func TestExportFailureTraceLegacyFieldsAndObservationOrder(t *testing.T) {
	var a exportFailureTraceAggregator
	now := time.Now().UTC()
	legacy := `{"msg":"Exporting failed. Dropping data.","error":"connection refused","caller":"exporterhelper/queue_sender.go:101","name":"otlp","data_type":"metrics"}`
	if trace, handled := a.track(legacy, "pod.log", appinsights.Information, now); !handled || trace == nil {
		t.Fatal("legacy exporter fields did not retain the first occurrence")
	}
	modern := exportFailureMessage(t, "otlp", "connection refused")
	for _, observed := range []time.Time{now.Add(time.Second), now.Add(-time.Second), now} {
		if trace, handled := a.track(modern, "pod.log", appinsights.Information, observed); !handled || trace != nil {
			t.Fatal("equivalent modern exporter fields did not aggregate")
		}
	}
	summaries := a.flush()
	if len(summaries) != 1 {
		t.Fatalf("summary count = %d, want 1", len(summaries))
	}
	assertTelemetryProperty(t, summaries[0].Properties, "occurrenceCount", "3")
	assertTelemetryProperty(t, summaries[0].Properties, "firstSeen", now.Add(-time.Second).Format(time.RFC3339Nano))
	assertTelemetryProperty(t, summaries[0].Properties, "lastSeen", now.Add(time.Second).Format(time.RFC3339Nano))
}

func TestExportFailureTraceGroupsAndPassthrough(t *testing.T) {
	var a exportFailureTraceAggregator
	now := time.Now()
	for _, tc := range []struct {
		source, exporter, failure string
	}{
		{"pod-a.log", "otlp", "connection refused"},
		{"pod-b.log", "otlp", "connection refused"},
		{"pod-a.log", "otlp/other", "connection refused"},
		{"pod-a.log", "otlp", "deadline exceeded"},
	} {
		message := exportFailureMessage(t, tc.exporter, tc.failure)
		if trace, handled := a.track(message, tc.source, appinsights.Information, now); !handled || trace == nil {
			t.Fatalf("distinct group did not retain first occurrence: %+v", tc)
		}
	}
	for _, message := range []string{
		"Exporting failed: malformed JSON",
		exportFailureMessage(t, "otlp", "permission denied"),
		`{"msg":"unrelated configuration error","error":"connection refused"}`,
		`{"msg":"Exporting failed","error":{"unexpected":"shape"}}`,
	} {
		if trace, handled := a.track(message, "pod-a.log", appinsights.Information, now); handled || trace != nil {
			t.Fatalf("unrecognized failure was swallowed: %s", message)
		}
	}
}

func TestExportFailureTraceOverflowPreservesLogs(t *testing.T) {
	var a exportFailureTraceAggregator
	now := time.Now()
	message := exportFailureMessage(t, "otlp", "connection refused")
	for i := 0; i < maxExportFailureTraceKeys; i++ {
		if _, handled := a.track(message, strconv.Itoa(i), appinsights.Information, now); !handled {
			t.Fatalf("group %d unexpectedly rejected", i)
		}
	}
	if _, handled := a.track(message, "overflow", appinsights.Information, now); handled {
		t.Fatal("overflow should fall back to unaggregated traces")
	}
	if trace, handled := a.track(message, "0", appinsights.Information, now); !handled || trace != nil {
		t.Fatal("existing group stopped aggregating at capacity")
	}
	if len(a.flush()) != 1 {
		t.Fatal("existing group's repeat was lost")
	}
}

func TestExportFailureTraceMissingIdentityPassesThrough(t *testing.T) {
	for _, field := range []string{"filepath", "otelcol.component.id", "otelcol.signal", "caller"} {
		for _, value := range []string{"missing", "", " \t"} {
			t.Run(field+"/"+value, func(t *testing.T) {
				var record map[string]string
				if err := json.Unmarshal([]byte(exportFailureMessage(t, "otlp", "connection refused")), &record); err != nil {
					t.Fatal(err)
				}
				source := "pod.log"
				if field == "filepath" {
					source = value
					if value == "missing" {
						source = ""
					}
				} else if value == "missing" {
					delete(record, field)
				} else {
					record[field] = value
				}
				message, err := json.Marshal(record)
				if err != nil {
					t.Fatal(err)
				}
				var a exportFailureTraceAggregator
				for i := 0; i < 2; i++ {
					if trace, handled := a.track(string(message), source, appinsights.Information, time.Now()); handled || trace != nil {
						t.Fatal("incomplete identity did not pass through")
					}
				}
			})
		}
	}
}

func TestExportFailureTraceConcurrentFlush(t *testing.T) {
	var a exportFailureTraceAggregator
	message := exportFailureMessage(t, "otlp", "connection refused")
	var wg sync.WaitGroup
	var mu sync.Mutex
	total := 0
	add := func(traces ...*appinsights.TraceTelemetry) {
		mu.Lock()
		defer mu.Unlock()
		for _, trace := range traces {
			n, err := strconv.Atoi(trace.Properties["occurrenceCount"])
			if err != nil {
				t.Error(err)
			}
			total += n
		}
	}
	for worker := 0; worker < 4; worker++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 100; i++ {
				trace, handled := a.track(message, "pod.log", appinsights.Information, time.Now())
				if !handled {
					t.Error("known failure unexpectedly passed through")
				}
				if trace != nil {
					add(trace)
				}
				if i%10 == 0 {
					add(a.flush()...)
				}
			}
		}()
	}
	wg.Wait()
	add(a.flush()...)
	if total != 400 {
		t.Fatalf("reported occurrences = %d, want 400", total)
	}
}

type recordingTelemetryClient struct {
	appinsights.TelemetryClient
	items []appinsights.Telemetry
}

func (c *recordingTelemetryClient) Track(item appinsights.Telemetry) {
	c.items = append(c.items, item)
}

func TestPushLogErrorsAggregatesOnlyExportFailureContainerLogs(t *testing.T) {
	originalClient, originalAggregator := TelemetryClient, exportFailureTraces
	t.Cleanup(func() {
		TelemetryClient, exportFailureTraces = originalClient, originalAggregator
	})
	client := &recordingTelemetryClient{}
	TelemetryClient = client
	exportFailureTraces = &exportFailureTraceAggregator{}
	failure := exportFailureMessage(t, "otlp", "connection refused")
	records := []map[interface{}]interface{}{
		{"log": []byte(failure), "filepath": []byte("pod.log")},
		{"log": []byte(failure), "filepath": []byte("pod.log")},
		{"log": []byte("unrelated error")},
		{"log": []byte("Metrics data publication failed")},
	}
	PushLogErrorsToAppInsightsTraces(records, appinsights.Information, fluentbitContainerLogsTag)
	flushExportFailureTraceSummaries()
	if len(client.items) != 3 {
		t.Fatalf("emitted %d traces, want first, unrelated batch, summary", len(client.items))
	}
	unrelated := client.items[1].(*appinsights.TraceTelemetry)
	if unrelated.Message != "unrelated error\nMetrics data publication failed" {
		t.Fatalf("unrelated logs changed: %s", unrelated.Message)
	}
	assertTelemetryProperty(t, client.items[2].(*appinsights.TraceTelemetry).Properties, "occurrenceCount", "1")

	client.items = nil
	PushLogErrorsToAppInsightsTraces(records[:2], appinsights.Information, "prometheus.log.targetallocator.tacontainer")
	if len(client.items) != 1 || client.items[0].(*appinsights.TraceTelemetry).Message != fmt.Sprintf("%s\n%s", failure, failure) {
		t.Fatal("logs from a different source were aggregated")
	}

	client.items = nil
	PushLogErrorsToAppInsightsTraces(records[:2], appinsights.Information, fluentbitContainerLogsTag)
	flushExportFailureTraceSummaries()
	if len(client.items) != 2 {
		t.Fatal("an all-aggregated batch emitted an empty trace or lost its summary")
	}
}
