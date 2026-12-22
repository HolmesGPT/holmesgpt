# Interactive Mode

HolmesGPT's interactive mode provides a powerful chat-like interface for iterative troubleshooting and investigation of cloud-native issues using LLMs.

## Getting Started

### Launching Interactive Mode

Interactive mode is the default when running `holmes ask`:

```bash
holmes ask
```

You can also provide an initial question:

```bash
holmes ask "what pods are failing?"
```

## Example Workflows

### Autonomous AI Investigation

In this example, the AI independently investigates and diagnoses an issue using its available tools:

```bash
holmes ask

User: why is the payment-service in production namespace not responding to requests?

╭─ Tools 5 ────────────────────────────────────────────────────────────────────────╮
│   1. kubectl get deployments -A | grep payment [bash] 1.3s 223 tokens            │
│   2. kubectl describe deploy payment-service -n producti… [bash] 1.4s 585 tokens │
│   3. kubectl get pods -n production | grep payment [bash] 1.2s 114 tokens        │
│   4. Fetch Logs (pod=payment-service-7b9c5d… [kubernetes/logs] 2.8s 2,058 tokens │
│   5. kubectl get events -n production | grep payment [bash] 1.1s 300 tokens      │
│   /show <number> to view full output                                             │
╰──────────────────────────────────────────────────────────────────────────────────╯
  Analyzed 3,282 tokens across 5 queries

╭─ AI Response ────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  Based on my investigation, the payment-service is not responding due to:        │
│                                                                                  │
│   1 Database Connection Failures: The logs show repeated "connection refused"    │
│     errors to payment-db:5432                                                    │
│   2 StatefulSet Down: The payment-db StatefulSet has 0/1 replicas running        │
│   3 PVC Pending: The database's PersistentVolumeClaim is stuck in Pending        │
│     status                                                                       │
│                                                                                  │
│  Root cause appears to be storage-related. Let me check the PVC status.          │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯

User: can you check why the PVC is pending?

╭─ Tools 3 ────────────────────────────────────────────────────────────────────────╮
│   6. kubectl describe pvc payment-db-pvc-0 -n production [bash] 1.3s 391 tokens  │
│   7. kubectl get storageclass fast-ssd -o yaml [bash] 1.1s 33 tokens (error)     │
│   8. kubectl get storageclass [bash] 1.2s 114 tokens                             │
│   /show <number> to view full output                                             │
╰──────────────────────────────────────────────────────────────────────────────────╯
  Analyzed 539 tokens across 3 queries

╭─ AI Response ────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  The PVC is pending because the requested StorageClass doesn't exist:            │
│                                                                                  │
│  Error from server (NotFound): storageclasses.storage.k8s.io "fast-ssd" not      │
│  found                                                                           │
│                                                                                  │
│  Available StorageClasses in the cluster:                                        │
│                                                                                  │
│   • gp2 (default) - EBS General Purpose SSD                                      │
│   • gp3 - EBS General Purpose SSD (newer generation)                             │
│   • io1 - EBS Provisioned IOPS SSD                                               │
│   • standard - EBS Magnetic volumes                                              │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯
```

### Human-in-the-Loop Investigation

In this example, the human provides additional context and runs commands the AI couldn't access:

```bash
holmes ask "users are reporting intermittent 502 errors on the checkout page but I don't see any pod failures"

User: users are reporting intermittent 502 errors on the checkout page but I don't see any pod failures

╭─ Tools 4 ────────────────────────────────────────────────────────────────────────╮
│   1. kubectl get pods -n production -o wide [bash] 1.4s 808 tokens               │
│   2. kubectl top pods -n production --containers [bash] 2.1s 469 tokens          │
│   3. Fetch Logs (pod=frontend-6d4cf56-abc, na… [kubernetes/logs] 3.2s 114 tokens │
│   4. Prometheus: Query (502 error rate) [prometheus/metrics] 1.9s 58 tokens      │
│   /show <number> to view full output                                             │
╰──────────────────────────────────────────────────────────────────────────────────╯
  Analyzed 1,450 tokens across 4 queries

╭─ AI Response ────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  All pods are healthy with normal resource usage. The 502 errors in the logs     │
│  show "upstream connect error". The errors spike every 10 minutes. I need        │
│  access to:                                                                      │
│                                                                                  │
│   • Load balancer/ingress controller logs                                        │
│   • Corporate proxy or WAF logs if you use one                                   │
│   • Database connection pool metrics from inside the app                         │
│   • Any recent network or firewall changes                                       │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯

User: /run aws elbv2 describe-target-health --target-group-arn arn:aws:elasticloadbalancing:us-east-1:123456:targetgroup/prod-tg/abc123
Running: aws elbv2 describe-target-health --target-group-arn arn:aws:elasticloadbalancing:us-east-1:123456:targetgroup/prod-tg/abc123
✓ Command succeeded (exit code: 0)
╭─ Command Output ─────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  {                                                                               │
│    "TargetHealthDescriptions": [                                                 │
│      {                                                                           │
│        "Target": {"Id": "i-0abc123", "Port": 80},                                │
│        "HealthCheckPort": "80",                                                  │
│        "TargetHealth": {                                                         │
│          "State": "unhealthy",                                                   │
│          "Reason": "Target.Timeout",                                             │
│          "Description": "Request timed out"                                      │
│        }                                                                         │
│      }                                                                           │
│    ]                                                                             │
│  }                                                                               │
│                                                                                  │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯
Share ran a command with LLM? (Y/n): y
Optional comment/question (press Enter to skip): This is our ALB target group

╭─ AI Response ────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  The issue is clearer now. The ALB target i-0abc123 is failing health checks     │
│  with timeouts. This EC2 instance appears to be outside your Kubernetes          │
│  cluster.                                                                        │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯

User: /run ssh admin@10.0.1.50 "sudo tail -100 /var/log/nginx/error.log | grep -i 'limiting' | head -5 | cut -d' ' -f1,2,6-"
Running: ssh admin@10.0.1.50 "sudo tail -100 /var/log/nginx/error.log | grep -i 'limiting' | head -5 | cut -d' ' -f1,2,6-"
✓ Command succeeded (exit code: 0)
╭─ Command Output ─────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  2024/11/20 10:00:01 limiting connections by zone "perip", client: 10.0.2.100    │
│  2024/11/20 10:10:02 limiting connections by zone "perip", client: 10.0.2.100    │
│  2024/11/20 10:20:01 limiting connections by zone "perip", client: 10.0.2.100    │
│  2024/11/20 10:30:03 limiting connections by zone "perip", client: 10.0.2.100    │
│  2024/11/20 10:40:02 limiting connections by zone "perip", client: 10.0.2.100    │
│                                                                                  │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯
Share ran a command with LLM? (Y/n): y
Optional comment/question (press Enter to skip): This is the nginx rate limiting on the EC2 instance. 10.0.2.100 is our k8s cluster NAT gateway

╭─ AI Response ────────────────────────────────────────────────────────────────────╮
│                                                                                  │
│  Root Cause Found: The 502 errors are caused by Nginx rate limiting on the EC2   │
│  instance:                                                                       │
│                                                                                  │
│   1 Every 10 minutes your Kubernetes pods hit the rate limit                     │
│   2 Source IP problem: All K8s traffic appears as one IP (10.0.2.100 - NAT       │
│     Gateway)                                                                     │
│   3 Nginx configuration: limit_req_zone $binary_remote_addr zone=perip treats    │
│     all K8s traffic as one client                                                │
│                                                                                  │
│  Solution:                                                                       │
│                                                                                  │
│                                                                                  │
│   # Update nginx config to use X-Forwarded-For for K8s traffic                   │
│   map $remote_addr $limit_key {                                                  │
│       "10.0.2.100" $http_x_forwarded_for;  # K8s NAT Gateway                     │
│       default      $binary_remote_addr;                                          │
│   }                                                                              │
│   limit_req_zone $limit_key zone=perip:10m rate=100r/s;                          │
│                                                                                  │
│                                                                                  │
╰──────────────────────────────────────────────────────────────────────────────────╯
```

### Scenarios to Consider Using /run or /shell

1. **Access to Data HolmesGPT Can't Access on Its Own**
   - ssh'ing into a machine
   - run commands with escalated permissions (sudo)
   - accessing data sources HolmesGPT can't access on its own

2. **Adding Business Context**
   - Pulling in marketing data with recent campaign launch times
   - Fetching planned maintenance windows from a source HolmesGPT does not know about

3. **Sharing Development/Testing Insights**
   - Point HolmesGPT at recent code deployments or git commits


## Tips and Best Practices

1. **Use `/clear` when switching topics** - This gives you a fresh context and prevents confusion
2. **Use `/run` if the AI is missing something important** - Guide the investigation by showing it what it is missing
3. **Check `/context` periodically** - Especially during long investigations
4. **View evidence with `/show`** - Full outputs often contain important details
5. **Add comments when sharing shell output** - Helps the AI understand what you're looking for

## Beyond Interactive Mode

For additional HolmesGPT usage patterns, see:

- **[CI/CD Troubleshooting](cicd-troubleshooting.md)** - Integrate HolmesGPT into deployment pipelines
