  // ---------------------------------------------------------------- vocabulary

  // Entity-type glyphs on a 16x16 grid. Shared by the canvas (Path2D) and the DOM (SVG),
  // so the legend always matches the graph. Type is never carried by color alone.
  const GLYPHS = {
    inference: "M8 1.8 9.6 6.4 14.2 8 9.6 9.6 8 14.2 6.4 9.6 1.8 8 6.4 6.4Z",
    cloud: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5.6a2.4 2.4 0 1 1 0 4.8a2.4 2.4 0 1 1 0-4.8Z",
    network: "M8 2 13.2 5v6L8 14 2.8 11V5Z",
    compute: "M3.8 3.8h8.4v8.4H3.8ZM6.2 1.8v2M9.8 1.8v2M6.2 12.2v2M9.8 12.2v2",
    container: "M2.5 2.5h11v11h-11ZM5.6 5.6h4.8v4.8H5.6Z",
    database: "M3 4.3c0-1.1 2.2-1.9 5-1.9s5 .8 5 1.9-2.2 1.9-5 1.9-5-.8-5-1.9ZM3 4.3v7.4c0 1.1 2.2 1.9 5 1.9s5-.8 5-1.9V4.3M3 8c0 1.1 2.2 1.9 5 1.9S13 9.1 13 8",
    storage: "M2.5 5h11l-1.3 8.5H3.8ZM3.6 5l1.2-2.5h6.4L12.4 5",
    messaging: "M2.5 3.8h11v8.4h-11ZM2.8 4.2 8 8.4l5.2-4.2",
    application: "M8 2 14 8l-6 6-6-6Z",
    source: "M5.6 4.2 2 8l3.6 3.8M10.4 4.2 14 8l-3.6 3.8",
    identity: "M8 2.6a2.6 2.6 0 1 1 0 5.2a2.6 2.6 0 1 1 0-5.2ZM2.9 13.6C3.5 11 5.5 9.6 8 9.6s4.5 1.4 5.1 4",
    infrastructure: "M5.5 2.5v11M10.5 2.5v11M2.5 5.5h11M2.5 10.5h11",
    unknown: "M8 5.5a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0-5Z",
  };
  const TYPE_LABELS = {
    inference: "Inference endpoint", cloud: "Cloud", network: "Network", compute: "Compute", container: "Container", database: "Database",
    storage: "Storage", messaging: "Messaging", application: "Application", source: "Source code",
    identity: "Identity", infrastructure: "Infrastructure as code", unknown: "Other",
  };
  const TYPE_ORDER = Object.keys(TYPE_LABELS);
  const typeKey = (t) => (GLYPHS[t] && t !== "unknown" ? t : "unknown");
  const GLYPH_PATHS = Object.fromEntries(Object.entries(GLYPHS).map(([k, d]) => [k, new Path2D(d)]));

  // Only three sources get a hue (validated all-pairs for colorblind and normal vision);
  // any other source folds into a neutral "other". Discovery, the inference layer, wears the orb.
  const SOURCE_HUES = new Set(["aws", "terraform", "github", "discovery"]);

  const CLASSES = {
    structural: { label: "Structural", note: "proved by an API response", dash: [] },
    declared: { label: "Declared", note: "stated in config or code", dash: [6, 4] },
    observed: { label: "Observed", note: "seen at runtime", dash: [1.5, 3.5] },
  };
  const CLASS_ORDER = Object.keys(CLASSES);
  const verb = (t) => String(t || "relates to").toLowerCase().replaceAll("_", " ");

  // ---------------------------------------------------------------- infrastructure vocabulary
  // A graph mapped from Terraform draws each block by what it is (an EKS cluster, a queue, a key), not as one
  // "infrastructure as code" mark. Same 16x16 grid and stroke as GLYPHS; the glyph says what a block is, and a
  // ring in one of three category hues (validated all-pairs, both themes) groups it. Inference keeps the orb.
  const RES_GLYPHS = {
    k8s: "M8 1.8 12.9 4.2 14.1 9.5 10.7 13.8H5.3L1.9 9.5 3.1 4.2ZM8 5.6a2.4 2.4 0 1 1 0 4.8a2.4 2.4 0 1 1 0-4.8Z",
    lambda: "M3.5 2.5h2.5l6.5 11h1.5M8.6 7.6 4.2 13.5",
    compute: GLYPHS.compute,
    lb: "M2.5 8h4M6.5 8 13.5 3.5M6.5 8h7M6.5 8l7 4.5",
    apigw: "M2.5 13.5V6.5L8 2.5l5.5 4v7M5.5 13.5V9h5v4.5",
    dns: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM2.5 8h11M8 2.5c-2 2.8-2 8.2 0 11M8 2.5c2 2.8 2 8.2 0 11",
    vpc: "M4.5 12.5a3 3 0 0 1-.4-6 4 4 0 0 1 7.7-.9 3 3 0 0 1 .7 6.9Z",
    subnet: "M2.5 2.5h11v11h-11ZM8 2.5v11M2.5 8h11",
    route: "M2.5 8h11M10 4.5 13.5 8 10 11.5",
    db: GLYPHS.database,
    table: "M2.5 3.5h11v9h-11ZM2.5 6.5h11M2.5 9.5h11M6.5 6.5v6",
    bucket: GLYPHS.storage,
    registry: "M8 2 13.5 4.8v6.4L8 14 2.5 11.2V4.8ZM2.5 4.8 8 7.6l5.5-2.8M8 7.6V14",
    queue: "M2 5.5h3v5H2ZM6.5 5.5h3v5h-3ZM11 5.5h3v5h-3Z",
    topic: "M8 7a1 1 0 1 1 0 2a1 1 0 1 1 0-2ZM5.2 5.2a4 4 0 0 0 0 5.6M10.8 5.2a4 4 0 0 1 0 5.6M3.1 3.1a7 7 0 0 0 0 9.8M12.9 3.1a7 7 0 0 1 0 9.8",
    stream: "M2 5c2-2 4 2 6 0s4-2 6 0M2 8.5c2-2 4 2 6 0s4-2 6 0M2 12c2-2 4 2 6 0s4-2 6 0",
    bus: "M2 8h12M4.5 8V5.4M8 8v2.6M11.5 8V5.4M4.5 2.4a1 1 0 1 1 0 2a1 1 0 1 1 0-2ZM11.5 2.4a1 1 0 1 1 0 2a1 1 0 1 1 0-2ZM8 11.6a1 1 0 1 1 0 2a1 1 0 1 1 0-2Z",
    mail: GLYPHS.messaging,
    role: GLYPHS.identity,
    policy: "M4 2h5.5L12 4.5V14H4ZM9.5 2v2.5H12M6 9.3l1.4 1.4L10.2 8",
    key: "M5.5 3a3 3 0 1 1 0 6a3 3 0 1 1 0-6ZM7.6 8.1l5.9 5.9M11.2 11.7l-1.6 1.6M13 13.5l-1.2 1.2",
    lock: "M4 7.5h8v6H4ZM5.8 7.5V5.3a2.2 2.2 0 0 1 4.4 0v2.2M8 10v1.5",
    cert: "M8 2a3.6 3.6 0 1 1 0 7.2a3.6 3.6 0 1 1 0-7.2ZM6 8.7 5 14l3-1.6 3 1.6-1-5.3",
    shield: "M8 1.8 13 3.8v4c0 3-2.2 5.2-5 6.4-2.8-1.2-5-3.4-5-6.4v-4Z",
    firewall: "M2.5 3.5h11v9h-11ZM2.5 6.5h11M2.5 9.5h11M6 3.5v3M10 6.5v3M6 9.5v3",
    alarm: "M4 11.5V7.5a4 4 0 0 1 8 0v4l1.2 1.2H2.8ZM6.6 13.8a1.5 1.5 0 0 0 2.8 0",
    logs: "M3 3h10M3 6h10M3 9h7M3 12h5",
    trail: "M2.5 13 6 9l3 2 4.5-6.5M10.5 4.5h3v3",
    budget: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM10 6.2c-.4-.7-1.1-1-2-1-1.2 0-2 .6-2 1.4 0 2 4 1 4 3 0 .9-.9 1.5-2.1 1.5-.9 0-1.7-.4-2.1-1.1M8 4.3v1M8 10.9v1",
    inference: GLYPHS.inference,
    folder: "M2 4.5h4.2l1.4 1.5H14v7.5H2Z",
    gear: "M8 5.5a2.5 2.5 0 1 1 0 5a2.5 2.5 0 1 1 0-5ZM8 1.8v2M8 12.2v2M1.8 8h2M12.2 8h2",
  };
  const RES_PATHS = Object.fromEntries(Object.entries(RES_GLYPHS).map(([k, d]) => [k, new Path2D(d)]));
  // Terraform resource type -> glyph, first match wins (AWS, Google, Kubernetes and the utility providers)
  const RES_RULES = [
    [/^aws_iam_(policy|role_policy)|^aws_s3_bucket_policy|^aws_ecr_repository_policy/, "policy"],
    [/^aws_iam_|^aws_eks_access|^google_service_account|^google_.*iam_(member|binding|policy)|^google_iam_workload/, "role"],
    [/^aws_eks_|^google_container_|^helm_release|^kubectl_|^kubernetes_(deployment|service|daemon|stateful|job|cron|ingress|config_map|namespace|service_account|cluster_role|role|priority|storage|manifest)/, "k8s"],
    [/^aws_lambda_|^google_cloudfunctions|^google_cloud_run/, "lambda"],
    [/^aws_(lb|alb|elb)(_|$)|^google_compute_(backend|forwarding|url_map|target_)/, "lb"],
    [/^aws_api_gateway|^aws_apigatewayv2/, "apigw"],
    [/^aws_route53|^google_dns/, "dns"],
    [/^aws_wafv2?_|^aws_shield|^google_compute_security_policy/, "shield"],
    [/^aws_security_group|^aws_vpc_security_group|^aws_network_acl|^google_compute_firewall/, "firewall"],
    [/^aws_kms|^google_kms/, "key"],
    [/^aws_secretsmanager|^aws_ssm_parameter|^kubernetes_secret|^google_secret_manager|^random_password|^tls_private_key/, "lock"],
    [/^aws_acm|^google_certificate|^google_compute_ssl/, "cert"],
    [/^aws_sqs|^google_cloud_tasks/, "queue"],
    [/^aws_sns|^google_pubsub/, "topic"],
    [/^aws_kinesis|^aws_msk/, "stream"],
    [/^aws_cloudwatch_event|^aws_scheduler|^aws_pipes|^google_eventarc|^google_cloud_scheduler/, "bus"],
    [/^aws_sesv?2?_/, "mail"],
    [/^aws_dynamodb/, "table"],
    [/^aws_(db_|rds_)|^google_sql_|^aws_elasticache|^google_redis|^postgresql_/, "db"],
    [/^aws_s3|^google_storage/, "bucket"],
    [/^aws_ecr|^google_artifact_registry|^aws_codeartifact/, "registry"],
    [/^aws_cloudwatch_(metric|composite)_alarm|^google_monitoring|^aws_prometheus|^aws_grafana/, "alarm"],
    [/^aws_cloudwatch_log|^google_logging/, "logs"],
    [/^aws_cloudtrail/, "trail"],
    [/^aws_budgets|^aws_ce_/, "budget"],
    [/^aws_bedrock|^aws_sagemaker|^google_vertex/, "inference"],
    [/^aws_subnet|^google_compute_subnetwork/, "subnet"],
    [/^aws_route(_|$)|^aws_route_table|^google_compute_route/, "route"],
    [/^aws_(vpc|internet_gateway|nat_gateway|eip|vpc_endpoint|egress_only)|^google_compute_(network|router|address|global_address)|^google_service_networking/, "vpc"],
    [/^aws_instance|^aws_launch_template|^aws_autoscaling|^google_compute_instance|^aws_spot/, "compute"],
    [/^kubernetes_/, "k8s"],
    [/^(random|null|time|tls|local|archive|http|terraform)_/, "gear"],
  ];
  // a module is drawn by its name when that says what it is, else by its busiest kind of block
  const MODULE_HINTS = [
    [/api_?gateway|apigw/, "apigw"], [/eks|k8s|kube|cluster_autoscaler|priority_class|storage_class|argocd|gke/, "k8s"],
    [/rds|database|postgres|pgadmin|cloudsql|sql/, "db"], [/dynamo/, "table"], [/(^|_)s3|bucket|gcs/, "bucket"],
    [/sqs|queue/, "queue"], [/sns|pubsub|notification/, "topic"], [/kinesis|stream/, "stream"], [/eventbridge|scheduler/, "bus"],
    [/(^|_)ses$|mail|gmail/, "mail"], [/route53|dns|domain/, "dns"], [/waf|armor/, "shield"], [/kms/, "key"],
    [/vault|secret/, "lock"], [/acm|cert|mtls/, "cert"], [/iam|access|federation|identity/, "role"],
    [/ecr|codeartifact|registry/, "registry"], [/monitoring|observability|alarm|grafana/, "alarm"], [/cloudtrail|audit/, "trail"],
    [/lambda|webhook|function/, "lambda"], [/nlb|ingress|(^|_)lb$|load_?balancer|gateway/, "lb"], [/vpc|network/, "vpc"],
    [/budget/, "budget"], [/bedrock|vertex|sagemaker/, "inference"], [/runner|compute|instance/, "compute"],
  ];
  const CATEGORIES = {
    run: { label: "Run and route", glyphs: ["k8s", "lambda", "compute", "lb", "apigw", "dns", "vpc", "subnet", "route"] },
    data: { label: "Data and messaging", glyphs: ["db", "table", "bucket", "registry", "queue", "topic", "stream", "bus", "mail"] },
    access: { label: "Access and secrets", glyphs: ["role", "policy", "key", "lock", "cert", "shield", "firewall"] },
    observe: { label: "Observability and other", glyphs: ["alarm", "logs", "trail", "budget", "folder", "gear"] },
    inference: { label: "Inference", glyphs: ["inference"] },
  };
  const CATEGORY_ORDER = Object.keys(CATEGORIES);
  const CATEGORY_OF = Object.fromEntries(CATEGORY_ORDER.flatMap((c) => CATEGORIES[c].glyphs.map((g) => [g, c])));
  // wiring that only completes another block (an attachment, a secret's version, a bucket's settings): hidden
  // until asked for, so a module reads as the few things it makes
  const PLUMBING = /^aws_iam_role_policy_attachment|^aws_iam_policy_attachment|^aws_iam_role_policy$|^aws_secretsmanager_secret_version|^aws_s3_bucket_(server_side|public_access|versioning|ownership|lifecycle|logging|cors|acl|notification)|^aws_ecr_(lifecycle|repository)_policy|^aws_vpc_security_group_(ingress|egress)_rule|^aws_security_group_rule|^aws_route_table_association|^aws_eks_access_policy_association|^aws_lambda_permission|^aws_api_gateway_(method|integration|method_response|integration_response|deployment)|^aws_cloudwatch_log_resource_policy|^(random|null|time|tls|local|archive)_|^google_project_service/;
  const resGlyph = (type) => (RES_RULES.find(([re]) => re.test(type || "")) || [null, "folder"])[1];
