package configmapsettings

import (
	"fmt"
	"log"
	"os"
	"regexp"
	"strings"
)

// metricAccountNamePattern constrains default_metric_account_name to the characters a
// Geneva metric account can actually contain.
var metricAccountNamePattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$`)

// namespacePattern is the RFC 1123 label form required for Kubernetes namespace names.
var namespacePattern = regexp.MustCompile(`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`)

func (cp *ConfigProcessor) PopulateSettingValuesFromConfigMap(metricsConfigBySection map[string]map[string]string) {
	// Populate default metric account name
	if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
		if value, ok := settings["default_metric_account_name"]; ok {
			trimmed := strings.TrimSpace(value)
			if trimmed == "" || metricAccountNamePattern.MatchString(trimmed) {
				cp.DefaultMetricAccountName = trimmed
				log.Printf("Using configmap setting for default metric account name: %s\n", cp.DefaultMetricAccountName)
			} else {
				log.Printf("Ignoring invalid default_metric_account_name in configmap; using default\n")
			}
		}
	}

	// Populate cluster alias
	if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
		if value, ok := settings["cluster_alias"]; ok {
			cp.ClusterAlias = strings.TrimSpace(value)
			log.Printf("Got configmap setting for cluster_alias: %s\n", cp.ClusterAlias)
			if cp.ClusterAlias != "" {
				cp.ClusterAlias = regexp.MustCompile(`[^0-9a-zA-Z]+`).ReplaceAllString(cp.ClusterAlias, "_")
				cp.ClusterAlias = strings.Trim(cp.ClusterAlias, "_")
				log.Printf("After replacing non-alpha-numeric characters with '_': %s\n", cp.ClusterAlias)
			}
		}
	}

	// Populate operator settings
	if operatorEnabled := os.Getenv("AZMON_OPERATOR_ENABLED"); operatorEnabled != "" && strings.ToLower(operatorEnabled) == "true" {
		cp.IsOperatorEnabledChartSetting = true
		if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
			if value, ok := settings["operator_enabled"]; ok {
				cp.IsOperatorEnabled = value == "true"
				log.Printf("Configmap setting enabling operator: %t\n", cp.IsOperatorEnabled)
			}
		}
	} else {
		cp.IsOperatorEnabledChartSetting = false
	}

	// Populate secrets access namespaces
	if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
		if value, ok := settings["secrets_access_namespaces"]; ok {
			trimmed := strings.TrimSpace(value)
			if trimmed != "" {
				var namespaces []string
				for _, ns := range strings.Split(trimmed, ",") {
					ns = strings.TrimSpace(ns)
					if ns == "" {
						continue
					}
					if len(ns) > 63 || !namespacePattern.MatchString(ns) {
						log.Printf("Ignoring invalid namespace in secrets_access_namespaces\n")
						continue
					}
					namespaces = append(namespaces, ns)
				}
				cp.SecretsAccessNamespaces = namespaces
				log.Printf("Using configmap setting for secrets_access_namespaces in targetallocator: %v\n", cp.SecretsAccessNamespaces)
			} else {
				log.Printf("configmap setting secrets_access_namespaces is empty\n")
			}
		} else {
			log.Printf("configmap setting secrets_access_namespaces is not set\n")
		}
	}

	// Populate deny filesystem access through ServiceMonitors/PodMonitors (opt-in)
	if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
		if value, ok := settings["deny_fs_access_through_sms"]; ok {
			cp.DenyFSAccessThroughSMs = strings.ToLower(strings.TrimSpace(value)) == "true"
			log.Printf("Configmap setting deny_fs_access_through_sms: %t\n", cp.DenyFSAccessThroughSMs)
		}
		if value, ok := settings["deny_arbitrary_fs_access"]; ok {
			cp.DenyArbitraryFSAccess = strings.EqualFold(strings.TrimSpace(value), "true")
			log.Printf("Configmap setting deny_arbitrary_fs_access: %t\n", cp.DenyArbitraryFSAccess)
		}
		if value, ok := settings["restrict_prometheus_config_providers"]; ok {
			cp.RestrictPrometheusConfigProviders = strings.EqualFold(strings.TrimSpace(value), "true")
			log.Printf("Configmap setting restrict_prometheus_config_providers: %t\n", cp.RestrictPrometheusConfigProviders)
		}
	}

	if operatorHttpsEnabled := os.Getenv("OPERATOR_TARGETS_HTTPS_ENABLED"); operatorHttpsEnabled != "" && strings.ToLower(operatorHttpsEnabled) == "true" {
		cp.TargetallocatorHttpsEnabledChartSetting = true
		cp.TargetallocatorHttpsEnabled = true
		if settings, ok := metricsConfigBySection["prometheus-collector-settings"]; ok {
			if value, ok := settings["https_config"]; ok {
				if strings.ToLower(value) == "false" {
					cp.TargetallocatorHttpsEnabled = false
				}
				log.Printf("Configmap setting enabling https between TargetAllocator and Replicaset: %s\n", value)
			}
			log.Printf("Effective value for enabling https between TargetAllocator and Replicaset: %t\n", cp.TargetallocatorHttpsEnabled)
		}
	} else {
		cp.TargetallocatorHttpsEnabledChartSetting = false
		cp.TargetallocatorHttpsEnabled = false
	}
}

func (fcw *FileConfigWriter) WriteConfigToFile(filename string, configParser *ConfigProcessor) error {
	file, err := os.OpenFile(filename, os.O_RDWR|os.O_CREATE|os.O_TRUNC, 0644)
	if err != nil {
		return fmt.Errorf("exception while opening file for writing prometheus-collector config environment variables: %s", err)
	}
	defer file.Close()

	file.WriteString(fmt.Sprintf("AZMON_DEFAULT_METRIC_ACCOUNT_NAME=%s\n", configParser.DefaultMetricAccountName))
	file.WriteString(fmt.Sprintf("AZMON_CLUSTER_LABEL=%s\n", configParser.ClusterLabel))
	file.WriteString(fmt.Sprintf("AZMON_CLUSTER_ALIAS=%s\n", configParser.ClusterAlias))
	file.WriteString(fmt.Sprintf("AZMON_OPERATOR_ENABLED_CHART_SETTING=%t\n", configParser.IsOperatorEnabledChartSetting))
	if configParser.IsOperatorEnabled {
		file.WriteString(fmt.Sprintf("AZMON_OPERATOR_ENABLED=%t\n", configParser.IsOperatorEnabled))
		file.WriteString(fmt.Sprintf("AZMON_OPERATOR_ENABLED_CFG_MAP_SETTING=%t\n", configParser.IsOperatorEnabled))
	}
	file.WriteString(fmt.Sprintf("AZMON_OPERATOR_HTTPS_ENABLED_CHART_SETTING=%t\n", configParser.TargetallocatorHttpsEnabledChartSetting))
	file.WriteString(fmt.Sprintf("AZMON_OPERATOR_HTTPS_ENABLED=%t\n", configParser.TargetallocatorHttpsEnabled))
	if len(configParser.SecretsAccessNamespaces) > 0 {
		file.WriteString(fmt.Sprintf("AZMON_SECRETS_ACCESS_NAMESPACES=%s\n", strings.Join(configParser.SecretsAccessNamespaces, ",")))
	}
	// deny_arbitrary_fs_access covers every scrape config source, so it also turns on the
	// ServiceMonitor/PodMonitor file restriction.
	if configParser.DenyFSAccessThroughSMs || configParser.DenyArbitraryFSAccess {
		file.WriteString("AZMON_DENY_FS_ACCESS_THROUGH_SMS=true\n")
	}
	file.WriteString(fmt.Sprintf("AZMON_DENY_ARBITRARY_FS_ACCESS=%t\n", configParser.DenyArbitraryFSAccess))
	file.WriteString(fmt.Sprintf("AZMON_RESTRICT_PROMETHEUS_CONFIG_PROVIDERS=%t\n", configParser.RestrictPrometheusConfigProviders))
	return nil
}

func (c *Configurator) Configure(metricsConfigBySection map[string]map[string]string) {
	configSchemaVersion := os.Getenv("AZMON_AGENT_CFG_SCHEMA_VERSION")
	log.Printf("Configure:Print the value of AZMON_AGENT_CFG_SCHEMA_VERSION: %s\n", configSchemaVersion)

	if configSchemaVersion != "" && (strings.TrimSpace(configSchemaVersion) == "v1" || strings.TrimSpace(configSchemaVersion) == "v2") {
		if len(metricsConfigBySection) > 0 {
			c.ConfigParser.PopulateSettingValuesFromConfigMap(metricsConfigBySection)
		}
	} else {
		if _, err := os.Stat(c.ConfigLoader.ConfigMapMountPath); err == nil {
			log.Printf("Unsupported/missing config schema version - '%s', using defaults, please use supported schema version\n", configSchemaVersion)
		}
	}

	if mac := os.Getenv("MAC"); mac != "" && strings.TrimSpace(mac) == "true" {
		clusterArray := strings.Split(strings.TrimSpace(os.Getenv("CLUSTER")), "/")
		c.ConfigParser.ClusterLabel = clusterArray[len(clusterArray)-1]
	} else {
		c.ConfigParser.ClusterLabel = os.Getenv("CLUSTER")
	}

	if c.ConfigParser.ClusterAlias != "" && len(c.ConfigParser.ClusterAlias) > 0 {
		c.ConfigParser.ClusterLabel = c.ConfigParser.ClusterAlias
		log.Printf("Using clusterLabel from cluster_alias: %s\n", c.ConfigParser.ClusterAlias)
	}

	log.Printf("AZMON_CLUSTER_ALIAS: '%s'\n", c.ConfigParser.ClusterAlias)
	log.Printf("AZMON_CLUSTER_LABEL: %s\n", c.ConfigParser.ClusterLabel)

	err := c.ConfigWriter.WriteConfigToFile(c.ConfigFilePath, c.ConfigParser)
	if err != nil {
		log.Printf("%v\n", err)
		return
	}
}

func parseConfigAndSetEnvInFile(metricsConfigBySection map[string]map[string]string) {

	operatorHttpsEnabled := false
	if strings.ToLower(os.Getenv("OPERATOR_TARGETS_HTTPS_ENABLED")) == "true" {
		operatorHttpsEnabled = true
	}

	configurator := &Configurator{
		ConfigLoader:   &FilesystemConfigLoader{ConfigMapMountPath: collectorSettingsMountPath},
		ConfigParser:   &ConfigProcessor{TargetallocatorHttpsEnabled: operatorHttpsEnabled},
		ConfigWriter:   &FileConfigWriter{ConfigProcessor: &ConfigProcessor{}},
		ConfigFilePath: collectorSettingsEnvVarPath,
	}

	configurator.Configure(metricsConfigBySection)
}
