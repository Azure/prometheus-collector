package shared

import (
	"fmt"
	"sort"
	"strings"

	"gopkg.in/yaml.v2"
)

// DropScrapeConfigsWithFileRefs removes custom Prometheus configuration that makes the
// collector read files from its own filesystem:
//   - scrape jobs that contain any *_file key (credentials_file, bearer_token_file,
//     password_file, client_secret_file, tls_config ca/cert/key files, kubeconfig_file, ...)
//     or http_headers.<name>.files;
//   - the top-level scrape_config_files list, which loads further scrape jobs from files;
//   - *_file keys anywhere else in the config. Offending global settings are removed;
//     any other top-level section that contains one is removed whole.
//
// file_sd_configs[].files is kept: it reads target lists, not credentials.
//
// It returns the filtered config, a description of each removed item, and an error.
// On error the returned config is empty, so callers that use it fail closed.
func DropScrapeConfigsWithFileRefs(promConfigYAML string) (string, []string, error) {
	var config map[interface{}]interface{}
	if err := yaml.Unmarshal([]byte(promConfigYAML), &config); err != nil {
		return "", nil, fmt.Errorf("parsing prometheus config: %w", err)
	}
	if len(config) == 0 {
		return promConfigYAML, nil, nil
	}

	var dropped []string
	keys := make([]string, 0, len(config))
	for key := range config {
		keys = append(keys, fmt.Sprint(key))
	}
	sort.Strings(keys)

	for _, key := range keys {
		value := config[key]
		switch key {
		case "scrape_configs":
			if value == nil {
				continue
			}
			jobs, ok := value.([]interface{})
			if !ok {
				return "", nil, fmt.Errorf("scrape_configs must be a list, got %T", value)
			}
			kept := make([]interface{}, 0, len(jobs))
			for index, job := range jobs {
				if refs := credentialFileRefs(job); len(refs) > 0 {
					dropped = append(dropped, fmt.Sprintf("%s (%s)", scrapeJobName(job, index), strings.Join(refs, ", ")))
					continue
				}
				kept = append(kept, job)
			}
			config[key] = kept
		case "scrape_config_files":
			delete(config, key)
			dropped = append(dropped, "scrape_config_files")
		case "global":
			if value == nil {
				continue
			}
			global, ok := value.(map[interface{}]interface{})
			if !ok {
				return "", nil, fmt.Errorf("global must be a map, got %T", value)
			}
			for globalKey, globalValue := range global {
				name := fmt.Sprint(globalKey)
				if strings.HasSuffix(name, "_file") || len(credentialFileRefs(globalValue)) > 0 {
					delete(global, globalKey)
					dropped = append(dropped, "global."+name)
				}
			}
		default:
			if strings.HasSuffix(key, "_file") || len(credentialFileRefs(value)) > 0 {
				delete(config, key)
				dropped = append(dropped, key)
			}
		}
	}
	if len(dropped) == 0 {
		return promConfigYAML, nil, nil
	}

	filtered, err := yaml.Marshal(config)
	if err != nil {
		return "", nil, fmt.Errorf("marshalling filtered prometheus config: %w", err)
	}
	return string(filtered), dropped, nil
}

func credentialFileRefs(node any) []string {
	var refs []string
	collectCredentialFileRefs("", "", node, &refs)
	sort.Strings(refs)
	return refs
}

func scrapeJobName(job any, index int) string {
	if values, ok := job.(map[interface{}]interface{}); ok {
		if name, ok := values["job_name"].(string); ok && name != "" {
			return name
		}
	}
	return fmt.Sprintf("scrape_configs[%d]", index)
}

// collectCredentialFileRefs walks node and records the path of every key that reads a
// file. listKey is the key whose list value contains node ("" otherwise); it is tracked
// structurally so a map key that merely looks like a path cannot spoof the
// file_sd_configs exemption.
func collectCredentialFileRefs(path, listKey string, node any, refs *[]string) {
	switch values := node.(type) {
	case map[interface{}]interface{}:
		for rawKey, value := range values {
			key := fmt.Sprint(rawKey)
			child := key
			if path != "" {
				child = path + "." + key
			}
			// file_sd_configs[].files lists target files; every other files key
			// (for example http_headers.<name>.files) sends file contents.
			if strings.HasSuffix(key, "_file") || (key == "files" && listKey != "file_sd_configs") {
				*refs = append(*refs, child)
				continue
			}
			if list, ok := value.([]interface{}); ok {
				for index, item := range list {
					collectCredentialFileRefs(fmt.Sprintf("%s[%d]", child, index), key, item, refs)
				}
				continue
			}
			collectCredentialFileRefs(child, "", value, refs)
		}
	case []interface{}:
		for index, item := range values {
			collectCredentialFileRefs(fmt.Sprintf("%s[%d]", path, index), "", item, refs)
		}
	}
}
