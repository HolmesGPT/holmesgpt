# Floo (MCP)

The Floo MCP server provides access to Floo, a platform for building and running production web apps with an agent. It enables Holmes to create and deploy apps, inspect deployments and logs, and work with the managed Postgres, auth, scheduled jobs, and storage behind those apps, all through a single remote MCP connection. No Floo MCP server needs to be deployed in your cluster: Floo hosts the server.

## Prerequisites

Before configuring the Floo MCP server, you need a Floo API key:

1. Sign in to [Floo](https://getfloo.com) and create an API key for your account
2. Copy the key immediately and store it somewhere secure
3. Set it as the `FLOO_KEY` environment variable, or store it in a Kubernetes Secret as shown below

See the [Floo MCP guide](https://getfloo.com/docs/guides/mcp) for how the server authenticates.

## Configuration

```yaml-toolset-config
mcp_servers:
  floo:
    description: "Floo - build and run production web apps with your agent: hosting, Postgres, auth, scheduled jobs and storage, managed through MCP"
    config:
      url: "https://api.getfloo.com/mcp"
      mode: streamable-http
      headers:
        Authorization: "Bearer {{ env.FLOO_KEY }}"
    llm_instructions: |
      Use Floo tools to build, deploy, and inspect production web apps.
      When investigating an app, first list the apps and their deployment
      status, then check the deployment logs before drawing conclusions.

---
secret:
  - --from-literal=FLOO_KEY=<YOUR_FLOO_KEY>

cli: |
  Set the environment variable:

  ```bash
  export FLOO_KEY=<YOUR_FLOO_KEY>
  ```

  Add the MCP server configuration to **~/.holmes/config.yaml**:

  ```yaml
  mcp_servers:
    floo:
      description: "Floo - build and run production web apps with your agent: hosting, Postgres, auth, scheduled jobs and storage, managed through MCP"
      config:
        url: "https://api.getfloo.com/mcp"
        mode: streamable-http
        headers:
          Authorization: "Bearer {{ env.FLOO_KEY }}"
      llm_instructions: |
        Use Floo tools to build, deploy, and inspect production web apps.
        When investigating an app, first list the apps and their deployment
        status, then check the deployment logs before drawing conclusions.
  ```

  --8<-- "snippets/toolset_refresh_warning.md"

test: |
  holmes ask "List the apps deployed on Floo and their statuses"
```

## Testing the Connection

```bash
holmes ask "List the apps deployed on Floo and their statuses"
```

## Common Use Cases

```bash
holmes ask "Why did the latest deployment of my Floo app fail? Check its logs"
```

```bash
holmes ask "Which scheduled jobs are configured for my Floo apps?"
```

```bash
holmes ask "Show me the recent logs for the Floo app that serves our internal dashboard"
```

## Additional Resources

- [Floo MCP guide](https://getfloo.com/docs/guides/mcp)
- [Remote MCP Servers](https://holmesgpt.dev/data-sources/remote-mcp-servers/)
