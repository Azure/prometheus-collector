package configmapsettings

import (
	"os"
	"path/filepath"

	ginkgo "github.com/onsi/ginkgo/v2"
	gomega "github.com/onsi/gomega"
)

var _ = ginkgo.Describe("When parsing the kubelet_scrape_tls_verify setting", func() {
	populate := func(settings map[string]string) *ConfigProcessor {
		cp := &ConfigProcessor{}
		cp.PopulateSettingValuesFromConfigMap(map[string]map[string]string{
			"prometheus-collector-settings": settings,
		})
		return cp
	}

	writeEnvFile := func(cp *ConfigProcessor) string {
		path := filepath.Join(ginkgo.GinkgoT().TempDir(), "prometheus-collector-settings-env")
		gomega.Expect((&FileConfigWriter{}).WriteConfigToFile(path, cp)).To(gomega.Succeed())
		content, err := os.ReadFile(path)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		return string(content)
	}

	ginkgo.DescribeTable("populating the setting",
		func(settings map[string]string, expected bool) {
			gomega.Expect(populate(settings).KubeletScrapeTLSVerify).To(gomega.Equal(expected))
		},
		ginkgo.Entry("is disabled when the key is absent", map[string]string{"cluster_alias": "x"}, false),
		ginkgo.Entry("is disabled when set to false", map[string]string{"kubelet_scrape_tls_verify": "false"}, false),
		ginkgo.Entry("is disabled when empty", map[string]string{"kubelet_scrape_tls_verify": ""}, false),
		ginkgo.Entry("is disabled for a non-boolean value", map[string]string{"kubelet_scrape_tls_verify": "yes"}, false),
		ginkgo.Entry("is enabled when set to true", map[string]string{"kubelet_scrape_tls_verify": "true"}, true),
		ginkgo.Entry("is enabled when set to TRUE with whitespace", map[string]string{"kubelet_scrape_tls_verify": " TRUE "}, true),
	)

	ginkgo.It("is disabled when the prometheus-collector-settings section is missing", func() {
		cp := &ConfigProcessor{}
		cp.PopulateSettingValuesFromConfigMap(map[string]map[string]string{})
		gomega.Expect(cp.KubeletScrapeTLSVerify).To(gomega.BeFalse())
	})

	ginkgo.It("exports AZMON_KUBELET_SCRAPE_TLS_VERIFY=true when enabled", func() {
		cp := populate(map[string]string{"kubelet_scrape_tls_verify": "true"})
		gomega.Expect(writeEnvFile(cp)).To(gomega.ContainSubstring("AZMON_KUBELET_SCRAPE_TLS_VERIFY=true\n"))
	})

	ginkgo.It("does not export AZMON_KUBELET_SCRAPE_TLS_VERIFY when disabled", func() {
		cp := populate(map[string]string{"kubelet_scrape_tls_verify": "false"})
		gomega.Expect(writeEnvFile(cp)).NotTo(gomega.ContainSubstring("AZMON_KUBELET_SCRAPE_TLS_VERIFY"))
	})
})

var _ = ginkgo.Describe("applyKubeletScrapeTLSVerify", func() {
	const kubeletJob = `scrape_configs:
- job_name: kubelet
  scheme: https
  tls_config:
    ca_file: /var/run/secrets/kubernetes.io/serviceaccount/ca.crt
    insecure_skip_verify: true
  bearer_token_file: /var/run/secrets/kubernetes.io/serviceaccount/token
  static_configs:
  - targets: ['10.0.0.4:10250']
`
	var file string

	ginkgo.BeforeEach(func() {
		file = filepath.Join(ginkgo.GinkgoT().TempDir(), "kubeletDefaultDs.yml")
		gomega.Expect(os.WriteFile(file, []byte(kubeletJob), 0644)).To(gomega.Succeed())
		previous, had := os.LookupEnv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
		ginkgo.DeferCleanup(func() {
			if had {
				os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", previous)
			} else {
				os.Unsetenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
			}
		})
	})

	read := func() string {
		content, err := os.ReadFile(file)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		return string(content)
	}

	ginkgo.It("leaves the default config unchanged when the setting is not enabled", func() {
		os.Unsetenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
		applyKubeletScrapeTLSVerify([]string{file})
		gomega.Expect(read()).To(gomega.Equal(kubeletJob))
	})

	ginkgo.It("leaves the default config unchanged when the setting is false", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "false")
		applyKubeletScrapeTLSVerify([]string{file})
		gomega.Expect(read()).To(gomega.Equal(kubeletJob))
	})

	ginkgo.It("enables certificate verification and keeps the CA when the setting is true", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		applyKubeletScrapeTLSVerify([]string{file})
		content := read()
		gomega.Expect(content).To(gomega.ContainSubstring("insecure_skip_verify: false"))
		gomega.Expect(content).NotTo(gomega.ContainSubstring("insecure_skip_verify: true"))
		gomega.Expect(content).To(gomega.ContainSubstring("ca_file: /var/run/secrets/kubernetes.io/serviceaccount/ca.crt"))
	})

	ginkgo.It("skips files that do not exist without failing", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		missing := filepath.Join(ginkgo.GinkgoT().TempDir(), "missing.yml")
		applyKubeletScrapeTLSVerify([]string{missing, file})
		gomega.Expect(read()).To(gomega.ContainSubstring("insecure_skip_verify: false"))
	})
})
