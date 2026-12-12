{{/*
One bearer token per release, shared by every MCP addon server and the Holmes
pod. Each addon container reads it as MCP_AUTH_TOKEN; Holmes sends it in the
Authorization header of every request (toolset-config.yaml). The chart-managed
Secret is created at deploy time by the auth-bootstrap hook Job, never
rendered, so `helm template`/ArgoCD output is deterministic.
*/}}

{{/*
Deployments of the enabled addons that read the token. The github PAT path and
the kubernetes addon run images that take no token, so they are left out.
*/}}
{{- define "holmes.mcpAuth.addonDeployments" -}}
{{- $a := .Values.mcpAddons -}}
{{- $names := list -}}
{{- if and $a.aws.enabled (not $a.aws.hosted.enabled) }}{{ $names = append $names (printf "%s-aws-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.azure.enabled }}{{ $names = append $names (printf "%s-azure-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.gcp.enabled }}{{ $names = append $names (printf "%s-gcp-mcp-server" .Release.Name) }}{{ end -}}
{{- if and $a.github.enabled $a.github.auth.githubApp.secretName }}{{ $names = append $names (printf "%s-github-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.gitlabMcp.enabled }}{{ $names = append $names (printf "%s-gitlab-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.sentry.enabled }}{{ $names = append $names (printf "%s-sentry-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.prefect.enabled }}{{ $names = append $names (printf "%s-prefect-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.kubernetesRemediation.enabled }}{{ $names = append $names (printf "%s-k8s-remediation-mcp-server" .Release.Name) }}{{ end -}}
{{- if $a.confluenceMcp.enabled }}{{ $names = append $names (printf "%s-confluence-mcp-server" .Release.Name) }}{{ end -}}
{{- toJson $names -}}
{{- end -}}

{{/* "true" when the token is in use: auth is on and an addon reads it. */}}
{{- define "holmes.mcpAuth.enabled" -}}
{{- if and .Values.mcpAddons.auth.enabled (include "holmes.mcpAuth.addonDeployments" . | fromJsonArray) }}true{{ end -}}
{{- end -}}

{{- define "holmes.mcpAuth.secretName" -}}
{{- if .Values.mcpAddons.auth.existingSecret -}}
{{- .Values.mcpAddons.auth.existingSecret -}}
{{- else -}}
{{- .Release.Name -}}-mcp-auth-token
{{- end -}}
{{- end -}}

{{/*
The addons that may run in their own namespace (config.namespace) cannot read
a Secret from the release namespace. The hook creates the Secret there only, so
such an addon needs existingSecret, created in both namespaces.
*/}}
{{- define "holmes.mcpAuth.validate" -}}
{{- if include "holmes.mcpAuth.enabled" . -}}
{{- range $addon := list "aws" "azure" "gcp" -}}
{{- $v := index $.Values.mcpAddons $addon -}}
{{- $ns := $v.config.namespace | default $.Release.Namespace -}}
{{- $hosted := and (eq $addon "aws") $v.hosted.enabled -}}
{{- if and $v.enabled (not $hosted) (ne $ns $.Release.Namespace) (not $.Values.mcpAddons.auth.existingSecret) -}}
{{- fail (printf "mcpAddons.%s.config.namespace is %q, but the shared MCP token Secret is created in the release namespace %q only. Set mcpAddons.auth.existingSecret to a Secret you create in both namespaces, or deploy the addon in the release namespace." $addon $ns $.Release.Namespace) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{/*
auth.rotation, as annotations for the Holmes and addon Deployments
(deploymentAnnotations also carries commonAnnotations). With the
generated token it goes on the Deployment itself: the change makes Helm/ArgoCD
run the auth-bootstrap hook, which replaces the token and restarts every pod
reading it, so it must not roll them a second time. With existingSecret there
is no hook, so it goes on the pod template (next to the Secret's checksum) to
roll them.
*/}}
{{- define "holmes.mcpAuth.rotation" -}}
{{- $rotation := .Values.mcpAddons.auth.rotation | default 0 -}}
{{- if and (kindIs "string" $rotation) (not (regexMatch "^[0-9]+$" $rotation)) -}}
{{- fail (printf "mcpAddons.auth.rotation must be a non-negative integer, got %q" $rotation) -}}
{{- end -}}
{{- $rotation | int64 | toString -}}
{{- end -}}

{{- define "holmes.mcpAuth.deploymentAnnotations" -}}
{{- include "holmes.commonAnnotations" . }}
{{- if and (include "holmes.mcpAuth.enabled" .) (not .Values.mcpAddons.auth.existingSecret) }}
robusta.dev/mcp-token-rotation: {{ include "holmes.mcpAuth.rotation" . | quote }}
{{- end }}
{{- end -}}

{{/*
Checksum of auth.existingSecret's token, so a plain `helm upgrade` after the
user changes it rolls the pods. lookup is empty under `helm template`/ArgoCD,
where the value is a constant; bump auth.rotation there instead.
*/}}
{{- define "holmes.mcpAuth.existingSecretChecksum" -}}
{{- $secret := lookup "v1" "Secret" .Release.Namespace .Values.mcpAddons.auth.existingSecret | default dict -}}
{{- dig "data" "token" "" $secret | sha256sum -}}
{{- end -}}

{{- define "holmes.mcpAuth.podAnnotations" -}}
{{- if and (include "holmes.mcpAuth.enabled" .) .Values.mcpAddons.auth.existingSecret -}}
robusta.dev/mcp-token-rotation: {{ include "holmes.mcpAuth.rotation" . | quote }}
checksum/mcp-auth-token: {{ include "holmes.mcpAuth.existingSecretChecksum" . }}
{{- end -}}
{{- end -}}

{{/*
env entries for an addon container. The images exit at startup without a
token unless told that none is configured.
*/}}
{{- define "holmes.mcpAuth.env" -}}
{{- if .Values.mcpAddons.auth.enabled }}
- name: MCP_AUTH_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "holmes.mcpAuth.secretName" . }}
      key: token
{{- else }}
- name: MCP_AUTH_DISABLED
  value: "true"
{{- end }}
{{- end -}}

{{/*
Adds the Authorization header to an mcp_servers config dict (in place).
Holmes renders {{ env.MCP_AUTH_TOKEN }} from its own env (holmes.yaml).
Usage: include "holmes.mcpAuth.addHeader" (dict "ctx" $ "config" $config)
*/}}
{{- define "holmes.mcpAuth.addHeader" -}}
{{- if .ctx.Values.mcpAddons.auth.enabled -}}
{{- $headers := .config.extra_headers | default dict -}}
{{- $_ := set $headers "Authorization" "Bearer {{ env.MCP_AUTH_TOKEN }}" -}}
{{- $_ := set .config "extra_headers" $headers -}}
{{- end -}}
{{- end -}}
