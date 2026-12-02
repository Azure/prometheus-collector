package utils

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/Azure/azure-sdk-for-go/sdk/azcore"
	"github.com/Azure/azure-sdk-for-go/sdk/azcore/policy"
	"github.com/prometheus/client_golang/api"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"github.com/prometheus/common/model"
	"google.golang.org/protobuf/encoding/protowire"
)

type fakeQueryCredential func(context.Context, policy.TokenRequestOptions) (azcore.AccessToken, error)

func (f fakeQueryCredential) GetToken(ctx context.Context, opts policy.TokenRequestOptions) (azcore.AccessToken, error) {
	return f(ctx, opts)
}

type fakeQueryTransport func(*http.Request) (*http.Response, error)

func (f fakeQueryTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	return f(req)
}

func TestPrometheusClientBoundsInitialToken(t *testing.T) {
	credential := fakeQueryCredential(func(ctx context.Context, _ policy.TokenRequestOptions) (azcore.AccessToken, error) {
		deadline, ok := ctx.Deadline()
		if !ok || time.Until(deadline) > 30*time.Second {
			t.Error("initial token request must have a 30-second deadline")
		}
		return azcore.AccessToken{Token: "token"}, nil
	})
	if _, err := createPrometheusAPIClient("https://example.test", credential); err != nil {
		t.Fatal(err)
	}
}

func TestQueryTransportRefreshAndErrors(t *testing.T) {
	type contextKey struct{}
	ctx := context.WithValue(context.Background(), contextKey{}, "request-context")
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, "https://example.test/api/v1/query", nil)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Authorization", "previous")

	wantToken := "first-token"
	tokenErr := errors.New("token acquisition failed")
	var credentialErr error
	calls, sent := 0, 0
	tr := &transport{
		credential: fakeQueryCredential(func(got context.Context, opts policy.TokenRequestOptions) (azcore.AccessToken, error) {
			calls++
			if got != ctx || got.Value(contextKey{}) != "request-context" {
				t.Error("request context was not propagated to credential")
			}
			if len(opts.Scopes) != 1 || opts.Scopes[0] != "https://prometheus.monitor.azure.com/.default" {
				t.Errorf("unexpected token scopes: %v", opts.Scopes)
			}
			return azcore.AccessToken{Token: wantToken, ExpiresOn: time.Now().Add(time.Hour)}, credentialErr
		}),
		underlyingTransport: fakeQueryTransport(func(got *http.Request) (*http.Response, error) {
			sent++
			if values := got.Header.Values("Authorization"); len(values) != 1 || values[0] != "Bearer "+wantToken {
				t.Error("request did not receive exactly the current bearer token")
			}
			if got.Context() != ctx {
				t.Error("request context was not propagated to transport")
			}
			return &http.Response{StatusCode: http.StatusOK, Body: http.NoBody}, nil
		}),
	}

	for _, current := range []string{"first-token", "refreshed-token"} {
		wantToken = current
		if _, err := tr.RoundTrip(req); err != nil {
			t.Fatal(err)
		}
	}
	if calls != 2 || sent != 2 {
		t.Fatalf("credential calls = %d, requests sent = %d; want 2 each", calls, sent)
	}
	if req.Header.Get("Authorization") != "previous" {
		t.Error("transport modified the original request")
	}

	credentialErr = tokenErr
	if _, err := tr.RoundTrip(req); !errors.Is(err, tokenErr) {
		t.Errorf("token error was not propagated: %v", err)
	}
	credentialErr = nil
	wantToken = ""
	if _, err := tr.RoundTrip(req); err == nil {
		t.Error("empty token should fail")
	}
	if sent != 2 {
		t.Error("request was sent after token acquisition failed")
	}
}

type deadlineQueryAPI struct {
	v1.API
	ctx context.Context
}

func (a *deadlineQueryAPI) Query(ctx context.Context, _ string, _ time.Time, _ ...v1.Option) (model.Value, v1.Warnings, v1.Infos, error) {
	a.ctx = ctx
	return model.Vector{}, nil, nil, nil
}

func TestInstantQueryBoundsRequest(t *testing.T) {
	client := &deadlineQueryAPI{}
	started := time.Now()
	if _, _, err := InstantQuery(client, "up"); err != nil {
		t.Fatal(err)
	}
	deadline, ok := client.ctx.Deadline()
	if !ok || deadline.Before(started) || deadline.After(started.Add(31*time.Second)) {
		t.Fatalf("query deadline = %v, present = %t", deadline, ok)
	}
	if client.ctx.Err() != context.Canceled {
		t.Fatal("query context was not canceled after use")
	}
}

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
			if got := HasOTLPContext(test.cluster, test.runID); got != test.want {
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
		return SendOTLP(server.Client(), server.URL+"/v1/metrics", "run123", time.Unix(1, 0))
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
		return ProbeOTLP(server.Client(), server.URL+"/v1/metrics", v1.NewAPI(client),
			"cluster", "run123", time.Unix(1, 0))
	}
	if err := check(); err == nil || !strings.Contains(err.Error(), "Metric otlpapp.intgauge is missing") {
		t.Fatalf("empty AMW result did not name the missing metric: %v", err)
	}
	samples = `[{"metric":{"scenario_run":"run123"},"value":[2,"1"]}]`
	if err := check(); err != nil {
		t.Fatal(err)
	}
}
