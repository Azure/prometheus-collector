package configprocessing

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"prometheus-collector/otelcollector/test/utils"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

/*
 * With ksm-config setting auth_filter: true, kube-state-metrics must refuse unauthenticated
 * callers on both of its ports, keep its health probes working, and still be scraped by the
 * ama-metrics replicaset, which authenticates with the least-privilege ama-metrics-ksm-scraper token.
 */
var _ = Describe("kube-state-metrics auth_filter enabled through ksm-config", Ordered, Label(utils.ConfigProcessingKSMAuthFilter), func() {
	httpClient := &http.Client{Timeout: 10 * time.Second}
	var filterActiveSince time.Time

	statusOf := func(url string) (int, error) {
		resp, err := httpClient.Get(url)
		if err != nil {
			return 0, err
		}
		defer resp.Body.Close()
		return resp.StatusCode, nil
	}

	ksmPod := func() (corev1.Pod, error) {
		pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "app.kubernetes.io/name", "ama-metrics-ksm")
		if err != nil {
			return corev1.Pod{}, err
		}
		if len(pods) == 0 {
			return corev1.Pod{}, fmt.Errorf("no ama-metrics-ksm pods found")
		}
		return pods[0], nil
	}

	It("refuses unauthenticated requests to the metrics port", func() {
		Eventually(func() (int, error) {
			return statusOf("http://ama-metrics-ksm.kube-system.svc.cluster.local:8080/metrics")
		}, 10*time.Minute, 15*time.Second).Should(Equal(http.StatusUnauthorized))
		filterActiveSince = time.Now()
	})

	It("refuses unauthenticated requests to the telemetry port", func() {
		pod, err := ksmPod()
		Expect(err).NotTo(HaveOccurred())
		code, err := statusOf(fmt.Sprintf("http://%s:8081/metrics", pod.Status.PodIP))
		Expect(err).NotTo(HaveOccurred())
		Expect(code).To(Equal(http.StatusUnauthorized))
	})

	It("keeps the kube-state-metrics liveness and readiness endpoints open and the pod ready", func() {
		pod, err := ksmPod()
		Expect(err).NotTo(HaveOccurred())
		for _, probe := range []string{fmt.Sprintf("http://%s:8080/livez", pod.Status.PodIP), fmt.Sprintf("http://%s:8081/readyz", pod.Status.PodIP)} {
			code, err := statusOf(probe)
			Expect(err).NotTo(HaveOccurred())
			Expect(code).To(Equal(http.StatusOK), probe)
		}
		ready := false
		for _, condition := range pod.Status.Conditions {
			if condition.Type == corev1.PodReady && condition.Status == corev1.ConditionTrue {
				ready = true
			}
		}
		Expect(ready).To(BeTrue(), "ama-metrics-ksm pod should be Ready")
	})

	It("is still scraped successfully by the ama-metrics replicaset", func() {
		Eventually(func() error {
			return kubeStateTargetHealthySince(filterActiveSince)
		}, 10*time.Minute, 30*time.Second).Should(Succeed())
	})
})

/*
 * After auth_filter was enabled, setting auth_filter: false must reopen the kube-state-metrics
 * endpoints through a config reload (the documented way to turn the option off), without the
 * kube-state-metrics container restarting, and the replicaset must keep scraping it.
 */
var _ = Describe("kube-state-metrics auth_filter turned off through ksm-config", Ordered, Label(utils.ConfigProcessingKSMAuthFilterOff), func() {
	httpClient := &http.Client{Timeout: 10 * time.Second}
	var openSince time.Time

	It("serves unauthenticated requests again without restarting kube-state-metrics", func() {
		Eventually(func() (int, error) {
			resp, err := httpClient.Get("http://ama-metrics-ksm.kube-system.svc.cluster.local:8080/metrics")
			if err != nil {
				return 0, err
			}
			defer resp.Body.Close()
			return resp.StatusCode, nil
		}, 10*time.Minute, 15*time.Second).Should(Equal(http.StatusOK))
		openSince = time.Now()

		// The endpoint must have reopened through a reload of the same pod. A replacement pod
		// (rollout or recreation) or a container restart after the settings change would also
		// reopen it, so require exactly one pod that was created, and whose containers were
		// last started, before the settings ConfigMap was last modified. Restarts that happened
		// before the change do not affect the result.
		settings, err := K8sClient.CoreV1().ConfigMaps("kube-system").Get(context.TODO(), "ama-metrics-settings-configmap", metav1.GetOptions{})
		Expect(err).NotTo(HaveOccurred())
		changedAt := settings.CreationTimestamp.Time
		for _, entry := range settings.ManagedFields {
			if entry.Time != nil && entry.Time.Time.After(changedAt) {
				changedAt = entry.Time.Time
			}
		}

		pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "app.kubernetes.io/name", "ama-metrics-ksm")
		Expect(err).NotTo(HaveOccurred())
		Expect(pods).To(HaveLen(1), "expected exactly one ama-metrics-ksm pod")
		pod := pods[0]
		Expect(pod.CreationTimestamp.Time.Before(changedAt)).To(BeTrue(),
			"ama-metrics-ksm pod %s (uid %s) was created at %s, after the settings change at %s", pod.Name, pod.UID, pod.CreationTimestamp.Time, changedAt)
		Expect(pod.Status.ContainerStatuses).NotTo(BeEmpty())
		for _, status := range pod.Status.ContainerStatuses {
			Expect(status.State.Running).NotTo(BeNil(), "kube-state-metrics container %s is not running", status.Name)
			Expect(status.State.Running.StartedAt.Time.Before(changedAt)).To(BeTrue(),
				"kube-state-metrics container %s (restartCount %d) started at %s, after the settings change at %s",
				status.Name, status.RestartCount, status.State.Running.StartedAt.Time, changedAt)
		}
	})

	It("is still scraped successfully by the ama-metrics replicaset", func() {
		Eventually(func() error {
			return kubeStateTargetHealthySince(openSince)
		}, 10*time.Minute, 30*time.Second).Should(Succeed())
	})
})

// kubeStateTargetHealthySince checks that an ama-metrics replicaset pod has a healthy
// kube-state-metrics target that was scraped after the given time.
func kubeStateTargetHealthySince(since time.Time) error {
	pods, err := utils.GetPodsWithLabel(K8sClient, "kube-system", "rsName", "ama-metrics")
	if err != nil {
		return err
	}
	responses := make([]*utils.APIResponse, len(pods))
	if err := utils.QueryPromUIFromPods(K8sClient, Cfg, "kube-system", "rsName", "ama-metrics", "prometheus-collector", "/api/v1/targets", true, true, responses); err != nil {
		return err
	}
	for _, response := range responses {
		if response == nil {
			continue
		}
		var targets v1.TargetsResult
		if err := json.Unmarshal(response.Data, &targets); err != nil {
			return err
		}
		for _, target := range targets.Active {
			if target.ScrapePool != "kube-state-metrics" {
				continue
			}
			if target.Health != v1.HealthGood {
				return fmt.Errorf("kube-state-metrics target health %q, last error %q", target.Health, target.LastError)
			}
			if target.LastScrape.Before(since) {
				return fmt.Errorf("no kube-state-metrics scrape since %s (last scrape %s)", since, target.LastScrape)
			}
			return nil
		}
	}
	return fmt.Errorf("kube-state-metrics target not found on any ama-metrics replicaset pod")
}
