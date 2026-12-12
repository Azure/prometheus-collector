package configmapsettings

import (
	"os"
	"path/filepath"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
)

var _ = Describe("ConfigMapSettings", func() {
	Describe("configurePodAnnotationSettings", func() {
		section := func(regex string) map[string]map[string]string {
			return map[string]map[string]string{
				"pod-annotation-based-scraping": {"podannotationnamespaceregex": regex},
			}
		}

		BeforeEach(func() {
			original := podAnnotationEnvVarPath
			podAnnotationEnvVarPath = filepath.Join(GinkgoT().TempDir(), "pod_annotation_env")
			DeferCleanup(func() { podAnnotationEnvVarPath = original })
		})

		It("should write the config to the output file", func() {
			Expect(configurePodAnnotationSettings(section("^namespace-regex|namespace-regex-2$"))).To(Succeed())

			content, err := os.ReadFile(podAnnotationEnvVarPath)
			Expect(err).NotTo(HaveOccurred())
			Expect(string(content)).To(Equal("AZMON_PROMETHEUS_POD_ANNOTATION_NAMESPACES_REGEX=^namespace-regex|namespace-regex-2$\nAZMON_PROMETHEUS_POD_ANNOTATION_SCRAPING_ENABLED=true\n"))
		})

		It("should return an error when the configmap is not mounted", func() {
			err := configurePodAnnotationSettings(nil)
			Expect(err).To(MatchError(ContainSubstring("configmap section not mounted, using defaults")))
		})

		It("should return an error when the out file cannot be created", func() {
			podAnnotationEnvVarPath = "/path/to/nonexistent/file"
			err := configurePodAnnotationSettings(section("^namespace-regex$"))
			Expect(err).To(MatchError(ContainSubstring("error opening file")))
		})

		It("should return an error for an invalid namespace regex", func() {
			err := configurePodAnnotationSettings(section("invalid-regex("))
			Expect(err).To(MatchError(ContainSubstring("Invalid namespace regex for pod annotations")))
		})
	})
})
