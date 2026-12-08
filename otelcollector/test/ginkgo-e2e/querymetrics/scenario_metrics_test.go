package querymetrics

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"maps"
	"net"
	"net/http"
	"os"
	"regexp"
	"syscall"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"github.com/prometheus/common/model"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"

	// "github.com/prometheus/common/model"

	"prometheus-collector/otelcollector/test/utils"
)

const acnsDNSProbeCommand = `printf '%s' "$PROBE" > /tmp/probe.go; go build -o /tmp/probe /tmp/probe.go; /tmp/probe; : > /tmp/acns-ready; while [ ! -f /tmp/acns-stop ]; do sleep 15; [ -f /tmp/acns-stop ] || /tmp/probe; done`

func acnsCounterSnapshot(samples model.Vector, source string) map[model.Fingerprint]model.SampleValue {
	snapshot := make(map[model.Fingerprint]model.SampleValue, len(samples))
	for _, sample := range samples {
		if source == "" || string(sample.Metric["source"]) == source {
			snapshot[sample.Metric.Fingerprint()] = sample.Value
		}
	}
	return snapshot
}

func freshNodeSamples(g Gomega, client v1.API, metric, job, cluster string, started time.Time, requireUp bool) model.Vector {
	samples := utils.FreshSamples(g, client, utils.MetricQuery(metric, job, cluster), started)
	g.Expect(utils.ValidateMetricSamples(samples, metric, job, cluster, time.Now(), requireUp)).To(Succeed())
	return samples
}

func expectFreshNodeCoverage(g Gomega, samples model.Vector, pods []corev1.Pod, metric string) {
	for _, pod := range pods {
		g.Expect(pod.Spec.NodeName).NotTo(BeEmpty())
		found := false
		for _, sample := range samples {
			found = found || string(sample.Metric["instance"]) == pod.Spec.NodeName
		}
		g.Expect(found).To(BeTrue(), "Metric %s is missing for node %s", metric, pod.Spec.NodeName)
	}
}

var _ = Describe("Scenario cluster metrics", func() {
	var expectedCluster string
	BeforeEach(func() {
		expectedCluster = os.Getenv("EXPECTED_CLUSTER")
		if expectedCluster == "" {
			Skip("Requires a scenario")
		}
	})
	It("ingests the configured alias and only its admitted annotation namespace", Label("cluster-identity"), func() {
		Expect(expectedCluster).To(Equal("Customer_Config_POC"))
		started := time.Now()
		pods := fmt.Sprintf(`weather_temperature{job="kubernetes-pods",cluster=%q,kubernetes_pod_name="annotation-target"`, expectedCluster)
		included := pods + fmt.Sprintf(`,kubernetes_namespace=%q}`, utils.ScenarioNamespace("ama-settings-included"))
		excluded := pods + fmt.Sprintf(`,kubernetes_namespace=%q}`, utils.ScenarioNamespace("ama-settings-excluded"))
		Eventually(func(g Gomega) {
			g.Expect(utils.ValidateMetricSamples(utils.FreshSamples(g, PrometheusQueryClient, utils.MetricQuery("up", "kubelet", expectedCluster), started),
				"up", "kubelet", expectedCluster, time.Now(), true)).To(Succeed())
			g.Expect(utils.ValidateMetricSamples(utils.FreshSamples(g, PrometheusQueryClient, included, started),
				"weather_temperature", "kubernetes-pods", expectedCluster, time.Now(), false)).To(Succeed())
		}, 8*time.Minute, 15*time.Second).Should(Succeed())
		Consistently(func(g Gomega) {
			g.Expect(utils.FreshSamples(g, PrometheusQueryClient, excluded, started)).To(BeEmpty())
		}, 90*time.Second, 15*time.Second).Should(Succeed())
	})

	It("ingests only the configured KSM pod labels and namespace annotations", Label("ksm-allowlist"), func() {
		const job = "kube-state-metrics"
		started := time.Now()
		checks := []struct{ metric, match, allowed, denied string }{
			{"kube_pod_labels", `,pod="allowlist-probe"`, "label_app", "label_not_allowed"},
			{"kube_namespace_annotations", "", "annotation_settings_test", "annotation_not_allowed"},
		}
		Eventually(func(g Gomega) {
			for _, check := range checks {
				selector := fmt.Sprintf(`%s{job=%q,cluster=%q,namespace=%q%s}`,
					check.metric, job, expectedCluster, utils.ScenarioNamespace("candidate-ksm-allowlist"), check.match)
				samples := utils.FreshSamples(g, PrometheusQueryClient, selector, started)
				g.Expect(utils.ValidateMetricSamples(samples, check.metric, job, expectedCluster, time.Now(), false)).To(Succeed())
				for _, sample := range samples {
					g.Expect(sample.Metric[model.LabelName(check.allowed)]).To(Equal(model.LabelValue("included")))
					g.Expect(sample.Metric).NotTo(HaveKey(model.LabelName(check.denied)))
				}
			}
		}, 8*time.Minute, 15*time.Second).Should(Succeed())
	})

	DescribeTable("ingests fresh node ConfigMap external labels", Label(utils.ConfigProcessingSettingsNodeConfigMap),
		func(job string) {
			started := time.Now()
			Eventually(func(g Gomega) {
				samples := utils.FreshSamples(g, PrometheusQueryClient, utils.MetricQuery("up", job, expectedCluster), started)
				g.Expect(utils.ValidateMetricSamples(samples, "up", job, expectedCluster, time.Now(), true)).To(Succeed())
				for _, sample := range samples {
					g.Expect(sample.Metric["external_label_1"]).To(Equal(model.LabelValue("external_label_value")))
					g.Expect(sample.Metric["external_label_123"]).To(Equal(model.LabelValue("external_label_value")))
				}
			}, 8*time.Minute, 15*time.Second).Should(Succeed())
		},
		Entry("Linux", "node-configmap"),
		Entry("Windows", "windows-node-configmap", Label(utils.WindowsLabel)),
	)

	It("filters a non-minimal node exporter metric with the minimal ingestion profile", Label("mip-enabled"), func() {
		started := time.Now()
		upQuery := utils.FreshMetricQuery(utils.MetricQuery("up", "node", expectedCluster), started)
		Eventually(func(g Gomega) {
			warnings, result, err := utils.InstantQuery(PrometheusQueryClient, upQuery)
			g.Expect(err).NotTo(HaveOccurred())
			g.Expect(warnings).To(BeEmpty())
			samples, ok := result.(model.Vector)
			g.Expect(ok).To(BeTrue())
			g.Expect(utils.ValidateMetricSamples(samples, "up", "node", expectedCluster, time.Now(), true)).To(Succeed())
		}, 8*time.Minute, 15*time.Second).Should(Succeed())

		metric := "node_filefd_allocated"
		query := utils.FreshMetricQuery(utils.MetricQuery(metric, "node", expectedCluster), started)
		Consistently(func(g Gomega) {
			warnings, result, err := utils.InstantQuery(PrometheusQueryClient, query)
			g.Expect(err).NotTo(HaveOccurred())
			g.Expect(warnings).To(BeEmpty())
			samples, ok := result.(model.Vector)
			g.Expect(ok).To(BeTrue())
			g.Expect(samples).To(BeEmpty(), "non-minimal metric %s was ingested with MIP enabled", metric)
		}, 90*time.Second, 15*time.Second).Should(Succeed())
	})
	It("ingests fresh Windows exporter CPU, memory and container sentinels from every Windows collector node", Label(utils.WindowsLabel, "cluster-network"), func() {
		if os.Getenv("EXPECT_WINDOWS_EXPORTER") != "true" {
			Skip("Windows exporter is not enabled for this lane")
		}
		pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "dsName", "ama-metrics-win-node")
		Expect(err).NotTo(HaveOccurred())
		Expect(pods).NotTo(BeEmpty())
		started := time.Now()
		for _, metric := range []string{"windows_cpu_time_total", "windows_memory_available_bytes", "windows_container_cpu_usage_seconds_total"} {
			Eventually(func(g Gomega) {
				samples := freshNodeSamples(g, PrometheusQueryClient, metric, "windows-exporter", expectedCluster, started, false)
				expectFreshNodeCoverage(g, samples, pods, metric)
			}, 8*time.Minute, 15*time.Second).Should(Succeed())
		}
	})

	DescribeTable("ingests managed ACNS node and pod metrics after controlled DNS and forward traffic", func(cilium bool) {
		nodePods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "dsName", "ama-metrics-node")
		Expect(err).NotTo(HaveOccurred())
		Expect(nodePods).NotTo(BeEmpty(), "ACNS basic metrics require Linux collector nodes")
		podName, podNamespace := os.Getenv("SCENARIO_POD_NAME"), os.Getenv("SCENARIO_POD_NAMESPACE")
		podUID, probeImage := os.Getenv("SCENARIO_POD_UID"), os.Getenv("SCENARIO_PROBE_IMAGE")
		runID := os.Getenv("SCENARIO_RUN_ID")
		Expect(podName).NotTo(BeEmpty(), "workflow pod name is required for ACNS attribution")
		Expect(podNamespace).To(Equal("testkube"), "ACNS probe cleanup requires the TestKube namespace")
		Expect(podUID).NotTo(BeEmpty(), "workflow pod UID is required for ACNS probe cleanup")
		Expect(probeImage).NotTo(BeEmpty(), "workflow runner image is required for ACNS probing")
		Expect(runID).To(MatchRegexp(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`))

		client := &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{Proxy: nil}}
		nodeJob, nodeMetric := "networkobservability-retina", "networkobservability_forward_bytes"
		if cilium {
			nodeJob, nodeMetric = "networkobservability-cilium", "cilium_forward_bytes_total"
		}
		for _, target := range []struct {
			job, metric string
		}{
			{nodeJob, nodeMetric},
			{"networkobservability-hubble", "hubble_dns_queries_total"},
		} {
			query := utils.MetricQuery(target.metric, target.job, expectedCluster)
			source := ""
			var baseline map[model.Fingerprint]model.SampleValue
			started := time.Now()
			if target.job == nodeJob {
				baselineStarted := time.Now()
				Eventually(func(g Gomega) {
					notBefore := time.Now().Add(-time.Minute)
					if notBefore.Before(baselineStarted) {
						notBefore = baselineStarted
					}
					samples := utils.FreshSamples(g, PrometheusQueryClient, query, notBefore)
					g.Expect(samples).NotTo(BeEmpty(), "Metric %s is missing", target.metric)
					baseline = acnsCounterSnapshot(samples, "")
				}, 8*time.Minute, 15*time.Second).Should(Succeed())
				started = time.Now()
			} else {
				id := make([]byte, 8)
				_, err := rand.Read(id)
				Expect(err).NotTo(HaveOccurred())
				probeJob := "acns-dns-" + hex.EncodeToString(id)
				pattern := regexp.QuoteMeta(podNamespace+"/"+probeJob+"-") + ".*"
				selector := fmt.Sprintf(`%s{job=%q,cluster=%q,source=~%q}`,
					target.metric, target.job, expectedCluster, pattern)
				warnings, result, err := utils.InstantQuery(PrometheusQueryClient, selector)
				Expect(err).NotTo(HaveOccurred())
				Expect(warnings).To(BeEmpty())
				before, ok := result.(model.Vector)
				Expect(ok).To(BeTrue())
				Expect(before).To(BeEmpty(), "new ACNS DNS probe must not have existing metrics")

				zero, deadline, ttl, automount := int32(0), int64(1200), int32(900), false
				probeLabels := map[string]string{
					"ama-metrics.azure.com/scenario-run": runID,
					"ama-metrics.azure.com/acns-probe":   "dns",
				}
				podLabels := maps.Clone(probeLabels)
				podLabels["azure.workload.identity/use"] = "true"
				job := &batchv1.Job{
					ObjectMeta: metav1.ObjectMeta{
						Name: probeJob, Namespace: podNamespace, Labels: probeLabels,
						OwnerReferences: []metav1.OwnerReference{{
							APIVersion: "v1", Kind: "Pod", Name: podName, UID: types.UID(podUID),
						}},
					},
					Spec: batchv1.JobSpec{
						BackoffLimit: &zero, ActiveDeadlineSeconds: &deadline, TTLSecondsAfterFinished: &ttl,
						Template: corev1.PodTemplateSpec{
							ObjectMeta: metav1.ObjectMeta{Labels: podLabels},
							Spec: corev1.PodSpec{
								ServiceAccountName: "testkube-api-server-tests-job", AutomountServiceAccountToken: &automount,
								RestartPolicy: corev1.RestartPolicyNever,
								NodeSelector:  map[string]string{"kubernetes.io/os": "linux", "kubernetes.io/arch": "amd64"},
								Containers: []corev1.Container{{
									Name: "dns", Image: probeImage,
									Command: []string{"/bin/sh", "-ec", acnsDNSProbeCommand},
									ReadinessProbe: &corev1.Probe{
										ProbeHandler:  corev1.ProbeHandler{Exec: &corev1.ExecAction{Command: []string{"/bin/sh", "-c", "test -f /tmp/acns-ready"}}},
										PeriodSeconds: 2,
									},
									Env: []corev1.EnvVar{
										{Name: "GOTOOLCHAIN", Value: "local"},
										{Name: "GO111MODULE", Value: "off"},
										{Name: "GOPROXY", Value: "off"},
										{Name: "CGO_ENABLED", Value: "0"},
										{Name: "PROBE", Value: `package main
import ("fmt"; "net"; "os")
func main() {
	if _, err := net.LookupHost("prometheus-reference-service.default.svc.cluster.local"); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}`},
									},
								}},
							},
						},
					},
				}
				started = time.Now()
				var probePod string
				DeferCleanup(func() {
					if probePod == "" {
						return
					}
					_, stderr, err := utils.ExecCmd(K8sClient, Cfg, probePod, "dns", podNamespace,
						[]string{"/bin/sh", "-c", ": > /tmp/acns-stop"})
					Expect(err).NotTo(HaveOccurred(), "failed to stop ACNS DNS probe: %s", stderr)
					Eventually(func(g Gomega) {
						ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
						defer cancel()
						pod, err := K8sClient.CoreV1().Pods(podNamespace).Get(ctx, probePod, metav1.GetOptions{})
						g.Expect(err).NotTo(HaveOccurred())
						g.Expect(pod.Status.Phase).To(Equal(corev1.PodSucceeded), "ACNS DNS probe did not stop cleanly")
					}, 2*time.Minute, 5*time.Second).Should(Succeed())
				})
				ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
				created, err := K8sClient.BatchV1().Jobs(podNamespace).Create(ctx, job, metav1.CreateOptions{})
				cancel()
				Expect(err).NotTo(HaveOccurred())
				Eventually(func(g Gomega) {
					ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
					defer cancel()
					pods, err := K8sClient.CoreV1().Pods(podNamespace).List(ctx, metav1.ListOptions{
						LabelSelector: "batch.kubernetes.io/controller-uid=" + string(created.UID),
					})
					g.Expect(err).NotTo(HaveOccurred())
					g.Expect(pods.Items).To(HaveLen(1), "ACNS DNS job must own one probe pod")
					probePod = pods.Items[0].Name
				}, 8*time.Minute, 5*time.Second).Should(Succeed())
				Eventually(func(g Gomega) {
					ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
					defer cancel()
					pod, err := K8sClient.CoreV1().Pods(podNamespace).Get(ctx, probePod, metav1.GetOptions{})
					g.Expect(err).NotTo(HaveOccurred())
					ready := false
					for _, condition := range pod.Status.Conditions {
						ready = ready || (condition.Type == corev1.PodReady && condition.Status == corev1.ConditionTrue)
					}
					g.Expect(ready).To(BeTrue(), "ACNS DNS probe has not completed its lookup")
				}, 8*time.Minute, 5*time.Second).Should(Succeed())
				source = podNamespace + "/" + probePod
				query = fmt.Sprintf(`%s{job=%q,cluster=%q,source=%q}`,
					target.metric, target.job, expectedCluster, source)
			}
			Eventually(func(g Gomega) {
				if target.job == nodeJob {
					_, err := net.LookupHost("prometheus-reference-service.default.svc.cluster.local")
					g.Expect(err).NotTo(HaveOccurred())
					response, err := client.Get("http://prometheus-reference-service.default.svc.cluster.local:2112/metrics")
					requestFailure := "request_failed"
					if errors.Is(err, syscall.ECONNREFUSED) {
						requestFailure = "connection_refused"
					}
					g.Expect(err).NotTo(HaveOccurred(),
						"SCENARIO_ACNS expected=reference_service_ready actual=%s", requestFailure)
					g.Expect(response.StatusCode).To(Equal(http.StatusOK),
						"SCENARIO_ACNS expected=http_200 actual=http_%d", response.StatusCode)
					_, copyErr := io.Copy(io.Discard, response.Body)
					closeErr := response.Body.Close()
					g.Expect(copyErr).NotTo(HaveOccurred())
					g.Expect(closeErr).NotTo(HaveOccurred())
				}
				warnings, result, err := utils.InstantQuery(PrometheusQueryClient,
					utils.FreshMetricQuery(utils.MetricQuery("up", target.job, expectedCluster), started))
				g.Expect(err).NotTo(HaveOccurred())
				g.Expect(warnings).To(BeEmpty())
				samples, ok := result.(model.Vector)
				g.Expect(ok).To(BeTrue())
				g.Expect(utils.ValidateMetricSamples(samples, "up", target.job, expectedCluster, time.Now(), true)).To(Succeed())
				g.Expect(samples).NotTo(BeEmpty(),
					"SCENARIO_ACNS expected=fresh_up_samples actual=empty metric=up job=%s samples=%d baseline=%d",
					target.job, len(samples), len(baseline))
				warnings, result, err = utils.InstantQuery(PrometheusQueryClient,
					utils.FreshMetricQuery(query, started))
				g.Expect(err).NotTo(HaveOccurred())
				g.Expect(warnings).To(BeEmpty())
				samples, ok = result.(model.Vector)
				g.Expect(ok).To(BeTrue())
				g.Expect(utils.ValidateMetricSamples(samples, target.metric, target.job, expectedCluster, time.Now(), false)).To(Succeed())
				g.Expect(samples).NotTo(BeEmpty(),
					"SCENARIO_ACNS expected=fresh_metric_samples actual=empty metric=%s job=%s samples=%d baseline=%d",
					target.metric, target.job, len(samples), len(baseline))
				if target.job == nodeJob {
					expectFreshNodeCoverage(g, samples, nodePods, target.metric)
				}
				observedTraffic := false
				for fingerprint, value := range acnsCounterSnapshot(samples, source) {
					before, existed := baseline[fingerprint]
					observedTraffic = observedTraffic || (source != "" && value > 0) || (existed && value > before)
				}
				g.Expect(observedTraffic).To(BeTrue(),
					"SCENARIO_ACNS expected=positive_counter actual=%t metric=%s job=%s samples=%d baseline=%d",
					observedTraffic, target.metric, target.job, len(samples), len(baseline))
				fmt.Fprintf(GinkgoWriter, "Managed ACNS evidence: job=%s metric=%s source=%q freshSamples=%d positiveIncrease=%t\n",
					target.job, target.metric, source, len(samples), observedTraffic)
			}, 8*time.Minute, 15*time.Second).Should(Succeed())
		}
	},
		Entry("managed non-Cilium Retina", Label("managed-acns"), false),
		Entry("managed Cilium", Label("managed-acns-cilium"), true),
	)

	It("ingests node network counters after traffic through the selected AKS network profile", Label("network-profile"), func() {
		started := time.Now()
		baselines := map[string]map[string]model.SampleValue{}
		for _, metric := range []string{"node_network_receive_bytes_total", "node_network_transmit_bytes_total"} {
			warnings, result, err := utils.InstantQuery(PrometheusQueryClient, utils.MetricQuery(metric, "node", expectedCluster))
			Expect(err).NotTo(HaveOccurred())
			Expect(warnings).To(BeEmpty())
			samples, ok := result.(model.Vector)
			Expect(ok).To(BeTrue())
			Expect(samples).NotTo(BeEmpty(), "Metric %s is missing", metric)
			baselines[metric] = map[string]model.SampleValue{}
			for _, sample := range samples {
				key := string(sample.Metric["instance"]) + "/" + string(sample.Metric["device"])
				baselines[metric][key] = sample.Value
			}
		}

		client := &http.Client{Timeout: 15 * time.Second, Transport: &http.Transport{Proxy: nil}}
		for range 3 {
			_, err := net.LookupHost("prometheus-reference-service.default.svc.cluster.local")
			Expect(err).NotTo(HaveOccurred())
			response, err := client.Get("http://prometheus-reference-service.default.svc.cluster.local:2112/metrics")
			Expect(err).NotTo(HaveOccurred())
			Expect(response.StatusCode).To(Equal(http.StatusOK))
			_, copyErr := io.Copy(io.Discard, response.Body)
			closeErr := response.Body.Close()
			Expect(copyErr).NotTo(HaveOccurred())
			Expect(closeErr).NotTo(HaveOccurred())
		}

		for _, metric := range []string{"node_network_receive_bytes_total", "node_network_transmit_bytes_total"} {
			Eventually(func(g Gomega) {
				warnings, result, err := utils.InstantQuery(PrometheusQueryClient,
					utils.FreshMetricQuery(utils.MetricQuery(metric, "node", expectedCluster), started))
				g.Expect(err).NotTo(HaveOccurred())
				g.Expect(warnings).To(BeEmpty())
				samples, ok := result.(model.Vector)
				g.Expect(ok).To(BeTrue())
				g.Expect(utils.ValidateMetricSamples(samples, metric, "node", expectedCluster, time.Now(), false)).To(Succeed())
				increased := false
				for _, sample := range samples {
					key := string(sample.Metric["instance"]) + "/" + string(sample.Metric["device"])
					baseline, existed := baselines[metric][key]
					increased = increased || (existed && sample.Value > baseline)
				}
				g.Expect(increased).To(BeTrue(), "%s did not increase after DNS and service traffic", metric)
			}, 8*time.Minute, 15*time.Second).Should(Succeed())
		}
	})

	DescribeTable("has fresh healthy kubelet data from every collector node", Label("cluster-network"),
		func(controller string) {
			pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "dsName", controller)
			Expect(err).NotTo(HaveOccurred())
			Expect(pods).NotTo(BeEmpty())
			started := time.Now()
			Eventually(func(g Gomega) {
				samples := freshNodeSamples(g, PrometheusQueryClient, "up", "kubelet", expectedCluster, started, true)
				expectFreshNodeCoverage(g, samples, pods, "up")
			}, 8*time.Minute, 15*time.Second).Should(Succeed())
		},
		Entry("Linux", "ama-metrics-node"),
		Entry("Windows", "ama-metrics-win-node", Label(utils.WindowsLabel)),
	)
})

var _ = Describe("Scenario OTLP ingestion", Label("scenario-otlp", "otlp"), func() {
	It("ingests a fresh run-specific OTLP metric", func() {
		expectedCluster := os.Getenv("EXPECTED_CLUSTER")
		if expectedCluster == "" || os.Getenv("SCENARIO_RUN_ID") == "" {
			Skip("Requires a scenario")
		}
		id := make([]byte, 16)
		_, err := rand.Read(id)
		Expect(err).NotTo(HaveOccurred())
		marker := hex.EncodeToString(id)
		started := time.Now()
		client := &http.Client{Timeout: 10 * time.Second}
		Eventually(func(g Gomega) {
			g.Expect(utils.ProbeOTLP(client, "http://candidate-otlp.kube-system.svc:56681/v1/metrics",
				PrometheusQueryClient, expectedCluster, marker, started)).To(Succeed())
		}, 10*time.Minute, 15*time.Second).Should(Succeed())
	})
})
