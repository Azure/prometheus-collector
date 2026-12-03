package shared

import (
	"testing"

	yaml "gopkg.in/yaml.v2"
)

const escapeTestConfig = `
global:
  scrape_interval: 30s
  external_labels:
    env: ${env:SOME_VAR}
    plain: value
scrape_configs:
  - job_name: test
    metrics_path: /metrics
    params:
      p: ["a-${file:/some/path}-b", "x$$y"]
    authorization:
      type: Bearer
      credentials: tok-${env:SOME_VAR}
    proxy_url: http://${env:SOME_VAR}:8080
    http_headers:
      X-Test:
        values: ["${file:/some/path}"]
    relabel_configs:
      - source_labels: [__address__]
        regex: (.*)$$
        replacement: $1
    static_configs:
      - targets: ["$NODE_IP:9100", "$$NODE_NAME:9100", "${env:SOME_VAR}:80"]
        labels:
          node: ${file:/some/path}
          port: 9100
`

func loadEscapeTestConfig(t *testing.T) map[string]interface{} {
	t.Helper()
	var cfg map[string]interface{}
	if err := yaml.Unmarshal([]byte(escapeTestConfig), &cfg); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	return cfg
}

func sc(cfg map[string]interface{}) map[interface{}]interface{} {
	return cfg["scrape_configs"].([]interface{})[0].(map[interface{}]interface{})
}

func TestEscapeDollarSigns(t *testing.T) {
	cases := map[string]string{
		"":             "",
		"plain":        "plain",
		"${env:X}":     "$${env:X}",
		"$${env:X}":    "$${env:X}",
		"a$b$$c":       "a$$b$$c",
		"x${file:/p}y": "x$${file:/p}y",
	}
	for in, want := range cases {
		if got := EscapeDollarSigns(in); got != want {
			t.Errorf("EscapeDollarSigns(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestEscapePromConfigStringValues(t *testing.T) {
	cfg := loadEscapeTestConfig(t)
	EscapePromConfigStringValues(cfg)

	ext := cfg["global"].(map[interface{}]interface{})["external_labels"].(map[interface{}]interface{})
	if ext["env"] != "$${env:SOME_VAR}" {
		t.Errorf("external_labels.env = %v", ext["env"])
	}
	if ext["plain"] != "value" {
		t.Errorf("external_labels.plain = %v", ext["plain"])
	}

	s := sc(cfg)
	params := s["params"].(map[interface{}]interface{})["p"].([]interface{})
	if params[0] != "a-$${file:/some/path}-b" || params[1] != "x$$y" {
		t.Errorf("params = %v", params)
	}
	if got := s["authorization"].(map[interface{}]interface{})["credentials"]; got != "tok-$${env:SOME_VAR}" {
		t.Errorf("credentials = %v", got)
	}
	if got := s["proxy_url"]; got != "http://$${env:SOME_VAR}:8080" {
		t.Errorf("proxy_url = %v", got)
	}
	hdr := s["http_headers"].(map[interface{}]interface{})["X-Test"].(map[interface{}]interface{})["values"].([]interface{})
	if hdr[0] != "$${file:/some/path}" {
		t.Errorf("header = %v", hdr)
	}

	// relabel fields are untouched here; the validator escapes them separately
	rc := s["relabel_configs"].([]interface{})[0].(map[interface{}]interface{})
	if rc["regex"] != "(.*)$$" || rc["replacement"] != "$1" {
		t.Errorf("relabel fields changed: %v", rc)
	}

	stc := s["static_configs"].([]interface{})[0].(map[interface{}]interface{})
	targets := stc["targets"].([]interface{})
	want := []string{"${env:NODE_IP}:9100", "${env:NODE_NAME}:9100", "$${env:SOME_VAR}:80"}
	for i, w := range want {
		if targets[i] != w {
			t.Errorf("targets[%d] = %v, want %v", i, targets[i], w)
		}
	}
	labels := stc["labels"].(map[interface{}]interface{})
	if labels["node"] != "$${file:/some/path}" {
		t.Errorf("labels.node = %v", labels["node"])
	}
	if labels["port"] != 9100 {
		t.Errorf("non-string value changed: %v", labels["port"])
	}
	if s["metrics_path"] != "/metrics" {
		t.Errorf("metrics_path = %v", s["metrics_path"])
	}
}

func TestUnescapePromConfigStringValues(t *testing.T) {
	cfg := loadEscapeTestConfig(t)
	EscapePromConfigStringValues(cfg)
	UnescapePromConfigStringValues(cfg)

	ext := cfg["global"].(map[interface{}]interface{})["external_labels"].(map[interface{}]interface{})
	if ext["env"] != "${env:SOME_VAR}" {
		t.Errorf("external_labels.env = %v", ext["env"])
	}
	s := sc(cfg)
	if got := s["authorization"].(map[interface{}]interface{})["credentials"]; got != "tok-${env:SOME_VAR}" {
		t.Errorf("credentials = %v", got)
	}
	params := s["params"].(map[interface{}]interface{})["p"].([]interface{})
	if params[1] != "x$y" {
		t.Errorf("params[1] = %v", params[1])
	}
	rc := s["relabel_configs"].([]interface{})[0].(map[interface{}]interface{})
	if rc["regex"] != "(.*)$$" {
		t.Errorf("relabel regex changed by unescape: %v", rc["regex"])
	}
}

func TestIsCustomConfigVariableExpansionDisabled(t *testing.T) {
	for val, want := range map[string]bool{"": false, "false": false, "yes": false, "true": true, " TRUE ": true} {
		t.Setenv(DisableCustomConfigVariableExpansionEnvVar, val)
		if got := IsCustomConfigVariableExpansionDisabled(); got != want {
			t.Errorf("env=%q got %v want %v", val, got, want)
		}
	}
}
