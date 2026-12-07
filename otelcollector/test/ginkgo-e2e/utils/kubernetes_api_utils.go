package utils

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"github.com/ghodss/yaml"
	"github.com/google/uuid"
	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"io"
	corev1 "k8s.io/api/core/v1"
	rbacv1 "k8s.io/api/rbac/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/util/httpstream"
	"k8s.io/apimachinery/pkg/version"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/rest"
	"k8s.io/client-go/tools/remotecommand"
	"maps"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

/*
 * Checks that the logs of all containers in all pods with the given label do not contain any errors.
 * Also returns an error if there are no pods that exist with the given label.
 */
func CheckContainerLogsForErrors(clientset *kubernetes.Clientset, namespace, labelName, labelValue string) error {
	// Get all pods with the given label
	pods, err := GetPodsWithLabel(clientset, namespace, labelName, labelValue)
	if err != nil {
		return err
	}

	// Check the logs of each container in each pod for errors
	for _, pod := range pods {
		for _, container := range pod.Spec.Containers {
			logs, err := getContainerLogs(clientset, pod.Namespace, pod.Name, container.Name)
			if err != nil {
				return err
			}

			if strings.Contains(logs, "error") || strings.Contains(logs, "Error") {
				// Get the exact log line of the error
				for _, line := range strings.Split(logs, "\n") {

					if strings.Contains(line, "error") || strings.Contains(line, "Error") {

						// Exclude known error lines that are transient
						shouldExcludeLine := false
						for _, lineToExclude := range LogLineErrorsToExclude {
							if strings.Contains(line, lineToExclude) {
								shouldExcludeLine = true
								break
							}
						}
						if shouldExcludeLine {
							continue
						}

						return fmt.Errorf("Logs for container %s in pod %s contain errors:\n %s", container.Name, pod.Name, line)
					}
				}
			}
		}
	}
	return nil
}

/*
 * Checks that the logs of all containers in all pods with the given label contain a key=value statement.
 * The match is whitespace-tolerant around '=' and is case-sensitive for both key and value.
 * Example: key="MINIMAL_INGESTION_PROFILE", expectedValue="true" will match lines like
 * "MINIMAL_INGESTION_PROFILE=true" or "MINIMAL_INGESTION_PROFILE = true".
 */
func CheckContainerLogsContainKeyValue(clientset *kubernetes.Clientset, namespace, labelName, labelValue, containerName, key, expectedValue string) error {
	// Get all pods with the given label
	pods, err := GetPodsWithLabel(clientset, namespace, labelName, labelValue)
	if err != nil {
		return err
	}

	// Strip ANSI escape codes from logs before matching for cleaner handling
	ansiRegex := regexp.MustCompile(`\x1b\[[0-9;]*[a-zA-Z]`)

	// Build a regex that tolerates spaces around '=' and treats key/value literally
	pattern := fmt.Sprintf(`(?m)%s\s*=\s*%s`, regexp.QuoteMeta(key), regexp.QuoteMeta(expectedValue))
	re := regexp.MustCompile(pattern)

	var missing []string

	// For each pod, fetch logs only for the requested container
	for _, pod := range pods {
		logs, err := getContainerLogs(clientset, pod.Namespace, pod.Name, containerName)
		if err != nil {
			return err
		}

		// Strip ANSI codes for matching
		cleanLogs := ansiRegex.ReplaceAllString(logs, "")

		if !re.MatchString(cleanLogs) {
			missing = append(missing, fmt.Sprintf("pod=%s container=%s", pod.Name, containerName))
		}
	}

	if len(missing) > 0 {
		return fmt.Errorf("logs do not contain '%s=%s' for: %s", key, expectedValue, strings.Join(missing, "; "))
	}

	return nil
}

/*
 * Convenience wrapper that ensures MINIMAL_INGESTION_PROFILE is logged as true for all containers
 * in all pods matching the provided label selector. This is expected to be true regardless of
 * whether a settings/config ConfigMap is present (the defaulting logic in the agent forces it to true
 * unless explicitly set false, which we do not allow). If the statement is missing or appears with a
 * different value, an error is returned listing the offending pod/container pairs.
 */
func CheckMinimalIngestionProfileTrue(clientset *kubernetes.Clientset, namespace, labelName, labelValue string) error {
	return CheckContainerLogsContainKeyValue(clientset, namespace, labelName, labelValue, "prometheus-collector", "MINIMAL_INGESTION_PROFILE", "true")
}

/*
 * Convenience wrapper that ensures MINIMAL_INGESTION_PROFILE is logged as false for all containers
 * in all pods matching the provided label selector. This is used when the settings configmap
 * explicitly sets minimalingestionprofile = false (v1) or minimal-ingestion-profile: enabled = false (v2).
 */
func CheckMinimalIngestionProfileFalse(clientset *kubernetes.Clientset, namespace, labelName, labelValue string) error {
	return CheckContainerLogsContainKeyValue(clientset, namespace, labelName, labelValue, "prometheus-collector", "MINIMAL_INGESTION_PROFILE", "false")
}

/*
 * Returns all pods in the given namespace with the given label.
 */
func GetPodsWithLabel(clientset *kubernetes.Clientset, namespace string, labelKey string, labelValue string) ([]corev1.Pod, error) {
	return getPodsWithLabel(context.Background(), clientset, namespace, labelKey, labelValue)
}

func getPodsWithLabel(ctx context.Context, clientset *kubernetes.Clientset, namespace string, labelKey string, labelValue string) ([]corev1.Pod, error) {
	podList, err := clientset.CoreV1().Pods(namespace).List(ctx, metav1.ListOptions{
		LabelSelector: labelKey + "=" + labelValue,
	})
	if err != nil {
		return nil, err
	}
	if podList == nil || len(podList.Items) == 0 {
		return nil, fmt.Errorf("no pods found with label %s=%s", labelKey, labelValue)
	}

	return podList.Items, nil
}

/*
 * Helper function that returns the logs of the given container in the given pod.
 */
func getContainerLogs(clientset *kubernetes.Clientset, namespace string, podName string, containerName string) (string, error) {
	req := clientset.CoreV1().RESTClient().Get().
		Namespace(namespace).
		Name(podName).
		Resource("pods").
		SubResource("log").
		Param("container", containerName).
		Param("timestamps", "true")

	readCloser, err := req.Stream(context.Background())
	if err != nil {
		return "", fmt.Errorf("failed to get logs for container %s in pod %s: %v", containerName, podName, err)
	}
	defer readCloser.Close()

	buf := new(bytes.Buffer)
	_, err = io.Copy(buf, readCloser)
	if err != nil {
		return "", fmt.Errorf("failed to read logs for container %s in pod %s: %v", containerName, podName, err)
	}

	return buf.String(), nil
}

/*
 * For the given list of processes, checks that all of them are running in all the containers with the given name, in the pods with the given label.
 */
func CheckAllProcessesRunning(K8sClient *kubernetes.Clientset, Cfg *rest.Config, labelName, labelValue, namespace, containerName string, processes []string) error {
	var processesGrepStringBuilder strings.Builder
	for _, process := range processes {
		processesGrepStringBuilder.WriteString(fmt.Sprintf("ps | grep \"%s\" | grep -v grep && ", process))
	}

	processesGrepString := strings.TrimSuffix(processesGrepStringBuilder.String(), " && ")

	command := []string{"bash", "-c", processesGrepString}

	pods, err := GetPodsWithLabel(K8sClient, namespace, labelName, labelValue)
	if err != nil {
		return fmt.Errorf("Error when getting pods with label %s=%s: %v", labelName, labelValue, err)
	}

	for _, pod := range pods {
		_, _, err := ExecCmd(K8sClient, Cfg, pod.Name, containerName, namespace, command)
		if err != nil {
			return fmt.Errorf("Error when running command %v in the container: %v", command, err)
		}
	}
	return nil
}

/*
 * For the given list of processes, checks that all of them are running in all the containers with the given name, in the pods with the given label.
 */
func CheckAllWindowsProcessesRunning(K8sClient *kubernetes.Clientset, Cfg *rest.Config, labelName, labelValue, namespace, containerName string, processes []string) error {
	var processesGrepStringBuilder strings.Builder
	processesGrepStringBuilder.WriteString(fmt.Sprintf("ps | findstr"))
	for _, process := range processes {
		processesGrepStringBuilder.WriteString(fmt.Sprintf(" /c:'%s'", process))
	}

	processesGrepString := strings.TrimSuffix(processesGrepStringBuilder.String(), "; ")

	command := []string{"powershell", "-Command", processesGrepString}

	pods, err := GetPodsWithLabel(K8sClient, namespace, labelName, labelValue)
	if err != nil {
		return fmt.Errorf("Error when getting pods with label %s=%s: %v", labelName, labelValue, err)
	}

	for _, pod := range pods {
		ret_stdout, _, err := ExecCmd(K8sClient, Cfg, pod.Name, containerName, namespace, command)
		if err != nil {
			return fmt.Errorf("Error when running command %v in the container: %v", command, err)
		}
		// Check if all processes are present in the ret_stdout
		for _, process := range processes {
			if !strings.Contains(ret_stdout, process) {
				return fmt.Errorf("Process %s is not running in pod %s container %s", process, pod.Name, containerName)
			}
		}
	}
	return nil
}

/*
 * Executes the given command in the specified container of the pod and returns the stdout and stderr.
 */
func ExecCmd(client *kubernetes.Clientset, config *rest.Config, podName string, containerName string, namespace string, command []string) (stdout string, stderr string, err error) {
	return execCmdWithContext(context.Background(), client, config, podName, containerName, namespace, command)
}

func execCmdWithContext(parent context.Context, client *kubernetes.Clientset, config *rest.Config, podName string, containerName string, namespace string, command []string) (stdout string, stderr string, err error) {
	req := client.CoreV1().RESTClient().Post().
		Resource("pods").
		Name(podName).
		Namespace(namespace).
		SubResource("exec")
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		return "", "", fmt.Errorf("Error setting up exec request: %v", err)
	}

	parameterCodec := runtime.NewParameterCodec(scheme)
	req.VersionedParams(&corev1.PodExecOptions{
		Command:   command,
		Container: containerName,
		Stdin:     false,
		Stdout:    true,
		Stderr:    true,
		TTY:       false,
	}, parameterCodec)

	// Like kubectl: WebSocket honors ctx during the upgrade, unlike SPDY; fall back only on upgrade failure.
	spdyExec, err := remotecommand.NewSPDYExecutor(config, "POST", req.URL())
	if err != nil {
		return "", "", fmt.Errorf("Error while creating command executor: %v", err)
	}
	wsExec, err := remotecommand.NewWebSocketExecutor(config, "GET", req.URL().String())
	if err != nil {
		return "", "", fmt.Errorf("Error while creating command executor: %v", err)
	}
	exec, err := remotecommand.NewFallbackExecutor(wsExec, spdyExec, func(err error) bool {
		return httpstream.IsUpgradeFailure(err) || httpstream.IsHTTPSProxyError(err)
	})
	if err != nil {
		return "", "", fmt.Errorf("Error while creating command executor: %v", err)
	}
	ctx, cancel := context.WithTimeout(parent, 60*time.Second)
	defer cancel()

	// Create filtered buffers for both stdout and stderr
	var stdoutB bytes.Buffer
	var stderrB bytes.Buffer

	// Create filter function to filter out SPDY debug messages
	filterFunc := func(data []byte) []byte {
		lines := strings.Split(string(data), "\n")
		var filteredLines []string
		for _, line := range lines {
			// Filter out SPDY executor debug messages
			if !strings.Contains(line, "Create stream") &&
				!strings.Contains(line, "Stream added, broadcasting") &&
				!strings.Contains(line, "Stream removed, broadcasting") &&
				!strings.Contains(line, "Reply frame received") &&
				!strings.Contains(line, "Data frame handling") &&
				!strings.Contains(line, "Data frame sent") &&
				!strings.Contains(line, "Data frame received") &&
				!strings.Contains(line, "Go away received") {
				filteredLines = append(filteredLines, line)
			}
		}
		return []byte(strings.Join(filteredLines, "\n"))
	}

	// Create filtering writers for both stdout and stderr
	stdoutWriter := &filteringWriter{
		underlying: &stdoutB,
		filter:     filterFunc,
	}

	stderrWriter := &filteringWriter{
		underlying: &stderrB,
		filter:     filterFunc,
	}

	if err := exec.StreamWithContext(ctx, remotecommand.StreamOptions{
		Stdout: stdoutWriter,
		Stderr: stderrWriter,
	}); err != nil {
		if ctx.Err() != nil {
			err = errors.Join(ctx.Err(), err)
		} else if deadline, ok := ctx.Deadline(); ok && !time.Now().Before(deadline) {
			err = errors.Join(context.DeadlineExceeded, err)
		}
		return stdoutB.String(), stderrB.String(), fmt.Errorf("Error when running command %v in the container: %w. Stderr: %s", command, err, stderrB.String())
	}

	return stdoutB.String(), stderrB.String(), nil
}

func execLivenessCmd(ctx context.Context, client *kubernetes.Clientset, config *rest.Config, podName, containerName, namespace string, command []string) (string, error) {
	if err := ctx.Err(); err != nil {
		return "", err
	}
	type result struct {
		stderr string
		err    error
	}
	done := make(chan result, 1)
	// ponytail: client-go may ignore cancellation; a timed-out test can leave this goroutine running.
	go func() {
		_, stderr, err := execCmdWithContext(ctx, client, config, podName, containerName, namespace, command)
		done <- result{stderr, err}
	}()
	var r result
	select {
	case r = <-done:
	case <-ctx.Done():
		select {
		case r = <-done:
		default:
			return "", ctx.Err()
		}
	}
	if err := ctx.Err(); err != nil {
		if r.err == nil && r.stderr != "" {
			r.err = fmt.Errorf("stderr: %s", r.stderr)
		}
		return r.stderr, errors.Join(err, r.err)
	}
	return r.stderr, r.err
}

// filteringWriter is a custom writer that filters out unwanted log messages
type filteringWriter struct {
	underlying io.Writer
	filter     func([]byte) []byte
}

func (fw *filteringWriter) Write(data []byte) (int, error) {
	filtered := fw.filter(data)
	if len(filtered) > 0 {
		_, err := fw.underlying.Write(filtered)
		return len(data), err // Return original length to avoid breaking the caller
	}
	return len(data), nil
}

/*
 * For a specified container name in pods with a given label and a process name, this checks that the liveness probe restarts the container when the process is terminated.
 */
func CheckLivenessProbeRestartForProcess(K8sClient *kubernetes.Clientset, Cfg *rest.Config, labelName, labelValue, namespace, containerName, terminatedMessage, processName string, restartCommand []string, timeout int64) error {
	return checkLivenessProbeRestartForProcess(K8sClient, labelName, labelValue, namespace, containerName, terminatedMessage, timeout, func(ctx context.Context, pod corev1.Pod) error {
		stderr, err := execLivenessCmd(ctx, K8sClient, Cfg, pod.Name, containerName, namespace, restartCommand)
		if err != nil {
			return err
		}
		if stderr != "" {
			return fmt.Errorf("stderr: %s", stderr)
		}
		return nil
	})
}

func checkLivenessProbeRestartForProcess(K8sClient *kubernetes.Clientset, labelName, labelValue, namespace, containerName, terminatedMessage string, timeout int64, action func(context.Context, corev1.Pod) error) error {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeout)*time.Second)
	pods, err := getPodsWithLabel(ctx, K8sClient, namespace, labelName, labelValue)
	cancel()
	if err != nil {
		return err
	}

	for _, pod := range pods {
		if pod.UID == "" {
			return fmt.Errorf("pod %s has no UID", pod.Name)
		}
		err = watchForPodRestart(K8sClient, namespace, labelName, labelValue, timeout, containerName, terminatedMessage, string(pod.UID), func(ctx context.Context) error {
			return action(ctx, pod)
		})
		if err != nil {
			return err
		}
	}

	return nil
}

/*
 * Runs action and waits for a new container restart with the specified termination message.
 * Errors if the container does not restart before the timeout.
 */
func WatchForPodRestart(K8sClient *kubernetes.Clientset, namespace, labelName, labelValue string, timeout int64, containerName, terminatedMessage string, action func(context.Context) error) error {
	return watchForPodRestart(K8sClient, namespace, labelName, labelValue, timeout, containerName, terminatedMessage, "", action)
}

func watchForPodRestart(K8sClient *kubernetes.Clientset, namespace, labelName, labelValue string, timeout int64, containerName, terminatedMessage, targetPodUID string, action func(context.Context) error) error {
	ctx, cancel := context.WithTimeout(context.Background(), time.Duration(timeout)*time.Second)
	defer cancel()
	labelSelector := fmt.Sprintf("%s=%s", labelName, labelValue)
	pods, err := K8sClient.CoreV1().Pods(namespace).List(ctx, metav1.ListOptions{
		LabelSelector: labelSelector,
	})
	if err != nil {
		return err
	}
	if pods.ResourceVersion == "" {
		return fmt.Errorf("pod list has no resource version")
	}
	restarts := make(map[string]int32)
	for _, pod := range pods.Items {
		for _, status := range pod.Status.ContainerStatuses {
			if pod.UID != "" && (targetPodUID == "" || string(pod.UID) == targetPodUID) && status.Name == containerName {
				restarts[string(pod.UID)] = status.RestartCount
			}
		}
	}
	if len(restarts) == 0 {
		return fmt.Errorf("no baseline for container %s in pods with label %s", containerName, labelSelector)
	}
	watcher, err := K8sClient.CoreV1().Pods(namespace).Watch(ctx, metav1.ListOptions{
		LabelSelector:   labelSelector,
		ResourceVersion: pods.ResourceVersion,
		TimeoutSeconds:  &timeout,
	})
	if err != nil {
		return err
	}
	defer watcher.Stop()

	// A Windows exec stream can hang after its container is killed, so the restart must not wait for the action.
	actionDone := make(chan error, 1)
	go func() { actionDone <- action(ctx) }()
	lastStatus := "none"
	for {
		select {
		case <-ctx.Done():
			return fmt.Errorf("%w; action completed: %t; last observed %s status: %s", ctx.Err(), actionDone == nil, containerName, lastStatus)
		case err := <-actionDone:
			if err != nil {
				return err
			}
			actionDone = nil
		case event, ok := <-watcher.ResultChan():
			if !ok {
				if err := ctx.Err(); err != nil {
					return fmt.Errorf("%w; action completed: %t; last observed %s status: %s", err, actionDone == nil, containerName, lastStatus)
				}
				return fmt.Errorf("%s=%s pod did not restart before timeout; action completed: %t; last observed %s status: %s", labelName, labelValue, actionDone == nil, containerName, lastStatus)
			}
			if event.Type != "MODIFIED" {
				continue
			}

			p, ok := event.Object.(*corev1.Pod)
			if !ok {
				return fmt.Errorf("event.Object is not of type *corev1.Pod")
			}

			baseline, ok := restarts[string(p.UID)]
			if !ok {
				continue
			}
			for _, containerStatus := range p.Status.ContainerStatuses {
				if containerStatus.Name == containerName && containerStatus.LastTerminationState.Terminated != nil {
					lastStatus = fmt.Sprintf("pod %s restarts %d->%d, reason %q, message %q", p.Name, baseline, containerStatus.RestartCount,
						containerStatus.LastTerminationState.Terminated.Reason, containerStatus.LastTerminationState.Terminated.Message)
				}
				if containerStatus.Name == containerName && containerStatus.LastTerminationState.Terminated != nil && containerStatus.LastTerminationState.Terminated.Reason != "OOMKilled" {
					if containerStatus.RestartCount > baseline && (terminatedMessage == "" || strings.Contains(containerStatus.LastTerminationState.Terminated.Message, terminatedMessage)) {
						return ctx.Err()
					}
				}
			}
		}
	}
}

/*
 * For all pods with the specified namespace and label value, ensure all containers within those pods have the status 'Running'.
 */
func CheckIfAllContainersAreRunning(clientset *kubernetes.Clientset, namespace, labelKey string, labelValue string) error {
	pods, err := GetPodsWithLabel(clientset, namespace, labelKey, labelValue)
	if err != nil {
		return errors.New(fmt.Sprintf("Error getting pods with the specified labels: %v", err))
	}

	for _, pod := range pods {
		if pod.Status.Phase != corev1.PodRunning {
			return errors.New(fmt.Sprintf("Pod is not runinng. Phase is: %v", pod.Status.Phase))
		}

		for _, containerStatus := range pod.Status.ContainerStatuses {
			if containerStatus.State.Running == nil {
				return errors.New(fmt.Sprintf("Container %s is not running", containerStatus.Name))
			}
		}
	}

	return nil
}

/*
 * Check that pods with the specified namespace and label value are scheduled in all the nodes. If a node has no schduled pod on it, return an error.
 * Also check that the containers are scheduled and running on those nodes.
 */
func CheckIfAllPodsScheduleOnNodes(clientset *kubernetes.Clientset, namespace, labelKey string, labelValue string, osLabel string) error {

	// Get list of all nodes
	nodes, err := clientset.CoreV1().Nodes().List(context.TODO(), metav1.ListOptions{})

	if err != nil {
		return errors.New(fmt.Sprintf("Error getting nodes with the specified labels: %v", err))
	}

	for _, node := range nodes.Items {
		if node.Labels["beta.kubernetes.io/os"] == osLabel {
			// Get list of pods scheduled on this node
			pods, err := clientset.CoreV1().Pods(namespace).List(context.TODO(), metav1.ListOptions{
				FieldSelector: "spec.nodeName=" + node.Name,
				LabelSelector: labelKey + "=" + labelValue,
			})

			if err != nil || pods == nil || len(pods.Items) == 0 {
				return errors.New(fmt.Sprintf("Error getting pods on node %s:", node.Name))
			}

			for _, pod := range pods.Items {
				if pod.Status.Phase != corev1.PodRunning {
					return errors.New(fmt.Sprintf("Pod is not runinng. Phase is: %v", pod.Status.Phase))
				}

				for _, containerStatus := range pod.Status.ContainerStatuses {
					if containerStatus.State.Running == nil {
						return errors.New(fmt.Sprintf("Container %s is not running", containerStatus.Name))
					}
				}
			}
		}
	}

	return nil
}

func CheckIfAllPodsScheduleOnSpecificNodesLabels(clientset *kubernetes.Clientset, namespace, labelKey string, labelValue string, nodeLabelKey string, nodeLabelValue string, osLabel string, requireNode bool) error {

	// Get list of all nodes
	nodes, err := clientset.CoreV1().Nodes().List(context.TODO(), metav1.ListOptions{})

	if err != nil {
		return errors.New(fmt.Sprintf("Error getting nodes with the specified labels: %v", err))
	}

	matched := false
	for _, node := range nodes.Items {
		if value, ok := node.Labels[nodeLabelKey]; ok && value == nodeLabelValue {
			nodeOS := node.Status.NodeInfo.OperatingSystem
			if nodeOS == "" {
				return fmt.Errorf("Node %s has no reported operating system", node.Name)
			}
			if nodeOS != osLabel {
				continue
			}
			matched = true

			// Get list of pods scheduled on this node
			pods, err := clientset.CoreV1().Pods(namespace).List(context.TODO(), metav1.ListOptions{
				FieldSelector: "spec.nodeName=" + node.Name,
				LabelSelector: labelKey + "=" + labelValue,
			})

			if err != nil || pods == nil || len(pods.Items) == 0 {
				return errors.New(fmt.Sprintf("Error getting pods on node %s:", node.Name))
			}
			for _, pod := range pods.Items {
				if pod.Status.Phase != corev1.PodRunning {
					return errors.New(fmt.Sprintf("Pod is not runinng. Phase is: %v", pod.Status.Phase))
				}

				for _, containerStatus := range pod.Status.ContainerStatuses {
					if containerStatus.State.Running == nil {
						return errors.New(fmt.Sprintf("Container %s is not running", containerStatus.Name))
					}
				}
			}
		}
	}

	if requireNode && !matched {
		return fmt.Errorf("No %s nodes found with %s=%s", osLabel, nodeLabelKey, nodeLabelValue)
	}
	return nil
}

/*
 * Update an unused field in configmap with a random value to cause a configmap update event.
 */
func GetAndUpdateConfigMap(ctx context.Context, clientset *kubernetes.Clientset, configMapName, configMapNamespace string) error {
	// Get the configmap
	configMap, err := clientset.CoreV1().ConfigMaps(configMapNamespace).Get(ctx, configMapName, metav1.GetOptions{})
	if err != nil {
		return fmt.Errorf("Failed to get configmap: %w", err)
	}

	// Update the configmap
	configMap.Data["test_field"] = uuid.New().String()
	_, err = clientset.CoreV1().ConfigMaps(configMapNamespace).Update(ctx, configMap, metav1.UpdateOptions{})
	if err != nil {
		return fmt.Errorf("Failed to update configmap: %w", err)
	}

	return nil
}

func GetAndUpdateTokenConfig(ctx context.Context, K8sClient *kubernetes.Clientset, Cfg *rest.Config, namespace, labelName, labelValue, containerName string, updateCommand []string) error {
	pods, err := getPodsWithLabel(ctx, K8sClient, namespace, labelName, labelValue)
	if err != nil {
		return err
	}

	for _, pod := range pods {
		stderr, err := execLivenessCmd(ctx, K8sClient, Cfg, pod.Name, containerName, namespace, updateCommand)
		if err != nil {
			return err
		}

		if stderr != "" {
			return fmt.Errorf("stderr: %s", stderr)
		}
	}

	return nil
}

/*
 * Returns the Kubernetes server version info.
 */
func GetKubernetesVersion(clientset *kubernetes.Clientset) (*version.Info, error) {
	return clientset.Discovery().ServerVersion()
}

/*
 * Returns the specified ClusterRole.
 */
func GetClusterRole(clientset *kubernetes.Clientset, name string) (*rbacv1.ClusterRole, error) {
	return clientset.RbacV1().ClusterRoles().Get(context.TODO(), name, metav1.GetOptions{})
}

/*
 * Returns the specified Role in the given namespace.
 */
func GetRole(clientset *kubernetes.Clientset, namespace string, name string) (*rbacv1.Role, error) {
	return clientset.RbacV1().Roles(namespace).Get(context.TODO(), name, metav1.GetOptions{})
}

/*
 * Returns the specified RoleBinding in the given namespace.
 */
func GetRoleBinding(clientset *kubernetes.Clientset, namespace string, name string) (*rbacv1.RoleBinding, error) {
	return clientset.RbacV1().RoleBindings(namespace).Get(context.TODO(), name, metav1.GetOptions{})
}

var K8sClient *kubernetes.Clientset

var Cfg *rest.Config

func ScenarioNamespace(name string) string {
	runID := os.Getenv("SCENARIO_RUN_ID")
	if runID == "" {
		return name
	}
	return name + "-" + strings.ReplaceAll(uuid.MustParse(runID).String(), "-", "")
}

func TransitionFixture(parts ...string) []byte {
	path := filepath.Join(append([]string{"..", "..", "scenarios", "settings"}, parts...)...)
	data, err := os.ReadFile(path)
	Expect(err).NotTo(HaveOccurred(), "fixture must come from this verified test-source checkout: %s", path)
	if os.Getenv("SCENARIO_RUN_ID") != "" {
		text := string(data)
		for _, name := range []string{
			"ama-settings-included-similar", "ama-settings-included", "ama-settings-excluded",
			"ama-settings-auth", "ama-secret-watch-test", "candidate-ksm-allowlist", "ama-settings-runner",
		} {
			pattern := regexp.MustCompile(`(^|[^a-z0-9-])` + regexp.QuoteMeta(name) + `([^a-z0-9-]|$)`)
			for {
				replaced := pattern.ReplaceAllString(text, "${1}"+ScenarioNamespace(name)+"${2}")
				if replaced == text {
					break
				}
				text = replaced
			}
		}
		data = []byte(text)
	}
	return data
}

func ReplaceSettings(data map[string]string) {
	cm, err := K8sClient.CoreV1().ConfigMaps("kube-system").Get(context.Background(),
		"ama-metrics-settings-configmap", metav1.GetOptions{})
	Expect(err).NotTo(HaveOccurred())
	cm.Data = maps.Clone(data)
	_, err = K8sClient.CoreV1().ConfigMaps("kube-system").Update(context.Background(), cm, metav1.UpdateOptions{})
	Expect(err).NotTo(HaveOccurred())
}

func SettingsPhase(variant, file string) time.Time {
	var cm corev1.ConfigMap
	Expect(yaml.Unmarshal(TransitionFixture(variant, file), &cm)).To(Succeed())
	Expect(cm.Name).To(Equal("ama-metrics-settings-configmap"))
	Expect(cm.Namespace).To(Equal("kube-system"))
	started := time.Now()
	ReplaceSettings(cm.Data)
	AddReportEntry("settings-phase-"+file, started.UTC().Format(time.RFC3339Nano))
	return started
}

func SettingsChanged(variant, file string) bool {
	var desired corev1.ConfigMap
	Expect(yaml.Unmarshal(TransitionFixture(variant, file), &desired)).To(Succeed())
	current, err := K8sClient.CoreV1().ConfigMaps("kube-system").Get(context.Background(),
		"ama-metrics-settings-configmap", metav1.GetOptions{})
	Expect(err).NotTo(HaveOccurred())
	return !maps.Equal(current.Data, desired.Data)
}

var settledContainers = []struct {
	key, label, container string
	reloads               bool // restarts on every settings change
	optional              bool // absent on clusters without that node pool
}{
	{"rsName", "ama-metrics", "prometheus-collector", true, false},
	{"rsName", "ama-metrics-operator-targets", "config-reader", true, false},
	{"rsName", "ama-metrics-operator-targets", "targetallocator", false, false},
	// Run 134189: Windows collectors reloaded after the ReplicaSet settled and killed a spec's exec.
	{"dsName", "ama-metrics-win-node", "prometheus-collector", true, true},
}

// ValidateContainerSettled returns the running container ID once it is ready and has reloaded since the change.
func ValidateContainerSettled(pod corev1.Pod, container string, since time.Time) (string, error) {
	for _, status := range pod.Status.ContainerStatuses {
		if status.Name != container {
			continue
		}
		if !status.Ready || status.State.Running == nil {
			return "", fmt.Errorf("%s/%s is not ready and running", pod.Name, container)
		}
		if !since.IsZero() && status.State.Running.StartedAt.Time.Before(since.Truncate(time.Second)) {
			return "", fmt.Errorf("%s/%s has not reloaded since the settings change at %s", pod.Name, container,
				since.UTC().Format(time.RFC3339))
		}
		return status.ContainerID, nil
	}
	return "", fmt.Errorf("%s has no %s container status", pod.Name, container)
}

const operatorClientCerts = "/etc/operator-targets/client/certs"

// PendingReload reports a liveness restart the product has already queued: a non-empty inotify output, or
// (run 132116's follow-on) operator client certs that config-reader rewrote but kubelet has not yet mounted.
var PendingReload = func(pod corev1.Pod, container string, windows bool) error {
	probe := func(name, container, namespace string, command []string) (string, string, error) {
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		defer cancel()
		return execCmdWithContext(ctx, K8sClient, Cfg, name, container, namespace, command)
	}
	if windows {
		// Run 134665: the container reports Ready minutes before otelcollector serves the UI (no readinessProbe).
		_, _, err := probe(pod.Name, container, pod.Namespace, []string{"powershell", "-Command",
			`if ((Test-Path C:\filesystemwatcher.txt) -and (Get-Item C:\filesystemwatcher.txt).Length -gt 0) { exit 1 }; $null = curl http://localhost:9090/api/v1/scrape_pools -UseBasicParsing`})
		return err
	}
	if _, _, err := probe(pod.Name, container, pod.Namespace, []string{"sh", "-c",
		`for f in /opt/inotifyoutput*.txt; do if [ -s "$f" ]; then echo "$f"; exit 1; fi; done`}); err != nil {
		return fmt.Errorf("%s/%s has a pending config-change restart: %v", pod.Name, container, err)
	}
	// Run 134711: replicas serve :9090 only after the first target-allocator sync, and have no readinessProbe.
	if container == "prometheus-collector" {
		if _, _, err := probe(pod.Name, container, pod.Namespace, []string{"sh", "-c",
			`curl -sf -o /dev/null http://localhost:9090/api/v1/scrape_pools`}); err != nil {
			return fmt.Errorf("%s/%s is not serving scrape_pools yet: %v", pod.Name, container, err)
		}
	}
	for _, c := range pod.Spec.Containers {
		for _, mount := range c.VolumeMounts {
			if c.Name != container || mount.MountPath != operatorClientCerts {
				continue
			}
			secret, err := K8sClient.CoreV1().Secrets(pod.Namespace).Get(context.Background(),
				"ama-metrics-operator-targets-client-tls-secret", metav1.GetOptions{})
			if err != nil {
				return err
			}
			for key, value := range secret.Data {
				mounted, _, err := probe(pod.Name, container, pod.Namespace,
					[]string{"cat", operatorClientCerts + "/" + key})
				if err != nil || mounted != string(value) {
					return fmt.Errorf("%s/%s has not mounted the current operator client %s", pod.Name, container, key)
				}
			}
		}
	}
	return nil
}

func WaitForCollectorsSettled(since time.Time) { waitForSettled(since, "") }

// WaitForReplicaSetSettled ignores the Windows DaemonSet, which parallel liveness specs restart on purpose.
func WaitForReplicaSetSettled(since time.Time) { waitForSettled(since, "rsName") }

// WaitForWindowsSettled covers only ama-metrics-win-node, the sole dsName entry in settledContainers.
func WaitForWindowsSettled(since time.Time) { waitForSettled(since, "dsName") }

func waitForSettled(since time.Time, key string) {
	// Requiring unchanged container IDs across two polls catches a restart that starts between the checks.
	var previous map[string]string
	Eventually(func(g Gomega) {
		current := map[string]string{}
		defer func() { previous = current }()
		for _, source := range settledContainers {
			if key != "" && source.key != key {
				continue
			}
			pods, err := GetPodsWithLabel(K8sClient, "kube-system", source.key, source.label)
			if source.optional && err != nil && strings.HasPrefix(err.Error(), "no pods found") {
				continue
			}
			g.Expect(err).NotTo(HaveOccurred())
			g.Expect(pods).NotTo(BeEmpty(), "no %s pods", source.label)
			reloadSince := time.Time{}
			if source.reloads {
				reloadSince = since
			}
			for _, pod := range pods {
				id, err := ValidateContainerSettled(pod, source.container, reloadSince)
				g.Expect(err).NotTo(HaveOccurred())
				if source.reloads {
					g.Expect(PendingReload(pod, source.container, source.label == "ama-metrics-win-node")).To(Succeed())
				}
				current[pod.Name+"/"+source.container] = id
			}
		}
		g.Expect(current).To(Equal(previous), "container identities changed since the previous poll")
	}, 21*time.Minute, SettlePoll).Should(Succeed())
	AddReportEntry("collectors-settled", time.Now().UTC().Format(time.RFC3339Nano))
}

// SettlePoll is a variable so unit tests can observe two polls quickly.
var SettlePoll = 15 * time.Second

func RestoreSettingsAfterTransition() {
	cm, err := K8sClient.CoreV1().ConfigMaps("kube-system").Get(context.Background(),
		"ama-metrics-settings-configmap", metav1.GetOptions{})
	Expect(err).NotTo(HaveOccurred())
	original := maps.Clone(cm.Data)
	DeferCleanup(func() { ReplaceSettings(original) })
}

func FallbackCluster(cluster, mac string) (string, error) {
	if strings.TrimSpace(mac) == "true" {
		parts := strings.Split(strings.TrimSpace(cluster), "/")
		cluster = parts[len(parts)-1]
	}
	if strings.TrimSpace(cluster) == "" {
		return "", fmt.Errorf("collector CLUSTER must independently establish the non-alias identity")
	}
	return cluster, nil
}

func TransitionCluster() string {
	pods, err := GetPodsWithLabel(K8sClient, "kube-system", "rsName", "ama-metrics")
	Expect(err).NotTo(HaveOccurred())
	var cluster, mac string
	for _, container := range pods[0].Spec.Containers {
		if container.Name != "prometheus-collector" {
			continue
		}
		for _, variable := range container.Env {
			switch variable.Name {
			case "CLUSTER":
				cluster = variable.Value
			case "MAC":
				mac = variable.Value
			}
		}
	}
	result, err := FallbackCluster(cluster, mac)
	Expect(err).NotTo(HaveOccurred())
	return result
}

func ValidateAnnotationReload(pod corev1.Pod, logs string, version string, after time.Time) error {
	for _, status := range pod.Status.ContainerStatuses {
		if status.Name == "prometheus-collector" && status.Ready && status.State.Running != nil &&
			(after.IsZero() || !status.State.Running.StartedAt.Time.Before(after.Truncate(time.Second))) {
			for _, line := range strings.Split(logs, "\n") {
				line = strings.ReplaceAll(strings.ReplaceAll(line, "\x1b[0;36m", ""), "\x1b[0m", "")
				if strings.TrimSpace(line) == "AZMON_AGENT_CFG_FILE_VERSION="+version {
					return nil
				}
			}
		}
	}
	return fmt.Errorf("%s has not started with settings version %s", pod.Name, version)
}

func ReplaceAuthSecret(data map[string][]byte) {
	namespace := ScenarioNamespace("ama-settings-auth")
	secret, err := K8sClient.CoreV1().Secrets(namespace).Get(context.Background(),
		"settings-auth-creds", metav1.GetOptions{})
	Expect(err).NotTo(HaveOccurred())
	secret.Data = data
	_, err = K8sClient.CoreV1().Secrets(namespace).Update(context.Background(), secret, metav1.UpdateOptions{})
	Expect(err).NotTo(HaveOccurred())
}

func RecoverAuthSecret() time.Time {
	var secret corev1.Secret
	Expect(yaml.Unmarshal(TransitionFixture("shared", "auth-recovered.yaml"), &secret)).To(Succeed())
	Expect(secret.Name).To(Equal("settings-auth-creds"))
	Expect(secret.Namespace).To(Equal(ScenarioNamespace("ama-settings-auth")))
	data := map[string][]byte{}
	for key, value := range secret.StringData {
		data[key] = []byte(value)
	}
	started := time.Now()
	ReplaceAuthSecret(data)
	return started
}

func CollectorRestarts() map[string]int32 {
	result := map[string]int32{}
	for _, selector := range []struct{ namespace, key, value string }{
		{"kube-system", "rsName", "ama-metrics"}, {"kube-system", "rsName", "ama-metrics-operator-targets"},
		{ScenarioNamespace("ama-settings-auth"), "app", "ama-settings-auth-target"},
	} {
		pods, err := GetPodsWithLabel(K8sClient, selector.namespace, selector.key, selector.value)
		Expect(err).NotTo(HaveOccurred())
		for _, pod := range pods {
			Expect(pod.UID).NotTo(BeEmpty())
			Expect(pod.Status.ContainerStatuses).To(HaveLen(len(pod.Spec.Containers)))
			for _, status := range pod.Status.ContainerStatuses {
				result[string(pod.UID)+"/"+status.Name] = status.RestartCount
			}
		}
	}
	Expect(result).NotTo(BeEmpty())
	return result
}
