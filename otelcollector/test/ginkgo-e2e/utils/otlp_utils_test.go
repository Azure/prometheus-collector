package utils

import (
	"bytes"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"google.golang.org/protobuf/encoding/protowire"
)

func TestSendOTLP(t *testing.T) {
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
	}))
	defer server.Close()
	if err := SendOTLP(server.Client(), server.URL+"/v1/metrics", "run123", time.Unix(1, 0)); err != nil {
		t.Fatal(err)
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
