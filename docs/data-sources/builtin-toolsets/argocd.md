# ArgoCD

By enabling this toolset, HolmesGPT will be able to fetch the status, deployment history, and configuration of ArgoCD applications.

![Holmes ArgoCD Demo](../../assets/Holmes_ArgoCD_demo.gif)

## Prerequisites

### Generating an ArgoCD token
This toolset requires an `ARGOCD_AUTH_TOKEN` environment variable. Generate an auth token by following [these steps](https://argo-cd.readthedocs.io/en/stable/user-guide/commands/argocd_account_generate-token/).

### Adding a Read-only Policy to ArgoCD
HolmesGPT requires specific permissions to access ArgoCD data. Add the permissions below to your ArgoCD RBAC configuration.

Edit the RBAC ConfigMap: `kubectl edit configmap argocd-rbac-cm -n argocd`

```yaml
# Add this to the data section of your argocd-rbac-cm configmap.
# Creates a 'holmesgpt' user with read-only permissions for troubleshooting.
data:
  policy.default: role:readonly
  policy.csv: |
    p, role:admin, *, *, *, allow
    p, role:admin, accounts, apiKey, *, allow
    p, holmesgpt, accounts, apiKey, holmesgpt, allow
    p, holmesgpt, projects, get, *, allow
    p, holmesgpt, applications, get, *, allow
    p, holmesgpt, repositories, get, *, allow
    p, holmesgpt, clusters, get, *, allow
    p, holmesgpt, applications, manifests, */*, allow
    p, holmesgpt, applications, resources, */*, allow
    g, admin, role:admin
```

## Configuration

In addition to setting permissions and generating an auth token, you will need to tell HolmesGPT how to connect to the server. This can be done two ways:

1. **Using port forwarding**. This is the recommended approach if your ArgoCD is inside your Kubernetes cluster.
2. **Setting the env var** `ARGOCD_SERVER`. This is the recommended approach if your ArgoCD is reachable through a public DNS.

### 1. Port Forwarding

This is the recommended approach if your ArgoCD is inside your Kubernetes cluster.

In Kubernetes, HolmesGPT needs permission to establish a port-forward to ArgoCD. The configuration below includes that authorization.

```yaml-toolset-config
customClusterRoleRules:
    - apiGroups: [""]
      resources: ["pods/portforward"]
      verbs: ["create"]
toolsets:
    argocd/core:
        enabled: true
---
secret:
  - --from-literal=ARGOCD_AUTH_TOKEN="<your-argocd-token>"
  - --from-literal=ARGOCD_OPTS="--port-forward --port-forward-namespace <your_argocd_namespace> --server <your_server_address> --grpc-web"
```

!!! note

    For in-cluster address, use the cluster DNS. For example: `--port-forward --port-forward-namespace argocd --server argocd-server.argocd.svc.cluster.local --grpc-web`

    - With `--port-forward` the ArgoCD CLI does not check the server certificate, so `--insecure` is redundant there and a self-signed certificate needs no setup
    - For a direct `--server` address (see "Server URL" below) with a self-signed certificate or private CA, mount the CA file into the Holmes pod with `additionalVolumes` and `additionalVolumeMounts` (under `holmes:` on the Robusta chart) and set `ARGOCD_OPTS="--server-crt /path/in/pod/ca.crt --grpc-web"` next to `ARGOCD_SERVER` (with the Holmes CLI, point `--server-crt` at the CA file on your machine), instead of using `--insecure`, which skips the check and sends credentials to whatever answers. The `certificate` value and `CERTIFICATE` do not apply, since the ArgoCD CLI does not read them
    - Change the namespace `--port-forward-namespace <your_argocd_namespace>` to the namespace in which your ArgoCD service is deployed
    - The option `--grpc-web` in `ARGOCD_OPTS` prevents some connection errors from leaking into the tool responses and provides a cleaner output for HolmesGPT

### 2. Server URL

This is the recommended approach if your ArgoCD is reachable through a public DNS.

```yaml-toolset-config {secret-qualifier=server-url}
toolsets:
    argocd/core:
        enabled: true
---
secret:
  - --from-literal=ARGOCD_AUTH_TOKEN="<your-argocd-token>"
  - --from-literal=ARGOCD_SERVER="argocd.example.com"
test: |
  holmes ask "Which ArgoCD applications are failing and why?"
```

## Capabilities

--8<-- "snippets/toolset_capabilities_intro.md"

| Tool Name | Description |
|-----------|-------------|
| argocd_app_list | List the applications in ArgoCD |
| argocd_app_get | Retrieve information about an existing application, such as its status and configuration |
| argocd_app_manifests | Retrieve manifests for an application |
| argocd_app_resources | List resources of an application |
| argocd_app_diff | Display the differences between the current state of an application and the desired state specified in its Git repository |
| argocd_app_history | List the deployment history of an application in ArgoCD |
| argocd_repo_list | List all the Git repositories that ArgoCD is currently managing |
| argocd_proj_list | List all available projects |
| argocd_proj_get | Retrieve information about an existing project, such as its applications and policies |
| argocd_cluster_list | List all known clusters |
