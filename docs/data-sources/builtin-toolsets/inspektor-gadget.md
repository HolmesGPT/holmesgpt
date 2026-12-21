# Inspektor Gadget

By enabling this toolset, HolmesGPT will be able to use [Inspektor Gadget](https://inspektor-gadget.io/) eBPF-based observability tools for deep Kubernetes node-level troubleshooting.

!!! note "This cluster only"
    This toolset reads only the cluster the Holmes agent runs in (or, outside a cluster, the kubeconfig's current context). To use it in an investigation of another cluster, see [Cross-Cluster Tools](../cross-cluster-tools.md).

## Prerequisites

1. Kubernetes cluster with `kubectl` configured
2. Node access permissions for `kubectl debug --profile=sysadmin`
3. Set the `ENABLE_INSPEKTOR_GADGET` environment variable
4. For tcpdump toolset: `tcpdump` CLI installed locally

These toolsets run only in the Holmes CLI. They are tagged `cli`, so the Holmes server, which is what runs in Kubernetes, does not load them, even when they are enabled.

## Configuration

```yaml-toolset-config
---
cli: |
  First, verify your environment is configured:

  ```bash
  # Verify kubectl is accessible
  kubectl version --client

  # Set the environment variable to enable Inspektor Gadget
  export ENABLE_INSPEKTOR_GADGET=true
  ```

  --8<-- "snippets/toolset_refresh_warning.md"
```

## Capabilities

Provides eBPF-based node-level observability via Inspektor Gadget, including process snapshots, socket inspection, execution tracing, and network packet capture.
