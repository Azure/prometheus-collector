package configprocessing

import (
	"context"
	"prometheus-collector/otelcollector/test/utils"
	"strings"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	_ "github.com/prometheus/prometheus/discovery/install" // Register service discovery implementations.
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

var _ = Describe("Customer alias and annotation transitions", Serial, func() {
	for _, variant := range []struct{ schema, label string }{
		{"v1", utils.ConfigProcessingCustomerTransitionsV1},
		{"v2", utils.ConfigProcessingCustomerTransitionsV2},
	} {
		schema := variant.schema
		It("changes and clears alias, then updates and removes annotation namespace selection in "+schema,
			Label(variant.label), func() {
				utils.RestoreSettingsAfterTransition()
				api, fallback := utils.TransitionAPI(), utils.TransitionCluster()
				includedNamespace := utils.ScenarioNamespace("ama-settings-included")
				excludedNamespace := utils.ScenarioNamespace("ama-settings-excluded")
				for _, phase := range []struct{ file, cluster, namespace string }{
					{"initial.yaml", "Customer_Config_POC", includedNamespace},
					{"alias-updated.yaml", "Customer_Config_Updated", includedNamespace},
					{"alias-cleared.yaml", fallback, includedNamespace},
					{"namespace-updated.yaml", fallback, excludedNamespace},
					{"namespace-invalid.yaml", fallback, ""},
					{"namespace-removed.yaml", fallback, ""},
				} {
					changed := utils.SettingsChanged("customer-transitions-"+schema, phase.file)
					started := utils.SettingsPhase("customer-transitions-"+schema, phase.file)
					since := time.Time{}
					if changed {
						since = started
					}
					if phase.file == "namespace-invalid.yaml" {
						expectInvalidAnnotationRegexReported(started)
					}
					utils.WaitForCollectorsSettled(since)
					Eventually(func() error {
						targets, err := utils.TransitionTargets()
						if err != nil {
							return err
						}
						return utils.ValidateTransitionTargets(targets, []string{
							"podMonitor/" + includedNamespace + "/settings-alias/0",
							"serviceMonitor/" + includedNamespace + "/settings-alias/0",
						}, "up", started)
					}, 8*time.Minute, 15*time.Second).Should(Succeed())
					for _, job := range []string{includedNamespace + "/settings-alias", "settings-monitor-target"} {
						utils.ExpectTransitionMetric(api, "weather_temperature", job, phase.cluster, "", started)
						utils.ExpectTransitionMetric(api, "up", job, phase.cluster, "", started)
					}
					utils.ExpectWindowsKubeProxy(api, phase.cluster, started)
					expected := annotationExpectation{}
					if phase.namespace != "" {
						expected = annotationExpectation{Regex: "^" + phase.namespace + "$", Namespaces: []string{phase.namespace}}
					}
					expectAnnotationNamespaces(api, phase.cluster, expected, started)
				}
			})
	}
})

// expectInvalidAnnotationRegexReported checks that an invalid annotation regex is reported after the
// normal fresh-process reload of both the collector and the config-reader.
func expectInvalidAnnotationRegexReported(started time.Time) {
	Eventually(func(g Gomega) {
		for _, source := range []struct{ label, container string }{
			{"ama-metrics", "prometheus-collector"}, {"ama-metrics-operator-targets", "config-reader"},
		} {
			pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "rsName", source.label)
			g.Expect(err).NotTo(HaveOccurred())
			for _, pod := range pods {
				startedAt := time.Time{}
				for _, status := range pod.Status.ContainerStatuses {
					if status.Name == source.container && status.Ready && status.State.Running != nil {
						startedAt = status.State.Running.StartedAt.Time
					}
				}
				g.Expect(startedAt.After(started)).To(BeTrue(),
					"%s/%s must reload through its normal fresh-process lifecycle", pod.Name, source.container)
				logs, err := K8sClient.CoreV1().Pods("kube-system").GetLogs(pod.Name, &corev1.PodLogOptions{
					Container: source.container, SinceTime: &metav1.Time{Time: started},
				}).DoRaw(context.Background())
				g.Expect(err).NotTo(HaveOccurred())
				g.Expect(strings.Contains(string(logs), "Invalid namespace regex for pod annotations: [")).To(BeTrue(),
					"%s/%s must report the invalid annotation regex", pod.Name, source.container)
			}
		}
	}, 8*time.Minute, 15*time.Second).Should(Succeed())
}

var _ = Describe("Credential reload and allowlist transitions, not valid-password rotation", Serial, func() {
	for _, variant := range []struct{ schema, label string }{
		{"v1", utils.ConfigProcessingSecretTransitionsV1},
		{"v2", utils.ConfigProcessingSecretTransitionsV2},
	} {
		schema := variant.schema
		Describe(schema, Ordered, Label(variant.label), func() {
			var api v1.API
			var cluster string
			namespace := utils.ScenarioNamespace("ama-settings-auth")
			jobs := []string{"podMonitor/" + namespace + "/settings-auth/0", "serviceMonitor/" + namespace + "/settings-auth/0"}
			metrics := []string{namespace + "/settings-auth", "settings-auth-target"}
			BeforeAll(func() {
				utils.RestoreSettingsAfterTransition()
				secret, err := K8sClient.CoreV1().Secrets(namespace).Get(context.Background(),
					"settings-auth-creds", metav1.GetOptions{})
				Expect(err).NotTo(HaveOccurred())
				original := secret.DeepCopy().Data
				DeferCleanup(func() { utils.ReplaceAuthSecret(original) })
				api, cluster = utils.TransitionAPI(), utils.TransitionCluster()
				AddReportEntry("true-credential-rotation", "deferred by user; only invalid-to-valid auth recovery is exercised")
			})
			It("reloads the dummy Secret from rejected credentials to authenticated fresh ingestion without a restart", func() {
				utils.WaitForCollectorsSettled(time.Time{})
				started, restarts := time.Now(), utils.CollectorRestarts()
				Eventually(func() error {
					return monitorTransitionState(jobs, "deliberately-invalid-test-user")
				},
					8*time.Minute, 15*time.Second).Should(Succeed())
				Eventually(func() error {
					targets, err := utils.TransitionTargets()
					if err != nil {
						return err
					}
					return utils.ValidateTransitionTargets(targets, jobs, "down", started)
				}, 8*time.Minute, 15*time.Second).Should(Succeed())
				expectAuthRecovered(api, cluster, jobs, metrics, utils.RecoverAuthSecret())
				Expect(utils.CollectorRestarts()).To(Equal(restarts), "Secret reload must not restart collectors, allocator or endpoint")
			})
		})
	}
})
