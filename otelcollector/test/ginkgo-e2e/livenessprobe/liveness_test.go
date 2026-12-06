package livenessprobe

import (
	"context"
	"fmt"
	"prometheus-collector/otelcollector/test/utils"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
)

const (
	otelTerminationMessage    = "OpenTelemetryCollector is not running"
	metricsTerminationMessage = "Metrics Extension is not running (configuration exists)"
	mdsdTerminationMessage    = "mdsd not running (configuration exists)"
	windowsConfigMessage      = "Config Map Updated or DCR/DCE updated since agent started"
	// A fresh Windows container waits initialDelaySeconds=300, then 3x60s probe failures, then a slow restart.
	windowsRestartTimeout = int64(600)
	// A fresh Linux container waits initialDelaySeconds=120, then 3x15s probe failures before restarting.
	linuxRestartTimeout = int64(240)
	// Run 134630: a Ready collector starts the TokenConfig inotify watch ~40s later, just before writing the
	// start-time file; an earlier append is never seen. The sleep covers inotifywait establishing its watch.
	linuxTokenConfigUpdate = "until [ -s /opt/microsoft/liveness/azmon-container-start-time ]; do sleep 1; done; sleep 2; " +
		"echo ' ' >> /etc/mdsd.d/config-cache/metricsextension/TokenConfig.json"
)

// All events that restart the replicaset pods need to be run sequentially to not conflict.
var _ = Describe("When replicaset prometheus-collector container liveness probe detects that", Ordered, func() {
	// Check restarts for each process not running.
	DescribeTable("the process", Ordered,
		func(namespace, labelName, labelValue, containerName, terminatedMessage, processName string, timeout int64) {
			restartCommand := []string{
				"sh",
				"-c",
				fmt.Sprintf("kill -9 $(ps ax | grep \"%s\" | fgrep -v grep | awk '{ print $1 }')", processName),
			}
			err := utils.CheckLivenessProbeRestartForProcess(K8sClient, Cfg, labelName, labelValue, namespace, containerName, terminatedMessage, processName, restartCommand, timeout)
			Expect(err).NotTo(HaveOccurred())

			// Wait for all processes in pod to start up before running any other tests
			time.Sleep(120 * time.Second)
		},
		Entry("otelcollector is not running, the container should restart", "kube-system", "rsName", "ama-metrics", "prometheus-collector",
			otelTerminationMessage, "otelcollector", linuxRestartTimeout,
		),
		Entry("MetricsExtension is not running, the container should restart", "kube-system", "rsName", "ama-metrics", "prometheus-collector",
			metricsTerminationMessage, "MetricsExtension", linuxRestartTimeout,
		),
		Entry("mdsd is not running, the container should restart", "kube-system", "rsName", "ama-metrics", "prometheus-collector",
			mdsdTerminationMessage, "mdsd -a -A -e", linuxRestartTimeout, Label(utils.MDSDLabel),
		),
	)

	Specify("the ama-metrics-prometheus-config configmap has updated, the container should restart", func() {
		changed := time.Now()
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "rsName", "ama-metrics", 120, "prometheus-collector",
			"inotifyoutput.txt has been updated - config changed", func(ctx context.Context) error {
				return utils.GetAndUpdateConfigMap(ctx, K8sClient, "ama-metrics-prometheus-config", "kube-system")
			},
		)
		Expect(err).NotTo(HaveOccurred())
		// config-reader also reloads and rotates the client TLS Secret; its reprojection restarts the collector again.
		utils.WaitForReplicaSetSettled(changed)
	})

	Specify("the TokenConfig.json file has updated from mdsd, the container should restart", Label(utils.MDSDLabel), func() {
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "rsName", "ama-metrics", 180, "prometheus-collector",
			"inotifyoutput-mdsd-config.txt has been updated - mdsd config changed", func(ctx context.Context) error {
				return utils.GetAndUpdateTokenConfig(ctx, K8sClient, Cfg, "kube-system", "rsName", "ama-metrics", "prometheus-collector", []string{"bash", "-c", linuxTokenConfigUpdate})
			},
		)
		Expect(err).NotTo(HaveOccurred())
		// The next suite queries replicas immediately. Zero cutoff: config-reader doesn't reload for TokenConfig.
		utils.WaitForReplicaSetSettled(time.Time{})
	})
})

var _ = Describe("When the daemonset prometheus-collector container liveness probe detects that", Ordered, func() {
	DescribeTable("the process", Ordered,
		func(namespace, labelName, labelValue, containerName, terminatedMessage, processName string, timeout int64) {
			restartCommand := []string{"sh", "-c", fmt.Sprintf("kill -9 $(ps ax | grep \"%s\" | fgrep -v grep | awk '{ print $1 }')", processName)}
			err := utils.CheckLivenessProbeRestartForProcess(K8sClient, Cfg, labelName, labelValue, namespace, containerName, terminatedMessage, processName, restartCommand, timeout)
			Expect(err).NotTo(HaveOccurred())

			// Wait for all processes in pod to start up before running any other tests
			time.Sleep(180 * time.Second)
		},
		Entry("otelcollector is not running, the container should restart", "kube-system", "dsName", "ama-metrics-node", "prometheus-collector",
			otelTerminationMessage, "otelcollector", int64(180), FlakeAttempts(2),
		),
		Entry("MetricsExtension is not running, the container should restart", "kube-system", "dsName", "ama-metrics-node", "prometheus-collector",
			metricsTerminationMessage, "MetricsExtension", int64(180), FlakeAttempts(2),
		),
		Entry("mdsd is not running, the container should restart", "kube-system", "dsName", "ama-metrics-node", "prometheus-collector",
			mdsdTerminationMessage, "mdsd -a -A -e", int64(180), FlakeAttempts(2), Label(utils.MDSDLabel),
		),
	)

	It("the ama-metrics-config-node configmap has updated, the container should restart", Label(utils.LinuxDaemonsetCustomConfig), func() {
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "dsName", "ama-metrics-node", 180, "prometheus-collector",
			"inotifyoutput.txt has been updated - config changed", func(ctx context.Context) error {
				return utils.GetAndUpdateConfigMap(ctx, K8sClient, "ama-metrics-prometheus-config-node", "kube-system")
			},
		)
		Expect(err).NotTo(HaveOccurred())
		time.Sleep(180 * time.Second)
	})

	Specify("the TokenConfig.json file has updated from mdsd, the container should restart", Label(utils.MDSDLabel), func() {
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "dsName", "ama-metrics-node", 180, "prometheus-collector",
			"inotifyoutput-mdsd-config.txt has been updated - mdsd config changed", func(ctx context.Context) error {
				return utils.GetAndUpdateTokenConfig(ctx, K8sClient, Cfg, "kube-system", "dsName", "ama-metrics-node", "prometheus-collector", []string{"bash", "-c", linuxTokenConfigUpdate})
			},
		)
		Expect(err).NotTo(HaveOccurred())
	})
})

var _ = Describe("When the windows prometheus-collector container liveness probe detects that", Ordered, Label(utils.WindowsLabel), func() {
	DescribeTable("the process", Ordered,
		func(namespace, labelName, labelValue, containerName, terminatedMessage, processName string, timeout int64) {
			restartCommand := []string{"powershell", fmt.Sprintf("get-process \"%s\" | stop-process", processName)}
			err := utils.CheckLivenessProbeRestartForProcess(K8sClient, Cfg, labelName, labelValue, namespace, containerName, terminatedMessage, processName, restartCommand, timeout)
			Expect(err).NotTo(HaveOccurred())

			// Wait for all processes in pod to start up before running any other tests
			time.Sleep(240 * time.Second)
		},
		Entry("otelcollector is not running, the container should restart", "kube-system", "dsName", "ama-metrics-win-node", "prometheus-collector",
			otelTerminationMessage, "otelcollector", windowsRestartTimeout, FlakeAttempts(2),
		),
		Entry("MetricsExtension is not running, the container should restart", "kube-system", "dsName", "ama-metrics-win-node", "prometheus-collector",
			metricsTerminationMessage, "MetricsExtension.Native", windowsRestartTimeout, FlakeAttempts(2),
		),
		Entry("mdsd is not running, the container should restart", "kube-system", "dsName", "ama-metrics-win-node", "prometheus-collector",
			mdsdTerminationMessage, "MonAgentLauncher", windowsRestartTimeout, FlakeAttempts(2), Label(utils.MDSDLabel),
		),
	)

	It("the prometheus config for the windows daemonset has updated, the container should restart", func() {
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "dsName", "ama-metrics-win-node", windowsRestartTimeout, "prometheus-collector",
			windowsConfigMessage, func(ctx context.Context) error {
				return utils.GetAndUpdateConfigMap(ctx, K8sClient, "ama-metrics-prometheus-config-node-windows", "kube-system")
			},
		)
		Expect(err).NotTo(HaveOccurred())
		utils.WaitForWindowsSettled(time.Time{})
	})

	Specify("the TokenConfig.json file has updated from mdsd, the container should restart", Label(utils.MDSDLabel), func() {
		err := utils.WatchForPodRestart(K8sClient, "kube-system", "dsName", "ama-metrics-win-node", windowsRestartTimeout, "prometheus-collector",
			windowsConfigMessage, func(ctx context.Context) error {
				return utils.GetAndUpdateTokenConfig(ctx, K8sClient, Cfg, "kube-system", "dsName", "ama-metrics-win-node", "prometheus-collector", []string{"powershell", "-Command", "echo ' ' >> C:\\opt\\genevamonitoringagent\\datadirectory\\mcs\\metricsextension\\TokenConfig.json"})
			},
		)
		Expect(err).NotTo(HaveOccurred())
		// Run 134665: prometheusui started 3s after this spec and hit a Windows collector mid-restart.
		utils.WaitForWindowsSettled(time.Time{})
	})
})
