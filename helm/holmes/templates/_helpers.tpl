{{/*
Return the service account name to use
*/}}
{{- define "holmes.serviceAccountName" -}}
{{- if .Values.customServiceAccountName -}}
{{ .Values.customServiceAccountName }}
{{- else if .Values.createServiceAccount -}}
{{ .Release.Name }}-holmes-service-account
{{- else -}}
default
{{- end -}}
{{- end -}}

{{/*
Determine if this is a Robusta (hosted) environment.
Returns "true" if ROBUSTA_UI_DOMAIN is not set OR ends with "robusta.dev"
*/}}
{{- define "holmes.isSaasEnvironment" -}}
{{- $robustaUiDomain := "" -}}
{{- range .Values.additionalEnvVars -}}
  {{- if eq .name "ROBUSTA_UI_DOMAIN" -}}
    {{- $robustaUiDomain = .value -}}
  {{- end -}}
{{- end -}}
{{- if or (eq $robustaUiDomain "") (hasSuffix ".robusta.dev" $robustaUiDomain) -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/*
- If enableTelemetry field exists in values: use its value
- If field does not exist: true for SaaS environments, false otherwise
*/}}
{{- define "holmes.enableTelemetry" -}}
{{- if hasKey .Values "enableTelemetry" -}}
{{- .Values.enableTelemetry -}}
{{- else if eq (include "holmes.isSaasEnvironment" .) "true" -}}
true
{{- else -}}
false
{{- end -}}
{{- end -}}

{{/*
Common annotations to apply to all objects created by this chart.
Usage: {{- include "holmes.commonAnnotations" . | nindent 4 }}
*/}}
{{- define "holmes.commonAnnotations" -}}
{{- range $key, $val := .Values.commonAnnotations }}
{{ $key | toYaml }}: {{ $val | toString | toYaml }}
{{- end }}
{{- end }}

{{/*
Common labels to apply to all objects created by this chart.
Reserved keys used in selector.matchLabels are rejected to prevent
Deployment reconciliation failures caused by label divergence.
Usage: {{- include "holmes.commonLabels" . | nindent 4 }}
*/}}
{{- define "holmes.commonLabels" -}}
{{- $reserved := list
    "app"
    "app.kubernetes.io/name"
    "app.kubernetes.io/instance"
    "app.kubernetes.io/component"
    "app.kubernetes.io/part-of"
    "app.kubernetes.io/managed-by" -}}
{{- with .Values.commonLabels }}
{{- range $key, $val := . }}
{{- if has $key $reserved }}
{{- fail (printf "commonLabels: key %q is reserved and cannot be overridden" $key) }}
{{- end }}
{{ $key | toYaml }}: {{ $val | toString | toYaml }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Checksum of the Secret DATA behind every skillRepos credential, for the
pod-template annotation: env comes from these Secrets via secretKeyRef, which
does not restart pods when the data rotates, so the rollout must be triggered
here. During `helm template` (no cluster) lookup returns nothing and the
checksum is stable.
*/}}
{{- define "holmes.skillRepoSecretsChecksum" -}}
{{- $parts := list -}}
{{- range .Values.skillRepos -}}
{{- with .tokenSecret -}}
{{- $existing := lookup "v1" "Secret" $.Release.Namespace .name -}}
{{- if and $existing $existing.data (hasKey $existing.data .key) -}}
{{- $parts = append $parts (dict "name" .name "key" .key "value" (index $existing.data .key)) -}}
{{- end -}}
{{- end -}}
{{- with .githubApp -}}
{{- with .privateKeySecret -}}
{{- $existing := lookup "v1" "Secret" $.Release.Namespace .name -}}
{{- if and $existing $existing.data (hasKey $existing.data .key) -}}
{{- $parts = append $parts (dict "name" .name "key" .key "value" (index $existing.data .key)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- end -}}
{{- /* Structured records, not joined values: concatenation would hash two
       adjacent secrets whose contents merely shifted a boundary identically. */ -}}
{{- toJson $parts | sha256sum -}}
{{- end -}}

{{/*
Names of the Secrets a piece of the values refers to, as a JSON list, at any
depth. A part with `enabled: false` is skipped, since its Secret is not used.
*/}}
{{- define "holmes.secretNames" -}}
{{- $names := list -}}
{{- if and (kindIs "map" .) (ne (toString .enabled) "false") -}}
{{- range $key, $value := . -}}
{{- if and (has $key (list "secretName" "existingSecret")) (kindIs "string" $value) -}}
{{- $names = append $names $value -}}
{{- else if and (has $key (list "secretKeyRef" "secretRef" "secret")) (kindIs "map" $value) (hasKey $value "name") -}}
{{- $names = append $names $value.name -}}
{{- else -}}
{{- $names = concat $names (include "holmes.secretNames" $value | fromJsonArray) -}}
{{- end -}}
{{- end -}}
{{- else if kindIs "slice" . -}}
{{- range . -}}
{{- $names = concat $names (include "holmes.secretNames" . | fromJsonArray) -}}
{{- end -}}
{{- end -}}
{{- toJson $names -}}
{{- end -}}

{{/*
Pod annotation that changes when a Secret the pod reads at startup changes, so
`helm upgrade` replaces the pod. It hashes each Secret's resourceVersion, so
that nothing derived from the data ends up on the pod. Empty when no such Secret
is found, which is always the case under `helm template`/ArgoCD, where lookup
returns nothing.
Usage: include "holmes.secretsAnnotation" (dict "namespace" $ns "values" $values)
*/}}
{{- define "holmes.secretsAnnotation" -}}
{{- $versions := dict -}}
{{- range include "holmes.secretNames" .values | fromJsonArray | compact -}}
{{- with lookup "v1" "Secret" $.namespace . -}}
{{- $_ := set $versions .metadata.name .metadata.resourceVersion -}}
{{- end -}}
{{- end -}}
{{- if $versions -}}
checksum/secrets: {{ toJson $versions | sha256sum }}
{{- end -}}
{{- end -}}

{{/*
The annotation for the Holmes pod. skillRepos and mcpAddons.auth have
annotations of their own. The TLS Secret counts only when the server also takes
the key password or the CA from it, since it picks up a new certificate itself.
*/}}
{{- define "holmes.podSecretsAnnotation" -}}
{{- $values := list .Values.additionalEnvVars .Values.additional_env_vars .Values.additional_env_froms .Values.additionalVolumes .Values.initContainers -}}
{{- if include "holmes.apiAuthEnabled" . -}}
{{- $values = append $values .Values.apiAuth -}}
{{- end -}}
{{- range .Values.extraEnvVarsSecrets -}}
{{- $values = append $values (dict "secretName" .) -}}
{{- end -}}
{{- with .Values.tls -}}
{{- if or .keyfilePasswordSecretKey .caCertsSecretKey -}}
{{- $values = append $values . -}}
{{- end -}}
{{- end -}}
{{- with .Values.mcpAddons.github -}}
{{- if and .enabled (not .auth.githubApp.secretName) -}}
{{- $values = append $values .auth -}}
{{- end -}}
{{- end -}}
{{- if include "holmes.kubernetesMcp.inHolmesPod" . -}}
{{- $values = append $values .Values.mcpAddons.kubernetes.config -}}
{{- end -}}
{{- include "holmes.secretsAnnotation" (dict "namespace" .Release.Namespace "values" $values) -}}
{{- end -}}

{{- define "holmes.apiAuthEnabled" -}}
{{- if and .Values.apiAuth.enabled (not (regexMatch "(?m)^- name: HOLMES_API_KEY$" (toYaml (concat (.Values.additionalEnvVars | default list) (.Values.additional_env_vars | default list))))) }}true{{- end }}
{{- end }}

{{- define "holmes.apiAuthEnv" -}}
{{- if include "holmes.apiAuthEnabled" . }}
- name: HOLMES_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.apiAuth.existingSecret | default (printf "%s-holmes-api-auth" .Release.Name) }}
      key: apiKey
- name: HOLMES_API_AUTH_CHECKSUM  # rolls the pods when apiAuth changes
  value: {{ toYaml .Values.apiAuth | sha256sum }}
{{- end }}
{{- end }}
