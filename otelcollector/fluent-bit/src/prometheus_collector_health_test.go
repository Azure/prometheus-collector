package main

import (
	"net/http"
	"net/http/httptest"
	"testing"
)

// TestPrometheusCollectorHealthMuxServesOnlyMetrics guards against the :2234 listener serving
// http.DefaultServeMux, where expvar and net/http/pprof register /debug/* handlers.
func TestPrometheusCollectorHealthMuxServesOnlyMetrics(t *testing.T) {
	srv := httptest.NewServer(newPrometheusCollectorHealthMux())
	defer srv.Close()

	for path, want := range map[string]int{
		"/metrics":      http.StatusOK,
		"/debug/pprof/": http.StatusNotFound,
		"/debug/vars":   http.StatusNotFound,
	} {
		resp, err := http.Get(srv.URL + path)
		if err != nil {
			t.Fatalf("GET %s: %v", path, err)
		}
		resp.Body.Close()
		if resp.StatusCode != want {
			t.Errorf("GET %s: got status %d, want %d", path, resp.StatusCode, want)
		}
	}
}
