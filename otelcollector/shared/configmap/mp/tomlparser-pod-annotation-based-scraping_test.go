package configmapsettings

import (
	"os"
	"path/filepath"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
)

var _ = Describe("configurePodAnnotationSettings", func() {
	var origEnvVarPath string

	BeforeEach(func() {
		origEnvVarPath = podAnnotationEnvVarPath
		podAnnotationEnvVarPath = filepath.Join(GinkgoT().TempDir(), "out")
	})

	AfterEach(func() {
		podAnnotationEnvVarPath = origEnvVarPath
	})

	section := func(regex string) map[string]map[string]string {
		return map[string]map[string]string{
			"pod-annotation-based-scraping": {"podannotationnamespaceregex": regex},
		}
	}

	It("writes the namespace regex and enabled flag to the output file", func() {
		Expect(configurePodAnnotationSettings(section("^namespace-regex|namespace-regex-2$"))).To(Succeed())

		content, err := os.ReadFile(podAnnotationEnvVarPath)
		Expect(err).NotTo(HaveOccurred())
		Expect(string(content)).To(Equal("AZMON_PROMETHEUS_POD_ANNOTATION_NAMESPACES_REGEX=^namespace-regex|namespace-regex-2$\nAZMON_PROMETHEUS_POD_ANNOTATION_SCRAPING_ENABLED=true\n"))
	})

	It("returns an error when the configmap is not mounted", func() {
		err := configurePodAnnotationSettings(nil)
		Expect(err).To(MatchError(ContainSubstring("configmap section not mounted, using defaults")))
	})

	It("returns an error when the output file cannot be created", func() {
		podAnnotationEnvVarPath = filepath.Join(GinkgoT().TempDir(), "missing-dir", "out")
		err := configurePodAnnotationSettings(section("^ns$"))
		Expect(err).To(MatchError(ContainSubstring("error opening file")))
	})

	It("returns an error for an invalid namespace regex", func() {
		err := configurePodAnnotationSettings(section("invalid-regex("))
		Expect(err).To(MatchError(ContainSubstring("Invalid namespace regex for pod annotations")))
	})
})