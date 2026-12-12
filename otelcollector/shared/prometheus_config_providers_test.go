package shared

import (
	"strings"
	"testing"
)

func TestValidatePrometheusConfigProviders(t *testing.T) {
	tests := []struct {
		name string
		uri  string
		raw  any
		want bool
	}{
		{
			name: "rejects file provider in prometheus receiver",
			uri:  "file:/config.yaml",
			raw: map[string]any{
				"receivers": map[string]any{
					"prometheus": map[string]any{"config": "${file:/var/run/secrets/token}"},
				},
			},
			want: true,
		},
		{
			name: "rejects arbitrary env provider in named prometheus receiver",
			uri:  "file:/config.yaml",
			raw: map[string]any{
				"receivers": map[string]any{
					"prometheus/custom": map[string]any{"config": "${env:SECRET}"},
				},
			},
			want: true,
		},
		{
			name: "rejects provider replacing receiver tree",
			uri:  "file:/config.yaml",
			raw:  map[string]any{"receivers": "${file:/tenant-receivers.yaml}"},
			want: true,
		},
		{
			name: "rejects provider in flattened config key",
			uri:  "file:/config.yaml",
			raw:  map[string]any{"receivers::prometheus::config::scrape_configs": "${env:SECRET}"},
			want: true,
		},
		{
			name: "allows node variables and relabel references",
			uri:  "file:/config.yaml",
			raw: map[string]any{
				"receivers": map[string]any{
					"prometheus": map[string]any{
						"config": map[string]any{
							"scrape_configs": []any{
								map[string]any{
									"relabel_configs": []any{
										map[string]any{"replacement": "$1-${1}-${env:NODE_NAME}-${env:NODE_IP}"},
									},
								},
							},
						},
					},
				},
			},
		},
		{
			name: "allows escaped provider-looking text",
			uri:  "file:/config.yaml",
			raw: map[string]any{
				"receivers": map[string]any{
					"prometheus": map[string]any{"config": "$${env:SECRET}"},
				},
			},
		},
		{
			name: "rejects dollar in node environment value",
			uri:  "env:NODE_NAME",
			raw:  "node-$name",
			want: true,
		},
		{
			name: "ignores providers in other receivers",
			uri:  "file:/config.yaml",
			raw: map[string]any{
				"receivers": map[string]any{
					"otlp": map[string]any{"endpoint": "${env:OTLP_ENDPOINT}"},
				},
			},
		},
	}

	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			err := ValidatePrometheusConfigProviders(test.uri, test.raw)
			if got := err != nil; got != test.want {
				t.Fatalf("ValidatePrometheusConfigProviders() error = %v, want error %t", err, test.want)
			}
		})
	}
}

func TestPrometheusConfigRefUsage(t *testing.T) {
	const config = `
global:
  query_log_file: /tmp/query.log
scrape_config_files: [/etc/extra/*.yml]
scrape_configs:
- job_name: files
  bearer_token_file: /var/run/secrets/token
  basic_auth:
    password_file: /etc/password
  tls_config:
    cert_file: /etc/cert.pem
  http_headers:
    X-Token:
      files: [/etc/header]
  file_sd_configs:
  - files: [/etc/targets.json]
- job_name: providers
  static_configs:
  - targets: ["${env:SECRET}", "$${file:/escaped}"]
  relabel_configs:
  - replacement: "$1-${env:NODE_NAME}-${env:NODE_IP}"
  - replacement: "${file:/etc/secret}"
`
	fields, providers, err := PrometheusConfigRefUsage(config)
	if err != nil {
		t.Fatal(err)
	}
	wantFields := "bearer_token_file,cert_file,file_sd_configs,files,password_file,query_log_file,scrape_config_files"
	if got := strings.Join(fields, ","); got != wantFields {
		t.Errorf("fileFields = %q, want %q", got, wantFields)
	}
	if got := strings.Join(providers, ","); got != "env,file" {
		t.Errorf("providers = %q, want %q", got, "env,file")
	}

	fields, providers, err = PrometheusConfigRefUsage("scrape_configs:\n- job_name: clean\n  relabel_configs:\n  - replacement: $1-${env:NODE_NAME}\n")
	if err != nil || len(fields) != 0 || len(providers) != 0 {
		t.Errorf("clean config = %v, %v, %v; want no usage", fields, providers, err)
	}
	if _, _, err := PrometheusConfigRefUsage("scrape_configs: ["); err == nil {
		t.Error("invalid config: want error")
	}
}
