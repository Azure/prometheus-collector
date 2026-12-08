package main

import (
	"context"
	"encoding/json"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/microsoft/ApplicationInsights-Go/appinsights"
	"github.com/microsoft/ApplicationInsights-Go/appinsights/contracts"
)

const (
	exportFailureTraceInterval = 5 * time.Minute
	maxExportFailureTraceKeys  = 256
)

var exportFailureTraces = &exportFailureTraceAggregator{}

type exportFailureTraceKey struct {
	source, exporter, signal, caller, message, kind string
	severity                                        contracts.SeverityLevel
}

type exportFailureTraceGroup struct {
	message             string
	firstSeen, lastSeen time.Time
	repeatedOccurrences int
}

type exportFailureTraceAggregator struct {
	mu     sync.Mutex
	groups map[exportFailureTraceKey]*exportFailureTraceGroup
}

func (a *exportFailureTraceAggregator) track(message, source string, severity contracts.SeverityLevel, now time.Time) (*appinsights.TraceTelemetry, bool) {
	var record struct {
		Message  string `json:"msg"`
		Error    string `json:"error"`
		Caller   string `json:"caller"`
		Exporter string `json:"otelcol.component.id"`
		Name     string `json:"name"`
		Signal   string `json:"otelcol.signal"`
		DataType string `json:"data_type"`
	}
	if !strings.Contains(message, "Exporting failed") || json.Unmarshal([]byte(message), &record) != nil ||
		!strings.HasPrefix(record.Message, "Exporting failed") {
		return nil, false
	}

	kind := exportFailureKind(record.Error)
	if kind == "" {
		return nil, false
	}
	if record.Exporter == "" {
		record.Exporter = record.Name
	}
	if record.Signal == "" {
		record.Signal = record.DataType
	}
	if strings.TrimSpace(source) == "" || strings.TrimSpace(record.Exporter) == "" ||
		strings.TrimSpace(record.Signal) == "" || strings.TrimSpace(record.Caller) == "" {
		return nil, false
	}
	key := exportFailureTraceKey{source, record.Exporter, record.Signal, record.Caller, record.Message, kind, severity}

	a.mu.Lock()
	defer a.mu.Unlock()
	if group, ok := a.groups[key]; ok {
		group.repeatedOccurrences++
		if now.Before(group.firstSeen) {
			group.firstSeen = now
		}
		if now.After(group.lastSeen) {
			group.lastSeen = now
		}
		return nil, true
	}
	// Overflow and unrecognized failures retain the existing, unaggregated trace path.
	if len(a.groups) >= maxExportFailureTraceKeys {
		return nil, false
	}
	if a.groups == nil {
		a.groups = make(map[exportFailureTraceKey]*exportFailureTraceGroup)
	}
	group := &exportFailureTraceGroup{message: message, firstSeen: now, lastSeen: now}
	a.groups[key] = group
	return newExportFailureTrace(key, group, 1, "first"), true
}

func exportFailureKind(message string) string {
	message = strings.ToLower(message)
	for _, kind := range []string{
		"connection refused",
		"deadline exceeded",
		"context canceled",
		"resourceexhausted",
		"unavailable",
	} {
		if strings.Contains(message, kind) {
			return kind
		}
	}
	return ""
}

func newExportFailureTrace(key exportFailureTraceKey, group *exportFailureTraceGroup, occurrences int, aggregationType string) *appinsights.TraceTelemetry {
	trace := appinsights.NewTraceTelemetry(group.message, key.severity)
	trace.Properties["tag"] = fluentbitContainerLogsTag
	trace.Properties["filepath"] = key.source
	trace.Properties["exportFailureKind"] = key.kind
	trace.Properties["occurrenceCount"] = strconv.Itoa(occurrences)
	trace.Properties["aggregationType"] = aggregationType
	trace.Properties["aggregationWindowSeconds"] = strconv.Itoa(int(exportFailureTraceInterval.Seconds()))
	trace.Properties["firstSeen"] = group.firstSeen.UTC().Format(time.RFC3339Nano)
	trace.Properties["lastSeen"] = group.lastSeen.UTC().Format(time.RFC3339Nano)
	return trace
}

func (a *exportFailureTraceAggregator) flush() []*appinsights.TraceTelemetry {
	a.mu.Lock()
	defer a.mu.Unlock()
	var traces []*appinsights.TraceTelemetry
	for key, group := range a.groups {
		// The first occurrence was already sent; summaries count only subsequent occurrences.
		if group.repeatedOccurrences > 0 {
			traces = append(traces, newExportFailureTrace(key, group, group.repeatedOccurrences, "summary"))
		}
	}
	a.groups = nil
	return traces
}

func flushExportFailureTraceSummaries() {
	for _, trace := range exportFailureTraces.flush() {
		TelemetryClient.Track(trace)
	}
}

func pushExportFailureTraceSummaries(ctx context.Context) {
	ticker := time.NewTicker(exportFailureTraceInterval)
	defer ticker.Stop()
	for waitForTelemetryTick(ctx, ticker.C) {
		flushExportFailureTraceSummaries()
	}
}
