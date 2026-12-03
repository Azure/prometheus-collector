package shared

import (
	"fmt"
	"os"
	"strings"
)

// DisableCustomConfigVariableExpansionEnvVar is set to "true" when the
// prometheus-collector-settings key disable_custom_config_variable_expansion is enabled.
// When set, every '$' in string values of the custom Prometheus scrape config is kept literal
// instead of being interpreted as a ${...} reference by the collector's config resolver.
const DisableCustomConfigVariableExpansionEnvVar = "AZMON_DISABLE_CUSTOM_CONFIG_VARIABLE_EXPANSION"

// IsCustomConfigVariableExpansionDisabled reports whether the opt-in setting is enabled.
func IsCustomConfigVariableExpansionDisabled() bool {
	return strings.EqualFold(strings.TrimSpace(os.Getenv(DisableCustomConfigVariableExpansionEnvVar)), "true")
}

// EscapeDollarSigns doubles every '$' so the collector's config resolver treats it literally.
// An existing "$$" is collapsed first so input that is already escaped is not double escaped.
// This is the same normalization the validator applies to relabel regex and replacement fields.
func EscapeDollarSigns(s string) string {
	s = strings.ReplaceAll(s, "$$", "$")
	return strings.ReplaceAll(s, "$", "$$")
}

// escapeStaticTarget escapes a static_configs target while keeping the supported
// $NODE_NAME and $NODE_IP references resolvable.
func escapeStaticTarget(s string) string {
	s = EscapeDollarSigns(s)
	s = strings.ReplaceAll(s, "$$NODE_NAME", "${env:NODE_NAME}")
	return strings.ReplaceAll(s, "$$NODE_IP", "${env:NODE_IP}")
}

// isRelabelRegexOrReplacement matches scrape_configs[].(metric_)relabel_configs[].(regex|replacement),
// which already have dedicated escaping in the validator and unescaping in the config reader.
func isRelabelRegexOrReplacement(path []string) bool {
	return len(path) == 5 &&
		path[0] == "scrape_configs" &&
		(path[2] == "relabel_configs" || path[2] == "metric_relabel_configs") &&
		(path[4] == "regex" || path[4] == "replacement")
}

// isStaticTarget matches scrape_configs[].static_configs[].targets[].
func isStaticTarget(path []string) bool {
	return len(path) == 6 &&
		path[0] == "scrape_configs" &&
		path[2] == "static_configs" &&
		path[4] == "targets"
}

// walkStringValues calls fn for every string value in node (maps and lists produced by
// gopkg.in/yaml.v2) and replaces the value with the result. Map keys are not modified.
func walkStringValues(node interface{}, path []string, fn func(path []string, s string) string) interface{} {
	switch v := node.(type) {
	case string:
		return fn(path, v)
	case map[interface{}]interface{}:
		for k, child := range v {
			v[k] = walkStringValues(child, append(path[:len(path):len(path)], fmt.Sprint(k)), fn)
		}
		return v
	case map[string]interface{}:
		for k, child := range v {
			v[k] = walkStringValues(child, append(path[:len(path):len(path)], k), fn)
		}
		return v
	case []interface{}:
		for i, child := range v {
			v[i] = walkStringValues(child, append(path[:len(path):len(path)], "[]"), fn)
		}
		return v
	default:
		return v
	}
}

// EscapePromConfigStringValues escapes '$' in every string value of a Prometheus config so the
// collector's config resolver does not expand ${...} references in it. Relabel regex and
// replacement fields are left untouched because the validator escapes them separately.
// Static targets keep the supported $NODE_NAME and $NODE_IP references.
func EscapePromConfigStringValues(promConfig map[string]interface{}) {
	walkStringValues(promConfig, nil, func(path []string, s string) string {
		switch {
		case isRelabelRegexOrReplacement(path):
			return s
		case isStaticTarget(path):
			return escapeStaticTarget(s)
		default:
			return EscapeDollarSigns(s)
		}
	})
}

// UnescapePromConfigStringValues reverses EscapePromConfigStringValues for consumers that read the
// generated collector config without running the config resolver (for example the target allocator).
// Relabel regex and replacement fields are left untouched because the config reader unescapes them separately.
func UnescapePromConfigStringValues(promConfig map[string]interface{}) {
	walkStringValues(promConfig, nil, func(path []string, s string) string {
		if isRelabelRegexOrReplacement(path) {
			return s
		}
		return strings.ReplaceAll(s, "$$", "$")
	})
}
