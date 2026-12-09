// Copyright The OpenTelemetry Authors
// SPDX-License-Identifier: Apache-2.0

package watcher

import (
	"log/slog"
	"net/url"
	"testing"

	"github.com/prometheus/common/config"
	promconfig "github.com/prometheus/prometheus/config"
	"github.com/prometheus/prometheus/discovery"
	httpsd "github.com/prometheus/prometheus/discovery/http"
	"github.com/stretchr/testify/assert"
)

func newDenyOAuth2Watcher() *PrometheusCRWatcher {
	return &PrometheusCRWatcher{
		denyOAuth2ThroughSMs: true,
		logger:               slog.Default(),
	}
}

func oauth2ScrapeConfig(job string) *promconfig.ScrapeConfig {
	return &promconfig.ScrapeConfig{
		JobName: job,
		HTTPClientConfig: config.HTTPClientConfig{
			OAuth2: &config.OAuth2{
				ClientID:     "client",
				ClientSecret: "secret",
				TokenURL:     "http://token.example.svc/token",
			},
		},
	}
}

func httpSDWithOAuth2(job string) *promconfig.ScrapeConfig {
	u, _ := url.Parse("http://sd.example.svc/targets")
	return &promconfig.ScrapeConfig{
		JobName: job,
		ServiceDiscoveryConfigs: discovery.Configs{
			&httpsd.SDConfig{
				URL: u.String(),
				HTTPClientConfig: config.HTTPClientConfig{
					OAuth2: &config.OAuth2{
						ClientID: "client",
						TokenURL: "http://token.example.svc/token",
					},
				},
			},
		},
	}
}

// TestFilterScrapeConfigsDropsOAuth2 verifies that a scrape config with a
// scrape-level oauth2 block is dropped when the guard is on.
func TestFilterScrapeConfigsDropsOAuth2(t *testing.T) {
	tw := newDenyOAuth2Watcher()
	cfg := &promconfig.Config{ScrapeConfigs: []*promconfig.ScrapeConfig{oauth2ScrapeConfig("oauth2")}}

	tw.filterScrapeConfigs(cfg)
	assert.Empty(t, cfg.ScrapeConfigs)
}

// TestFilterScrapeConfigsDropsNestedOAuth2 verifies that an oauth2 block inside
// a service discovery config is also dropped.
func TestFilterScrapeConfigsDropsNestedOAuth2(t *testing.T) {
	tw := newDenyOAuth2Watcher()
	cfg := &promconfig.Config{ScrapeConfigs: []*promconfig.ScrapeConfig{httpSDWithOAuth2("nested")}}

	tw.filterScrapeConfigs(cfg)
	assert.Empty(t, cfg.ScrapeConfigs)
}

// TestFilterScrapeConfigsKeepsOAuth2WhenDisabled verifies the default
// behaviour is unchanged: with only the file-system guard on, oauth2 configs
// are kept.
func TestFilterScrapeConfigsKeepsOAuth2WhenDisabled(t *testing.T) {
	tw := newDenyFSWatcher()
	cfg := &promconfig.Config{ScrapeConfigs: []*promconfig.ScrapeConfig{oauth2ScrapeConfig("oauth2"), httpSDWithOAuth2("nested")}}

	tw.filterScrapeConfigs(cfg)
	assert.Len(t, cfg.ScrapeConfigs, 2)
}

// TestFilterScrapeConfigsOAuth2KeepsSafeConfigs verifies that configs without
// oauth2 are kept, including ones that reference files when only the oauth2
// guard is on.
func TestFilterScrapeConfigsOAuth2KeepsSafeConfigs(t *testing.T) {
	tw := newDenyOAuth2Watcher()
	cfg := &promconfig.Config{
		ScrapeConfigs: []*promconfig.ScrapeConfig{
			{JobName: "plain"},
			{
				JobName: "basic-auth",
				HTTPClientConfig: config.HTTPClientConfig{
					BasicAuth: &config.BasicAuth{Username: "u", Password: "p"},
				},
			},
			{
				JobName: "file-ref",
				HTTPClientConfig: config.HTTPClientConfig{
					Authorization: &config.Authorization{Type: "Bearer", CredentialsFile: "/path/to/token"},
				},
			},
			oauth2ScrapeConfig("oauth2"),
		},
	}

	tw.filterScrapeConfigs(cfg)
	assert.Len(t, cfg.ScrapeConfigs, 3)
	for _, sc := range cfg.ScrapeConfigs {
		assert.NotEqual(t, "oauth2", sc.JobName)
	}
}

// TestFilterScrapeConfigsBothGuards verifies both guards apply together.
func TestFilterScrapeConfigsBothGuards(t *testing.T) {
	tw := &PrometheusCRWatcher{
		denyFSAccessThroughSMs: true,
		denyOAuth2ThroughSMs:   true,
		logger:                 slog.Default(),
	}
	cfg := &promconfig.Config{
		ScrapeConfigs: []*promconfig.ScrapeConfig{
			{JobName: "plain"},
			{
				JobName: "file-ref",
				HTTPClientConfig: config.HTTPClientConfig{
					Authorization: &config.Authorization{Type: "Bearer", CredentialsFile: "/path/to/token"},
				},
			},
			oauth2ScrapeConfig("oauth2"),
			httpSDWithOAuth2("nested"),
		},
	}

	tw.filterScrapeConfigs(cfg)
	assert.Len(t, cfg.ScrapeConfigs, 1)
	assert.Equal(t, "plain", cfg.ScrapeConfigs[0].JobName)
}

// TestDeniedOAuth2Reason checks the reported reason for each shape.
func TestDeniedOAuth2Reason(t *testing.T) {
	assert.Equal(t, "", deniedOAuth2Reason(nil))
	assert.Equal(t, "", deniedOAuth2Reason(&promconfig.ScrapeConfig{JobName: "plain"}))
	assert.Equal(t, "oauth2", deniedOAuth2Reason(oauth2ScrapeConfig("oauth2")))
	assert.Contains(t, deniedOAuth2Reason(httpSDWithOAuth2("nested")), "oauth2")
}
