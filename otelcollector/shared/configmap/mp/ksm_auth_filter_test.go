package configmapsettings

import (
	"os"
	"path/filepath"
	"time"

	ginkgo "github.com/onsi/ginkgo/v2"
	gomega "github.com/onsi/gomega"
	"gopkg.in/yaml.v2"
)

const testKubeStateJob = `scrape_configs:
- job_name: kube-state-metrics
  scrape_interval: 30s
  label_limit: 63
  static_configs:
  - targets: ['$$KUBE_STATE_NAME$$.$$POD_NAMESPACE$$.svc.cluster.local:8080']
`

func writeTempFile(dir, name, content string) string {
	path := filepath.Join(dir, name)
	gomega.Expect(os.WriteFile(path, []byte(content), 0600)).To(gomega.Succeed())
	return path
}

func kubeStateJob(path string) map[interface{}]interface{} {
	data, err := os.ReadFile(path)
	gomega.Expect(err).NotTo(gomega.HaveOccurred())
	var config map[string]interface{}
	gomega.Expect(yaml.Unmarshal(data, &config)).To(gomega.Succeed())
	scrapeConfigs := config["scrape_configs"].([]interface{})
	gomega.Expect(scrapeConfigs).To(gomega.HaveLen(1))
	return scrapeConfigs[0].(map[interface{}]interface{})
}

var _ = ginkgo.Describe("kube-state-metrics auth_filter", func() {
	var dir string

	ginkgo.BeforeEach(func() {
		dir = ginkgo.GinkgoT().TempDir()
	})

	ginkgo.DescribeTable("reading auth_filter from the ksm-config options file",
		func(content string, want bool, wantErr bool) {
			got, err := ksmAuthFilterEnabled(writeTempFile(dir, "ksm-config", content))
			if wantErr {
				gomega.Expect(err).To(gomega.HaveOccurred())
			} else {
				gomega.Expect(err).NotTo(gomega.HaveOccurred())
			}
			gomega.Expect(got).To(gomega.Equal(want))
		},
		ginkgo.Entry("enabled", "auth_filter: true\n", true, false),
		ginkgo.Entry("enabled alongside other options", "resources:\n  pods: {}\nauth_filter: true\nmetric_denylist:\n- kube_secret_info\n", true, false),
		ginkgo.Entry("explicitly disabled", "auth_filter: false\n", false, false),
		ginkgo.Entry("not set", "labels_allow_list:\n  pods:\n  - app\n", false, false),
		ginkgo.Entry("empty file", "", false, false),
		ginkgo.Entry("invalid YAML", "auth_filter: [true\n", false, true),
		ginkgo.Entry("non-boolean value", "auth_filter: maybe\n", false, true),
	)

	ginkgo.It("returns an error when the options file is missing", func() {
		got, err := ksmAuthFilterEnabled(filepath.Join(dir, "missing"))
		gomega.Expect(err).To(gomega.HaveOccurred())
		gomega.Expect(got).To(gomega.BeFalse())
	})

	ginkgo.It("adds the service account token to every scrape config", func() {
		path := writeTempFile(dir, "kubestate.yml", testKubeStateJob)
		gomega.Expect(SetBearerTokenFileConfig(path, ksmScraperTokenFilePath)).To(gomega.Succeed())
		job := kubeStateJob(path)
		gomega.Expect(job["bearer_token_file"]).To(gomega.Equal(ksmScraperTokenFilePath))
		gomega.Expect(job["job_name"]).To(gomega.Equal("kube-state-metrics"))
		gomega.Expect(job["scrape_interval"]).To(gomega.Equal("30s"))
	})

	ginkgo.It("fails when the file has no scrape configs", func() {
		path := writeTempFile(dir, "empty.yml", "global: {}\n")
		gomega.Expect(SetBearerTokenFileConfig(path, ksmScraperTokenFilePath)).NotTo(gomega.Succeed())
	})

	ginkgo.Context("when updating the default kube-state-metrics job", func() {
		var previousDir, previousTokenPath, tokenPath string

		ginkgo.BeforeEach(func() {
			var err error
			previousDir, err = os.Getwd()
			gomega.Expect(err).NotTo(gomega.HaveOccurred())
			gomega.Expect(os.Chdir(dir)).To(gomega.Succeed())
			writeTempFile(dir, kubeStateDefaultFile, testKubeStateJob)
			previousTokenPath = ksmScraperTokenFilePath
			tokenPath = filepath.Join(dir, "ksm-scraper-token")
			ksmScraperTokenFilePath = tokenPath
			ksmScraperTokenPending = false
		})

		ginkgo.AfterEach(func() {
			os.Unsetenv("AZMON_KSM_AUTH_FILTER_ENABLED")
			ksmScraperTokenFilePath = previousTokenPath
			ksmScraperTokenPending = false
			gomega.Expect(os.Chdir(previousDir)).To(gomega.Succeed())
		})

		ginkgo.It("leaves the job unchanged when auth_filter is not enabled", func() {
			os.Unsetenv("AZMON_KSM_AUTH_FILTER_ENABLED")
			gomega.Expect(addKubeStateAuthIfEnabled()).To(gomega.BeTrue())
			data, err := os.ReadFile(kubeStateDefaultFile)
			gomega.Expect(err).NotTo(gomega.HaveOccurred())
			gomega.Expect(string(data)).To(gomega.Equal(testKubeStateJob))
			gomega.Expect(ksmScraperTokenPending).To(gomega.BeFalse())
		})

		ginkgo.It("leaves the job unchanged when auth_filter is false", func() {
			os.Setenv("AZMON_KSM_AUTH_FILTER_ENABLED", "false")
			gomega.Expect(addKubeStateAuthIfEnabled()).To(gomega.BeTrue())
			data, err := os.ReadFile(kubeStateDefaultFile)
			gomega.Expect(err).NotTo(gomega.HaveOccurred())
			gomega.Expect(string(data)).To(gomega.Equal(testKubeStateJob))
			gomega.Expect(ksmScraperTokenPending).To(gomega.BeFalse())
		})

		ginkgo.It("adds the scraper token when auth_filter is enabled and the token is mounted", func() {
			os.Setenv("AZMON_KSM_AUTH_FILTER_ENABLED", "true")
			writeTempFile(dir, "ksm-scraper-token", "token")
			gomega.Expect(addKubeStateAuthIfEnabled()).To(gomega.BeTrue())
			job := kubeStateJob(kubeStateDefaultFile)
			gomega.Expect(job["bearer_token_file"]).To(gomega.Equal(tokenPath))
			gomega.Expect(ksmScraperTokenPending).To(gomega.BeFalse())
		})

		ginkgo.It("leaves the kube-state-metrics job out, never unauthenticated, while the token is missing", func() {
			os.Setenv("AZMON_KSM_AUTH_FILTER_ENABLED", "true")
			gomega.Expect(addKubeStateAuthIfEnabled()).To(gomega.BeFalse())
			gomega.Expect(ksmScraperTokenPending).To(gomega.BeTrue())
		})

		ginkgo.It("signals the liveness probe once the missing token is mounted", func() {
			os.Setenv("AZMON_KSM_AUTH_FILTER_ENABLED", "true")
			gomega.Expect(addKubeStateAuthIfEnabled()).To(gomega.BeFalse())
			liveness := writeTempFile(dir, "inotifyoutput.txt", "")
			go waitForKSMScraperToken(liveness, 10*time.Millisecond)
			gomega.Consistently(func() int64 {
				info, err := os.Stat(liveness)
				gomega.Expect(err).NotTo(gomega.HaveOccurred())
				return info.Size()
			}, 100*time.Millisecond, 10*time.Millisecond).Should(gomega.BeZero())
			writeTempFile(dir, "ksm-scraper-token", "token")
			gomega.Eventually(func() int64 {
				info, err := os.Stat(liveness)
				gomega.Expect(err).NotTo(gomega.HaveOccurred())
				return info.Size()
			}, 2*time.Second, 10*time.Millisecond).Should(gomega.BeNumerically(">", 0))
		})

		ginkgo.It("does not watch for the token when nothing is pending", func() {
			liveness := writeTempFile(dir, "inotifyoutput.txt", "")
			writeTempFile(dir, "ksm-scraper-token", "token")
			WatchKSMScraperTokenIfPending(liveness)
			gomega.Consistently(func() int64 {
				info, err := os.Stat(liveness)
				gomega.Expect(err).NotTo(gomega.HaveOccurred())
				return info.Size()
			}, 100*time.Millisecond, 10*time.Millisecond).Should(gomega.BeZero())
		})
	})
})
