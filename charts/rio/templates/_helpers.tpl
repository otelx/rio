{{- define "rio.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- define "rio.fullname" -}}
{{- default (printf "%s-%s" .Release.Name (include "rio.name" .)) .Values.fullnameOverride | trunc 40 | trimSuffix "-" -}}
{{- end -}}
{{- define "rio.sa" -}}
{{- default (include "rio.fullname" .) .Values.serviceAccount.name -}}
{{- end -}}
{{- define "rio.tlsName" -}}
{{- default (printf "%s-tls" (include "rio.fullname" .)) .Values.webhook.tls.secretName -}}
{{- end -}}
{{- define "rio.image" -}}
{{- if .digest -}}{{ .repository }}@{{ .digest }}{{- else -}}{{ .repository }}:{{ .tag }}{{- end -}}
{{- end -}}
{{- define "rio.selector" -}}
app.kubernetes.io/name: {{ include "rio.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: operator
{{- end -}}
{{- define "rio.labels" -}}
{{- with .Values.commonLabels }}{{ toYaml . }}{{ end }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{ include "rio.selector" . }}
{{- end -}}
{{- define "rio.annotations" -}}
{{- with .Values.commonAnnotations }}{{ toYaml . }}{{ end }}
helm.sh/resource-policy: keep
meta.helm.sh/release-name: {{ .Release.Name | quote }}
meta.helm.sh/release-namespace: {{ .Release.Namespace | quote }}
{{- end -}}
{{- define "rio.owner" -}}{{ .Release.Namespace }}/{{ .Release.Name }}{{- end -}}
{{- define "rio.retained" -}}
{{- $name := include "rio.fullname" . -}}
{{- $ns := .Release.Namespace -}}
{{- $items := list
 (dict "group" "admissionregistration.k8s.io" "version" "v1" "resource" "mutatingwebhookconfigurations" "name" $name)
 (dict "group" "apps" "version" "v1" "resource" "deployments" "namespace" $ns "name" $name)
 (dict "group" "" "version" "v1" "resource" "services" "namespace" $ns "name" $name) -}}
{{- if .Values.rbac.create -}}
{{- $items = concat $items (list
 (dict "group" "rbac.authorization.k8s.io" "version" "v1" "resource" "clusterrolebindings" "name" $name)
 (dict "group" "rbac.authorization.k8s.io" "version" "v1" "resource" "clusterroles" "name" "rio-operator")
 (dict "group" "rbac.authorization.k8s.io" "version" "v1" "resource" "rolebindings" "namespace" $ns "name" $name)
 (dict "group" "rbac.authorization.k8s.io" "version" "v1" "resource" "roles" "namespace" $ns "name" $name)) -}}
{{- end -}}
{{- if .Values.serviceAccount.create -}}
{{- $items = append $items (dict "group" "" "version" "v1" "resource" "serviceaccounts" "namespace" $ns "name" (include "rio.sa" .)) -}}
{{- end -}}
{{- if eq .Values.webhook.tls.mode "generated" -}}
{{- $items = append $items (dict "group" "" "version" "v1" "resource" "secrets" "namespace" $ns "name" (include "rio.tlsName" .)) -}}
{{- end -}}
{{- if eq .Values.webhook.tls.mode "certManager" -}}
{{- $items = append $items (dict "group" "cert-manager.io" "version" "v1" "resource" "certificates" "namespace" $ns "name" $name) -}}
{{- end -}}
{{ toJson $items }}
{{- end -}}
{{- define "rio.scheduling" -}}
securityContext: {{ toYaml .Values.podSecurityContext | nindent 2 }}
{{- with .Values.imagePullSecrets }}
imagePullSecrets: {{ toYaml . | nindent 2 }}
{{- end }}
nodeSelector: {{ toYaml .Values.nodeSelector | nindent 2 }}
{{- with .Values.tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.affinity }}
affinity: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.topologySpreadConstraints }}
topologySpreadConstraints: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .Values.priorityClassName }}
priorityClassName: {{ . | quote }}
{{- end }}
{{- end -}}
