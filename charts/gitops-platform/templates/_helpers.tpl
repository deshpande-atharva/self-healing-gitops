{{/*
Expand the name of the chart.
*/}}
{{- define "gitops-platform.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "gitops-platform.fullname" -}}
{{- printf "%s-%s" (include "gitops-platform.name" .) .Release.Name | trunc 63 | trimSuffix "-" }}
{{- end }}
