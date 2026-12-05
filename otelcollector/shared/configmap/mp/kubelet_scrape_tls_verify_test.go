package configmapsettings

import (
	"os"
	"path/filepath"
	"strings"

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

	const windowsHTTPJob = `scrape_configs:
- job_name: windows-exporter
  scheme: http
  tls_config:
    ca_file: /var/run/secrets/kubernetes.io/serviceaccount/ca.crt
    insecure_skip_verify: true
  bearer_token_file: /var/run/secrets/kubernetes.io/serviceaccount/token
  kubernetes_sd_configs:
  - role: node
  relabel_configs:
  - source_labels: [__address__]
    regex: (.+?)(\:\d+)?
    replacement: $$1:9182
    target_label: __address__
`

	read := func(path string) string {
		content, err := os.ReadFile(path)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		return string(content)
	}

	writeTemp := func(name, content string) string {
		path := filepath.Join(ginkgo.GinkgoT().TempDir(), name)
		gomega.Expect(os.WriteFile(path, []byte(content), 0644)).To(gomega.Succeed())
		return path
	}

	ginkgo.It("leaves the default config unchanged when the setting is not enabled", func() {
		os.Unsetenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
		win := writeTemp("windowsexporterDefaultRsSimple.yml", windowsHTTPJob)
		gomega.Expect(applyKubeletScrapeTLSVerify([]string{file}, []string{win})).To(gomega.BeEmpty())
		gomega.Expect(read(file)).To(gomega.Equal(kubeletJob))
		gomega.Expect(read(win)).To(gomega.Equal(windowsHTTPJob))
	})

	ginkgo.It("leaves the default config unchanged when the setting is false", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "false")
		gomega.Expect(applyKubeletScrapeTLSVerify([]string{file}, nil)).To(gomega.BeEmpty())
		gomega.Expect(read(file)).To(gomega.Equal(kubeletJob))
	})

	ginkgo.It("enables certificate verification and keeps the CA when the setting is true", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		gomega.Expect(applyKubeletScrapeTLSVerify([]string{file}, nil)).To(gomega.BeEmpty())
		content := read(file)
		gomega.Expect(content).To(gomega.ContainSubstring("insecure_skip_verify: false"))
		gomega.Expect(content).NotTo(gomega.ContainSubstring("insecure_skip_verify: true"))
		gomega.Expect(content).To(gomega.ContainSubstring("ca_file: /var/run/secrets/kubernetes.io/serviceaccount/ca.crt"))
		gomega.Expect(content).To(gomega.ContainSubstring("bearer_token_file:"))
	})

	ginkgo.It("handles case and whitespace variants of the skip-verify value", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		variant := writeTemp("kubeletDefaultRsSimple.yml", strings.Replace(kubeletJob, "insecure_skip_verify: true", "insecure_skip_verify:  True ", 1))
		gomega.Expect(applyKubeletScrapeTLSVerify([]string{variant}, nil)).To(gomega.BeEmpty())
		gomega.Expect(verifyKubeletScrapeHardened(read(variant), false)).To(gomega.Succeed())
	})

	// The Windows image ships the default scrape configs with CRLF line endings.
	ginkgo.It("enables certificate verification in CRLF files and keeps their line endings", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		crlf := writeTemp("kubeletDefaultDs.yml", strings.ReplaceAll(kubeletJob, "\n", "\r\n"))
		gomega.Expect(applyKubeletScrapeTLSVerify([]string{crlf}, nil)).To(gomega.BeEmpty())
		content := read(crlf)
		gomega.Expect(content).To(gomega.ContainSubstring("insecure_skip_verify: false\r\n"))
		gomega.Expect(strings.Count(content, "\r\n")).To(gomega.Equal(strings.Count(content, "\n")))
		gomega.Expect(content).To(gomega.Equal(strings.ReplaceAll(strings.ReplaceAll(kubeletJob, "insecure_skip_verify: true", "insecure_skip_verify: false"), "\n", "\r\n")))
		gomega.Expect(verifyKubeletScrapeHardened(content, false)).To(gomega.Succeed())
	})

	ginkgo.It("removes the bearer token from CRLF plain-HTTP node jobs and keeps their line endings", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		win := writeTemp("windowsexporterDefaultRsSimple.yml", strings.ReplaceAll(windowsHTTPJob, "\n", "\r\n"))
		gomega.Expect(applyKubeletScrapeTLSVerify(nil, []string{win})).To(gomega.BeEmpty())
		content := read(win)
		gomega.Expect(content).NotTo(gomega.ContainSubstring("bearer_token_file"))
		gomega.Expect(strings.Count(content, "\r\n")).To(gomega.Equal(strings.Count(content, "\n")))
		gomega.Expect(verifyKubeletScrapeHardened(content, true)).To(gomega.Succeed())
	})

	ginkgo.It("removes the bearer token from plain-HTTP node jobs and leaves the rest of the job unchanged", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		win := writeTemp("windowsexporterDefaultRsSimple.yml", windowsHTTPJob)
		gomega.Expect(applyKubeletScrapeTLSVerify(nil, []string{win})).To(gomega.BeEmpty())
		content := read(win)
		gomega.Expect(content).NotTo(gomega.ContainSubstring("bearer_token_file"))
		gomega.Expect(content).To(gomega.ContainSubstring("scheme: http\n"))
		gomega.Expect(content).To(gomega.ContainSubstring("replacement: $$1:9182"))
		gomega.Expect(verifyKubeletScrapeHardened(content, true)).To(gomega.Succeed())
	})

	ginkgo.It("fails closed: reports files it cannot read and still hardens the others", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		missing := filepath.Join(ginkgo.GinkgoT().TempDir(), "missing.yml")
		unhardened := applyKubeletScrapeTLSVerify([]string{missing, file}, nil)
		gomega.Expect(unhardened).To(gomega.Equal(map[string]bool{missing: true}))
		gomega.Expect(read(file)).To(gomega.ContainSubstring("insecure_skip_verify: false"))
	})

	ginkgo.It("fails closed: reports files that do not parse and leaves them unwritten", func() {
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		broken := writeTemp("cadvisorDefaultDs.yml", "scrape_configs: [\n  insecure_skip_verify: true\n")
		unhardened := applyKubeletScrapeTLSVerify([]string{broken}, nil)
		gomega.Expect(unhardened).To(gomega.HaveKey(broken))
		gomega.Expect(read(broken)).To(gomega.ContainSubstring("insecure_skip_verify: true"))
	})

	ginkgo.It("drops only the unhardened jobs from the default config list", func() {
		configs := []string{kubeletDefaultFileDs, cadvisorDefaultFileDs, coreDNSDefaultFile}
		gomega.Expect(dropUnhardenedConfigs(configs, map[string]bool{})).To(gomega.Equal(configs))
		gomega.Expect(dropUnhardenedConfigs(configs, map[string]bool{cadvisorDefaultFileDs: true})).
			To(gomega.Equal([]string{kubeletDefaultFileDs, coreDNSDefaultFile}))
	})
})

var _ = ginkgo.Describe("kubelet_scrape_tls_verify scope over the shipped default scrape configs", func() {
	// The shipped default scrape configs in the repo. Not defaultPromConfigPathPrefix: that is the in-image path and
	// other specs reassign it, so reading it here would depend on spec order.
	const shippedDefaultPromConfigDir = "../../../configmapparser/default-prom-configs/"
	// apiserverDefault.yml also skips verification with the bearer, but targets the kube-apiserver endpoint, which is
	// managed by the platform rather than this collector; it is intentionally out of scope for this setting.
	outOfScope := map[string]bool{apiserverDefaultFile: true}

	read := func(path string) string {
		content, err := os.ReadFile(path)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		return string(content)
	}

	ginkgo.It("covers exactly the kubelet/cAdvisor TLS jobs and the plain-HTTP Windows jobs", func() {
		gomega.Expect(kubeletScrapeTLSFiles).To(gomega.ConsistOf(
			kubeletDefaultFileRsSimple, kubeletDefaultFileRsAdvanced, kubeletDefaultFileDs,
			kubeletDefaultFileRsAdvancedWindowsDaemonset, cadvisorDefaultFileRsSimple,
			cadvisorDefaultFileRsAdvanced, cadvisorDefaultFileDs))
		gomega.Expect(nodeHTTPBearerFiles).To(gomega.ConsistOf(windowsExporterDefaultRsSimpleFile, windowsKubeProxyDefaultFileRsSimpleFile))
		gomega.Expect(kubeletScrapeTLSFiles).NotTo(gomega.ContainElement(apiserverDefaultFile))
	})

	// hardenShipped copies every shipped default scrape config (optionally converted to CRLF, as in the Windows image),
	// enables the setting and checks that exactly the guarded files are hardened.
	hardenShipped := func(crlf bool) {
		previous, had := os.LookupEnv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
		ginkgo.DeferCleanup(func() {
			if had {
				os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", previous)
			} else {
				os.Unsetenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY")
			}
		})
		os.Setenv("AZMON_KUBELET_SCRAPE_TLS_VERIFY", "true")
		dir := ginkgo.GinkgoT().TempDir()
		entries, err := os.ReadDir(shippedDefaultPromConfigDir)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		gomega.Expect(entries).NotTo(gomega.BeEmpty())
		guarded := map[string]bool{}
		for _, f := range append(append([]string{}, kubeletScrapeTLSFiles...), nodeHTTPBearerFiles...) {
			guarded[f] = true
		}
		var tlsCopies, bearerCopies []string
		originals := map[string]string{}
		for _, entry := range entries {
			if entry.IsDir() {
				continue
			}
			original := read(filepath.Join(shippedDefaultPromConfigDir, entry.Name()))
			if crlf {
				original = strings.ReplaceAll(strings.ReplaceAll(original, "\r\n", "\n"), "\n", "\r\n")
			}
			copyPath := filepath.Join(dir, entry.Name())
			gomega.Expect(os.WriteFile(copyPath, []byte(original), 0644)).To(gomega.Succeed())
			originals[copyPath] = original
			for _, f := range kubeletScrapeTLSFiles {
				if f == entry.Name() {
					tlsCopies = append(tlsCopies, copyPath)
				}
			}
			for _, f := range nodeHTTPBearerFiles {
				if f == entry.Name() {
					bearerCopies = append(bearerCopies, copyPath)
				}
			}
		}
		gomega.Expect(tlsCopies).To(gomega.HaveLen(len(kubeletScrapeTLSFiles)))
		gomega.Expect(bearerCopies).To(gomega.HaveLen(len(nodeHTTPBearerFiles)))

		gomega.Expect(applyKubeletScrapeTLSVerify(tlsCopies, bearerCopies)).To(gomega.BeEmpty())
		for _, path := range tlsCopies {
			content := read(path)
			gomega.Expect(verifyKubeletScrapeHardened(content, false)).To(gomega.Succeed(), path)
			gomega.Expect(strings.Count(content, "insecure_skip_verify: false")).To(gomega.Equal(1), path)
			gomega.Expect(content).To(gomega.ContainSubstring("bearer_token_file:"), path)
		}
		for _, path := range bearerCopies {
			gomega.Expect(verifyKubeletScrapeHardened(read(path), true)).To(gomega.Succeed(), path)
		}
		for _, path := range append(append([]string{}, tlsCopies...), bearerCopies...) {
			content := read(path)
			if crlf {
				gomega.Expect(strings.Count(content, "\r\n")).To(gomega.Equal(strings.Count(content, "\n")), "%s should keep CRLF line endings", path)
			} else {
				gomega.Expect(content).NotTo(gomega.ContainSubstring("\r"), path)
			}
		}
		for path, original := range originals {
			if !guarded[filepath.Base(path)] {
				gomega.Expect(read(path)).To(gomega.Equal(original), path)
			}
		}
	}

	ginkgo.It("hardens the shipped guarded jobs and leaves every other default scrape config unchanged (LF, as in the Linux image)", func() {
		hardenShipped(false)
	})

	ginkgo.It("hardens the shipped guarded jobs and leaves every other default scrape config unchanged (CRLF, as in the Windows image)", func() {
		hardenShipped(true)
	})

	ginkgo.It("has no other default job that sends the bearer token without server verification", func() {
		entries, err := os.ReadDir(shippedDefaultPromConfigDir)
		gomega.Expect(err).NotTo(gomega.HaveOccurred())
		covered := append(append([]string{}, kubeletScrapeTLSFiles...), nodeHTTPBearerFiles...)
		for _, entry := range entries {
			name := entry.Name()
			if entry.IsDir() || outOfScope[name] {
				continue
			}
			content := read(filepath.Join(shippedDefaultPromConfigDir, name))
			if !strings.Contains(content, "bearer_token_file") {
				continue
			}
			content = strings.ReplaceAll(content, "\r\n", "\n")
			if insecureSkipVerifyTrueRegex.MatchString(content) || strings.Contains(content, "scheme: http\n") {
				gomega.Expect(covered).To(gomega.ContainElement(name),
					"default job %s sends the bearer token without server verification but is not covered by kubelet_scrape_tls_verify", name)
			}
		}
	})
})
