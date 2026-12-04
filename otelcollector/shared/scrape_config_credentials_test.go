package shared

import (
	"strings"
	"testing"

	"gopkg.in/yaml.v2"
)

func TestDropScrapeConfigsWithFileRefs(t *testing.T) {
	input := `scrape_configs:
- job_name: safe
  file_sd_configs:
  - files: [/etc/prometheus/targets.yaml]
- job_name: exposed
  bearer_token_file: /var/run/secrets/token
- job_name: certificate
  tls_config:
    cert_file: /var/run/secrets/cert
`

	filtered, dropped, err := DropScrapeConfigsWithFileRefs(input)
	if err != nil {
		t.Fatal(err)
	}
	if len(dropped) != 2 || !strings.Contains(dropped[0], "exposed") || !strings.Contains(dropped[1], "certificate") {
		t.Fatalf("dropped jobs = %v, want exposed and certificate", dropped)
	}

	var config map[interface{}]interface{}
	if err := yaml.Unmarshal([]byte(filtered), &config); err != nil {
		t.Fatal(err)
	}
	jobs, ok := config["scrape_configs"].([]interface{})
	if !ok || len(jobs) != 1 {
		t.Fatalf("filtered scrape_configs = %#v, want only the safe job", config["scrape_configs"])
	}
	job := jobs[0].(map[interface{}]interface{})
	if job["job_name"] != "safe" {
		t.Fatalf("remaining job_name = %v, want safe", job["job_name"])
	}
}

func TestDropScrapeConfigsWithFileRefsLeavesUnchangedConfig(t *testing.T) {
	input := "scrape_configs:\n- job_name: safe\n  static_configs: []\n"
	filtered, dropped, err := DropScrapeConfigsWithFileRefs(input)
	if err != nil {
		t.Fatal(err)
	}
	if filtered != input || len(dropped) != 0 {
		t.Fatalf("got (%q, %v), want original config and no dropped jobs", filtered, dropped)
	}
}

func TestDropScrapeConfigsWithFileRefsFailsClosedOnMalformedConfig(t *testing.T) {
	for name, input := range map[string]string{
		"invalid yaml":            "scrape_configs: [",
		"scrape_configs not list": "scrape_configs:\n  job_name: exposed\n  bearer_token_file: /var/run/secrets/token\n",
		"global not map":          "global: [scrape_failure_log_file]\n",
	} {
		t.Run(name, func(t *testing.T) {
			filtered, dropped, err := DropScrapeConfigsWithFileRefs(input)
			if err == nil || filtered != "" || len(dropped) != 0 {
				t.Fatalf("got (%q, %v, %v), want empty config, no dropped items, and an error", filtered, dropped, err)
			}
		})
	}
}

func TestDropScrapeConfigsWithFileRefsHeaderFiles(t *testing.T) {
	input := `scrape_configs:
- job_name: header-file
  http_headers:
    X-Token:
      files: [/var/run/secrets/token]
- job_name: header-inline
  http_headers:
    X-Tenant:
      values: [team-a]
- job_name: spoofed-name
  http_headers:
    a.file_sd_configs[0]:
      files: [/var/run/secrets/token]
`
	filtered, dropped, err := DropScrapeConfigsWithFileRefs(input)
	if err != nil {
		t.Fatal(err)
	}
	if len(dropped) != 2 || !strings.Contains(dropped[0], "header-file") || !strings.Contains(dropped[1], "spoofed-name") {
		t.Fatalf("dropped = %v, want header-file and spoofed-name", dropped)
	}
	assertJobNames(t, filtered, "header-inline")
}

func TestDropScrapeConfigsWithFileRefsTopLevelFileKeys(t *testing.T) {
	input := `global:
  scrape_interval: 30s
  scrape_failure_log_file: /tmp/failures.log
scrape_config_files:
- /etc/config/settings/prometheus/extra-jobs
scrape_configs:
- job_name: safe
  static_configs:
  - targets: [localhost:9090]
`
	filtered, dropped, err := DropScrapeConfigsWithFileRefs(input)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Join(dropped, ";") != "global.scrape_failure_log_file;scrape_config_files" {
		t.Fatalf("dropped = %v, want global.scrape_failure_log_file and scrape_config_files", dropped)
	}
	var config map[interface{}]interface{}
	if err := yaml.Unmarshal([]byte(filtered), &config); err != nil {
		t.Fatal(err)
	}
	if _, ok := config["scrape_config_files"]; ok {
		t.Fatal("scrape_config_files was kept")
	}
	global := config["global"].(map[interface{}]interface{})
	if global["scrape_interval"] != "30s" || global["scrape_failure_log_file"] != nil {
		t.Fatalf("global = %v, want scrape_interval kept and scrape_failure_log_file removed", global)
	}
	assertJobNames(t, filtered, "safe")
}

func TestDropScrapeConfigsWithFileRefsEmptyConfig(t *testing.T) {
	filtered, dropped, err := DropScrapeConfigsWithFileRefs("")
	if err != nil || filtered != "" || len(dropped) != 0 {
		t.Fatalf("got (%q, %v, %v), want empty config unchanged", filtered, dropped, err)
	}
}

func assertJobNames(t *testing.T, filtered string, want ...string) {
	t.Helper()
	var config map[interface{}]interface{}
	if err := yaml.Unmarshal([]byte(filtered), &config); err != nil {
		t.Fatal(err)
	}
	jobs, _ := config["scrape_configs"].([]interface{})
	var got []string
	for _, job := range jobs {
		got = append(got, job.(map[interface{}]interface{})["job_name"].(string))
	}
	if strings.Join(got, ",") != strings.Join(want, ",") {
		t.Fatalf("remaining jobs = %v, want %v", got, want)
	}
}
