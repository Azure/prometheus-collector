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
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"syscall"
	"testing"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"github.com/prometheus/client_golang/api"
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

func labelMetricQuery(metric, job, runID string) string {
	query := fmt.Sprintf(`%s{job=%q`, metric, job)
	if job == "prometheus-reference-service" && runID != "" {
		query += fmt.Sprintf(`,scenario_run=%q`, runID)
	}
	return query + "}"
}

func TestLabelMetricQuery(t *testing.T) {
	for _, test := range []struct {
		job, runID, want string
	}{
		{"prometheus-reference-service", "run-id", `up{job="prometheus-reference-service",scenario_run="run-id"}`},
		{"prometheus-reference-service", "", `up{job="prometheus-reference-service"}`},
		{"prometheus_ref_app", "run-id", `up{job="prometheus_ref_app"}`},
	} {
		if got := labelMetricQuery("up", test.job, test.runID); got != test.want {
			t.Errorf("query = %q, want %q", got, test.want)
		}
	}
}

func TestValidateMetricSamplesNamesMissing(t *testing.T) {
	err := utils.ValidateMetricSamples(nil, "networkobservability_forward_bytes", "networkobservability-retina", "cluster", time.Now(), false)
	if err == nil || err.Error() != "Metric networkobservability_forward_bytes is missing" {
		t.Fatalf("unexpected missing-metric error: %v", err)
	}
	err = utils.ValidateMetricSamples(model.Vector{nil}, "up", "node", "", time.Now(), false)
	if err == nil || strings.Contains(err.Error(), "is missing") {
		t.Fatalf("empty cluster reported as a missing metric: %v", err)
	}
}

func TestACNSDNSProbeCommand(t *testing.T) {
	shell, err := exec.LookPath("sh")
	if err != nil {
		t.Skip("sh is unavailable")
	}
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprintf("fail-repeat-%t", fail), func(t *testing.T) {
			dir := t.TempDir()
			fake := filepath.Join(dir, "fake.sh")
			calls := filepath.Join(dir, "calls")
			probe := "#!/bin/sh\nprintf 'lookup\\n' >> \"$CALLS\"\nif [ \"$FAIL_ON_REPEAT\" = true ] && [ \"$(wc -l < \"$CALLS\")\" -ge 2 ]; then exit 7; fi\n"
			if err := os.WriteFile(fake, []byte(probe), 0700); err != nil {
				t.Fatal(err)
			}
			script := strings.ReplaceAll(acnsDNSProbeCommand, "/tmp/", `"$PROBE_DIR"/`)
			script = `n=0; go() { cp "$FAKE" "$3"; chmod +x "$3"; }; sleep() { n=$((n+1)); [ "$n" -lt 3 ] || : > "$PROBE_DIR/acns-stop"; }; ` + script
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			cmd := exec.CommandContext(ctx, shell, "-ec", script)
			cmd.WaitDelay = time.Second
			cmd.Env = append(os.Environ(), "PROBE=ignored", "PROBE_DIR="+filepath.ToSlash(dir), "FAKE="+filepath.ToSlash(fake), "CALLS="+filepath.ToSlash(calls), fmt.Sprintf("FAIL_ON_REPEAT=%t", fail))
			output, err := cmd.CombinedOutput()
			if (err != nil) != fail {
				t.Fatalf("unexpected probe exit: %v: %s", err, output)
			}
			data, err := os.ReadFile(calls)
			if err != nil {
				t.Fatal(err)
			}
			want := 3
			if fail {
				want = 2
			}
			if got := strings.Count(string(data), "lookup\n"); got != want {
				t.Fatalf("got %d lookups, want %d", got, want)
			}
			if _, err := os.Stat(filepath.Join(dir, "acns-ready")); err != nil {
				t.Fatalf("probe was not ready after its first successful lookup: %v", err)
			}
		})
	}
}

func acnsCounterSnapshot(samples model.Vector, source string) map[model.Fingerprint]model.SampleValue {
	snapshot := make(map[model.Fingerprint]model.SampleValue, len(samples))
	for _, sample := range samples {
		if source == "" || string(sample.Metric["source"]) == source {
			snapshot[sample.Metric.Fingerprint()] = sample.Value
		}
	}
	return snapshot
}

func TestACNSCounterSnapshot(t *testing.T) {
	probe := &model.Sample{Metric: model.Metric{"source": "testkube/probe", "qtypes": "a"}, Value: 4}
	other := &model.Sample{Metric: model.Metric{"source": "testkube/other", "qtypes": "a"}, Value: 3}
	samples := model.Vector{probe, other}
	baseline := acnsCounterSnapshot(samples, "testkube/probe")
	other.Value = 10
	after := acnsCounterSnapshot(samples, "testkube/probe")
	if len(baseline) != 1 || len(after) != 1 || after[probe.Metric.Fingerprint()] != baseline[probe.Metric.Fingerprint()] {
		t.Fatal("unrelated pod traffic changed the probe snapshot")
	}
	probe.Value++
	after = acnsCounterSnapshot(samples, "testkube/probe")
	if after[probe.Metric.Fingerprint()] <= baseline[probe.Metric.Fingerprint()] {
		t.Fatal("probe traffic did not increase its counter")
	}
	if len(acnsCounterSnapshot(samples, "")) != 2 {
		t.Fatal("node counters must remain unfiltered")
	}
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

func TestFreshNodeCoverageReportsMissingMetric(t *testing.T) {
	pods := []corev1.Pod{
		{Spec: corev1.PodSpec{NodeName: "node-1"}},
		{Spec: corev1.PodSpec{NodeName: "node-2"}},
	}
	samples := model.Vector{&model.Sample{Metric: model.Metric{"instance": "node-1"}}}
	message := ""
	g := NewGomega(func(text string, _ ...int) { message = text })
	expectFreshNodeCoverage(g, samples, pods, "windows_cpu_time_total")
	if !strings.Contains(message, "Metric windows_cpu_time_total is missing for node node-2") {
		t.Fatalf("missing node metric not named: %s", message)
	}
	samples = append(samples, &model.Sample{Metric: model.Metric{"instance": "node-2"}})
	message = ""
	expectFreshNodeCoverage(g, samples, pods, "windows_cpu_time_total")
	if message != "" {
		t.Fatalf("complete node coverage failed: %s", message)
	}
}

func TestFreshNodeSamples(t *testing.T) {
	for _, test := range []struct {
		metric, job string
		requireUp   bool
	}{
		{"windows_cpu_time_total", "windows-exporter", false},
		{"up", "kubelet", true},
	} {
		t.Run(test.job, func(t *testing.T) {
			started := time.Now().Add(-time.Minute)
			sourceTime := started.Add(-time.Minute)
			selector := utils.MetricQuery(test.metric, test.job, "cluster")
			filter := fmt.Sprintf("timestamp(%s) >= %.3f", selector, float64(started.UnixMilli())/1000)
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				result := "[]"
				if !strings.Contains(r.FormValue("query"), filter) || !sourceTime.Before(started) {
					result = fmt.Sprintf(`[{"metric":{"__name__":%q,"job":%q,"cluster":"cluster","instance":"node"},"value":[%d,"1"]}]`,
						test.metric, test.job, time.Now().Unix())
				}
				fmt.Fprintf(w, `{"status":"success","data":{"resultType":"vector","result":%s}}`, result)
			}))
			defer server.Close()
			client, err := api.NewClient(api.Config{Address: server.URL})
			if err != nil {
				t.Fatal(err)
			}
			failed := false
			message := ""
			g := NewGomega(func(text string, _ ...int) {
				if !failed {
					message = text
				}
				failed = true
			})
			freshNodeSamples(g, v1.NewAPI(client), test.metric, test.job, "cluster", started, test.requireUp)
			if !failed {
				t.Fatal("a sample scraped before the test was accepted")
			}
			if !strings.Contains(message, "Metric "+test.metric+" is missing") {
				t.Fatalf("missing metric was not named: %s", message)
			}
			sourceTime = started.Add(time.Second)
			failed = false
			freshNodeSamples(g, v1.NewAPI(client), test.metric, test.job, "cluster", started, test.requireUp)
			if failed {
				t.Fatal("a sample scraped after the test started was rejected")
			}
		})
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
			utils.CheckMinimalProfile(g, PrometheusQueryClient, query, metric)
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

var _ = Describe("Query Metrics Test Suite", func() {

	DescribeTable("should return the expected results for specified Prometheus metrics in each job",
		func(job string, expectedMetrics []string) {
			for _, metric := range expectedMetrics {
				query := labelMetricQuery(metric, job, os.Getenv("SCENARIO_RUN_ID"))

				warnings, result, err := utils.InstantQuery(PrometheusQueryClient, query)
				Expect(err).NotTo(HaveOccurred())
				Expect(warnings).To(BeEmpty())

				vectorResult, ok := result.(model.Vector)
				Expect(ok).To(BeTrue(), "result should be of type model.Vector for metric %s", metric)
				Expect(vectorResult).NotTo(BeEmpty(), "Metric %s is missing", metric)

				found := false
				noClusterLabel := false
				noJobLabel := false
				noInstanceLabel := false
				for _, sample := range vectorResult {
					if string(sample.Metric["__name__"]) == metric {
						found = true
						break
					}
					if val, ok := sample.Metric["cluster"]; !ok || val == "" {
						noClusterLabel = true
						break
					}
					if val, ok := sample.Metric["job"]; !ok || val == "" {
						noJobLabel = true
						break
					}
					if val, ok := sample.Metric["instance"]; !ok || val == "" {
						noInstanceLabel = true
						break
					}
				}
				Expect(found).To(BeTrue(), fmt.Sprintf("Expected metric %q not found", metric))
				Expect(noClusterLabel).To(BeFalse(), fmt.Sprintf("Expected metric %q does not have cluster label", metric))
				Expect(noJobLabel).To(BeFalse(), fmt.Sprintf("Expected metric %q does not have job label", metric))
				Expect(noInstanceLabel).To(BeFalse(), fmt.Sprintf("Expected metric %q does not have instance label", metric))
			}
		},
		Entry("default job 'cadvisor'", "cadvisor", []string{
			"container_spec_cpu_period",
			"container_spec_cpu_quota",
			"container_cpu_usage_seconds_total",
			"container_memory_rss",
			"container_network_receive_bytes_total",
			"container_network_transmit_bytes_total",
			"container_network_receive_packets_total",
			"container_network_transmit_packets_total",
			"container_network_receive_packets_dropped_total",
			"container_network_transmit_packets_dropped_total",
			"container_fs_reads_total",
			"container_fs_writes_total",
			"container_fs_reads_bytes_total",
			"container_fs_writes_bytes_total",
			"container_memory_working_set_bytes",
			"container_memory_cache",
			"container_memory_swap",
			"container_cpu_cfs_throttled_periods_total",
			"container_cpu_cfs_periods_total",
			// "container_memory_usage_bytes",
			// "kubernetes_build_info",
		}),
		Entry("default job 'kubelet'", "kubelet", []string{
			// "kubelet_volume_stats_used_bytes",
			// "kubelet_volume_stats_used_bytes",
			"kubelet_node_name",
			"kubelet_running_pods",
			// "kubelet_running_pod_count",
			"kubelet_running_containers",
			// "kubelet_running_container_count",
			"volume_manager_total_volumes",
			// "kubelet_node_config_error",
			"kubelet_runtime_operations_total",
			// kubelet v1.36.5 creates this series only on a runtime error, so reimaged nodes lack it (fixed upstream in 1537ae18d0).
			// "kubelet_runtime_operations_errors_total",
			// "kubelet_runtime_operations_duration_seconds",
			"kubelet_runtime_operations_duration_seconds_bucket",
			"kubelet_runtime_operations_duration_seconds_sum",
			"kubelet_runtime_operations_duration_seconds_count",
			// "kubelet_pod_start_duration_seconds",
			"kubelet_pod_start_duration_seconds_bucket",
			"kubelet_pod_start_duration_seconds_sum",
			"kubelet_pod_start_duration_seconds_count",
			// "kubelet_pod_worker_duration_seconds",
			"kubelet_pod_worker_duration_seconds_bucket",
			"kubelet_pod_worker_duration_seconds_sum",
			"kubelet_pod_worker_duration_seconds_count",
			// "storage_operation_duration_seconds",
			"storage_operation_duration_seconds_bucket",
			"storage_operation_duration_seconds_sum",
			"storage_operation_duration_seconds_count",
			// "storage_operation_errors_total",
			// "kubelet_cgroup_manager_duration_seconds",
			"kubelet_cgroup_manager_duration_seconds_bucket",
			"kubelet_cgroup_manager_duration_seconds_sum",
			"kubelet_cgroup_manager_duration_seconds_count",
			// "kubelet_pleg_relist_duration_seconds",
			"kubelet_pleg_relist_duration_seconds_bucket",
			// "kubelet_pleg_relist_duration_sum",
			"kubelet_pleg_relist_duration_seconds_count",
			// "kubelet_pleg_relist_interval_seconds",
			"kubelet_pleg_relist_interval_seconds_bucket",
			"kubelet_pleg_relist_interval_seconds_sum",
			"kubelet_pleg_relist_interval_seconds_count",
			"rest_client_requests_total",
			// "rest_client_request_duration_seconds",
			"rest_client_request_duration_seconds_bucket",
			"rest_client_request_duration_seconds_sum",
			"rest_client_request_duration_seconds_count",
			"process_resident_memory_bytes",
			"process_cpu_seconds_total",
			"go_goroutines",
			// "kubelet_volume_stats_capacity_bytes",
			// "kubelet_volume_stats_available_bytes",
			// "kubelet_volume_stats_inodes_used",
			// "kubelet_volume_stats_inodes",
			"kubernetes_build_info",
		}),
		Entry("job 'nodeexporter' (job=node)", "node", []string{
			"node_cpu_seconds_total",
			"node_memory_MemAvailable_bytes",
			"node_memory_Buffers_bytes",
			"node_memory_Cached_bytes",
			"node_memory_MemFree_bytes",
			"node_memory_Slab_bytes",
			"node_memory_MemTotal_bytes",
			// "node_netstat_Tcp_RetransSegs",
			// "node_netstat_Tcp_OutSegs",
			// "node_netstat_TcpExt_TCPSynRetrans",
			"node_load1",
			"node_load5",
			"node_load15",
			"node_disk_read_bytes_total",
			"node_disk_written_bytes_total",
			"node_disk_io_time_seconds_total",
			"node_filesystem_size_bytes",
			"node_filesystem_avail_bytes",
			"node_filesystem_readonly",
			"node_network_receive_bytes_total",
			"node_network_transmit_bytes_total",
			"node_vmstat_pgmajfault",
			"node_network_receive_drop_total",
			"node_network_transmit_drop_total",
			"node_disk_io_time_weighted_seconds_total",
			"node_exporter_build_info",
			"node_time_seconds",
			"node_uname_info",
		}),
		Entry("job 'kube-state-metrics' (job=kube-state-metrics)", "kube-state-metrics", []string{
			// "kube_job_status_succeeded",
			// "kube_job_spec_completions",
			"kube_daemonset_status_desired_number_scheduled",
			"kube_daemonset_status_number_ready",
			"kube_deployment_status_replicas_ready",
			"kube_pod_container_status_last_terminated_reason",
			// "kube_pod_container_status_waiting_reason",
			"kube_pod_container_status_restarts_total",
			"kube_node_status_allocatable",
			"kube_pod_owner",
			"kube_pod_container_resource_requests",
			"kube_pod_status_phase",
			"kube_pod_container_resource_limits",
			"kube_replicaset_owner",
			// "kube_resourcequota",
			"kube_namespace_status_phase",
			"kube_node_status_capacity",
			"kube_node_info",
			"kube_pod_info",
			"kube_deployment_spec_replicas",
			"kube_deployment_status_replicas_available",
			"kube_deployment_status_replicas_updated",
			// "kube_statefulset_status_replicas_ready",
			// "kube_statefulset_status_replicas",
			// "kube_statefulset_status_replicas_updated",
			// "kube_job_status_start_time",
			// "kube_job_status_active",
			// "kube_job_failed",
			// "kube_horizontalpodautoscaler_status_desired_replicas",
			// "kube_horizontalpodautoscaler_status_current_replicas",
			// "kube_horizontalpodautoscaler_spec_min_replicas",
			// "kube_horizontalpodautoscaler_spec_max_replicas",
			// "kubernetes_build_info",
			"kube_node_status_condition",
			// "kube_node_spec_taint",
			"kube_pod_container_info",
			"kube_pod_status_ready",
			"kube_pod_status_scheduled",
			"kube_node_spec_unschedulable",
			// Only emitted when the cluster has statefulsets/PVs; uncomment if the e2e cluster gets them.
			// "kube_statefulset_metadata_generation",
			// "kube_statefulset_status_observed_generation",
			// "kube_persistentvolumeclaim_access_mode",
			// "kube_persistentvolumeclaim_labels",
			// "kube_persistentvolume_status_phase",
		}),
		Entry("prometheus-reference-app", "prometheus_ref_app", []string{
			"myapp_measurements_total",
			"myapp_temperature",
			"myapp_rainfall",
			"empty_dimension_rainfall",
			"max_dimension_rainfall",
			"upperGaugeFqyOtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYephoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNtEVHczWymZEGRx_UbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywsXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwfftgzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer",
			"myapp_temperature_summary",
			"myapp_temperature_summary_count",
			"myapp_temperature_summary_sum",
			"myapp_rainfall_summary",
			"myapp_rainfall_summary_count",
			"myapp_rainfall_summary_sum",
			"upperSummaryyOtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNrEVHc_WymZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywsXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwffthzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer",
			"upperSummaryyOtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNrEVHc_WymZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywsXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwffthzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer_count",
			"upperSummaryyOtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNrEVHc_WymZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywsXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwffthzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer_sum",
			"max_dimension_rainfall_summary",
			"max_dimension_rainfall_summary_count",
			"max_dimension_rainfall_summary_sum",
			"empty_dimension_summary",
			"empty_dimension_summary_count",
			"empty_dimension_summary_sum",
			"myapp_temperature_histogram_bucket",
			"myapp_temperature_histogram_count",
			"myapp_temperature_histogram_sum",
			"myapp_rainfall_histogram_bucket",
			"myapp_rainfall_histogram_count",
			"myapp_rainfall_histogram_sum",
			"upperHistogramtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNtEVHczWy_ZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywtrXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwfftkzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer_bucket",
			"upperHistogramtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNtEVHczWy_ZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywtrXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwfftkzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer_count",
			"upperHistogramtBTnstaUDVyHTkqkQOTOSbCMUzpBtykcaoOYgphoAVbYzWvBMWHGnCEApFYGwUzayYWTegbAQomgbabGBpgzXZNtEVHczWy_ZEGRxFUbzNVZvvhQutrDYcNDKwRErwUxKuJYxGCEywtrXAvJGCufsEGzDUCmBPfPpcboHdHNjvmdEdtvVZzMTPyfCFwfftkzHSzoBkQSJJZxPUkyzpknfbfwbdUnZftFYqyBzmrbdQfmnMOBcer_sum",
			"max_dimension_rainfall_histogram_bucket",
			"max_dimension_rainfall_histogram_count",
			"max_dimension_rainfall_histogram_sum",
			"empty_dimension_histogram_bucket",
			"empty_dimension_histogram_count",
			"empty_dimension_histogram_sum",
			"untyped_metric",
			"request_processing_seconds_count",
			"request_processing_seconds_sum",
		}),
	)

	DescribeTable("should return the expected labels for specified metrics in each job",
		func(job string, metric string, labels map[string]string) {
			query := fmt.Sprintf("%s{job=\"%s\"}", metric, job)

			warnings, result, err := utils.InstantQuery(PrometheusQueryClient, query)
			Expect(err).NotTo(HaveOccurred())
			Expect(warnings).To(BeEmpty())

			vectorResult, ok := result.(model.Vector)
			Expect(ok).To(BeTrue(), "result should be of type model.Vector for metric %s", metric)
			Expect(vectorResult).NotTo(BeEmpty(), "Metric %s is missing", metric)

			for _, sample := range vectorResult {
				for label, expectedValue := range labels {
					val, ok := sample.Metric[model.LabelName(label)]
					Expect(ok).To(BeTrue(), fmt.Sprintf("Expected label %q not found in metric %q for the job %s", label, metric, job))
					Expect(string(val)).To(MatchRegexp(expectedValue), fmt.Sprintf("Label %q in metric %q for job %s has unexpected value: %s", label, metric, job, val))
				}
			}
		},
		Entry("Relabeling with dollar signs", "prometheus_ref_app", "up", map[string]string{
			"double_dollar_sign": "prometheus-reference-app", // Legacy backwards compatibility for $$1 when single $ was not supported
			"single_dollar_sign": "prometheus-reference-app",
		}),
		Entry("Relabeling with $NODE_NAME and $NODE_IP", "node-configmap", "up", map[string]string{
			"node_name_single_dollar_sign": ".+", // Node Name and IP env var substitution is only for daemonset
			"node_ip_single_dollar_sign":   "\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}",
			"node_name_double_dollar_sign": ".+",                                        // Legacy backwards compatibility for $$NODE_NAME when single $ was not supported
			"node_ip_double_dollar_sign":   "\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}", // Legacy backwards compatibility for $$NODE_IP when single $ was not supported
		}, Label(utils.LinuxDaemonsetCustomConfig)),
		Entry("Relabeling with dollar signs & external labels for PodMonitor", "default/referenceapp", "up", map[string]string{
			"double_dollar_sign": "\\$1",                     // PodMonitor does not have the legacy backwards compatibility for $$1
			"single_dollar_sign": "prometheus-reference-app", // $1 does work for PodMonitor
			"external_label_1":   "external_label_value",
			"external_label_123": "external_label_value",
		}),
		Entry("Relabeling with dollar signs & external labels for ServiceMonitor", "prometheus-reference-service", "up", map[string]string{
			"double_dollar_sign": "\\$1",                     // ServiceMonitor does not have the legacy backwards compatibility for $$1
			"single_dollar_sign": "prometheus-reference-app", // $1 does work for ServiceMonitor
			"external_label_1":   "external_label_value",
			"external_label_123": "external_label_value",
		}),
		Entry("External labels are applied from ReplicaSet Configmap", "prometheus_ref_app", "up", map[string]string{
			"external_label_1":   "external_label_value",
			"external_label_123": "external_label_value",
		}),
		Entry("External labels are applied from DaemonSet Configmap", "node-configmap", "up", map[string]string{
			"external_label_1":   "external_label_value",
			"external_label_123": "external_label_value",
		}, Label(utils.LinuxDaemonsetCustomConfig)),
		Entry("External labels are applied from Windows DaemonSet Configmap", "windows-node-configmap", "up", map[string]string{
			"external_label_1":   "external_label_value",
			"external_label_123": "external_label_value",
		}, Label(utils.WindowsLabel)),
	)

	Context("When querying metrics", func() {
		DescribeTable("should return the expected results for up=1 for all jobs",
			func(jobs []string) {
				for _, job := range jobs {
					// Run the query for the job
					warnings, result, err := utils.InstantQuery(PrometheusQueryClient, fmt.Sprintf("up{job=\"%s\"} == 1", job))
					Expect(err).NotTo(HaveOccurred(), "failed to execute query for job %s", job)

					// Ensure there are no warnings
					Expect(warnings).To(BeEmpty(), "warnings should be empty for job %s", job)

					// Ensure there is at least one result
					vectorResult, ok := result.(model.Vector)
					Expect(ok).To(BeTrue(), "result should be of type model.Vector for job %s", job)
					Expect(vectorResult).NotTo(BeEmpty(), "result should not be empty for job %s", job)

					// Ensure that all results have the 'up' metric with a value of 1
					for _, sample := range vectorResult {
						Expect(string(sample.Metric["__name__"])).To(Equal("up"), "metric name should be 'up' for job %s", job)
						Expect(sample.Value.String()).To(Equal("1"), "metric value should be '1' for job %s", job)
					}
				}
			},
			Entry("AKS jobs", []string{"kubelet", "cadvisor", "kube-state-metrics", "node", "networkobservability-retina"}, Label(utils.RetinaLabel)),
			Entry("Arc jobs", []string{"kubelet", "cadvisor", "kube-state-metrics", "node"}, Label(utils.ArcExtensionLabel)),
		)

		It("should return the expected results for OTLP data-quality validation metrics", Label(utils.OTLPLabel), func() {
			metrics := []string{
				"otlpapp.intcounter.total",
				"otlpapp.floatcounter.total",
				"otlpapp.intgauge",
				"otlpapp.floatgauge",
				"otlpapp.intupdowncounter",
				"otlpapp.floatupdowncounter",
				"otlpapp.intexponentialhistogram",
				"otlpapp.floatexponentialhistogram",
				"otlpapp.intexplicithistogram",
				"otlpapp.floatexplicithistogram",
			}

			for _, metric := range metrics {
				query := fmt.Sprintf("{\"%s\"}", metric)

				warnings, result, err := utils.InstantQuery(PrometheusQueryClient, query)
				Expect(err).NotTo(HaveOccurred())
				Expect(warnings).To(BeEmpty())

				vectorResult, ok := result.(model.Vector)
				Expect(ok).To(BeTrue(), "result should be of type model.Vector for metric %s", metric)
				Expect(vectorResult).NotTo(BeEmpty(), "Metric %s is missing", metric)

				labelName := "temporality"
				deltaLabelFound := false
				cumulativeLabelFound := false
				for _, sample := range vectorResult {
					val, ok := sample.Metric[model.LabelName(labelName)]
					if !ok {
						Expect(ok).To(BeTrue(), fmt.Sprintf("Expected label %q not found in metric %q", labelName, metric))
					}
					if string(val) == "delta" {
						deltaLabelFound = true
					} else if string(val) == "cumulative" {
						cumulativeLabelFound = true
					}

					_, ok = sample.Metric[model.LabelName("cluster")]
					Expect(ok).To(BeTrue(), fmt.Sprintf("Expected label %q not found in metric %q", "cluster", metric))
				}

				Expect(deltaLabelFound).To(BeTrue(), fmt.Sprintf("Expected metric %q to have a sample with delta temporality label", metric))
				Expect(cumulativeLabelFound).To(BeTrue(), fmt.Sprintf("Expected metric %q to have a sample with cumulative temporality label", metric))
			}
		})

	})
})
