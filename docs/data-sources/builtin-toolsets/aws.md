# AWS (MCP)

Holmes connects to the hosted [AWS MCP Server](https://docs.aws.amazon.com/agent-toolkit/latest/userguide/mcp-server.html), which gives it **read-only access to any AWS API** you permit via IAM: EC2, RDS, ELB, CloudWatch, CloudTrail, S3, Lambda, Cost Explorer and hundreds more. Holmes signs every request with its own AWS credentials (SigV4), so nothing else is deployed and every call shows up in CloudTrail.

## Overview

- **Helm users**: Holmes authenticates on its own service account with IRSA (IAM Roles for Service Accounts) or EKS Pod Identity (see the note under Step 2)
- **CLI users**: Holmes uses your local AWS credentials (`~/.aws`, environment variables or a named profile)

!!! warning "Migrating from the AWS API MCP server pod"
    Without `mcpAddons.aws.hosted.enabled: true` the chart still deploys the previous `aws-api-mcp-server` pod with the `aws-api-mcp-sa` service account, so existing values keep working. That server is [deprecated by AWS](https://github.com/awslabs/mcp/blob/main/src/aws-api-mcp-server/MIGRATION.md) and will be removed from the chart in an upcoming release: to switch, set `hosted.enabled: true`, point the IAM role's trust policy at the **Holmes service account** instead ([Step 2](#step-2-deploy-aws-mcp) names it for your chart) and annotate it as shown below. In hosted mode `mcpAddons.aws.serviceAccount`, `image`, `networkPolicy` and `resources` are ignored. Export your current values with `helm get values <release> -n <namespace> > values.yaml` before upgrading.

## Single Account Setup

### Step 1: Set Up IAM Permissions

!!! tip "CLI users can skip this step"
    Holmes CLI uses your local AWS credentials directly. Skip to [Step 2](#step-2-deploy-aws-mcp).

Holmes needs an IAM role with read-only permissions that its Kubernetes service account can assume. That service account is the one Holmes runs as, `<service-account>`, which [Step 2](#step-2-deploy-aws-mcp) names for your chart. We provide a default IAM policy that works for most users; restrict it if needed. Read-only access is enforced by this policy - the MCP server itself exposes write operations too, so attach only read permissions.

=== "Helper Scripts (recommended)"

    ```bash
    # Download the scripts
    curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws/enable-oidc-provider.sh
    curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws/setup-irsa.sh
    curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws/aws-mcp-iam-policy.json
    chmod +x enable-oidc-provider.sh setup-irsa.sh

    # 1. Enable OIDC provider for your EKS cluster (if not already enabled)
    # This script takes no flags: it reads the CLUSTER_NAME and AWS_REGION environment variables
    CLUSTER_NAME=<cluster-name> AWS_REGION=<region> ./enable-oidc-provider.sh

    # 2. Create the IAM policy and role, trusting the Holmes service account
    # --cluster-name is the EKS cluster Holmes runs in
    # --namespace must match the namespace where Holmes is deployed
    ./setup-irsa.sh --cluster-name <cluster-name> --region <region> --namespace <namespace> --service-account <service-account>
    ```

    Both scripts need the AWS CLI and [eksctl](https://eksctl.io/installation/) (the latter only to create the cluster's IAM OIDC provider). `enable-oidc-provider.sh` checks that the cluster exists, then creates and associates the cluster's IAM OIDC provider with `eksctl utils associate-iam-oidc-provider`. `setup-irsa.sh` creates the same provider if it is still missing, and then:

    - creates the IAM policy `holmes-aws-mcp-policy` from `aws-mcp-iam-policy.json` (the file must sit next to the script), or reuses it if it already exists
    - creates the IAM role `holmes-aws-mcp-role-<cluster-name>`, adding a numeric suffix (`-1`, `-2`, ...) if that name is taken, with a trust policy that lets only `<namespace>/<service-account>` assume it
    - attaches the policy to the role

    It does not annotate the service account; you do that in Step 2. The script outputs the role ARN at the end. Save it for Step 2:
    ```
    Role ARN: arn:aws:iam::123456789012:role/holmes-aws-mcp-role-<cluster-name>
    ```

=== "Manual Setup"

    **Create the IAM policy:**

    ```bash
    # Download the policy
    curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws/aws-mcp-iam-policy.json

    # Create the IAM policy
    aws iam create-policy \
      --policy-name HolmesMCPReadOnly \
      --policy-document file://aws-mcp-iam-policy.json
    ```

    The complete policy is available on GitHub: [aws-mcp-iam-policy.json](https://github.com/robusta-dev/holmes-mcp-integrations/blob/master/servers/aws/aws-mcp-iam-policy.json)

    **Create the IAM role:**

    ```bash
    # Get your OIDC provider URL
    OIDC_PROVIDER=$(aws eks describe-cluster --name <cluster-name> --query "cluster.identity.oidc.issuer" --output text | sed -e "s/^https:\/\///")

    # Create the trust policy
    cat > trust-policy.json << EOF
    {
      "Version": "2012-10-17",
      "Statement": [
        {
          "Effect": "Allow",
          "Principal": {
            "Federated": "arn:aws:iam::ACCOUNT_ID:oidc-provider/${OIDC_PROVIDER}"
          },
          "Action": "sts:AssumeRoleWithWebIdentity",
          "Condition": {
            "StringEquals": {
              "${OIDC_PROVIDER}:aud": "sts.amazonaws.com",
              "${OIDC_PROVIDER}:sub": "system:serviceaccount:<namespace>:<service-account>"
            }
          }
        }
      ]
    }
    EOF

    # Create the role
    aws iam create-role \
      --role-name HolmesMCPRole \
      --assume-role-policy-document file://trust-policy.json

    # Attach the policy to the role
    aws iam attach-role-policy \
      --role-name HolmesMCPRole \
      --policy-arn arn:aws:iam::ACCOUNT_ID:policy/HolmesMCPReadOnly
    ```

    **Note the role ARN** - you'll need it in the next step: `arn:aws:iam::ACCOUNT_ID:role/HolmesMCPRole`

### Step 2: Deploy AWS MCP

Choose your installation method.

```yaml-toolset-config
serviceAccount:  # IAM role from Step 1
  annotations:
    eks.amazonaws.com/role-arn: "arn:aws:iam::ACCOUNT_ID:role/HolmesMCPRole"

mcpAddons:
  aws:
    enabled: true
    hosted:
      enabled: true
    config:
      region: "us-east-1"  # Default region for AWS queries. Set your region, or the closest one with an AWS MCP endpoint: https://docs.aws.amazon.com/general/latest/gr/aws-mcp.html
---
deployment-values: [service-account, holmes-deployment]
cli: |
  **Prerequisites:** working AWS credentials (`aws sts get-caller-identity` should succeed). Set `AWS_PROFILE` or `profile` below to use a named profile, including `aws sso login` / `aws login` profiles.

  **Configure Holmes CLI**

  Add to `~/.holmes/config.yaml`:

  ```yaml
  mcp_servers:
    aws_api:
      description: "AWS MCP Server - query any AWS API for investigating infrastructure issues"
      config:
        mode: aws
        region: "us-east-1"   # Default region for AWS queries. Set your region, or the closest one with an AWS MCP endpoint: https://docs.aws.amazon.com/general/latest/gr/aws-mcp.html
        # profile: "your-profile"  # Optional: AWS profile from ~/.aws/config
      llm_instructions: |
        IMPORTANT: When investigating issues related to AWS resources or Kubernetes workloads running on AWS, you MUST actively use this MCP server to gather data rather than providing manual instructions to the user.

        Use `aws___run_script` to query AWS: `data = await call_boto3(service_name='ec2', operation_name='DescribeInstances', params={...})` (async, keyword-only, PascalCase operation names), then end the script with a `result` dict as the final expression. Batch related lookups into one script and return only the fields you need.

        ## Investigation Principles

        1. First, gather current state and configuration using AWS APIs
        2. Check CloudTrail for recent changes that might have caused the issue
        3. Collect metrics and logs from CloudWatch if available
        4. Analyze all gathered data before providing conclusions

        **Never say "check in AWS console" or "verify in AWS" - instead, use the MCP server to check it yourself.**
  ```

  --8<-- "snippets/toolset_refresh_warning.md"

  ??? info "Alternative: AWS's stdio proxy"
      If you prefer AWS's own client, run [mcp-proxy-for-aws](https://github.com/aws/mcp-proxy-for-aws) as a stdio subprocess instead. It needs [uv](https://docs.astral.sh/uv/getting-started/installation/) and signs with the same local credentials:

      ```yaml
      mcp_servers:
        aws_api:
          description: "AWS MCP Server - query any AWS API for investigating infrastructure issues"
          config:
            mode: stdio
            command: "uvx"
            args: ["mcp-proxy-for-aws-cli@1.7.0", "https://aws-mcp.us-east-1.api.aws/mcp"]
            env:
              AWS_REGION: "us-east-1"
              # AWS_PROFILE: "your-profile"
      ```

      Do not add the proxy's `--read-only` flag: it hides `aws___run_script`, the only tool that calls AWS APIs.

  **Test it**

  ```bash
  holmes ask "List my EC2 instances and their current status"
  ```
```

!!! note "EKS Pod Identity instead of IRSA"
    EKS Pod Identity works in place of IRSA. Holmes signs requests with the AWS SDK's default credential chain, which includes the container credential provider that EKS Pod Identity uses; the SDK version Holmes ships is above the minimum that supports it ([AWS docs](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-minimum-sdk.html)).

    To use it, skip the `eks.amazonaws.com/role-arn` annotation and the OIDC provider. Instead:

    1. Install the [EKS Pod Identity Agent](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-agent-setup.html) add-on (built into EKS Auto Mode).
    2. Create the IAM role with a [trust policy](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-role.html) for the `pods.eks.amazonaws.com` service principal (actions `sts:AssumeRole` and `sts:TagSession`) and attach the read-only policy from Step 1.
    3. Associate the role with the Holmes service account ([AWS docs](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-association.html)). Every pod that runs as that account gets the role, so if Holmes runs as the namespace's `default` service account, first remove `createServiceAccount: false` so the chart creates one for Holmes, or set `customServiceAccountName` to one that only Holmes uses and that has the Kubernetes permissions Holmes needs. Then run: `aws eks create-pod-identity-association --cluster-name <cluster-name> --role-arn <role-arn> --namespace <namespace> --service-account <service-account>`
    4. Restart the Holmes pod so EKS injects the Pod Identity environment variables.

    For several accounts, keep Pod Identity for the Holmes pod and let its role assume a role in each target account:

    1. In each target account, create a role with the read-only policy from Step 1 and a trust policy that allows only the Pod Identity role to call `sts:AssumeRole` and `sts:TagSession`. If Holmes already uses a role there, add that statement to its trust policy and keep the others, since other clusters may use them.
    2. Give the Pod Identity role a permission policy that allows `sts:AssumeRole` and `sts:TagSession` on each target role ARN. The trust and permission policies are in Step 1 of [cross-account access with EKS Pod Identity](https://docs.aws.amazon.com/eks/latest/userguide/pod-id-assign-target-role.html); do not follow its Step 2, which sets a target role on the Pod Identity association.
    3. Set `credential_source: EcsContainer`, and no `source_profile`, on each profile under `multiAccount.profiles` (see [Step 4: Configure Helm Chart](#step-4-configure-helm-chart)), upgrade, and restart the Holmes pod.

    The helper scripts only set up IRSA, so do not run them with Pod Identity: `setup-multi-account-iam.sh` replaces the trust policy of a target role that already exists.

**Step 3: Verify the deployment**

In Kubernetes, Holmes logs the IAM identity it authenticated with:

```bash
kubectl logs -l app=holmes | grep "aws_api"
```

## Multi-Account Setup

If you have a single Holmes agent that needs to query AWS resources across multiple accounts (e.g., a staging account and a production account), use this setup instead of the single account setup above.

With EKS Pod Identity, follow the [Pod Identity note](#step-2-deploy-aws-mcp) instead of Steps 1 to 3 below.

!!! note "Alternative: One agent per account"
    You can also deploy a separate Holmes agent in each AWS account. If you use [Robusta](https://home.robusta.dev/), you can manage a fleet of agents across environments from a single pane of glass. The multi-account setup below is for when you want **one agent** to reach into **multiple accounts**.

??? info "How It Works"
    When multi-account mode is enabled:

    1. Holmes gets one AWS toolset (`aws_api`) for all accounts; every tool call names an account, and Holmes signs it with that account's AWS profile
    2. The chart renders an AWS config file where, by default, every profile assumes the account's IAM role with the pod's projected service account token (`AssumeRoleWithWebIdentity`); the AWS SDK refreshes the credentials itself. With EKS Pod Identity, profiles use `credential_source: EcsContainer` instead (see the [Pod Identity note](#step-2-deploy-aws-mcp))
    3. By default, the IAM roles in the target accounts trust the Holmes service account of your cluster; with Pod Identity they trust the Pod Identity role

### Step 1: Download the Setup Script

```bash
# Download the setup script
curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws-multi-account/scripts/setup-multi-account-iam.sh
chmod +x setup-multi-account-iam.sh

# Download example configuration file and the read-only policy
curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws-multi-account/scripts/multi-cluster-config-example.yaml
curl -O https://raw.githubusercontent.com/robusta-dev/holmes-mcp-integrations/master/servers/aws/aws-mcp-iam-policy.json
```

??? info "What the Script Does"
    The script requires `aws`, `jq` and [mikefarah's `yq`](https://github.com/mikefarah/yq) (the Python package also named `yq` does not work with it), and runs every AWS call with the `--profile` set for that account in the configuration file (`target_accounts[].profile`), so you need a local AWS CLI profile for each target account.

    For each target account, the script:

    1. **Creates OIDC Providers**: Sets up OIDC providers for each cluster in the target account
    2. **Creates IAM Role**: Creates a role with trust policy allowing `assume_role_with_web_identity` from all configured clusters
    3. **Attaches Permissions**: Applies the read-only permissions policy to the role as an inline policy; if the role already exists, its trust policy is overwritten
    4. **Generates `holmes_config.yaml`**: After `setup` succeeds for every account, writes the Helm values for Step 4, with a profile per target account

### Step 2: Create Configuration File

Copy `multi-cluster-config-example.yaml` to `multi-cluster-config.yaml`, the file the script reads by default:

```bash
cp multi-cluster-config-example.yaml multi-cluster-config.yaml
```

Edit `multi-cluster-config.yaml` with your cluster and account details. `kubernetes.service_account` must be the Holmes service account that [Step 2](#step-2-deploy-aws-mcp) of Single Account Setup names for your chart.

??? example "Example Configuration"
    ```yaml
    clusters:
      - name: prod-cluster
        region: us-east-1
        account_id: "111111111111"
        oidc_issuer_id: AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA

      - name: staging-cluster
        region: us-west-2
        account_id: "111111111111"
        oidc_issuer_id: BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB

    kubernetes:
      namespace: <namespace>  # Must match the namespace where Holmes is deployed
      service_account: <service-account>

    iam:
      role_name: EKSMultiAccountMCPRole
      policy_name: MCPReadOnlyPolicy
      session_duration: 3600

    target_accounts:
      - profile: dev
        account_id: "111111111111"
        description: "Development account"

      - profile: prod
        account_id: "222222222222"
        description: "Production account"
    ```

To get the `oidc_issuer_id` for each cluster:

```bash
# Get the OIDC issuer URL for your cluster
aws eks describe-cluster --name <cluster-name> --query "cluster.identity.oidc.issuer" --output text
# Output: https://oidc.eks.us-east-1.amazonaws.com/id/AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA

# The issuer ID is the last part of the URL (after /id/)
```

### Step 3: Run the Setup

```bash
# Basic usage (uses default config: multi-cluster-config.yaml)
./setup-multi-account-iam.sh setup

# With custom config file
./setup-multi-account-iam.sh setup my-config.yaml

# With custom permissions file
./setup-multi-account-iam.sh setup my-config.yaml ./aws-mcp-iam-policy.json

# For verify and teardown, add your config file's name if it is not the default

# Verify the setup
./setup-multi-account-iam.sh verify

# Teardown: removes the role from each target account. The OIDC providers, which
# other roles may use, are removed only with TEARDOWN_OIDC=true
./setup-multi-account-iam.sh teardown
```

### Step 4: Configure Helm Chart

Once the IAM roles are set up, configure the Helm chart to enable multi-account mode. The setup script writes the values for this to `holmes_config.yaml`, which works with both the Holmes and the Robusta chart: add `-f holmes_config.yaml` after your own values file when you upgrade. The script sets every profile's `region` to the first cluster's region. Change it for accounts whose resources are in another region, and again after each `setup` run, which rewrites the file. The block below shows the same values with the optional settings. CLI users instead add one `mode: aws` server to `~/.holmes/config.yaml` with an `accounts` map keyed by profile names from `~/.aws/config`, each entry with its `account_id` and `description`.

```yaml-helm-values
# No IRSA annotation needed: by default each role is assumed with the pod's projected token
# (for EKS Pod Identity, see the note under the single account setup)
mcpAddons:
  aws:
    enabled: true
    hosted:
      enabled: true
    config:
      region: "us-east-1"  # Default region for all accounts; it must have an AWS MCP endpoint: https://docs.aws.amazon.com/general/latest/gr/aws-mcp.html

    multiAccount:
      enabled: true
      profiles:
        dev:
          account_id: "111111111111"
          role_arn: "arn:aws:iam::111111111111:role/EKSMultiAccountMCPRole"
          description: "Development account"   # shown to the LLM when it picks an account
          region: "us-east-1"                  # optional, defaults to config.region
        prod:
          account_id: "222222222222"
          role_arn: "arn:aws:iam::222222222222:role/EKSMultiAccountMCPRole"
          description: "Production account"
          # Instead of the pod token, assume this role from another profile's credentials
          # (or set credential_source: EcsContainer to use EKS Pod Identity credentials):
          # source_profile: dev
      llm_account_descriptions: |
        dev is the development account and contains the development resources.
        prod is the production account and contains the production resources.
```

## Example Usage

```
"Why can't my application connect to RDS? It stopped working after 3 PM yesterday."
```

```
"What changed in our AWS infrastructure in the last 24 hours?"
```

```
"Why did our AWS costs increase 40% last week?"
```

```
"Is there something wrong with our load balancer? Users are reporting timeouts."
```

```
"What security groups are attached to our production EC2 instances?"
```

```
"Can you check the EKS node group status and see if there are any capacity issues?"
```

## Troubleshooting

```bash
# "AWS credentials check failed" in holmes toolset list / Holmes logs:
# verify the pod's identity is the IAM role, not the node role
kubectl exec deploy/<holmes-deployment> -n <namespace> -- python -c "import boto3; print(boto3.client('sts').get_caller_identity()['Arn'])"

# Trust policy mismatch (AccessDenied on AssumeRoleWithWebIdentity):
# the `sub` condition must name the Holmes service account
kubectl get deploy -l app=holmes -n <namespace> -o jsonpath='{.items[0].spec.template.spec.serviceAccountName}'

# 401 from https://aws-mcp.<region>.api.aws/mcp: credentials expired or the
# region in config.region does not exist; re-run `aws sso login` for CLI profiles

# Slow or timed-out tool calls: aws___run_script takes 10-20 s per call;
# raise MCP_TOOL_CALL_TIMEOUT_SEC (default 120) if your scripts need longer
```
