{{- define "ama-metrics.aclDaemonSets" -}}
{{- range $index, $document := splitList "\n---" . -}}
{{- if trim $document -}}
{{- $object := fromYaml $document -}}
{{- if $index }}{{ "\n---\n" }}{{ end -}}
{{- if and (eq $object.kind "DaemonSet") (hasPrefix "ama-metrics-node" $object.metadata.name) -}}
  {{- range $acl := list false true -}}
    {{- $daemonSet := deepCopy $object -}}
    {{- $spec := $daemonSet.spec.template.spec -}}
    {{- if $acl -}}
      {{- $_ := set $daemonSet.metadata "name" (printf "%s-acl" $object.metadata.name) -}}
      {{- $_ := set $daemonSet.spec.selector.matchLabels "kubernetes.azure.com/selinux-profile" "acl" -}}
      {{- $_ := set $daemonSet.spec.template.metadata.labels "kubernetes.azure.com/selinux-profile" "acl" -}}
      {{- range $container := $spec.containers -}}
        {{- if has $container.name (list "prometheus-collector" "addon-token-adapter") -}}
          {{- $security := $container.securityContext | default dict -}}
          {{- $_ := set $security "seLinuxOptions" (dict "type" "spc_t") -}}
          {{- $_ := set $container "securityContext" $security -}}
        {{- end -}}
      {{- end -}}
    {{- end -}}
    {{- range $term := $spec.affinity.nodeAffinity.requiredDuringSchedulingIgnoredDuringExecution.nodeSelectorTerms -}}
      {{- $requirement := dict "key" "kubernetes.azure.com/os-sku" "operator" (ternary "In" "NotIn" $acl) "values" (list "AzureContainerLinux") -}}
      {{- $_ := set $term "matchExpressions" (append ($term.matchExpressions | default list) $requirement) -}}
    {{- end -}}
    {{- if $acl }}{{ "\n---\n" }}{{ end -}}
    {{- toYaml $daemonSet -}}
  {{- end -}}
{{- else -}}
  {{- $document -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}