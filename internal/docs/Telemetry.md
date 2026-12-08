Application Insights telemetry resources :


| Cloud             | Subscription | Resource Group                                | Name                                      |
|-------------------|--------------|-----------------------------------------------|-------------------------------------------|
| AzureCloud        | LA_ContainerInsights_Monitoring_USEast_Prod_02 | ContainerInsightsPrometheusCollector-Prod | ContainerInsightsPrometheusCollector-Prod |
| AzureChinaCloud   | LA_ContainerInsights_INFRAINSIGHTS_MoonCake_PROD_00 | ContainerInsightsPrometheusCollector-Mooncake | ContainerInsightsPrometheusCollector-Mooncake |
| AzureUSGovernment | LA_ContainerInsights_ContainerInsights_Fairfax_PROD_00 | ContainerInsightsPrometheusCollector-Fairfax | ContainerInsightsPrometheusCollector-Fairfax |
| ussec             | N/A          | N/A                                           | ContainerInsightsPrometheusCollector-USSec |
| usnat             | N/A          | N/A                                           | ContainerInsightsPrometheusCollector-USNat |

## Allocator diagnostics and repeated export failures

Fluent Bit samples the target allocator's diagnostic metrics every five minutes.
Metric names and labels are unchanged. This does not change target discovery,
sharding, customer scrape intervals, or customer metric ingestion. Short-lived
jobs and allocation states can be missed between diagnostic snapshots.

Repeated, structured OpenTelemetry `Exporting failed` container logs are grouped
by source log file, exporter, signal, caller, message, severity, and recognized
failure kind. The first occurrence is sent to App Insights immediately. Every
five minutes, a trace with the same representative message reports subsequent
occurrences. A window with no repetitions produces no summary. The plugin also
stops and joins telemetry producers on normal exit, drains pending summaries,
and waits for the SDK submission completion signal within a three-second shutdown
budget. Producers' network requests are canceled and tickers stopped before the
SDK channel closes. If shutdown times out, pending telemetry may be lost; the SDK
is never closed underneath an active producer. Abrupt termination can also lose
pending counts. Local files, stdout, collector-health counters, process CPU/memory
telemetry, and other traces are unchanged.

Recognized failure kinds are connection refused, deadline exceeded, context
canceled, ResourceExhausted, and Unavailable. Unknown or malformed messages pass
through unchanged. Records missing a source filepath, exporter, signal, or caller
(after legacy field fallback) also pass through rather than merging identities.
At most 256 groups are retained per plugin process per window;
new groups beyond that limit also pass through unchanged.

The first trace and summaries retain `prometheus.log.prometheuscollectorcontainer`
as their `tag` and include the usual common dimensions. Additional properties are:

| Property | Meaning |
|----------|---------|
| `aggregationType` | `first` or `summary` |
| `occurrenceCount` | One for the first trace; subsequent occurrences only for a summary |
| `exportFailureKind` | Recognized error category |
| `filepath` | Source container log file, distinguishing workloads forwarded by the same agent |
| `firstSeen`, `lastSeen` | UTC observation times for the group |
| `aggregationWindowSeconds` | 300 |

To count reported occurrences across old and new agent versions, rather than
counting representative trace rows:

```kusto
traces
| where timestamp > ago(1h)
| where customDimensions.tag == "prometheus.log.prometheuscollectorcontainer"
| where message contains "Exporting failed"
| extend occurrences = coalesce(tolong(customDimensions.occurrenceCount), 1)
| summarize ReportedOccurrences = sum(occurrences) by bin(timestamp, 5m)
```

Legacy traces can batch multiple log lines into one row, so their fallback count
is a trace-row count, not an exact historical failure count. Summary timestamps
reflect emission time; `firstSeen` and `lastSeen` describe the observation range.
Exact per-occurrence timing and changing error details remain in local logs.

Existing dashboard queries require no schema migration. Allocator panels using
one-hour or four-hour buckets continue to work with fewer observations. The
process metrics used by performance, rollout, and configuration panels retain
their names, properties, and five-minute reporting cadence.
