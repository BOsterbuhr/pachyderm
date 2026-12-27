{{- define "pam.fullname" -}}
{{- .Release.Name -}}
{{- end -}}

{{- define "pam.selectorLabels" -}}
app.kubernetes.io/name: agent-manager
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}

{{- define "pam.labels" -}}
{{ include "pam.selectorLabels" . }}
app.kubernetes.io/managed-by: {{ .Release.Service | quote }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | quote }}
{{- end -}}

{{- define "pam.managerHost" -}}
{{ printf "%s.%s.svc.%s" (include "pam.fullname" .) .Release.Namespace .Values.clusterDomain }}
{{- end -}}

{{- define "pam.image" -}}
{{- if .Values.image.digest -}}
{{ printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else -}}
{{ printf "%s:%s" .Values.image.repository (required "set image.tag or image.digest" .Values.image.tag) }}
{{- end -}}
{{- end -}}

{{- define "pam.pullSecrets" -}}
{{- with .Values.image.pullSecrets }}
imagePullSecrets:
  {{- range . }}
  - name: {{ . | quote }}
  {{- end }}
{{- end }}
{{- end -}}

{{- define "pam.securityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}

{{- define "pam.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 1000
runAsGroup: 1000
fsGroup: 1000
seccompProfile:
  type: RuntimeDefault
{{- end -}}

{{- define "pam.placement" -}}
{{- with .nodeSelector }}
nodeSelector: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .tolerations }}
tolerations: {{ toYaml . | nindent 2 }}
{{- end }}
{{- with .affinity }}
affinity: {{ toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{- define "pam.sharedEnv" -}}
- name: PAM_PORTABLE
  value: "true"
- name: PAM_MANAGER_HOST
  value: {{ include "pam.managerHost" . | quote }}
- name: PAM_MODEL_NAME
  value: {{ .Values.model.name | quote }}
- name: PAM_SANDBOX_DRIVER
  value: kubernetes
- name: PAM_SANDBOX_NAMESPACE
  value: {{ .Values.sandbox.namespace | quote }}
- name: PAM_SANDBOX_IMAGE
  value: {{ .Values.sandbox.image | quote }}
- name: PAM_SANDBOX_RUNTIME_CLASS
  value: {{ .Values.sandbox.runtimeClassName | quote }}
- name: PAM_SANDBOX_SERVICE_ACCOUNT
  value: {{ printf "%s-sandbox" .Release.Name | quote }}
- name: PAM_SANDBOX_RELEASE
  value: {{ .Release.Name | quote }}
{{- end -}}
