package configmapsettings

import (
	"os"

	ginkgo "github.com/onsi/ginkgo/v2"
	gomega "github.com/onsi/gomega"
)

var _ = ginkgo.Describe("When deny_arbitrary_fs_access filters custom scrape configuration", func() {
	const fileRefConfig = "scrape_configs:\n- job_name: safe\n  static_configs:\n  - targets: [localhost:9090]\n- job_name: file-ref\n  authorization:\n    credentials_file: /var/run/secrets/token\n"

	ginkgo.It("leaves the custom config unchanged when the setting is off", func() {
		ginkgo.GinkgoT().Setenv("AZMON_DENY_ARBITRARY_FS_ACCESS", "false")
		gomega.Expect(dropScrapeConfigsWithFileAccess(fileRefConfig)).To(gomega.Equal(fileRefConfig))
	})

	ginkgo.It("drops jobs that read files when the setting is on", func() {
		ginkgo.GinkgoT().Setenv("AZMON_DENY_ARBITRARY_FS_ACCESS", "true")
		filtered := dropScrapeConfigsWithFileAccess(fileRefConfig)
		gomega.Expect(filtered).To(gomega.ContainSubstring("job_name: safe"))
		gomega.Expect(filtered).NotTo(gomega.ContainSubstring("file-ref"))
		gomega.Expect(filtered).NotTo(gomega.ContainSubstring("credentials_file"))
	})

	ginkgo.It("drops all custom configuration when the config cannot be checked", func() {
		ginkgo.GinkgoT().Setenv("AZMON_DENY_ARBITRARY_FS_ACCESS", "true")
		gomega.Expect(dropScrapeConfigsWithFileAccess("scrape_configs: [")).To(gomega.BeEmpty())
	})

	ginkgo.It("reports file and provider usage while the restrictions are off", func() {
		ginkgo.GinkgoT().Setenv("AZMON_DENY_ARBITRARY_FS_ACCESS", "false")
		ginkgo.GinkgoT().Setenv("AZMON_CUSTOM_CONFIG_FILE_REF_FIELDS", "")
		ginkgo.GinkgoT().Setenv("AZMON_CUSTOM_CONFIG_PROVIDER_REFS", "")
		setCustomConfigRefTelemetry(fileRefConfig + "  static_configs:\n  - targets: ['${env:SECRET}']\n")
		gomega.Expect(os.Getenv("AZMON_CUSTOM_CONFIG_FILE_REF_FIELDS")).To(gomega.Equal("credentials_file"))
		gomega.Expect(os.Getenv("AZMON_CUSTOM_CONFIG_PROVIDER_REFS")).To(gomega.Equal("env"))
	})
})
