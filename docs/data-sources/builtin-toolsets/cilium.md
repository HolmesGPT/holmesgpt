# Cilium

By enabling this toolset, HolmesGPT will be able to interact with Cilium CNI and Hubble network observability, providing comprehensive network troubleshooting and monitoring capabilities for Kubernetes clusters.

!!! note "Which cluster these tools read"
    The `cilium` commands use the current context of the kubeconfig on the machine running the Holmes CLI, so switch context to investigate another cluster. The `hubble` commands query a Hubble server instead (`localhost:4245` unless you configure another), so point that at the same cluster, for example by restarting `cilium hubble port-forward`.

## Prerequisites

1. Cilium CNI installed in your Kubernetes cluster
2. Hubble network observability enabled (for Hubble tools)
3. `cilium` CLI tool installed and configured
4. `hubble` CLI tool installed and configured (for Hubble tools)
5. Appropriate RBAC permissions for Cilium resources

These toolsets run only in the Holmes CLI. They are tagged `cli`, so the Holmes server, which is what runs in Kubernetes, does not load them, even when they are enabled.

## Configuration

```yaml-toolset-config
---
cli: |
  First, ensure your tools are properly configured:

  ```bash
  # Verify Cilium is accessible
  cilium version
  cilium status

  # Verify Hubble is accessible (if using Hubble tools)
  hubble version
  hubble status
  ```

  Then add the following to **~/.holmes/config.yaml**. Create the file if it doesn't exist:

  ```yaml
  toolsets:
    cilium/core:
      enabled: true
    hubble/observability:
      enabled: true
  ```

  --8<-- "snippets/toolset_refresh_warning.md"
```

## Advanced Configuration

You can configure additional settings for enhanced functionality:

```yaml
toolsets:
  cilium/core:
    enabled: true
    config:
      timeout: 60  # Command timeout in seconds
  hubble/observability:
    enabled: true
    config:
      max_flows: 10000  # Maximum flows to observe
      timeout: 120      # Extended timeout for flow monitoring
```

## Use Cases

### Network Connectivity Troubleshooting
- **Pod-to-Pod Communication**: Use `hubble_observe_between_namespaces` to diagnose connectivity issues
- **Service Resolution**: Observe DNS flows with `hubble_observe_dns`
- **Load Balancing Issues**: Analyze service traffic patterns with `hubble_observe_service`

### Network Policy Debugging
- **Policy Violations**: Use `hubble_observe_drops` to see blocked traffic
- **Policy Verdicts**: Use `hubble_observe_policy_verdicts` to see which flows policies allowed or denied
- **Security Events**: Monitor with `hubble_observe_security_events`

### Performance Analysis
- **Network Monitoring**: Recent flows with `hubble_observe`
- **Flow Analysis**: Detailed traffic patterns with `hubble_observe_json`
- **Component Health**: Status checking with `cilium_status_verbose`

### Multi-Cluster Networking
- **Cluster Mesh**: Status and connectivity with `cilium_clustermesh_status`
- **Cross-Cluster Flows**: Monitor inter-cluster traffic patterns

## Common Troubleshooting Scenarios

### "My pods can't communicate"

1. Check Cilium agent health: `cilium_status`
2. Observe blocked flows: `hubble_observe_drops`
3. Check policy verdicts: `hubble_observe_policy_verdicts`

### "DNS resolution is failing"

1. Check DNS queries and responses: `hubble_observe_dns`
2. Look for dropped flows: `hubble_observe_drops`

### "Network policies aren't working"

1. View dropped flows: `hubble_observe_drops`
2. Check policy verdicts: `hubble_observe_policy_verdicts`

### "Load balancing issues"

1. Check Cilium agent health: `cilium_status`
2. Observe the service's traffic: `hubble_observe_service`
