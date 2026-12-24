# RabbitMQ

By enabling this toolset, HolmesGPT will be able to detect RabbitMQ partitions, memory alerts, and disk alerts and suggest mitigations.

This toolset follows a two-step process to detect partition:

1. The nodes and partitioning status is obtained by fetching information from the configured `api_url`.
2. If some nodes are reported as not-running, the toolset will try to contact these nodes individually and deduce any partitioning state for any node that is actually running.

## Configuration

```yaml-toolset-config
toolsets:
  rabbitmq/core:
    enabled: true
    config:
      clusters:
        - id: rabbitmq # must be unique across all configured clusters
          username: <user>
          password: <password>
          api_url: <http://rabbitmq.rabbitmq:15672>
```

## Advanced Configuration

Below is the full list of options for this toolset:

```yaml
rabbitmq/core:
  enabled: true
  config:
    clusters:
      - id: rabbitmq # must be unique across all configured clusters
        username: <user>
        password: <password>
        api_url: <http://rabbitmq.rabbitmq:15672>
        timeout_seconds: 30 # timeout for HTTP requests
        verify_ssl: true # SSL certificate verification (default: true)
```

### SSL Verification

Holmes verifies the server's TLS certificate by default (`verify_ssl: true`). For a self-signed certificate or a private CA, trust that certificate or CA with the chart's `certificate` value, or the `CERTIFICATE` environment variable in the CLI (see [`CERTIFICATE`](../../reference/environment-variables.md#certificate)), which keeps verification on. `verify_ssl: false` is the last-resort opt-out: Holmes then sends the username and password without checking the server's identity, so a man-in-the-middle can read them. Use it only over a network you trust.

```yaml-toolset-config
toolsets:
  rabbitmq/core:
    enabled: true
    config:
      clusters:
        - id: rabbitmq
          api_url: https://rabbitmq.internal:15672
          username: <user>
          password: <password>
          verify_ssl: true  # default
```

## Capabilities

| Tool Name | Description |
|-----------|-------------|
| get_rabbitmq_cluster_status | Get cluster status and partition information |
| get_rabbitmq_node_info | Get detailed information about RabbitMQ nodes |
| get_rabbitmq_queue_info | Get information about queues |
| get_rabbitmq_exchange_info | Get information about exchanges |
| get_rabbitmq_memory_usage | Get memory usage statistics |
| get_rabbitmq_disk_usage | Get disk usage statistics |
