package utils_test

import (
	"strings"
	"testing"

	"github.com/onsi/gomega"
	"prometheus-collector/otelcollector/test/utils"
)

func TestScenarioFixtureNamespace(t *testing.T) {
	t.Setenv("SCENARIO_RUN_ID", "123e4567-e89b-12d3-a456-426614174000")
	name := "ama-settings-auth-123e4567e89b12d3a456426614174000"
	if got := utils.ScenarioNamespace("ama-settings-auth"); got != name {
		t.Fatalf("unexpected run-specific namespace %q", got)
	}
	gomega.RegisterTestingT(t)
	fixture := string(utils.TransitionFixture("shared", "auth-recovered.yaml"))
	if !strings.Contains(fixture, "namespace: "+name) {
		t.Fatalf("fixture uses the wrong namespace: %s", fixture)
	}
	targets := string(utils.TransitionFixture("shared", "auth-targets.yaml"))
	if !strings.Contains(targets, "namespace: "+name) || !strings.Contains(targets, "app: ama-settings-auth-target") {
		t.Fatal("fixture namespace or target label was changed incorrectly")
	}
	settings := string(utils.TransitionFixture("customer-transitions-v1", "initial.yaml"))
	if !strings.Contains(settings, "^"+utils.ScenarioNamespace("ama-settings-included")+"$") {
		t.Fatal("fixture annotation regex does not match the run-scoped namespace")
	}
	t.Setenv("SCENARIO_RUN_ID", "")
	if got := utils.ScenarioNamespace("ama-settings-auth"); got != "ama-settings-auth" {
		t.Fatalf("non-scenario namespace changed: %q", got)
	}
}
