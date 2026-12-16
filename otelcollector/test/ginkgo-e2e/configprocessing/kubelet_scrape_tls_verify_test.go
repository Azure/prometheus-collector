package configprocessing

import (
	"context"
	"encoding/json"
	"fmt"
	"prometheus-collector/otelcollector/test/utils"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	v1 "github.com/prometheus/client_golang/api/prometheus/v1"
	"github.com/prometheus/prometheus/config"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

/*
 * kubelet_scrape_tls_verify = true (applied by ama-metrics-settings-configmap-kubelet-scrape-tls-verify.yaml).
 *
 * With the setting enabled, every default kubelet/cadvisor scrape job must verify the kubelet serving certificate
 * against the cluster CA (insecure_skip_verify: false). Whether the scrape then succeeds depends on the node:
 *   - nodes with kubelet serving certificate rotation (label kubernetes.azure.com/kubelet-serving-ca=cluster) serve a
 *     cluster-CA-signed certificate with the node IP, so the kubelet/cadvisor targets must be up;
 *   - nodes without rotation serve a self-signed certificate, so the targets must fail closed with an x509 error.
 *
 * Scenarios covered (one spec each; a spec is skipped, not passed, when the cluster has no node of that kind):
 *   - Linux DaemonSet (ama-metrics-node) on amd64 nodes: kubelet + cadvisor jobs
 *   - Linux DaemonSet (ama-metrics-node) on arm64 nodes: kubelet + cadvisor jobs
 *   - Windows DaemonSet (ama-metrics-win-node): kubelet job (the Windows DaemonSet has no cadvisor job)
 *   - ReplicaSet (ama-metrics): kubelet/cadvisor jobs that discover all nodes (Linux and Windows)
 *   - Nodes without kubelet serving certificate rotation: targets fail closed
 */

const (
	kubeletServingCALabel   = "kubernetes.azure.com/kubelet-serving-ca"
	kubeletServingCAValue   = "cluster"
	kubeletScrapeClusterCA  = "/var/run/secrets/kubernetes.io/serviceaccount/ca.crt"
	kubeletScrapeNodeSDName = "__meta_kubernetes_node_name"
)

var kubeletScrapeJobs = []string{"kubelet", "cadvisor"}

type kubeletScrapePod struct {
	name     string
	nodeName string
	isLinux  bool
	arch     string
	rotation bool
}

func (p kubeletScrapePod) String() string {
	return fmt.Sprintf("%s (node %s, linux=%t, arch=%s, rotation=%t)", p.name, p.nodeName, p.isLinux, p.arch, p.rotation)
}

type kubeletScrapeNode struct {
	isLinux  bool
	arch     string
	rotation bool
}

func getKubeletScrapeNodes() (map[string]kubeletScrapeNode, error) {
	nodes, err := K8sClient.CoreV1().Nodes().List(context.TODO(), metav1.ListOptions{})
	if err != nil {
		return nil, err
	}
	result := map[string]kubeletScrapeNode{}
	for _, node := range nodes.Items {
		result[node.Name] = kubeletScrapeNode{
			isLinux:  node.Labels["kubernetes.io/os"] != "windows",
			arch:     node.Labels["kubernetes.io/arch"],
			rotation: node.Labels[kubeletServingCALabel] == kubeletServingCAValue,
		}
	}
	return result, nil
}

func getKubeletScrapePods(labelKey, labelValue string, keep func(kubeletScrapePod) bool) ([]kubeletScrapePod, error) {
	nodes, err := getKubeletScrapeNodes()
	if err != nil {
		return nil, err
	}
	// List pods directly rather than using utils.GetPodsWithLabel, which returns an error when no pod matches: an
	// empty selection (e.g. no Windows DaemonSet pods on a Linux-only cluster) must lead to a Skip, not a failure.
	pods, err := K8sClient.CoreV1().Pods("kube-system").List(context.TODO(), metav1.ListOptions{
		LabelSelector: labelKey + "=" + labelValue,
	})
	if err != nil {
		return nil, err
	}
	result := []kubeletScrapePod{}
	for _, pod := range pods.Items {
		node, ok := nodes[pod.Spec.NodeName]
		if !ok {
			continue
		}
		p := kubeletScrapePod{name: pod.Name, nodeName: pod.Spec.NodeName, isLinux: node.isLinux, arch: node.arch, rotation: node.rotation}
		if keep(p) {
			result = append(result, p)
		}
	}
	return result, nil
}

func queryKubeletScrapePod(p kubeletScrapePod, path string) (utils.APIResponse, error) {
	var response utils.APIResponse
	var command []string
	if p.isLinux {
		command = []string{"sh", "-c", fmt.Sprintf("curl \"http://localhost:9090%s\"", path)}
	} else {
		command = []string{"powershell", "-c", fmt.Sprintf("(curl \"http://localhost:9090%s\" -UseBasicParsing).Content", path)}
	}
	stdout, _, err := utils.ExecCmd(K8sClient, Cfg, p.name, "prometheus-collector", "kube-system", command)
	if err != nil {
		return response, err
	}
	if stdout == "" {
		return response, fmt.Errorf("empty response for %s from %s", path, p)
	}
	if err := json.Unmarshal([]byte(stdout), &response); err != nil {
		return response, fmt.Errorf("failed to unmarshal %s from %s: %s", path, p, err.Error())
	}
	if response.Status != "success" {
		return response, fmt.Errorf("query %s on %s failed: %s", path, p, stdout)
	}
	return response, nil
}

// kubeletScrapeJobsOnPod returns the kubelet/cadvisor scrape jobs configured on the pod's Prometheus receiver.
func kubeletScrapeJobsOnPod(p kubeletScrapePod) (map[string]*config.ScrapeConfig, error) {
	response, err := queryKubeletScrapePod(p, "/api/v1/status/config")
	if err != nil {
		return nil, err
	}
	var configResult v1.ConfigResult
	if err := json.Unmarshal([]byte(response.Data), &configResult); err != nil {
		return nil, err
	}
	promConfig, err := config.Load(configResult.YAML, nil)
	if err != nil {
		return nil, err
	}
	jobs := map[string]*config.ScrapeConfig{}
	for _, sc := range promConfig.ScrapeConfigs {
		for _, jobName := range kubeletScrapeJobs {
			if sc.JobName == jobName {
				jobs[jobName] = sc
			}
		}
	}
	return jobs, nil
}

func kubeletScrapeTargetsOnPod(p kubeletScrapePod, jobs map[string]*config.ScrapeConfig) ([]v1.ActiveTarget, error) {
	response, err := queryKubeletScrapePod(p, "/api/v1/targets")
	if err != nil {
		return nil, err
	}
	var targetsResult v1.TargetsResult
	if err := json.Unmarshal([]byte(response.Data), &targetsResult); err != nil {
		return nil, err
	}
	result := []v1.ActiveTarget{}
	for _, target := range targetsResult.Active {
		if _, ok := jobs[target.ScrapePool]; ok {
			result = append(result, target)
		}
	}
	return result, nil
}

// expectVerifiedJobs checks that every kubelet/cadvisor job on the pod verifies the kubelet serving certificate
// against the cluster CA, and that each required job is present.
func expectVerifiedJobs(g Gomega, p kubeletScrapePod, jobs map[string]*config.ScrapeConfig, requiredJobs []string) {
	for _, jobName := range requiredJobs {
		g.Expect(jobs).To(HaveKey(jobName), "expected job %s on %s", jobName, p)
	}
	for jobName, job := range jobs {
		g.Expect(job.HTTPClientConfig.TLSConfig.InsecureSkipVerify).To(BeFalse(), "job %s on %s should verify the kubelet serving certificate", jobName, p)
		g.Expect(job.HTTPClientConfig.TLSConfig.CAFile).To(Equal(kubeletScrapeClusterCA), "job %s on %s should verify against the cluster CA", jobName, p)
	}
}

func expectTargetUp(g Gomega, p kubeletScrapePod, target v1.ActiveTarget) {
	GinkgoWriter.Printf("[KubeletScrapeTLSVerify] %s: %s %s health=%s lastError=%q\n", p, target.ScrapePool, target.ScrapeURL, target.Health, target.LastError)
	g.Expect(target.Health).To(Equal(v1.HealthGood), "%s target %s on %s should be up with certificate verification enabled, lastError: %s", target.ScrapePool, target.ScrapeURL, p, target.LastError)
}

func expectTargetFailsClosed(g Gomega, p kubeletScrapePod, target v1.ActiveTarget) {
	GinkgoWriter.Printf("[KubeletScrapeTLSVerify] %s: %s %s health=%s lastError=%q\n", p, target.ScrapePool, target.ScrapeURL, target.Health, target.LastError)
	g.Expect(target.Health).To(Equal(v1.HealthBad), "%s target %s on %s (no kubelet serving certificate rotation) should fail certificate verification", target.ScrapePool, target.ScrapeURL, p)
	g.Expect(target.LastError).To(ContainSubstring("x509"), "%s target %s on %s should fail with a certificate error", target.ScrapePool, target.ScrapeURL, p)
}

// checkDaemonSetPods verifies the node-local kubelet/cadvisor jobs on each DaemonSet pod. Targets must be up when the
// node has kubelet serving certificate rotation and must fail closed otherwise.
func checkDaemonSetPods(pods []kubeletScrapePod, requiredJobs []string) {
	for _, p := range pods {
		p := p
		Eventually(func(g Gomega) {
			jobs, err := kubeletScrapeJobsOnPod(p)
			g.Expect(err).NotTo(HaveOccurred())
			expectVerifiedJobs(g, p, jobs, requiredJobs)

			targets, err := kubeletScrapeTargetsOnPod(p, jobs)
			g.Expect(err).NotTo(HaveOccurred())
			for jobName := range jobs {
				found := false
				for _, target := range targets {
					if target.ScrapePool != jobName {
						continue
					}
					found = true
					if p.rotation {
						expectTargetUp(g, p, target)
					} else {
						expectTargetFailsClosed(g, p, target)
					}
				}
				g.Expect(found).To(BeTrue(), "expected an active %s target on %s", jobName, p)
			}
		}, 10*time.Minute, 30*time.Second).Should(Succeed())
	}
}

var _ = Describe("kubelet_scrape_tls_verify setting", Label(utils.ConfigProcessingKubeletScrapeTLSVerify), func() {
	It("verifies the kubelet serving certificate for the kubelet and cadvisor jobs on the Linux DaemonSet on amd64 nodes", func() {
		pods, err := getKubeletScrapePods("dsName", "ama-metrics-node", func(p kubeletScrapePod) bool {
			return p.isLinux && p.arch == "amd64" && p.rotation
		})
		Expect(err).NotTo(HaveOccurred())
		if len(pods) == 0 {
			Skip("no ama-metrics-node pod on a Linux amd64 node with kubelet serving certificate rotation")
		}
		checkDaemonSetPods(pods, kubeletScrapeJobs)
	})

	It("verifies the kubelet serving certificate for the kubelet and cadvisor jobs on the Linux DaemonSet on arm64 nodes", func() {
		pods, err := getKubeletScrapePods("dsName", "ama-metrics-node", func(p kubeletScrapePod) bool {
			return p.isLinux && p.arch == "arm64" && p.rotation
		})
		Expect(err).NotTo(HaveOccurred())
		if len(pods) == 0 {
			Skip("no ama-metrics-node pod on a Linux arm64 node with kubelet serving certificate rotation")
		}
		checkDaemonSetPods(pods, kubeletScrapeJobs)
	})

	It("verifies the kubelet serving certificate for the kubelet job on the Windows DaemonSet", func() {
		pods, err := getKubeletScrapePods("dsName", "ama-metrics-win-node", func(p kubeletScrapePod) bool {
			return !p.isLinux && p.rotation
		})
		Expect(err).NotTo(HaveOccurred())
		if len(pods) == 0 {
			Skip("no ama-metrics-win-node pod on a Windows node with kubelet serving certificate rotation")
		}
		// The Windows DaemonSet scrapes the node-local kubelet only; it has no cadvisor job.
		checkDaemonSetPods(pods, []string{"kubelet"})
	})

	It("verifies the kubelet serving certificate for the kubelet and cadvisor jobs on the ReplicaSet", func() {
		nodes, err := getKubeletScrapeNodes()
		Expect(err).NotTo(HaveOccurred())
		pods, err := getKubeletScrapePods("rsName", "ama-metrics", func(p kubeletScrapePod) bool { return true })
		Expect(err).NotTo(HaveOccurred())
		Expect(pods).NotTo(BeEmpty(), "expected ama-metrics replicaset pods")

		jobsFound := 0
		Eventually(func(g Gomega) {
			// configuredJobs: kubelet/cadvisor jobs configured on any ReplicaSet pod.
			// checkedJobs: jobs with at least one target on a known node whose scrape outcome was checked.
			configuredJobs := map[string]bool{}
			checkedJobs := map[string]bool{}
			for _, p := range pods {
				jobs, err := kubeletScrapeJobsOnPod(p)
				g.Expect(err).NotTo(HaveOccurred())
				expectVerifiedJobs(g, p, jobs, nil)
				for jobName := range jobs {
					configuredJobs[jobName] = true
				}

				targets, err := kubeletScrapeTargetsOnPod(p, jobs)
				g.Expect(err).NotTo(HaveOccurred())
				for _, target := range targets {
					node, ok := nodes[target.DiscoveredLabels[kubeletScrapeNodeSDName]]
					if !ok {
						continue
					}
					if node.rotation {
						expectTargetUp(g, p, target)
					} else {
						expectTargetFailsClosed(g, p, target)
					}
					checkedJobs[target.ScrapePool] = true
				}
			}
			// Every configured job must have had at least one target checked across all ReplicaSet pods, so the spec
			// cannot pass when discovery returns no targets or no target's node can be resolved.
			for jobName := range configuredJobs {
				g.Expect(checkedJobs).To(HaveKey(jobName), "expected at least one %s target on a known node to be checked across the ama-metrics replicaset pods", jobName)
			}
			jobsFound = len(configuredJobs)
		}, 10*time.Minute, 30*time.Second).Should(Succeed())

		if jobsFound == 0 {
			Skip("the ama-metrics replicaset has no kubelet or cadvisor job in this mode (node-local jobs run on the DaemonSets)")
		}
	})

	It("fails closed for kubelet and cadvisor targets on nodes without kubelet serving certificate rotation", func() {
		noRotation := func(p kubeletScrapePod) bool { return !p.rotation }
		linuxPods, err := getKubeletScrapePods("dsName", "ama-metrics-node", noRotation)
		Expect(err).NotTo(HaveOccurred())
		windowsPods, err := getKubeletScrapePods("dsName", "ama-metrics-win-node", noRotation)
		Expect(err).NotTo(HaveOccurred())
		if len(linuxPods) == 0 && len(windowsPods) == 0 {
			Skip("every node with an ama-metrics DaemonSet pod has kubelet serving certificate rotation (" + kubeletServingCALabel + "=" + kubeletServingCAValue + ")")
		}
		checkDaemonSetPods(linuxPods, kubeletScrapeJobs)
		checkDaemonSetPods(windowsPods, []string{"kubelet"})
	})
})
