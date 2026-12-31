# GCP (MCP)

Connect Holmes to Google Cloud Platform for investigating infrastructure issues, audit logs, and retrieving historical data from deleted resources.

??? info "How it works"
    The GCP MCP addon consists of three specialized servers:

    - **gcloud MCP**: General GCP management via gcloud CLI commands, supporting multi-project queries
    - **Observability MCP**: Cloud Logging, Monitoring, Trace, and Error Reporting - can retrieve historical logs for deleted Kubernetes resources
    - **Storage MCP**: Cloud Storage operations and management

## Holmes CLI

The official Google Cloud MCP servers run locally on your machine via `npx`. Authentication uses your existing `gcloud` credentials.

**Prerequisites:** Node.js must be installed.

**Step 1: Authenticate**

```bash
gcloud auth login
gcloud auth application-default login
```

**Step 2: Add to `~/.holmes/config.yaml`**

```yaml
mcp_servers:
  gcp_gcloud:
    description: "Google Cloud management via gcloud CLI"
    config:
      mode: stdio
      command: "npx"
      args: ["-y", "@google-cloud/gcloud-mcp"]
  gcp_observability:
    description: "GCP Observability - Cloud Logging, Monitoring, Trace, Error Reporting"
    config:
      mode: stdio
      command: "npx"
      args: ["-y", "@google-cloud/observability-mcp"]
  gcp_storage:
    description: "Google Cloud Storage operations"
    config:
      mode: stdio
      command: "npx"
      args: ["-y", "@google-cloud/storage-mcp"]
```

You can use all three servers together or pick only the ones you need.

**Step 3: Test it**

```bash
holmes ask "List all GKE clusters in my project"
```

## Helm Chart Deployment

For in-cluster deployments, choose an authentication method based on your environment:

- **[GKE with Workload Identity](#gke-with-workload-identity)** — Recommended for GKE clusters (no key management)
- **[Service Account Key](#service-account-key)** — Works anywhere (EKS, AKS, on-premise)

### GKE with Workload Identity

Workload Identity is Google's recommended way to authenticate workloads on GKE. It eliminates service account keys by allowing Kubernetes service accounts to impersonate GCP service accounts.

**Define your variables:**

```bash
PROJECT_ID=your-project-id
CLUSTER_NAME=your-cluster-name
REGION=your-region
```

**Step 1: Enable Workload Identity on Your Cluster**

```bash
gcloud container clusters update ${CLUSTER_NAME} \
  --project ${PROJECT_ID} \
  --workload-pool=${PROJECT_ID}.svc.id.goog \
  --region ${REGION}
```

**Step 2: Enable Workload Identity on Node Pools**

Repeat for each node pool where Holmes pods may run, replacing `<node-pool-name>` with your node pool name:

```bash
gcloud container node-pools update <node-pool-name> \
  --project ${PROJECT_ID} \
  --cluster ${CLUSTER_NAME} \
  --workload-metadata=GKE_METADATA \
  --region ${REGION}
```

**Step 3: Create and Configure GCP Service Account**

```bash
# Create service account
gcloud iam service-accounts create holmes-gcp-mcp \
  --display-name="Holmes GCP MCP Service Account"

# Grant roles (see IAM Permissions Details below for full list)
SA_EMAIL=holmes-gcp-mcp@${PROJECT_ID}.iam.gserviceaccount.com

for role in browser compute.viewer container.viewer logging.privateLogViewer monitoring.viewer; do
  gcloud projects add-iam-policy-binding ${PROJECT_ID} \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/${role}"
done
```

??? info "IAM Permissions Details"
    For most users, we recommend granting ~50 read-only roles using the [setup script](https://github.com/robusta-dev/holmes-mcp-integrations/tree/master/servers/gcp) with `--skip-key-generation`:

    ```bash
    git clone https://github.com/robusta-dev/holmes-mcp-integrations.git
    cd holmes-mcp-integrations/servers/gcp
    ./setup-gcp-service-account.sh --project ${PROJECT_ID} --skip-key-generation
    ```

    **What's Included:** Audit logs, networking, database metadata, security findings, container visibility, monitoring/logging/tracing.

    **Security Boundaries:** Read-only metadata access. Cannot read storage objects, secret values, or modify resources.

**Step 4: Bind Kubernetes Service Account to GCP Service Account**

Replace `<namespace>` with the Kubernetes namespace where Holmes will be deployed:

```bash
gcloud iam service-accounts add-iam-policy-binding holmes-gcp-mcp@${PROJECT_ID}.iam.gserviceaccount.com \
  --project ${PROJECT_ID} \
  --role roles/iam.workloadIdentityUser \
  --member "serviceAccount:${PROJECT_ID}.svc.id.goog[<namespace>/gcp-mcp-sa]"
```

**Step 5: Deploy with Helm**

```yaml-helm-values
mcpAddons:
  gcp:
    enabled: true
    serviceAccount:
      name: gcp-mcp-sa
      annotations:
        iam.gke.io/gcp-service-account: "holmes-gcp-mcp@PROJECT_ID.iam.gserviceaccount.com"
    # GKE Standard only (Autopilot rejects this selector): uncomment to run the pod on node pools
    # with Workload Identity, so it uses the service account above.
    # nodeSelector:
    #   iam.gke.io/gke-metadata-server-enabled: "true"
    # Optional: defaults when user doesn't specify. Holmes can query any project the SA has access to.
    config:
      project: "your-primary-project"
      region: "us-central1"
    gcloud:
      enabled: true
    observability:
      enabled: true
    storage:
      enabled: true
```

### Service Account Key

If you're not using GKE, or prefer not to use Workload Identity, you can authenticate with a service account key instead.

**Step 1: Create GCP Service Account**

Replace `<namespace>` with the Kubernetes namespace Holmes runs in:

```bash
git clone https://github.com/robusta-dev/holmes-mcp-integrations.git
cd holmes-mcp-integrations/servers/gcp

./setup-gcp-service-account.sh \
  --project your-project-id \
  --k8s-namespace <namespace>
```

The script creates a service account with ~50 read-only IAM roles, generates a key, and creates a Kubernetes secret (`gcp-sa-key`).

**Step 2: Configure HolmesGPT**

```yaml-helm-values
mcpAddons:
  gcp:
    enabled: true
    serviceAccountKey:
      secretName: "gcp-sa-key"
    # Optional: defaults when user doesn't specify. Holmes can query any project the SA has access to.
    config:
      project: "your-primary-project"
      region: "us-central1"
    gcloud:
      enabled: true
    observability:
      enabled: true
    storage:
      enabled: true
```

### Troubleshooting

```bash
# Find the MCP server pod of your Holmes release
POD=$(kubectl get pod -n YOUR_NAMESPACE -l app.kubernetes.io/name=gcp-mcp-server,app.kubernetes.io/instance=YOUR_RELEASE_NAME -o name | head -n 1)

# Check if secret is mounted
kubectl exec -n YOUR_NAMESPACE "$POD" -c gcloud-mcp -- ls -la /var/secrets/gcp/

# Verify authentication
kubectl exec -n YOUR_NAMESPACE "$POD" -c gcloud-mcp -- gcloud auth list

# Check service account roles
gcloud projects get-iam-policy PROJECT_ID --flatten="bindings[].members" --filter="bindings.members:holmes-gcp-mcp@"

# Check pod logs
kubectl logs -n YOUR_NAMESPACE -l app.kubernetes.io/name=gcp-mcp-server,app.kubernetes.io/instance=YOUR_RELEASE_NAME --all-containers --tail=-1
```

## GCP SRE Skills (Optional)

Pair the GCP MCP servers with Google Cloud's open-source [SRE Plugin](https://github.com/GoogleCloudPlatform/sre-plugin) (`GoogleCloudPlatform/sre-plugin`), a collection of 16 `SKILL.md` playbooks for GKE and Cloud Run incident triage, Cloud Logging and Monitoring analysis, SLO management, architecture discovery, safe read-only investigations, and postmortem generation.

!!! note "Playbook prerequisites (`cloud-monitoring` and companion files)"
    - The `cloud-monitoring` playbook requires Google Cloud's remote Cloud Monitoring MCP server (`https://monitoring.googleapis.com/mcp`), which provides `query_range`, `list_timeseries`, and `get_alert_policy`; it is unavailable with `@google-cloud/observability-mcp` alone. See the setup details below to enable it.
    - Playbooks that read companion `references/` or `scripts/` files from disk (such as `gcp-playbooks` and `monitoring-graphs`) require filesystem access to a local clone (`custom_skill_paths`) or the synced checkout directory (`SKILL_REPOS_DIR`, `/var/holmes/skill-repos` on Helm), since `fetch_skill` returns only the `SKILL.md` body. Self-contained `SKILL.md` playbooks (such as `investigation-entrypoint`, `generic-mitigations`, and `postmortem-generator`) work directly via `fetch_skill`.

??? info "Remote Cloud Monitoring MCP setup (for the `cloud-monitoring` playbook)"
    **1. Enable the remote MCP server and grant IAM roles.** Google Cloud's remote MCP server requires `mcp.tools.call` (`roles/mcp.toolUser`) in addition to the Cloud Monitoring role (`roles/monitoring.viewer` for read-only queries — see [Use the Cloud Monitoring MCP server](https://docs.cloud.google.com/monitoring/docs/use-monitoring-mcp)):

    ```bash
    gcloud beta services mcp enable monitoring.googleapis.com --project ${PROJECT_ID}

    for role in mcp.toolUser monitoring.viewer; do
      gcloud projects add-iam-policy-binding ${PROJECT_ID} \
        --member="serviceAccount:${SA_EMAIL}" \
        --role="roles/${role}"
    done
    ```

    **2. Configure Holmes to send Google OAuth 2.0 credentials.** Holmes connects via `streamable-http` using an `Authorization: Bearer ...` header and `x-goog-user-project` (see [MCP Servers](../remote-mcp-servers.md#streamable-http-recommended) and [Set up authentication for MCP servers](https://docs.cloud.google.com/mcp/set-up-authentication-mcp-servers); Google's remote MCP servers do not support Dynamic Client Registration, so pass an `Authorization` header rather than `oauth.enabled: true`):

    ```yaml
    mcp_servers:
      google_monitoring:
        description: "Google Cloud Monitoring remote MCP server"
        config:
          url: "https://monitoring.googleapis.com/mcp"
          mode: streamable-http
          headers:
            Authorization: "Bearer {{ env.GCP_ACCESS_TOKEN }}"
            x-goog-user-project: "your-project-id"
    ```

    Generate a short-lived token with `export GCP_ACCESS_TOKEN="$(gcloud auth print-access-token)"` (tokens expire after 1 hour; for server deployments, forward per-request tokens via `extra_headers` using [HTTP Header Propagation](../header-propagation.md)).

Because the repository is public, Holmes syncs it directly with no credentials required (see [Skills — From a GitHub Repository](../../reference/skills.md#from-a-github-repository)):

```yaml-toolset-config
skillRepos:
  - url: https://github.com/GoogleCloudPlatform/sre-plugin.git
    branch: main
    subPath: skills
---
cli: |
  Add to `~/.holmes/config.yaml`:

  ```yaml
  skill_repos:
    - url: https://github.com/GoogleCloudPlatform/sre-plugin.git
      branch: main
      sub_path: skills
  ```
```

## Common Use Cases

```
"Show me logs from the payment-service pod that was OOMKilled this morning"
```

```
"List all GKE clusters across our dev, staging, and prod projects"
```

```
"Who modified the firewall rules in the last 24 hours?"
```

```
"Why is my application getting 403 errors accessing the data-bucket?"
```
