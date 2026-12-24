# Built-in Toolsets

HolmesGPT includes pre-built integrations for popular monitoring and observability tools. Some work automatically with Kubernetes, while others require API keys or configuration.

### Cloud Providers

<div class="grid cards" markdown>

-   [:material-aws:{ .lg .middle } **AWS (MCP)**](aws.md)
-   [:material-microsoft-azure:{ .lg .middle } **Azure (MCP)**](azure-mcp.md)
-   [:material-google-cloud:{ .lg .middle } **GCP (MCP)**](gcp.md)

</div>

### Observability

<div class="grid cards" markdown>

-   [:simple-datadog:{ .lg .middle } **Datadog**](datadog.md)
-   [:simple-newrelic:{ .lg .middle } **New Relic**](newrelic.md)
-   [:material-chart-line:{ .lg .middle } **Coralogix**](coralogix-logs.md)
-   [:material-robot:{ .lg .middle } **Robusta**](robusta.md)
-   [:simple-prometheus:{ .lg .middle } **Prometheus**](prometheus.md)
-   [:simple-victoriametrics:{ .lg .middle } **VictoriaMetrics**](victoriametrics.md)
-   [:simple-grafana:{ .lg .middle } **Grafana Dashboards**](grafanadashboards.md)
-   [:simple-grafana:{ .lg .middle } **Grafana (MCP)**](grafana-mcp.md)
-   [:simple-grafana:{ .lg .middle } **Loki**](grafanaloki.md)
-   [:simple-elasticsearch:{ .lg .middle } **Elasticsearch / OpenSearch**](elasticsearch.md)
-   [:simple-splunk:{ .lg .middle } **Splunk (MCP)**](splunk-mcp.md)
-   [:simple-grafana:{ .lg .middle } **Tempo**](grafanatempo.md)
-   [:material-bug:{ .lg .middle } **Sentry (MCP)**](sentry-mcp.md)
-   [:simple-victoriametrics:{ .lg .middle } **VictoriaLogs**](victorialogs.md)
-   [:material-monitor-dashboard:{ .lg .middle } **Zabbix**](zabbix.md)

</div>

### Databases

<div class="grid cards" markdown>

-   [:simple-clickhouse:{ .lg .middle } **ClickHouse**](database-clickhouse.md)
-   [:simple-mariadb:{ .lg .middle } **MariaDB**](database-mariadb.md)
-   [:simple-mysql:{ .lg .middle } **MySQL**](database-mysql.md)
-   [:simple-postgresql:{ .lg .middle } **PostgreSQL**](database-postgresql.md)
-   [:simple-sqlite:{ .lg .middle } **SQLite**](database-sqlite.md)
-   [:material-database:{ .lg .middle } **SQL Server**](database-sqlserver.md)
-   [:material-microsoft-azure:{ .lg .middle } **Azure SQL Database**](database-sqlserver.md#azure-sql-database)
-   [:simple-mongodb:{ .lg .middle } **MongoDB**](mongodb.md)
-   [:simple-mongodb:{ .lg .middle } **MongoDB Atlas**](mongodb-atlas.md)

</div>

### ITSM & Ticketing

<div class="grid cards" markdown>

-   [:material-ticket:{ .lg .middle } **ServiceNow**](servicenow.md)

</div>

### Knowledge Bases

<div class="grid cards" markdown>

-   [:simple-jira:{ .lg .middle } **Atlassian Rovo (MCP)**](atlassian-rovo-mcp.md)
-   [:simple-mattermost:{ .lg .middle } **Mattermost**](mattermost.md)
-   [:simple-confluence:{ .lg .middle } **Confluence**](confluence.md)
-   [:simple-confluence:{ .lg .middle } **Confluence (MCP)**](confluence-mcp.md)
-   [:material-github:{ .lg .middle } **GitHub (MCP)**](github-mcp.md)
-   [:simple-gitlab:{ .lg .middle } **GitLab (MCP)**](gitlab-mcp.md)
-   [:simple-notion:{ .lg .middle } **Notion**](notion.md)
-   [:material-forum:{ .lg .middle } **Slab**](slab.md)

</div>

### Kubernetes & Containers

**Core Kubernetes access** — pick one read-only toolset, plus the remediation MCP if you need write actions. The built-in Kubernetes toolset covers only the cluster the agent runs in (or, when Holmes is given a kubeconfig, the kubeconfig's current context): for another cluster, run an agent there ([Cross-Cluster Tools](../cross-cluster-tools.md), requires the Robusta platform) or use [Kubernetes (MCP)](kubernetes-mcp.md#multiple-clusters-mounted-kubeconfig). For Amazon ECS, use [AWS (MCP)](aws.md).

<div class="grid cards" markdown>

-   [:simple-kubernetes:{ .lg .middle } **Kubernetes**](kubernetes.md) — default, read-only via `kubectl`
-   [:simple-kubernetes:{ .lg .middle } **Kubernetes (MCP)**](kubernetes-mcp.md) — read-only with OAuth/OIDC
-   [:simple-kubernetes:{ .lg .middle } **Kubernetes Remediation (MCP)**](kubernetes-remediation-mcp.md) — write actions (restart, scale, drain)

</div>

**Other container & Kubernetes tooling:**

<div class="grid cards" markdown>

-   [:simple-docker:{ .lg .middle } **Docker**](docker.md)
-   [:material-package:{ .lg .middle } **Helm**](helm.md)
-   [:simple-redhatopenshift:{ .lg .middle } **OpenShift**](openshift.md)
-   [:simple-kubernetes:{ .lg .middle } **KubeVela**](kubevela.md)
-   [:simple-argo:{ .lg .middle } **ArgoCD**](argocd.md)
-   [:simple-cilium:{ .lg .middle } **Cilium**](cilium.md)
-   [:material-cloud-sync:{ .lg .middle } **Crossplane**](crossplane.md)
-   [:material-magnify:{ .lg .middle } **Inspektor Gadget**](inspektor-gadget.md)
-   [:material-microsoft-azure:{ .lg .middle } **Azure Kubernetes Service**](aks.md)
-   [:material-heart-pulse:{ .lg .middle } **AKS Node Health**](aks-node-health.md)

</div>

### CI/CD

<div class="grid cards" markdown>

-   [:simple-jenkins:{ .lg .middle } **Jenkins (MCP)**](jenkins-mcp.md)

</div>

### Workflow Orchestration

<div class="grid cards" markdown>

-   [:material-pipe:{ .lg .middle } **Prefect (MCP)**](prefect-mcp.md)

</div>

### Other

<div class="grid cards" markdown>

-   [:simple-apachekafka:{ .lg .middle } **Kafka**](kafka.md)
-   [:simple-rabbitmq:{ .lg .middle } **RabbitMQ**](rabbitmq.md)
-   [:material-console:{ .lg .middle } **Bash**](bash.md)
-   [:material-network:{ .lg .middle } **Connectivity Check**](connectivity-check.md)
-   [:material-web:{ .lg .middle } **Internet**](internet.md)

</div>
