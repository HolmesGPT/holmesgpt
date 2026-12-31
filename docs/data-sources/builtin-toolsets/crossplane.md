# Crossplane

By enabling this toolset, HolmesGPT will be able to troubleshoot Crossplane-managed infrastructure by inspecting providers, compositions, claims, composite resources, and managed resources across the full resource hierarchy.

!!! note "This cluster only"
    This toolset reads only the cluster the Holmes agent runs in (or, when Holmes is given a kubeconfig, the kubeconfig's current context). To use it in an investigation of another cluster, see [Cross-Cluster Tools](../cross-cluster-tools.md).

## Prerequisites

Crossplane must be installed on your Kubernetes cluster. HolmesGPT uses `kubectl` to query Crossplane custom resources, so no additional CLI tools are required.

HolmesGPT needs read access to Crossplane CRDs. If you use Kubernetes RBAC, ensure the service account has permissions to `get` and `list` the following API groups:

```yaml
# Add to your ClusterRole
- apiGroups: ["pkg.crossplane.io"]
  resources: ["providers", "providerrevisions"]
  verbs: ["get", "list"]
- apiGroups: ["apiextensions.crossplane.io"]
  resources: ["compositeresourcedefinitions", "compositions"]
  verbs: ["get", "list"]
# For managed resources, add the specific API groups used by your providers.
# Example for AWS provider:
- apiGroups: ["s3.aws.upbound.io", "rds.aws.upbound.io", "ec2.aws.upbound.io"]
  resources: ["*"]
  verbs: ["get", "list"]
```

## Crossplane v2 (namespaced resources)

In Crossplane v2, composite resources (XRs) and managed resources can be namespaced. The XR, managed resource and event tools take an optional `namespace` parameter. Without it, listing and event tools search all namespaces (`-A`), and named lookups behave as they do for cluster-scoped resources.

## Configuration

```yaml-toolset-config
customClusterRoleRules:
    - apiGroups: ["pkg.crossplane.io"]
      resources: ["providers", "providerrevisions"]
      verbs: ["get", "list"]
    - apiGroups: ["apiextensions.crossplane.io"]
      resources: ["compositeresourcedefinitions", "compositions"]
      verbs: ["get", "list"]
toolsets:
    crossplane/core:
        enabled: true
---
test: |
  holmes ask "Which Crossplane managed resources are failing and why?"
```

## Common Use Cases

```bash
holmes ask "Which Crossplane managed resources are failing and why?"
```

```bash
holmes ask "Are all Crossplane providers healthy?"
```

```bash
holmes ask "Trace the claim my-database in namespace production and find which managed resource is broken"
```

```bash
holmes ask "Why is my S3 bucket not becoming ready?"
```
