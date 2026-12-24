# Helm ✓

!!! info "Enabled by default in the Holmes CLI"
    The Holmes CLI enables this toolset by default when `helm` is installed. The Holmes server, which the Helm charts deploy, loads it only when the config enables it, as in [Configuration](#configuration) below.

By enabling this toolset, HolmesGPT will be able to provide read access to a cluster's Helm charts and releases.

!!! note "This cluster only"
    This toolset reads only the cluster the Holmes agent runs in (or, when Holmes is given a kubeconfig, the kubeconfig's current context). To use it in an investigation of another cluster, see [Cross-Cluster Tools](../cross-cluster-tools.md).

## Configuration

In Kubernetes, the `secrets` rule is needed because Helm stores each release's record as a Secret. Unless `namespaceScopedRBAC` is `true`, the chart puts these rules in a ClusterRole, which lets Holmes read every Secret in the cluster. To limit Holmes to the namespace it runs in, use [Release namespace only](#release-namespace-only) below.

```yaml-toolset-config
toolsets:
    helm/core:
        enabled: true
customClusterRoleRules:
    - apiGroups: [""]
      resources: ["secrets", "pods", "services", "configmaps", "persistentvolumeclaims"]
      verbs: ["get", "list", "watch"]
    - apiGroups: [""]
      resources: ["namespaces"]
      verbs: ["get"]
    - apiGroups: ["apps"]
      resources: ["deployments", "statefulsets", "daemonsets"]
      verbs: ["get", "list", "watch"]
    - apiGroups: ["batch"]
      resources: ["jobs", "cronjobs"]
      verbs: ["get", "list", "watch"]
    - apiGroups: ["networking.k8s.io"]
      resources: ["ingresses"]
      verbs: ["get", "list", "watch"]
```

### Release namespace only

With `namespaceScopedRBAC: true`, the chart renders all of Holmes's RBAC rules, not only these, as a Role and RoleBinding in the release namespace. Holmes can then read Secrets, Helm releases and every other resource only in that namespace, and cluster-scoped resources such as nodes not at all. `helm_list` then needs the `namespace` parameter; without it, the call returns a forbidden error.

```yaml-helm-values
namespaceScopedRBAC: true

toolsets:
    helm/core:
        enabled: true
customClusterRoleRules:
    - apiGroups: [""]
      resources: ["secrets", "pods", "services", "configmaps", "persistentvolumeclaims"]
      verbs: ["get", "list", "watch"]
    - apiGroups: ["apps"]
      resources: ["deployments", "statefulsets", "daemonsets"]
      verbs: ["get", "list", "watch"]
    - apiGroups: ["batch"]
      resources: ["jobs", "cronjobs"]
      verbs: ["get", "list", "watch"]
    - apiGroups: ["networking.k8s.io"]
      resources: ["ingresses"]
      verbs: ["get", "list", "watch"]
```

## Capabilities

--8<-- "snippets/toolset_capabilities_intro.md"

| Tool Name | Description |
|-----------|-------------|
| helm_list | List the Helm releases in every namespace, or in one namespace when given |
| helm_values | Use to gather Helm values or any released helm chart |
| helm_status | Check the status of a Helm release |
| helm_history | Get the revision history of a Helm release |
| helm_manifest | Fetch the generated Kubernetes manifest for a Helm release |
| helm_hooks | Get the hooks for a Helm release |
| helm_chart | Show the chart used to create a Helm release |
| helm_notes | Show the notes provided by the Helm chart |
