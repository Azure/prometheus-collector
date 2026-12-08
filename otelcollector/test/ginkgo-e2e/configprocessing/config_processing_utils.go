package configprocessing

import (
	"context"
	"encoding/json"
	"fmt"
	"reflect"
	"slices"
	"strings"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	promv1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"github.com/prometheus/prometheus/config"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"prometheus-collector/otelcollector/test/utils"
)

// pollUntilPasses retries a DescribeTable body until its assertions pass; the harness has already restarted collectors.
func pollUntilPasses(body any) any {
	fn := reflect.ValueOf(body)
	return reflect.MakeFunc(fn.Type(), func(args []reflect.Value) []reflect.Value {
		Eventually(func() error {
			return InterceptGomegaFailure(func() { fn.Call(args) })
		}, 5*time.Minute, 10*time.Second).Should(Succeed())
		return nil
	}).Interface()
}

func collectorScrapeConfigs(check func([]*config.ScrapeConfig) error) error {
	responses, err := utils.QueryCollectorPromUI("/api/v1/status/config")
	if err != nil {
		return err
	}
	for _, response := range responses {
		var data promv1.ConfigResult
		if err := json.Unmarshal(response.Data, &data); err != nil {
			return err
		}
		configs, err := utils.ParseScrapeJobs[*config.ScrapeConfig](data.YAML)
		if err != nil {
			return err
		}
		if err := check(configs); err != nil {
			return fmt.Errorf("pod %s: %w", response.PodName, err)
		}
	}
	return nil
}

func monitorTransitionState(jobs []string, username string) error {
	return collectorScrapeConfigs(func(configs []*config.ScrapeConfig) error {
		for _, expected := range jobs {
			found := false
			for _, job := range configs {
				if job.JobName != expected {
					continue
				}
				found = true
				if job.HTTPClientConfig.BasicAuth == nil || job.HTTPClientConfig.BasicAuth.Username != username {
					return fmt.Errorf("unexpected dummy username for %s", expected)
				}
			}
			if !found {
				return fmt.Errorf("missing expected monitor job %s", expected)
			}
		}
		return nil
	})
}

type annotationExpectation struct {
	Regex      string
	Namespaces []string
}

func expectMonitorJobs(allowed, denied []string) {
	check := func() error {
		return collectorScrapeConfigs(func(configs []*config.ScrapeConfig) error {
			found := func(prefix string) bool {
				return slices.ContainsFunc(configs, func(job *config.ScrapeConfig) bool {
					return strings.HasPrefix(job.JobName, prefix+"/")
				})
			}
			for _, prefix := range allowed {
				if !found(prefix) {
					return fmt.Errorf("allowed control %s was not reconciled", prefix)
				}
			}
			for _, prefix := range denied {
				if found(prefix) {
					return fmt.Errorf("disallowed monitor %s was generated", prefix)
				}
			}
			return nil
		})
	}
	Eventually(check, 5*time.Minute, 15*time.Second).Should(Succeed())
	Consistently(check, time.Minute, 15*time.Second).Should(Succeed())
}

func expectAuthRecovered(api promv1.API, cluster string, jobs, metrics []string, after time.Time) {
	Eventually(func() error { return monitorTransitionState(jobs, "admin") },
		8*time.Minute, 15*time.Second).Should(Succeed())
	Eventually(func() error {
		targets, err := utils.TransitionTargets()
		if err != nil {
			return err
		}
		return utils.ValidateTransitionTargets(targets, jobs, "up", after)
	}, 8*time.Minute, 15*time.Second).Should(Succeed())
	for _, job := range metrics {
		utils.ExpectTransitionMetric(api, "my_metric", job, cluster, "", after)
	}
}

func expectAnnotationNamespaces(api promv1.API, cluster string, expected annotationExpectation, after time.Time) {
	checkTargets := func() error {
		for _, control := range []struct {
			namespace, name string
			annotated       bool
		}{
			{"ama-settings-included", "unannotated-target", false},
			{"ama-settings-included-similar", "annotation-target", true},
		} {
			namespace := utils.ScenarioNamespace(control.namespace)
			ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
			pod, err := K8sClient.CoreV1().Pods(namespace).Get(ctx, control.name, metav1.GetOptions{})
			cancel()
			if err != nil {
				return fmt.Errorf("annotation control %s/%s: %w", namespace, control.name, err)
			}
			ready := false
			for _, condition := range pod.Status.Conditions {
				ready = ready || (condition.Type == corev1.PodReady && condition.Status == corev1.ConditionTrue)
			}
			if pod.Status.Phase != corev1.PodRunning || pod.Status.PodIP == "" || !ready {
				return fmt.Errorf("annotation control %s/%s is not ready", pod.Namespace, pod.Name)
			}
			scrape, exists := pod.Annotations["prometheus.io/scrape"]
			if (!control.annotated && exists) || (control.annotated && (scrape != "true" ||
				pod.Annotations["prometheus.io/port"] != "2112" || pod.Annotations["prometheus.io/path"] != "/metrics")) {
				return fmt.Errorf("annotation control %s/%s has unexpected scrape annotations", pod.Namespace, pod.Name)
			}
		}
		if err := collectorScrapeConfigs(func(jobs []*config.ScrapeConfig) error {
			for _, job := range jobs {
				if job.JobName != "kubernetes-pods" {
					continue
				}
				if expected.Regex == "" {
					return fmt.Errorf("removed annotation job remains configured")
				}
				for _, rule := range job.RelabelConfigs {
					if rule.Action == "keep" && len(rule.SourceLabels) == 1 &&
						rule.SourceLabels[0] == "__meta_kubernetes_namespace" && rule.Regex.String() == expected.Regex {
						return nil
					}
				}
				return fmt.Errorf("annotation namespace selector has not converged")
			}
			if expected.Regex != "" {
				return fmt.Errorf("admitted annotation job missing from config")
			}
			return nil
		}); err != nil {
			return err
		}
		targets, err := utils.TransitionTargets()
		if err != nil {
			return err
		}
		return utils.ValidateAnnotationTargets(targets, expected.Namespaces, after)
	}
	Eventually(checkTargets, 8*time.Minute, 15*time.Second).Should(Succeed())
	after = time.Now()
	AddReportEntry("annotation-observation-start", after.UTC().Format(time.RFC3339Nano))
	check := func(g Gomega) {
		g.Expect(checkTargets()).To(Succeed())
		for _, namespace := range []string{utils.ScenarioNamespace("ama-settings-included"),
			utils.ScenarioNamespace("ama-settings-excluded"), utils.ScenarioNamespace("ama-settings-included-similar")} {
			selector := fmt.Sprintf("weather_temperature{job=%q,cluster=%q,kubernetes_namespace=%q,kubernetes_pod_name=%q}",
				"kubernetes-pods", cluster, namespace, "annotation-target")
			samples := utils.FreshSamples(g, api, selector, after)
			if slices.Contains(expected.Namespaces, namespace) {
				g.Expect(utils.ValidateMetricSamples(samples, "weather_temperature", "kubernetes-pods", cluster, time.Now(), false)).To(Succeed())
			} else {
				g.Expect(samples).To(BeEmpty(), "excluded annotation namespace %s still ingests new samples", namespace)
			}
		}
		g.Expect(utils.FreshSamples(g, api, fmt.Sprintf("weather_temperature{job=%q,cluster=%q,kubernetes_pod_name=%q}",
			"kubernetes-pods", cluster, "unannotated-target"), after)).To(BeEmpty(), "unannotated negative control ingests new samples")
	}
	Eventually(check, 8*time.Minute, 15*time.Second).Should(Succeed())
	Consistently(check, time.Minute, 15*time.Second).Should(Succeed())
}
