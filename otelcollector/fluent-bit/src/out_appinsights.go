package main

import (
	"github.com/fluent/fluent-bit-go/output"
	"github.com/microsoft/ApplicationInsights-Go/appinsights"
)
import (
	"C"
	"os"
	"strings"
	"unsafe"
)

//export FLBPluginRegister
func FLBPluginRegister(ctx unsafe.Pointer) int {
	// Needs Fluent Bit >= 4.2.3 (fluent/fluent-bit#11011); older versions lack event_type in the def struct.
	return output.FLBPluginRegisterWithEventType(ctx, output.FLB_OUTPUT_LOGS|output.FLB_OUTPUT_METRICS, "appinsights", "AppInsights GO!")
}

// (fluentbit will call this)
// ctx (context) pointer to fluentbit context (state/ c code)
//
//export FLBPluginInit
func FLBPluginInit(ctx unsafe.Pointer) int {

	// This will not load the plugin instance. FLBPluginFlush won't be called.
	if os.Getenv("TELEMETRY_DISABLED") == "true" {
		Log("Telemetry disabled. Not initializing telemetry plugin.")
		return output.FLB_ERROR
	}

	Log("Initializing out_appinsights go plugin for fluentbit")
	var agentVersion string
	agentVersion = os.Getenv("AGENT_VERSION")

	InitializePlugin(agentVersion)

	// Run a go routine that hosts Prometheus metrics for the health of the agent
	// Volume numbers are picked up from the ME logs in the fluent-bit pipeline
	// Other metrics are from environment variables and otelcollector logs
	if strings.ToLower(os.Getenv(envPrometheusCollectorHealth)) == "true" {
		pluginTelemetry.start(ExposePrometheusCollectorHealthMetrics)
	}
	if strings.ToLower(os.Getenv(envControllerType)) == "replicaset" {
		pluginTelemetry.start(SendCoreCountToAppInsightsMetrics)
	}

	if strings.ToLower(os.Getenv(envControllerType)) == "daemonset" {
		pluginTelemetry.start(SendContainersCpuMemoryToAppInsightsMetrics)
	}

	// Collect, aggregate, and send CPU and Memory usage telemetry for the processes below
	osType := os.Getenv("OS_TYPE")
	processNames := []string{"otelcollector", "MetricsExtension"}
	if osType == "windows" {
		processNames = []string{"otelcollector", "MetricsExtension.Native"}
	}
	processAggregations := InitProcessAggregations(processNames, osType)
	pluginTelemetry.start(processAggregations.CollectStats)
	pluginTelemetry.start(processAggregations.SendToAppInsights)

	pluginTelemetry.start(PushMEProcessedAndReceivedCountToAppInsightsMetrics)
	pluginTelemetry.start(pushExportFailureTraceSummaries)

	return output.FLB_OK
}

//export FLBPluginFlush
func FLBPluginFlush(data unsafe.Pointer, length C.int, tag *C.char) int {
	pluginTelemetry.flushMu.RLock()
	defer pluginTelemetry.flushMu.RUnlock()
	if pluginTelemetry.stopped {
		return output.FLB_OK
	}

	var ret int
	var record map[interface{}]interface{}
	var records []map[interface{}]interface{}

	// Create Fluent Bit decoder
	dec := NewDecoder(data, int(length))

	// Iterate Records
	for {
		// Extract Record
		ret, _, record = GetRecord(dec)
		if ret != 0 {
			break
		}
		records = append(records, record)
	}

	incomingTag := strings.ToLower(C.GoString(tag))

	// Metrics Extension logs with metrics received, dropped, and processed counts
	switch incomingTag {
	case fluentbitEventsProcessedLastPeriodTag:
		return UpdateMEReceivedMetricsCount(records)
	case fluentbitProcessedCountTag:
		return UpdateMEMetricsProcessedCount(records)
	case fluentbitDiagnosticHeartbeatTag:
		return PushMetricsDroppedCountToAppInsightsMetrics(records)
	case fluentbitInfiniteMetricTag:
		return PushInfiniteMetricLogToAppInsightsEvents(records)
	case fluentbitExportingFailedTag:
		return RecordExportingFailed(records)
	// Prometheus metrics from otelcollector, Prometheus UX, and targetallocator
	case "prometheus.metrics.otelcollector", "prometheus.metrics.prometheus", "prometheus.metrics.targetallocator", "prometheus.metrics.volume":
		return SendPrometheusMetricsToAppInsights(records, incomingTag)
	default:
		// Error messages from metrics extension and otelcollector
		return PushLogErrorsToAppInsightsTraces(records, appinsights.Information, incomingTag)
	}
}

// FLBPluginExit exits the plugin
//
//export FLBPluginExit
func FLBPluginExit() int {
	if !pluginTelemetry.shutdown(telemetryShutdownTimeout) {
		Log("Timed out waiting for telemetry shutdown; pending telemetry may be lost.")
	}
	return output.FLB_OK
}

func main() {
}
