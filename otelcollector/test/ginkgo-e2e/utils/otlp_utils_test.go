package utils_test

import (
	"bytes"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/api"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"google.golang.org/protobuf/encoding/protowire"

	"prometheus-collector/otelcollector/test/utils"
)

func TestOTLPContext(t *testing.T) {
	for _, test := range []struct {
		name, cluster, runID string
		want                 bool
	}{
		{"missing run ID", "cluster", "", false},
		{"missing cluster", "", "run-id", false},
		{"configured", "cluster", "run-id", true},
	} {
		t.Run(test.name, func(t *testing.T) {
			if got := utils.HasOTLPContext(test.cluster, test.runID); got != test.want {
				t.Fatalf("OTLP context = %t, want %t", got, test.want)
			}
		})
	}
}

func TestSendOTLP(t *testing.T) {
	status, response := http.StatusOK, []byte{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, err := io.ReadAll(r.Body)
		if err != nil || r.Method != http.MethodPost || r.URL.Path != "/v1/metrics" ||
			r.Header.Get("Content-Type") != "application/x-protobuf" {
			t.Error("invalid OTLP protobuf request")
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		// ExportMetricsServiceRequest.resource_metrics.scope_metrics.metrics
		for _, field := range []protowire.Number{1, 2, 2} {
			body = protoBytes(t, body, field)
		}
		gauge := protoBytes(t, body, 5)
		point := protoBytes(t, gauge, 1)
		attribute := protoBytes(t, point, 7)
		if string(protoBytes(t, body, 1)) != "otlpapp.intgauge" ||
			string(protoBytes(t, attribute, 1)) != "scenario_run" ||
			string(protoBytes(t, protoBytes(t, attribute, 2), 1)) != "run123" ||
			!bytes.Contains(point, protowire.AppendFixed64(protowire.AppendTag(nil, 3, protowire.Fixed64Type), 1e9)) ||
			!bytes.Contains(point, protowire.AppendFixed64(protowire.AppendTag(nil, 4, protowire.Fixed64Type), math.Float64bits(1))) {
			t.Errorf("invalid OTLP point: %x", point)
		}
		w.WriteHeader(status)
		w.Write(response)
	}))
	defer server.Close()
	send := func() error {
		return utils.SendOTLP(server.Client(), server.URL+"/v1/metrics", "run123", time.Unix(1, 0))
	}
	if err := send(); err != nil {
		t.Fatal(err)
	}
	status = http.StatusBadRequest
	if err := send(); err == nil {
		t.Fatal("HTTP failure passed")
	}
	status = http.StatusOK
	partial := protowire.AppendVarint(protowire.AppendTag(nil, 1, protowire.VarintType), 1)
	response = protowire.AppendBytes(protowire.AppendTag(nil, 1, protowire.BytesType), partial)
	if err := send(); err == nil {
		t.Fatal("partial rejection passed")
	}
	response = []byte{0x0a, 0x05}
	if err := send(); err == nil {
		t.Fatal("malformed protobuf response passed")
	}
}

func protoBytes(t *testing.T, b []byte, field protowire.Number) []byte {
	t.Helper()
	for len(b) > 0 {
		num, typ, n := protowire.ConsumeTag(b)
		m := -1
		if n >= 0 {
			m = protowire.ConsumeFieldValue(num, typ, b[n:])
		}
		if m < 0 {
			t.Errorf("malformed protobuf: %x", b)
			return nil
		}
		if num == field && typ == protowire.BytesType {
			value, _ := protowire.ConsumeBytes(b[n:])
			return value
		}
		b = b[n+m:]
	}
	// Errorf, not Fatalf: this runs in the httptest handler goroutine.
	t.Errorf("protobuf field %d missing", field)
	return nil
}

func TestProbeOTLP(t *testing.T) {
	samples := `[]`
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/v1/metrics" {
			return
		}
		query := r.FormValue("query")
		if !strings.Contains(query, `scenario_run="run123"`) ||
			!strings.Contains(query, `cluster="cluster"`) || !strings.Contains(query, ">= 1.000") {
			t.Errorf("query lacks run marker or start time: %s", query)
		}
		fmt.Fprintf(w, `{"status":"success","data":{"resultType":"vector","result":%s}}`, samples)
	}))
	defer server.Close()
	client, err := api.NewClient(api.Config{Address: server.URL})
	if err != nil {
		t.Fatal(err)
	}
	check := func() error {
		return utils.ProbeOTLP(server.Client(), server.URL+"/v1/metrics", v1.NewAPI(client),
			"cluster", "run123", time.Unix(1, 0))
	}
	if err := check(); err == nil {
		t.Fatal("empty AMW result passed")
	}
	samples = `[{"metric":{"scenario_run":"run123"},"value":[2,"1"]}]`
	if err := check(); err != nil {
		t.Fatal(err)
	}
}
