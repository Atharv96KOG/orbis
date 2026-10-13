/*
 * Orbis graph explorer. No dependencies, no network: the graph arrives inline
 * (written by orbis-connect) or from a file the user opens.
 *
 * Served by the Orbis app, the same page leads with inference and adds the
 * Phases view. The model calls Discovery found come in the payload: endpoint
 * nodes, CALLS edges, and the inference path, which wear the orb's color. The
 * view opens on them. Phases talk to the app's API, the only network this page
 * ever uses, and only when it's served.
 *
 * Every string that comes from the graph is inserted with textContent or as a
 * DOM node, never as HTML.
 */
(() => {
  "use strict";

  // ---------------------------------------------------------------- helpers

  const $ = (id) => document.getElementById(id);
  const SVG_NS = "http://www.w3.org/2000/svg";
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const motionOK = () => !reducedMotion.matches;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  const easeInOut = (t) => (t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2);
  const numberFormat = new Intl.NumberFormat();
  const fmt = (n) => numberFormat.format(n);
  const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
  const formatDate = (iso) => {
    const d = iso ? new Date(iso) : null;
    return d && !Number.isNaN(d.getTime()) ? dateFormat.format(d) : null;
  };
  const plural = (n, one, many = `${one}s`) => `${fmt(n)} ${n === 1 ? one : many}`;
  const isTyping = (t) => t && (t.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(t.tagName));

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of children.flat(Infinity)) {
      if (c === null || c === undefined || c === false) continue;
      node.append(c instanceof Node ? c : String(c));
    }
    return node;
  }

  function svgEl(tag, attrs = {}, ...children) {
    const node = document.createElementNS(SVG_NS, tag);
    for (const [k, v] of Object.entries(attrs)) if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    for (const c of children) node.append(c);
    return node;
  }

  const icon = (viewBox, cls, ...paths) =>
    svgEl("svg", { viewBox, class: cls, "aria-hidden": "true", focusable: "false" },
      ...paths.map((d) => svgEl("path", { d })));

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

  // ---------------------------------------------------------------- data

  function readEmbedded() {
    const raw = $("orbis-data").textContent.trim();
    if (!raw || raw === "null" || raw.startsWith("__")) return null;
    return JSON.parse(raw);
  }

  // Accepts the explorer payload orbis-connect embeds, or graph/system_graph.json.
  function normalizePayload(raw, label = null) {
    if (raw && Array.isArray(raw.entities) && Array.isArray(raw.relationships)) return { ...raw, label };
    const g = raw && raw.graph;
    const edges = g && (g.edges || g.links);
    if (g && Array.isArray(g.nodes) && Array.isArray(edges)) {
      return {
        generated_at: raw.generated_at,
        status: raw.complete === true ? "COMPLETE" : raw.complete === false ? "INCOMPLETE" : null,
        failed_connectors: raw.failed_connectors || [],
        connectors: [],
        entities: g.nodes,
        // orbis-connect writes endpoints as source_entity/target_entity; plain node-link uses source/target
        relationships: edges.map((e) => (e.source_entity ? e : { ...e, source_entity: e.source, target_entity: e.target, source: null })),
        candidates: [],
        unresolved: [],
        label,
      };
    }
    throw new Error("This file isn't an Orbis graph. Open graph/system_graph.json from an orbis-connect output directory.");
  }

  // Terraform's local names are often just "this" or "main"; for an entity only Terraform
  // knows, the compact address says which one: module.vpc.aws_nat_gateway.this -> vpc/aws_nat_gateway.this
  function displayName(e, props, sources) {
    const name = String(e.name || e.id);
    const address = typeof props.address === "string" ? props.address : null;
    const terraformOnly = sources.length > 0 && sources.every((s) => String(s).split(":")[0] === "terraform");
    if (!address || !terraformOnly || props.kind === "module") return name;
    const parts = address.split(".");
    const modules = [];
    let i = 0;
    while (parts[i] === "module" && i + 2 < parts.length) { modules.push(parts[i + 1]); i += 2; }
    return [...modules, parts.slice(i).join(".")].join("/");
  }

  function buildModel(payload) {
    const nodes = [];
    const byId = new Map();
    for (const e of payload.entities) {
      if (!e || typeof e.id !== "string" || byId.has(e.id)) continue;
      const identities = e.external_identities && typeof e.external_identities === "object" ? e.external_identities : {};
      const props = e.properties && typeof e.properties === "object" ? e.properties : {};
      const sources = Array.isArray(e.sources) && e.sources.length ? e.sources.map(String) : Object.keys(identities);
      const n = {
        id: e.id, name: displayName(e, props, sources), type: typeKey(e.type), rawType: e.type,
        sources, identities, props, confidence: typeof e.confidence === "number" ? e.confidence : 1,
        firstSeen: e.first_seen, lastSeen: e.last_seen,
        out: [], in: [], candidates: [], index: nodes.length,
        x: 0, y: 0, vx: 0, vy: 0, fx: null, fy: null, r: 9, degree: 0, visible: true,
      };
      n.search = [n.name, n.id, ...Object.values(identities), props.arn, props.provider_id, props.address, props.full_name]
        .filter((v) => typeof v === "string").join(" \u0000 ").toLowerCase();
      nodes.push(n);
      byId.set(n.id, n);
    }
    const links = [];
    for (const r of payload.relationships) {
      const s = byId.get(r && r.source_entity), t = byId.get(r && r.target_entity);
      if (!s || !t) continue;
      const l = {
        id: r.id || `${s.id}>${t.id}:${links.length}`, s, t,
        type: r.relationship_type || "REFERENCES",
        cls: CLASSES[r.relationship_class] ? r.relationship_class : "declared",
        source: r.source || null, evidence: Array.isArray(r.evidence) ? r.evidence : [],
        confidence: typeof r.confidence === "number" ? r.confidence : 1, visible: true,
        models: Array.isArray(r.models) ? r.models : null, settings: typeof r.settings === "number" ? r.settings : null,
      };
      links.push(l);
      s.out.push(l);
      t.in.push(l);
    }
    const onPath = new Set((payload.inference && payload.inference.nodes) || []);
    for (const n of nodes) {
      n.degree = n.out.length + n.in.length;
      n.r = 10 + Math.min(8, Math.sqrt(n.degree) * 1.8);
      n.inference = n.type === "inference" || onPath.has(n.id);
      if (n.type === "inference") n.r = Math.max(n.r, 16);
    }
    for (const l of links) l.inference = l.s.inference && l.t.inference;
    for (const c of payload.candidates || []) {
      const a = byId.get(c.entity_a), b = byId.get(c.entity_b);
      if (!a || !b) continue;
      a.candidates.push({ other: b, score: c.score, reasons: c.reasons || [] });
      b.candidates.push({ other: a, score: c.score, reasons: c.reasons || [] });
    }
    const callSites = payload.inference && Array.isArray(payload.inference.call_sites) ? payload.inference.call_sites : null;
    return { nodes, links, byId, payload, callSites };
  }

  // ---------------------------------------------------------------- layout

  // A force layout with Barnes-Hut repulsion. Deterministic: the same graph
  // always settles into the same picture (no Math.random anywhere).
  class Layout {
    constructor(nodes, links) {
      this.nodes = nodes;
      this.links = links;
      this.alpha = 1;
      this.alphaMin = 0.002;
      this.alphaDecay = 1 - Math.pow(0.002, 1 / 300);
      this.velocityDecay = 0.42;
      this.charge = -240;
      this.center = 0.07;     // pull toward the middle; unconnected entities get more of it
      this.loneCenter = 0.22;
      this.theta2 = 0.81;
      this.place();
      this.refresh();
    }

    place() {
      // Same types start together, busiest first, on a golden-angle spiral.
      const order = [...this.nodes].sort((a, b) =>
        TYPE_ORDER.indexOf(a.type) - TYPE_ORDER.indexOf(b.type) || b.degree - a.degree || (a.id < b.id ? -1 : 1));
      order.forEach((n, i) => {
        const radius = 16 * Math.sqrt(i + 0.5), angle = i * 2.399963;
        n.x = radius * Math.cos(angle);
        n.y = radius * Math.sin(angle);
        n.vx = n.vy = 0;
      });
    }

    refresh() {
      this.active = this.nodes.filter((n) => n.visible);
      this.activeLinks = this.links.filter((l) => l.visible && l.s !== l.t);
      for (const l of this.activeLinks) {
        const ds = Math.max(1, l.s.degree), dt = Math.max(1, l.t.degree);
        l.strength = 1 / Math.min(ds, dt);
        l.bias = ds / (ds + dt);
        l.distance = infra.on ? (l.type === "CONTAINS" ? 70 : 130) : l.type === "CONTAINS" ? 46 : 66;
      }
    }

    get running() { return this.alpha >= this.alphaMin; }
    heat(a) { this.alpha = Math.max(this.alpha, a); }

    tick() {
      this.alpha += -this.alpha * this.alphaDecay;
      const alpha = this.alpha, nodes = this.active;
      for (const l of this.activeLinks) {
        const s = l.s, t = l.t;
        let x = t.x + t.vx - s.x - s.vx || (l.s.index % 5 - 2) * 1e-3;
        let y = t.y + t.vy - s.y - s.vy || (l.t.index % 5 - 2) * 1e-3;
        let d = Math.sqrt(x * x + y * y);
        d = ((d - l.distance) / d) * alpha * l.strength;
        x *= d; y *= d;
        t.vx -= x * l.bias; t.vy -= y * l.bias;
        s.vx += x * (1 - l.bias); s.vy += y * (1 - l.bias);
      }
      if (nodes.length > 1) {
        const tree = buildTree(nodes);
        const strength = this.charge * alpha;
        for (const n of nodes) applyCharge(tree, n, strength, this.theta2);
      }
      const c = this.center * alpha, lone = Math.max(this.center, this.loneCenter) * alpha;
      for (const n of nodes) {
        const pull = n.degree ? c : lone;
        n.vx -= n.x * pull;
        n.vy -= n.y * pull;
        if (this.maxStep) { // a glide, not a jump: cap how far a node moves in one step
          const v = Math.hypot(n.vx, n.vy);
          if (v > this.maxStep) { n.vx *= this.maxStep / v; n.vy *= this.maxStep / v; }
        }
        if (n.fx !== null) { n.x = n.fx; n.vx = 0; } else { n.vx *= 1 - this.velocityDecay; n.x += n.vx; }
        if (n.fy !== null) { n.y = n.fy; n.vy = 0; } else { n.vy *= 1 - this.velocityDecay; n.y += n.vy; }
      }
    }

    settle(maxTicks = 600) {
      for (let i = 0; i < maxTicks && this.running; i++) this.tick();
    }
  }

  const newCell = (x, y, size) => ({ x, y, size, node: null, extra: 0, kids: null, count: 0, cx: 0, cy: 0 });

  function buildTree(nodes) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      if (n.x < x0) x0 = n.x; if (n.y < y0) y0 = n.y;
      if (n.x > x1) x1 = n.x; if (n.y > y1) y1 = n.y;
    }
    const root = newCell(x0 - 1, y0 - 1, Math.max(x1 - x0, y1 - y0) + 2);
    for (const n of nodes) insert(root, n, 0);
    accumulate(root);
    return root;
  }

  function insert(cell, n, depth) {
    if (!cell.kids) {
      if (!cell.node) { cell.node = n; return; }
      if (depth > 30) { cell.extra++; return; } // coincident points
      const old = cell.node;
      cell.node = null;
      cell.kids = [null, null, null, null];
      insertKid(cell, old, depth);
    }
    insertKid(cell, n, depth);
  }

  function insertKid(cell, n, depth) {
    const half = cell.size / 2;
    const east = n.x >= cell.x + half, south = n.y >= cell.y + half;
    const i = (south ? 2 : 0) + (east ? 1 : 0);
    if (!cell.kids[i]) cell.kids[i] = newCell(cell.x + (east ? half : 0), cell.y + (south ? half : 0), half);
    insert(cell.kids[i], n, depth + 1);
  }

  function accumulate(cell) {
    if (!cell.kids) {
      cell.count = cell.node ? 1 + cell.extra : 0;
      if (cell.node) { cell.cx = cell.node.x; cell.cy = cell.node.y; }
      return;
    }
    let count = 0, cx = 0, cy = 0;
    for (const k of cell.kids) {
      if (!k) continue;
      accumulate(k);
      count += k.count; cx += k.cx * k.count; cy += k.cy * k.count;
    }
    cell.count = count;
    cell.cx = cx / count;
    cell.cy = cy / count;
  }

  function applyCharge(root, n, strength, theta2) {
    const stack = [root];
    while (stack.length) {
      const cell = stack.pop();
      if (!cell.count) continue;
      let dx = cell.cx - n.x, dy = cell.cy - n.y;
      let l = dx * dx + dy * dy;
      if (cell.kids && (cell.size * cell.size) / l >= theta2) {
        for (const k of cell.kids) if (k) stack.push(k);
        continue;
      }
      let count = cell.count;
      if (!cell.kids && cell.node === n) count -= 1;
      if (count <= 0) continue;
      if (l < 1e-6) { dx = ((n.index % 7) - 3) * 1e-2 || 1e-2; dy = ((n.index % 5) - 2) * 1e-2 || 1e-2; l = dx * dx + dy * dy; }
      if (l < 1) l = 1;
      n.vx += (dx * strength * count) / l;
      n.vy += (dy * strength * count) / l;
    }
  }

  // ---------------------------------------------------------------- app state

  const app = {
    model: null,
    layout: null,
    selected: null,
    hovered: null,
    view: "graph",
    query: "",
    hidden: { types: new Set(), sources: new Set(), classes: new Set() },
    sort: { key: "name", dir: 1 },
    listLimit: 100,
    orbital: false,
    cam: { k: 1, x: 0, y: 0 },
    camTween: null,
    theme: null,
    tickMs: 1,       // a layout step's cost, ms
    slowmo: null,    // { factor, owed }: the layout plays out factor-times slower until it settles
    tween: null,     // a timed glide in progress (opening or leaving a module's page)
  };

  const canvas = $("graph");
  const ctx = canvas.getContext("2d");
  const well = $("well");
  let viewW = 0, viewH = 0, dpr = 1;
  let frameRequested = false;
  let dirty = true;

  // ---------------------------------------------------------------- theme colors

  function readThemeColors() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name) => cs.getPropertyValue(name).trim();
    app.theme = {
      well: v("--well"), raised: v("--raised"), ink: v("--ink"), ink2: v("--ink-2"), ink3: v("--ink-3"),
      edge: v("--edge"), ring: v("--ring"), orb: v("--orb"), accent: v("--accent-text"), shadeDark: v("--shade-dark"), shadeLight: v("--shade-light"),
      src: { aws: v("--src-aws"), terraform: v("--src-terraform"), github: v("--src-github"),
             discovery: v("--src-discovery"), other: v("--src-other") },
      cat: { run: v("--cat-run"), data: v("--cat-data"), access: v("--cat-access"), observe: v("--edge"), inference: v("--orb") },
    };
  }
  // "terraform:infra/bootstrap" is still Terraform: the hue follows the part before the colon
  const sourceKey = (name) => String(name).split(":")[0];
  const sourceColor = (name) => (SOURCE_HUES.has(sourceKey(name)) ? app.theme.src[sourceKey(name)] : app.theme.src.other);
  const sourceVar = (name) => (SOURCE_HUES.has(sourceKey(name)) ? `var(--src-${sourceKey(name)})` : "var(--src-other)");

  // ---------------------------------------------------------------- camera

  const toScreenX = (x) => x * app.cam.k + app.cam.x;
  const toScreenY = (y) => y * app.cam.k + app.cam.y;
  const toWorld = (px, py) => [(px - app.cam.x) / app.cam.k, (py - app.cam.y) / app.cam.k];
  const screenRadius = (n) => Math.max(4, n.r * app.cam.k);

  let canvasRect = { left: 0, top: 0 };

  function resize() {
    const rect = canvas.getBoundingClientRect();
    canvasRect = rect;
    const firstSize = viewW === 0;
    const cx = viewW / 2, cy = viewH / 2;
    viewW = rect.width;
    viewH = rect.height;
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(viewW * dpr));
    canvas.height = Math.max(1, Math.round(viewH * dpr));
    if (!firstSize) { // keep the same world point in the middle
      app.cam.x += viewW / 2 - cx;
      app.cam.y += viewH / 2 - cy;
    }
    requestDraw();
  }

  function visibleBounds() {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, any = false;
    for (const n of app.model.nodes) {
      if (!n.visible) continue;
      any = true;
      x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r);
      x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
    }
    return any ? { x0, y0, x1, y1 } : { x0: -50, y0: -50, x1: 50, y1: 50 };
  }

  function fitTarget() {
    if (present.on) { // presenting: clear of the caption band, and onto the highlight once there is one
      let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      for (const n of present.highlight || app.model.nodes) {
        if (!n.visible) continue;
        x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r); x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
      }
      const top = 190, side = present.highlight ? 360 : 80, bottom = present.highlight ? 220 : 80;
      const k = clamp(Math.min((viewW - 2 * side) / (x1 - x0 || 1), (viewH - top - bottom) / (y1 - y0 || 1)), 0.08, 1.6);
      return { k, x: viewW / 2 - ((x0 + x1) / 2) * k, y: top + (viewH - top - bottom) / 2 - ((y0 + y1) / 2) * k };
    }
    const b = visibleBounds(), pad = Math.min(72, Math.min(viewW, viewH) * 0.1);
    const k = clamp(Math.min((viewW - 2 * pad) / (b.x1 - b.x0 || 1), (viewH - 2 * pad) / (b.y1 - b.y0 || 1)), 0.08, 2.2);
    return { k, x: viewW / 2 - ((b.x0 + b.x1) / 2) * k, y: viewH / 2 - ((b.y0 + b.y1) / 2) * k };
  }

  function moveCamera(target, animate = true) {
    if (!animate || !motionOK()) {
      app.camTween = null;
      Object.assign(app.cam, target);
      requestDraw();
      return;
    }
    app.camTween = { from: { ...app.cam }, to: target, start: performance.now(), duration: 520 };
    requestDraw();
  }

  const fit = (animate = true) => moveCamera(fitTarget(), animate);

  // The inference path, framed with room around it: the view the served page opens on.
  const inferenceNodes = () => (app.model ? app.model.nodes.filter((n) => n.visible && (infra.lanes || n.inference)) : []);
  function frameInference(animate = true) {
    const nodes = inferenceNodes();
    if (!nodes.length) { fit(animate); return; }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r);
      x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
    }
    if (infra.lanes && infra.lanes.sections.length) y1 = Math.max(y1, infra.lanes.restTop - 60); // modules opened from the path
    if (infra.lanes) y0 = Math.min(y0, infra.lanes.top - 20); // clear of the switch above the lanes
    const pad = Math.min(viewW, viewH) * (infra.lanes ? 0.1 : 0.28);
    const k = clamp(Math.min((viewW - 2 * pad) / (x1 - x0 || 1), (viewH - 2 * pad) / (y1 - y0 || 1)), 0.08, 1.3);
    moveCamera({ k, x: viewW / 2 - ((x0 + x1) / 2) * k, y: viewH / 2 - ((y0 + y1) / 2) * k }, animate);
  }

  function zoomAt(px, py, factor, animate = false) {
    const k = clamp(app.cam.k * factor, 0.06, 6);
    const [wx, wy] = toWorld(px, py);
    moveCamera({ k, x: px - wx * k, y: py - wy * k }, animate);
  }

  // The part of the graph not covered by the inspector when it floats over it
  // (a drawer on tablets, a bottom sheet on phones).
  function openArea() {
    const area = { x0: 0, y0: 0, x1: viewW, y1: viewH };
    if (inspector.hidden || getComputedStyle(inspector).position !== "fixed") return area;
    const c = canvas.getBoundingClientRect(), i = inspector.getBoundingClientRect();
    if (i.top - c.top > viewH * 0.25) area.y1 = Math.max(80, i.top - c.top - 12); // bottom sheet
    else if (i.left - c.left > viewW * 0.25) area.x1 = Math.max(80, i.left - c.left - 12); // side drawer
    return area;
  }

  function centerOn(n) {
    const k = clamp(Math.max(app.cam.k, 1.15), 0.06, 2.4), a = openArea();
    moveCamera({ k, x: (a.x0 + a.x1) / 2 - n.x * k, y: (a.y0 + a.y1) / 2 - n.y * k });
  }

  // ---------------------------------------------------------------- frame loop

  function requestDraw() {
    dirty = true;
    if (!frameRequested) {
      frameRequested = true;
      requestAnimationFrame(frame);
    }
  }

  // what one layout step costs here (a running average), so a slowed unfolding can do a fixed share of a normal frame
  function timedTick(layout) {
    const t0 = performance.now();
    layout.tick();
    app.tickMs = 0.8 * app.tickMs + 0.2 * Math.max(0.05, performance.now() - t0);
  }

  function frame(now) {
    frameRequested = false;
    let again = false;
    const layout = app.layout;
    if (layout && layout.running && !app.orbital) {
      const budget = performance.now() + 9;
      if (present.on) layout.tick();
      else if (app.slowmo) { // a fifth of the ticks a normal frame would fit, so the unfolding plays out factor-times slower
        app.slowmo.owed += Math.max(1, 9 / app.tickMs) / app.slowmo.factor;
        for (; app.slowmo.owed >= 1 && layout.running; app.slowmo.owed--) timedTick(layout);
        if (!layout.running && !app.slowmo.opening) { app.slowmo = null; layout.maxStep = 0; }
      } else do { timedTick(layout); } while (layout.running && performance.now() < budget);
      dirty = true;
      again = layout.running;
    }
    if (app.orbitalTween) again = stepOrbital(now) || again;
    if (present.on || app.slowmo) { // ease toward the fit, every frame: presenting, or unfolding every module
      const t = fitTarget(), e = present.on ? 0.035 : 0.05;
      app.cam.k += (t.k - app.cam.k) * e; app.cam.x += (t.x - app.cam.x) * e; app.cam.y += (t.y - app.cam.y) * e;
      dirty = true; again = true;
    }
    if (app.camTween) {
      const t = clamp((now - app.camTween.start) / app.camTween.duration, 0, 1), e = easeInOut(t);
      const { from, to } = app.camTween;
      app.cam.k = from.k + (to.k - from.k) * e;
      app.cam.x = from.x + (to.x - from.x) * e;
      app.cam.y = from.y + (to.y - from.y) * e;
      if (t >= 1) app.camTween = null; else again = true;
      dirty = true;
    }
    if (app.tween) { again = stepTween(now) || again; dirty = true; }
    if (dirty) { draw(); dirty = false; }
    if (again) requestDraw();
    else if (app.pendingFit) { // true: fit everything; a node: centre on it once the layout rests
      const target = app.pendingFit;
      app.pendingFit = false;
      if (target === true) fit(true); else if (target === "inference") frameInference(true); else centerOn(target);
    }
  }

  // ---------------------------------------------------------------- drawing

  function focusSet() {
    if (present.highlight) return present.highlight;
    const n = app.hovered || app.selected;
    if (!n) return null;
    const set = new Set([n]);
    for (const l of n.out) set.add(l.t);
    for (const l of n.in) set.add(l.s);
    if (app.selected && app.hovered && app.hovered !== app.selected) set.add(app.selected);
    // memsy is wired to eks, which is configured for OpenAI: selecting memsy lights eks -> OpenAI API too
    const queue = [...set].filter((m) => m.inference);
    while (queue.length) {
      const m = queue.pop();
      for (const l of [...m.out, ...m.in]) {
        const o = l.s === m ? l.t : l.s;
        if (l.inference && l.visible && !set.has(o)) { set.add(o); queue.push(o); }
      }
    }
    return set;
  }

  function draw() {
    if (!app.model) return;
    const T = app.theme, k = app.cam.k;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, viewW, viewH);
    if (present.on) { ctx.fillStyle = T.well; ctx.fillRect(0, 0, viewW, viewH); }
    const focus = focusSet();
    const focusNode = app.hovered || app.selected;
    const margin = 60;
    const onScreen = (n) => {
      const x = toScreenX(n.x), y = toScreenY(n.y);
      return x > -margin && x < viewW + margin && y > -margin && y < viewH + margin;
    };

    // orbital view (an easter egg): faint orbit guides around the centre
    if (app.orbital && app.orbitalRings) {
      ctx.lineWidth = 1;
      ctx.strokeStyle = T.ink3;
      ctx.globalAlpha = 0.22;
      for (const r of app.orbitalRings) {
        ctx.beginPath();
        ctx.arc(toScreenX(0), toScreenY(0), r * k, 0, Math.PI * 2);
        ctx.stroke();
      }
      ctx.globalAlpha = 1;
    }

    if (infra.on) drawInfraEdges(focus, focusNode, onScreen);
    else {
    // edges: one stroke per class, dimmed ones first, then the ones around the focus
    ctx.lineCap = "round";
    const passes = focus ? [false, true] : [false];
    for (const highlighted of passes) {
      for (const cls of CLASS_ORDER) {
        ctx.beginPath();
        let any = false;
        for (const l of app.model.links) {
          if (!l.visible || l.cls !== cls || l.s === l.t || l.inference || isFading(l)) continue;
          const touches = focusNode && (l.s === focusNode || l.t === focusNode);
          if (infra.on && l.s.isRoot && !touches) continue;
          if (Boolean(touches) !== highlighted) continue;
          if (!onScreen(l.s) && !onScreen(l.t)) continue;
          const p = edgeGeometry(l);
          if (!p) continue;
          ctx.moveTo(p[0], p[1]);
          ctx.lineTo(p[2], p[3]);
          if (k > 0.45) arrowHead(p);
          any = true;
        }
        if (!any) continue;
        ctx.setLineDash(CLASSES[cls].dash);
        ctx.strokeStyle = highlighted ? T.ink2 : T.edge;
        ctx.globalAlpha = highlighted ? 0.95 : focus ? 0.14 : app.orbital ? 0.22 : infra.on ? 0.34 : 0.62;
        ctx.lineWidth = highlighted ? 1.6 : 1.1;
        ctx.stroke();
      }
    }
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;

    // inference: the model calls and the code that makes them, in the orb's color; lit when the focus reaches them
    for (const lit of [false, true]) {
      ctx.beginPath();
      let anyInference = false;
      for (const l of app.model.links) {
        if (!l.visible || !l.inference || l.s === l.t || isFading(l) || (!onScreen(l.s) && !onScreen(l.t))) continue;
        if ((!focus || (focus.has(l.s) && focus.has(l.t))) !== lit) continue;
        const p = edgeGeometry(l);
        if (!p) continue;
        ctx.moveTo(p[0], p[1]);
        ctx.lineTo(p[2], p[3]);
        if (k > 0.3) arrowHead(p);
        anyInference = true;
      }
      if (anyInference) {
        ctx.strokeStyle = T.orb;
        ctx.lineWidth = lit && focus ? 2.6 : 2.2;
        ctx.globalAlpha = lit ? 0.95 : 0.3;
        ctx.stroke();
        ctx.globalAlpha = 1;
      }
    }

    // edges whose ends are still fading: drawn one by one, as faint as their faintest end
    if (app.tween) {
      for (const l of app.model.links) {
        if (!l.visible || l.s === l.t || !isFading(l) || (infra.on && l.s.isRoot)) continue;
        const p = edgeGeometry(l);
        if (!p) continue;
        ctx.beginPath(); ctx.moveTo(p[0], p[1]); ctx.lineTo(p[2], p[3]); if (k > 0.45) arrowHead(p);
        ctx.setLineDash(l.inference ? [] : CLASSES[l.cls].dash);
        ctx.strokeStyle = l.inference ? T.orb : T.edge;
        ctx.lineWidth = l.inference ? 2.2 : 1.1;
        ctx.globalAlpha = Math.min(l.s.fade ?? 1, l.t.fade ?? 1) * (l.inference ? 0.95 : infra.on ? 0.34 : 0.62);
        ctx.stroke();
      }
      ctx.setLineDash([]); ctx.globalAlpha = 1;
    }

    }

    if (infra.on && infra.lanes) drawLaneHeadings();
    if (infra.on) drawEdgeLabels(onScreen);

    // nodes
    let visibleCount = 0;
    for (const n of app.model.nodes) if (n.visible) visibleCount++;
    const shadows = visibleCount <= 700 && k * 9 >= 6;
    for (const n of app.model.nodes) {
      if (!n.visible || !onScreen(n)) continue;
      drawNode(n, focus && !focus.has(n), shadows);
    }

    // labels last, so they sit above everything
    if (infra.on) drawInfraLabels(focus, visibleCount); else drawLabels(focus, visibleCount);
    if (present.on) drawCaption();

    // selection: the logo's ring-and-orb, around the selected entity
    if (app.selected && app.selected.visible) {
      const n = app.selected, x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 9.5;
      ctx.lineWidth = 2;
      ctx.strokeStyle = T.ring;
      ctx.beginPath();
      ctx.arc(x, y, r, 0.36, Math.PI * 2 - 0.36);
      ctx.stroke();
      ctx.fillStyle = T.orb;
      ctx.beginPath();
      ctx.arc(x + r, y, 3.4, 0, Math.PI * 2);
      ctx.fill();
    }
    if (app.hovered && app.hovered !== app.selected) {
      const n = app.hovered, x = toScreenX(n.x), y = toScreenY(n.y);
      ctx.lineWidth = 1.2;
      ctx.strokeStyle = T.ink3;
      ctx.beginPath();
      ctx.arc(x, y, screenRadius(n) + 9.5, 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  const HEADING_FONT = '600 11px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
  function drawLaneHeadings() {
    const T = app.theme, L = infra.lanes;
    ctx.font = HEADING_FONT;
    ctx.textBaseline = "middle";
    const section = (title, worldY) => {
      ctx.textAlign = "left";
      ctx.fillStyle = T.ink3;
      const x0 = toScreenX(-((GRID_COLS - 1) / 2) * GRID_DX - 30), y = toScreenY(worldY);
      ctx.fillText(title.toUpperCase(), x0, y);
      ctx.strokeStyle = T.edge; ctx.globalAlpha = 0.35; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x0, y + 12); ctx.lineTo(toScreenX(((GRID_COLS - 1) / 2) * GRID_DX + 30), y + 12); ctx.stroke();
      ctx.globalAlpha = 1;
    };
    for (const sec of L.sections) section(`${sec.title} · ${fmt(sec.count)}`, sec.y);
    ctx.textAlign = "start";
  }

  // which models an inference edge carries, on the edge itself
  function drawEdgeLabels(onScreen) {
    if (app.cam.k < 0.5) return;
    const T = app.theme;
    ctx.font = LABEL_FONT;
    ctx.textBaseline = "middle";
    ctx.textAlign = "center";
    ctx.lineJoin = "round";
    for (const l of app.model.links) {
      if (!l.visible || !l.label || (!onScreen(l.s) && !onScreen(l.t))) continue;
      const focusNode = app.hovered || app.selected;
      if (!infra.lanes && !(focusNode && (l.s === focusNode || l.t === focusNode))) continue;
      const curve = edgeCurve(l);
      if (!curve) continue;
      const x = curve.mid[0], y = curve.mid[1] - 9;
      ctx.lineWidth = 4; ctx.strokeStyle = T.well; ctx.strokeText(l.label, x, y);
      ctx.fillStyle = T.accent; ctx.fillText(l.label, x, y);
    }
    ctx.textAlign = "start";
  }

  // ---- the infrastructure graph's relationships and names, drawn for reading
  // Edges are curves: a gentle arc in the force layout, an S between the inference lanes. A rolled-up edge thickens
  // with the references it stands for; every edge fades toward its middle, so long crossings recede and what's near
  // a node reads first. A focus brings its own edges forward and all but hides the rest. Arrows only where they help.
  function edgeCurve(l) {
    const sx = toScreenX(l.s.x), sy = toScreenY(l.s.y), tx = toScreenX(l.t.x), ty = toScreenY(l.t.y);
    const dx = tx - sx, dy = ty - sy, d = Math.hypot(dx, dy);
    const rs = screenRadius(l.s) + 5, rt = screenRadius(l.t) + 7;
    if (d < rs + rt + 4) return null;
    if (infra.lanes && Math.abs(dx) > 60) { // between lanes: leave flat, bend, arrive flat
      const ux = Math.sign(dx), a = [sx + ux * rs, sy], b = [tx - ux * rt, ty], mx = (a[0] + b[0]) / 2;
      return { kind: "c", a, c1: [mx, a[1]], c2: [mx, b[1]], b, dir: [ux, 0], mid: [mx, (a[1] + b[1]) / 2] };
    }
    const bend = Math.min(48, d * 0.1), cx = (sx + tx) / 2 - (dy / d) * bend, cy = (sy + ty) / 2 + (dx / d) * bend;
    const ls = Math.hypot(cx - sx, cy - sy) || 1, le = Math.hypot(tx - cx, ty - cy) || 1;
    const a = [sx + ((cx - sx) / ls) * rs, sy + ((cy - sy) / ls) * rs], b = [tx - ((tx - cx) / le) * rt, ty - ((ty - cy) / le) * rt];
    return { kind: "q", a, c: [cx, cy], b, dir: [(tx - cx) / le, (ty - cy) / le],
             mid: [0.25 * a[0] + 0.5 * cx + 0.25 * b[0], 0.25 * a[1] + 0.5 * cy + 0.25 * b[1]] };
  }
  function traceCurve(p) {
    ctx.moveTo(p.a[0], p.a[1]);
    if (p.kind === "c") ctx.bezierCurveTo(p.c1[0], p.c1[1], p.c2[0], p.c2[1], p.b[0], p.b[1]);
    else ctx.quadraticCurveTo(p.c[0], p.c[1], p.b[0], p.b[1]);
  }
  function curveArrow(p, size = 5.5) {
    const [ex, ey] = p.b, [ux, uy] = p.dir, ax = ex - ux * size, ay = ey - uy * size;
    ctx.moveTo(ax - uy * size * 0.6, ay + ux * size * 0.6);
    ctx.lineTo(ex, ey);
    ctx.lineTo(ax + uy * size * 0.6, ay - ux * size * 0.6);
  }
  const withAlpha = (color, a) => {
    const m = /^#([0-9a-f]{6})$/i.exec(String(color).trim());
    if (!m) return color;
    const v = parseInt(m[1], 16);
    return `rgba(${v >> 16}, ${(v >> 8) & 255}, ${v & 255}, ${Math.max(0, Math.min(1, a)).toFixed(3)})`;
  };

  function drawInfraEdges(focus, focusNode, onScreen) {
    const T = app.theme, k = app.cam.k, lit = [];
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    for (const l of app.model.links) {
      if (!l.visible || l.s === l.t) continue;
      const touches = Boolean(focusNode && (l.s === focusNode || l.t === focusNode));
      if (l.s.isRoot && !touches) continue; // a root holds every module: its spokes aren't drawn
      if (!onScreen(l.s) && !onScreen(l.t)) continue;
      const fade = Math.min(l.s.fade ?? 1, l.t.fade ?? 1);
      if (fade <= 0.01) continue;
      const p = edgeCurve(l);
      if (!p) continue;
      const bright = l.inference ? !focus || (focus.has(l.s) && focus.has(l.t)) : touches;
      if (bright && (focus || l.inference)) { lit.push([l, p, fade]); continue; }
      const weight = l.count ? Math.log2(l.count + 1) : 1;
      const base = focus ? 0.07 : Math.min(0.55, 0.2 + weight * 0.08);
      const a = base * fade * (l.inference ? 1 : 1);
      // bright at both ends, faint across the middle
      const g = ctx.createLinearGradient(p.a[0], p.a[1], p.b[0], p.b[1]);
      const color = l.inference ? T.orb : T.edge;
      g.addColorStop(0, withAlpha(color, a)); g.addColorStop(0.5, withAlpha(color, a * 0.35)); g.addColorStop(1, withAlpha(color, a));
      ctx.beginPath(); traceCurve(p);
      ctx.strokeStyle = g;
      ctx.lineWidth = l.inference ? 2 : Math.min(3, 0.8 + weight * 0.45);
      ctx.stroke();
    }
    // what the focus touches, and the inference path, on top and whole
    for (const [l, p, fade] of lit) {
      ctx.beginPath(); traceCurve(p);
      if (l.inference || k > 0.7) curveArrow(p);
      ctx.strokeStyle = l.inference ? T.orb : T.ink2;
      ctx.globalAlpha = (l.inference ? 0.95 : 0.85) * fade;
      ctx.lineWidth = l.inference ? (focus ? 2.6 : 2.2) : 1.6 + Math.min(1.4, (l.count ? Math.log2(l.count + 1) : 1) * 0.3);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  // Names you can read: a resource by its own name with the underscores gone (its type when the name is a
  // placeholder like "this"), a module by name with its block count quietly beside it. Each label tries four places
  // around its node and takes the first that covers no other name or node; the most important claim space first.
  const PLACEHOLDER = /^(this|main|default|app|current|primary|self|all|it|cluster|role|policy|bucket|key)$/i;
  function labelParts(n) {
    if (n.vlabel === undefined) {
      const tidy = (t) => String(t || "").replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
      let main = n.name, sub = "";
      if (n.type === "inference") main = n.name;
      else if (n.isModule) { main = tidy(n.props.name || n.name); sub = `${n.where ? `${n.where} · ` : ""}${fmt(n.blocks)}`; }
      else if (n.isRoot) main = n.label || n.name;
      else if (n.tf && n.props.kind === "module") { main = tidy(n.props.name || n.name); sub = n.nestedBlocks ? fmt(n.nestedBlocks) : ""; }
      else if (n.tf && n.props.type) {
        const name = String(n.props.name || ""), type = tidy(String(n.props.type).replace(/^(aws|google|kubernetes|helm|kubectl|random|null|time)_/, ""));
        main = !name || PLACEHOLDER.test(name) ? type : tidy(name);
      }
      n.vlabel = main.length > 26 ? `${main.slice(0, 25)}…` : main;
      n.vsub = sub;
      n.vw = null;
    }
    return n;
  }

  function drawInfraLabels(focus, visibleCount) {
    const T = app.theme, k = app.cam.k;
    if (k < LABEL_MIN_ZOOM) return;
    const onScreen = (n) => { const x = toScreenX(n.x), y = toScreenY(n.y); return x > -60 && x < viewW + 60 && y > -40 && y < viewH + 40; };
    const visible = app.model.nodes.filter((n) => n.visible && onScreen(n) && !(n.fade != null && n.fade < 0.7));
    const pinned = new Set([app.selected, app.hovered].filter(Boolean));
    for (const n of visible) if ((n.inference || (infra.lanes && !n.backdrop)) && !(focus && !focus.has(n))) pinned.add(n);
    if (focus && focus.size <= 40) for (const n of focus) pinned.add(n);
    const showAll = (visibleCount <= 120 && k >= 0.5) || (visibleCount <= 260 && k >= 0.8) || k >= 1.2;
    const rank = (n) => (n === app.selected || n === app.hovered ? 1e9 : 0) + (pinned.has(n) ? 1e6 : 0) + (n.isModule ? 1e3 : 0) + n.r * 10 + n.degree;
    const candidates = visible.filter((n) => pinned.has(n) || (showAll && !(focus && !focus.has(n)))).sort((a, b) => rank(b) - rank(a));
    const discs = visible.map((n) => { const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 4; return [x - r, y - r, x + r, y + r, n]; });
    const placed = [];
    const hits = (b, owner) => placed.some((q) => b[0] < q[2] && b[2] > q[0] && b[1] < q[3] && b[3] > q[1])
      || discs.some((q) => q[4] !== owner && b[0] < q[2] && b[2] > q[0] && b[1] < q[3] && b[3] > q[1]);
    const MAIN = '600 12px "Instrument Sans", ui-sans-serif, system-ui, sans-serif', SUB = '500 11px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    for (const n of candidates) {
      labelParts(n);
      if (n.vw == null) { ctx.font = MAIN; n.vw = ctx.measureText(n.vlabel).width; ctx.font = SUB; n.vsw = n.vsub ? ctx.measureText(n.vsub).width : 0; }
      const w = n.vw + (n.vsub ? 6 + n.vsw : 0), h = 18, px = 6;
      const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n);
      const gap = n === app.selected ? 20 : 9; // clear of the selection's orb, on the right
      const spots = [[x + r + gap, y - h / 2], [x - r - 9 - w - 2 * px, y - h / 2], [x - w / 2 - px, y + r + 8], [x - w / 2 - px, y - r - 8 - h]];
      let box = null;
      for (const [bx, by] of spots) { const b = [bx, by, bx + w + 2 * px, by + h]; if (!hits(b, n)) { box = b; break; } }
      if (!box) { if (!pinned.has(n)) continue; box = [spots[0][0], spots[0][1], spots[0][0] + w + 2 * px, spots[0][1] + h]; }
      placed.push(box);
      const strong = pinned.has(n);
      ctx.globalAlpha = strong ? 0.94 : 0.82;
      ctx.fillStyle = strong ? T.raised : T.well;
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(box[0], box[1], box[2] - box[0], h, 6); else ctx.rect(box[0], box[1], box[2] - box[0], h);
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.font = MAIN;
      ctx.fillStyle = n.type === "inference" ? T.orb : strong ? T.ink : T.ink2;
      ctx.fillText(n.vlabel, box[0] + px, box[1] + h / 2 + 0.5);
      if (n.vsub) { ctx.font = SUB; ctx.fillStyle = T.ink3; ctx.fillText(n.vsub, box[0] + px + n.vw + 6, box[1] + h / 2 + 0.5); }
    }
  }

  const isFading = (l) => (l.s.fade != null && l.s.fade < 1) || (l.t.fade != null && l.t.fade < 1);

  function edgeGeometry(l) {
    const sx = toScreenX(l.s.x), sy = toScreenY(l.s.y), tx = toScreenX(l.t.x), ty = toScreenY(l.t.y);
    const dx = tx - sx, dy = ty - sy, d = Math.hypot(dx, dy);
    const rs = screenRadius(l.s) + 5, rt = screenRadius(l.t) + 7;
    if (d < rs + rt + 4) return null;
    const ux = dx / d, uy = dy / d;
    return [sx + ux * rs, sy + uy * rs, tx - ux * rt, ty - uy * rt, ux, uy];
  }

  function arrowHead(p) {
    const [, , ex, ey, ux, uy] = p, size = 5;
    const ax = ex - ux * size, ay = ey - uy * size;
    ctx.moveTo(ax - uy * size * 0.6, ay + ux * size * 0.6);
    ctx.lineTo(ex, ey);
    ctx.lineTo(ax + uy * size * 0.6, ay - ux * size * 0.6);
  }

  function drawNode(n, dim, shadows) {
    const T = app.theme, x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n);
    const fade = n.fade == null ? 1 : n.fade;
    if (fade <= 0.01) return;
    const alpha = (dim ? 0.2 : 1) * fade;
    if (n.inference) { // a halo of the orb's color: inference leads the picture
      ctx.globalAlpha = (dim ? 0.06 : 0.2) * fade;
      ctx.fillStyle = T.orb;
      ctx.beginPath(); ctx.arc(x, y, r + 11, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = alpha;

    // a soft raised disc: a dark shadow down-right, a light one up-left
    ctx.fillStyle = T.raised;
    if (shadows && !dim) {
      const o = Math.max(1.5, r * 0.16), blur = Math.max(3, r * 0.45);
      ctx.shadowColor = T.shadeDark; ctx.shadowBlur = blur; ctx.shadowOffsetX = o; ctx.shadowOffsetY = o;
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.shadowColor = T.shadeLight; ctx.shadowOffsetX = -o; ctx.shadowOffsetY = -o;
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.shadowColor = "transparent"; ctx.shadowBlur = 0; ctx.shadowOffsetX = 0; ctx.shadowOffsetY = 0;
    } else {
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = T.edge; ctx.globalAlpha *= 0.5; ctx.stroke(); ctx.globalAlpha = alpha;
    }

    // entity type glyph
    if (r >= 5) {
      const scale = (r * 1.1) / 16;
      ctx.save();
      ctx.translate(x - 8 * scale, y - 8 * scale);
      ctx.scale(scale, scale);
      ctx.lineWidth = 1.3 / scale; // ~1.3px on screen at any zoom
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.strokeStyle = n.type === "inference" ? T.orb : infra.on ? T.ink : T.ink2;
      ctx.stroke((infra.on && n.glyph && RES_PATHS[n.glyph]) || GLYPH_PATHS[n.type] || GLYPH_PATHS.unknown);
      ctx.restore();
    }

    // infrastructure view: one ring in the category's hue, open on the right like the logo's ensō
    if (infra.on && (n.tf || n.type === "inference")) {
      ctx.lineWidth = r >= 6 ? 2.6 : 1.8;
      ctx.lineCap = "round";
      ctx.strokeStyle = T.cat[n.cat] || T.cat.observe;
      ctx.beginPath();
      ctx.arc(x, y, r + 4, 0.4, Math.PI * 2 - 0.4);
      ctx.stroke();
      if (n.isModule && infra.expanded.has(n.top)) { // an open module: a second, inner ring
        ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(x, y, r - 2.5, 0, Math.PI * 2); ctx.stroke();
      }
      ctx.globalAlpha = 1;
      return;
    }

    // provenance: one orbit arc per source, opening on the right like the logo's ensō
    const count = n.sources.length;
    if (count) {
      const ra = r + 4, gap = count === 1 ? 0.6 : 0.42, span = (Math.PI * 2 - gap * count) / count;
      ctx.lineWidth = r >= 6 ? 2.4 : 1.6;
      ctx.lineCap = "round";
      n.sources.forEach((src, i) => {
        const start = gap / 2 + i * (span + gap);
        ctx.strokeStyle = sourceColor(src);
        ctx.beginPath();
        ctx.arc(x, y, ra, start, start + span);
        ctx.stroke();
      });
    }
    ctx.globalAlpha = 1;
  }

  const LABEL_FONT = '500 12px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';

  function labelFor(n) {
    if (n.label === undefined) {
      n.label = n.name;
      n.labelW = null;
    }
    const cut = infra.on ? 24 : 34; // modules sit closer than code does
    if (n.label.length > cut && !n.labelCut) { n.label = `${n.label.slice(0, cut - 2)}…`; n.labelCut = true; n.labelW = null;
    }
    if (n.labelW == null) { ctx.font = LABEL_FONT; n.labelW = ctx.measureText(n.label).width; }
    return n.label;
  }

  const LABEL_MIN_ZOOM = 0.5; // zoomed out past this, no names at all: the shape of the graph is the point

  function drawLabels(focus, visibleCount) {
    const T = app.theme, k = app.cam.k;
    if (k < LABEL_MIN_ZOOM) return;
    const placed = [];
    const candidates = [];
    const priority = new Set();
    if (app.selected) priority.add(app.selected);
    if (app.hovered) priority.add(app.hovered);
    if (focus && focus.size <= 40) for (const n of focus) priority.add(n);
    for (const n of app.model.nodes) if (n.inference && n.visible && !(focus && !focus.has(n))) priority.add(n);
    for (const n of priority) if (n.visible) candidates.push(n);
    // small graphs are labelled at the fitted zoom; big ones once you zoom in
    const showAll = (visibleCount <= 200 && k >= 0.4) || (visibleCount <= 450 && k >= 0.95);
    if (showAll) {
      for (const n of app.model.nodes) if (n.visible && !priority.has(n) && !(focus && !focus.has(n))) candidates.push(n);
    }
    // nodes are obstacles too: a label never covers another entity's disc
    const discs = [];
    if (showAll) {
      for (const n of app.model.nodes) {
        if (!n.visible) continue;
        const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 5;
        if (x > -40 && x < viewW + 40 && y > -40 && y < viewH + 40) discs.push([x - r, y - r, x + r, y + r]);
      }
    }
    const hits = (box, list) => list.some((b) => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1]);
    ctx.font = LABEL_FONT;
    ctx.textBaseline = "middle";
    ctx.lineJoin = "round";
    for (const n of candidates) {
      if (n.fade != null && n.fade < 0.7) continue; // a label arrives with its node, not before
      const x = toScreenX(n.x), y = toScreenY(n.y);
      if (x < -200 || x > viewW + 20 || y < -20 || y > viewH + 20) continue;
      const text = labelFor(n);
      const lx = x + screenRadius(n) + (n === app.selected ? 18 : 10), w = n.labelW; // clear of the selection orb
      const box = [lx - 3, y - 9, lx + w + 3, y + 9];
      if (!priority.has(n) && (hits(box, placed) || hits(box, discs))) continue;
      placed.push(box);
      ctx.lineWidth = 4;
      ctx.strokeStyle = T.well;
      ctx.strokeText(text, lx, y);
      ctx.fillStyle = priority.has(n) ? T.ink : T.ink2;
      ctx.fillText(text, lx, y);
    }
  }

  // ---------------------------------------------------------------- hit testing & pointer

  function hitTest(px, py) {
    let best = null, bestD = Infinity;
    for (const n of app.model.nodes) {
      if (!n.visible) continue;
      const dx = toScreenX(n.x) - px, dy = toScreenY(n.y) - py, d = dx * dx + dy * dy;
      const reach = Math.max(12, screenRadius(n) + 6); // >= 24px target
      if (d <= reach * reach && d < bestD) { best = n; bestD = d; }
    }
    return best;
  }

  const pointers = new Map();
  let drag = null;
  let pinch = null;

  function localPoint(e) {
    return [e.clientX - canvasRect.left, e.clientY - canvasRect.top];
  }

  canvas.addEventListener("pointerdown", (e) => {
    if (!app.model) return;
    const [x, y] = localPoint(e);
    canvas.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x, y });
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), k: app.cam.k };
      drag = null;
      return;
    }
    const node = hitTest(x, y);
    drag = { id: e.pointerId, node, x0: x, y0: y, x, y, moved: false };
    app.camTween = null;
    hideTooltip();
  });

  canvas.addEventListener("pointermove", (e) => {
    if (!app.model) return;
    const [x, y] = localPoint(e);
    if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x, y });
    if (pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const d = Math.hypot(a.x - b.x, a.y - b.y);
      const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      zoomAt(mx, my, (pinch.k * (d / pinch.d)) / app.cam.k);
      return;
    }
    if (drag && drag.id === e.pointerId) {
      const dx = x - drag.x, dy = y - drag.y;
      if (!drag.moved && Math.hypot(x - drag.x0, y - drag.y0) > 4) drag.moved = true;
      drag.x = x; drag.y = y;
      if (!drag.moved) return;
      if (drag.node && !app.orbital) {
        const [wx, wy] = toWorld(x, y);
        drag.node.fx = wx; drag.node.fy = wy;
        app.layout.heat(0.12);
      } else if (!drag.node) {
        canvas.classList.add("is-panning");
        app.cam.x += dx; app.cam.y += dy;
      }
      requestDraw();
      return;
    }
    const hit = hitTest(x, y);
    if (hit !== app.hovered) {
      app.hovered = hit;
      canvas.classList.toggle("is-over-node", Boolean(hit));
      requestDraw();
    }
    if (hit) showTooltip(hit, x, y); else hideTooltip();
  });

  function endPointer(e) {
    pointers.delete(e.pointerId);
    if (pointers.size < 2) pinch = null;
    if (!drag || drag.id !== e.pointerId) return;
    const d = drag;
    drag = null;
    canvas.classList.remove("is-panning");
    if (!d.moved && e.type === "pointerup") {
      if (d.node) select(d.node, { center: false });
      else if (app.selected) select(null);
    }
  }
  canvas.addEventListener("pointerup", endPointer);
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", () => {
    if (app.hovered) { app.hovered = null; requestDraw(); }
    canvas.classList.remove("is-over-node");
    hideTooltip();
  });
  canvas.addEventListener("wheel", (e) => {
    if (!app.model) return;
    e.preventDefault();
    const [x, y] = localPoint(e);
    zoomAt(x, y, Math.exp(-e.deltaY * (e.ctrlKey ? 0.012 : 0.0016)));
  }, { passive: false });
  canvas.addEventListener("dblclick", (e) => {
    const [x, y] = localPoint(e);
    if (!hitTest(x, y)) fit(true);
  });

  // ---------------------------------------------------------------- tooltip

  const tooltip = $("tooltip");
  let tooltipFor = null;
  let tooltipSize = [0, 0];
  function showTooltip(n, x, y) {
    if (tooltipFor !== n) { // render and measure once per entity; after that it only moves
      tooltip.replaceChildren(
        el("strong", { text: n.name, translate: "no" }),
        el("span", { text: `${TYPE_LABELS[n.type]}, from ${listJoin(n.sources) || "an unknown source"}` }),
      );
      tooltip.hidden = false;
      tooltipSize = [tooltip.offsetWidth, tooltip.offsetHeight];
      tooltipFor = n;
    }
    const [w, h] = tooltipSize;
    tooltip.style.left = `${clamp(x + 16, 8, viewW - w - 8)}px`;
    tooltip.style.top = `${clamp(y + 16, 8, viewH - h - 8)}px`;
  }
  function hideTooltip() { tooltip.hidden = true; tooltipFor = null; }

  const listFormat = typeof Intl.ListFormat === "function" ? new Intl.ListFormat(undefined, { type: "conjunction" }) : null;
  const listJoin = (items) => (listFormat ? listFormat.format(items) : items.join(", "));

  // ---------------------------------------------------------------- infrastructure view
  // Served with a graph view (ORBIS_GRAPH_VIEW), a graph mapped from Terraform is drawn one node per module:
  // a module's blocks fold into it until it's opened, references between folded blocks roll up into one edge
  // between their modules, and wiring blocks (PLUMBING) wait behind "show details". Two layouts:
  //   inference       the path to the model providers in three lanes (wired to, where inference is configured,
  //                   the providers), the rest of the infrastructure in a quiet grid below
  //   infrastructure  every module, laid out by force, with the inference path lit where it sits
  const infra = { on: false, mode: "inference", switchable: false, details: false, expanded: new Set(), lanes: null };
  const MODE_LABELS = { inference: "Inference", infrastructure: "Infrastructure" };

  function prepareInfra(model) {
    const modules = new Map(); // "<terraform source>|module.name" -> its module node
    for (const n of model.nodes) {
      const p = n.props, src = n.sources.find((s) => sourceKey(s) === "terraform");
      if (n.type === "inference") { n.glyph = "inference"; n.cat = "inference"; continue; }
      if (!src) continue;
      n.tf = true;
      const address = String(p.address || "");
      const top = /^module\.[^.[]+(\[[^\]]*\])?/.exec(address);
      n.top = top ? `${src}|${top[0]}` : null;
      n.plumbing = p.kind === "data_source" || PLUMBING.test(p.type || "");
      if (p.kind === "module" && top && address === top[0]) { n.isModule = true; n.members = []; modules.set(n.top, n); }
      else if (p.kind === "root_module") { n.isRoot = true; n.glyph = "folder"; n.label = src.split(":")[1] || n.name; }
      else if (p.kind === "repository") n.glyph = "folder";
      else if (p.kind === "module") n.glyph = "folder";
      else {
        n.glyph = resGlyph(p.type);
        n.label = `${String(p.type || "").replace(/^(aws|google|kubernetes)_/, "")}.${p.name || n.name}`;
      }
    }
    for (const n of model.nodes) {
      if (!n.top || n.isModule) continue;
      const mod = modules.get(n.top);
      if (mod) { n.module = mod; mod.members.push(n); } else n.top = null;
    }
    for (const mod of modules.values()) {
      const name = String(mod.props.name || mod.name).toLowerCase();
      const hint = MODULE_HINTS.find(([re]) => re.test(name));
      const counts = new Map();
      for (const c of mod.members) {
        if (!c.plumbing && c.glyph && !["gear", "policy", "folder"].includes(c.glyph)) counts.set(c.glyph, (counts.get(c.glyph) || 0) + 1);
      }
      const busiest = [...counts.entries()].sort((a, b) => b[1] - a[1])[0];
      mod.glyph = hint ? hint[1] : busiest ? busiest[0] : "folder";
      mod.blocks = mod.members.filter((c) => !c.plumbing).length;
    }
    // a module name two roots share (argocd on AWS and on GCP) says which cloud it's in
    const roots = (mod) => mod.top.split("|")[0].split(":")[1] || "";
    const seen = new Map();
    for (const mod of modules.values()) seen.set(mod.props.name, (seen.get(mod.props.name) || 0) + 1);
    for (const mod of modules.values()) {
      const where = seen.get(mod.props.name) > 1 ? ` (${roots(mod).split("/")[1] || roots(mod)})` : "";
      mod.where = where ? roots(mod).split("/")[1] || roots(mod) : "";
      mod.label = `${mod.props.name || mod.name}${where} · ${mod.blocks}`;
      mod.r = 12 + Math.min(10, Math.sqrt(mod.members.length) * 1.5);
    }
    for (const n of model.nodes) {
      if (!n.cat) n.cat = CATEGORY_OF[n.glyph] || "observe";
      if (n.type === "inference") n.label = n.name;
      if (n.label !== undefined) n.labelW = null;
    }
    for (const n of model.nodes) { // a nested module, folded on its parent's page: how many blocks it holds
      if (!n.tf || n.isModule || n.props.kind !== "module") continue;
      const at = n.props.address;
      n.nestedBlocks = model.nodes.filter((c) => c !== n && !c.plumbing && c.props.module_path && (c.props.module_path === at || c.props.module_path.startsWith(`${at}.`))).length;
    }
    model.modules = modules;
    for (const l of model.links) if (l.models && l.models.length) l.label = l.models.length > 2 ? `${l.models.slice(0, 2).join(", ")} +${l.models.length - 2}` : l.models.join(", ");
  }

  // hidden by the view, not by a filter: a folded module's blocks and, until asked for, the wiring
  const infraHidden = (n) => (infra.mode === "module" ? !infra.page.keep.has(n) || (n.plumbing && !infra.details && !n.inference)
    : !n.inference && ((n.plumbing && !infra.details) || (n.module && !infra.expanded.has(n.top))
    || (n.isRoot && n.sources.some((s) => served.hideRoots.includes(s)))));
  const labelOf = (n) => n.label || n.name;
  const nameOf = (n) => (n.isModule ? String(n.props.name || n.name) : labelOf(n));

  function rebuildRollups(model) {
    const own = (l) => !l.rollup;
    model.links = model.links.filter(own);
    for (const n of model.nodes) { n.out = n.out.filter(own); n.in = n.in.filter(own); }
    const direct = new Set(model.links.filter((l) => l.s.visible && l.t.visible).map((l) => `${l.s.id}>${l.t.id}`));
    const rep = (n) => (n.visible ? n : n.module && n.module.visible ? n.module : null);
    const merged = new Map();
    for (const l of model.links) {
      if (l.s.visible && l.t.visible) continue;
      const s = rep(l.s), t = rep(l.t);
      if (!s || !t || s === t || direct.has(`${s.id}>${t.id}`)) continue;
      const key = `${s.id}>${t.id}`;
      let r = merged.get(key);
      if (!r) {
        r = { id: `rollup:${key}`, s, t, type: l.type, cls: l.cls, source: l.source, evidence: [], confidence: l.confidence,
              visible: true, rollup: true, count: 0 };
        merged.set(key, r);
      }
      r.count++;
      if (r.evidence.length < 5) r.evidence.push(`${labelOf(l.s)} ${verb(l.type)} ${labelOf(l.t)}`);
    }
    for (const r of merged.values()) {
      if (r.count > 5) r.evidence.push(`and ${fmt(r.count - 5)} more`);
      r.inference = r.s.inference && r.t.inference;
      model.links.push(r); r.s.out.push(r); r.t.in.push(r);
    }
    for (const n of model.nodes) n.degree = n.out.length + n.in.length;
  }

  const LANE_X = [-380, 0, 380], LANE_GAP = 92, GRID_COLS = 6, GRID_DX = 205, GRID_DY = 92;
  const byCategoryThenName = (a, b) => CATEGORY_ORDER.indexOf(a.cat) - CATEGORY_ORDER.indexOf(b.cat) || (labelOf(a) < labelOf(b) ? -1 : 1);

  const WIRED_MAX = 8; // the closest-wired blocks beside the path; the rest wait in the grid

  function layInference(model) {
    const vis = model.nodes.filter((n) => n.visible);
    const providers = vis.filter((n) => n.type === "inference").sort(byCategoryThenName);
    const holders = vis.filter((n) => n.inference && n.type !== "inference");
    const onPath = new Set([...providers, ...holders]);
    // each lane is ordered by where its neighbours sit in the next lane, so edges run straight, not across
    const rank = new Map(providers.map((n, i) => [n, i]));
    const centre = (n, lane) => {
      const at = [...n.out, ...n.in].map((l) => rank.get(l.s === n ? l.t : l.s)).filter((v) => v !== undefined);
      return at.length ? at.reduce((a, b) => a + b, 0) / at.length : lane.length;
    };
    holders.sort((a, b) => centre(a, providers) - centre(b, providers) || byCategoryThenName(a, b));
    holders.forEach((n, i) => rank.set(n, i));
    const weight = new Map();
    for (const h of holders) {
      for (const l of [...h.out, ...h.in]) {
        const o = l.s === h ? l.t : l.s;
        if (l.visible && o.visible && !onPath.has(o) && !o.isRoot && o.module !== h) weight.set(o, (weight.get(o) || 0) + (l.count || 1));
      }
    }
    const wired = [...weight.keys()].sort((a, b) => weight.get(b) - weight.get(a) || byCategoryThenName(a, b)).slice(0, WIRED_MAX)
      .sort((a, b) => centre(a, holders) - centre(b, holders) || byCategoryThenName(a, b));
    const lanes = [wired, holders, providers];
    let tallest = 1;
    lanes.forEach((lane, i) => {
      lane.forEach((n, j) => {
        n.fx = n.x = LANE_X[i]; n.fy = n.y = (j - (lane.length - 1) / 2) * LANE_GAP; n.vx = n.vy = 0;
      });
      tallest = Math.max(tallest, lane.length);
    });
    const placed = new Set(lanes.flat());
    let top = ((tallest - 1) / 2) * LANE_GAP + 230;
    const sections = [];
    for (const mod of [...lanes.flat(), ...vis].filter((n, i, all) => n.isModule && infra.expanded.has(n.top) && all.indexOf(n) === i)) {
      const inside = mod.members.filter((c) => c.visible && !placed.has(c)).sort(byCategoryThenName);
      if (!inside.length) continue;
      if (!placed.has(mod)) inside.unshift(mod);
      inside.forEach((n, j) => {
        n.fx = n.x = ((j % GRID_COLS) - (GRID_COLS - 1) / 2) * GRID_DX;
        n.fy = n.y = top + Math.floor(j / GRID_COLS) * GRID_DY;
        n.vx = n.vy = 0; placed.add(n);
      });
      sections.push({ title: `Inside ${nameOf(mod)}`, count: mod.members.filter((c) => c.visible).length, y: top - 74 });
      top += Math.ceil(inside.length / GRID_COLS) * GRID_DY + 150;
    }
    for (const n of vis) if (!placed.has(n)) n.visible = false; // the Infrastructure tab shows the rest
    const wiredSet = new Set(wired); // links among the wired-to modules are context of context: not drawn here
    for (const l of model.links) if (l.visible && wiredSet.has(l.s) && wiredSet.has(l.t)) l.visible = false;
    for (const l of model.links) if (l.visible && (!l.s.visible || !l.t.visible)) l.visible = false;
    infra.lanes = { top: -((tallest - 1) / 2) * LANE_GAP - 74, restTop: top - 74, sections,
                    counts: lanes.map((lane) => lane.length), more: Math.max(0, weight.size - WIRED_MAX) };
  }

  // a root left out (ORBIS_GRAPH_HIDE_ROOTS) takes with it what hung only off it: its blocks with nothing else drawn
  // to or from them (a root's spokes aren't drawn)
  function hideLoose(model) {
    const tied = new Set();
    for (const l of model.links) {
      if (!l.visible || l.s === l.t || l.s.isRoot) continue;
      tied.add(l.s); tied.add(l.t);
    }
    for (const n of model.nodes) {
      if (n.visible && !n.inference && !n.isRoot && !tied.has(n) && n.sources.every((s) => served.hideRoots.includes(s))) n.visible = false;
    }
    for (const l of model.links) if (l.visible && (!l.s.visible || !l.t.visible)) l.visible = false;
  }

  function releaseLanes(model) {
    for (const n of model.nodes) n.fx = n.fy = null;
    infra.lanes = null;
  }

  // inference: the lanes, then the camera on them; infrastructure: a fresh force layout, then fit
  function setInfraMode(mode) {
    if (!infra.on || mode === infra.mode) return;
    infra.mode = mode;
    if (mode === "infrastructure") { releaseLanes(app.model); app.layout.place(); }
    if (mode === "infrastructure") { applyFilters({ reheat: false }); app.layout.heat(1); app.layout.settle(420); }
    renderInfraControls();
    applyFilters({ reheat: mode === "infrastructure" });
    if (mode === "inference") requestAnimationFrame(() => frameInference(true));
    else app.pendingFit = true;
  }

  function toggleModule(n) {
    if (!n || !n.isModule) return;
    if (infra.mode === "module") leaveModule(); else enterModule(n);
  }

  // A module's own page: the module, its blocks and the model providers they reach, laid out fresh, its name in a
  // banner over the graph. Back (or Esc) folds it and returns to the tab it was opened from.
  // Opening a module is a transition, not a cut. Focus: the camera leans toward the module while the rest of the
  // graph fades away. Unfold: its blocks glide out of the module node to their places, staggered, fading in with
  // their edges, while the camera frames them. Back plays it in reverse, and the graph returns exactly where it was.
  const FOCUS_MS = 380, UNFOLD_MS = 1000, FOLD_MS = 420;

  function enterModule(mod) {
    if (app.tween) return;
    const own = mod.members.filter((n) => n.props.module_path === mod.props.address); // nested modules stay folded
    const keep = new Set([mod, ...own]);
    for (const n of [mod, ...own]) {
      for (const l of [...n.out, ...n.in]) {
        const o = l.s === n ? l.t : l.s;
        if (o.type === "inference") keep.add(o);
      }
    }
    const page = infra.page = { mod, from: infra.mode, keep, cam: { ...app.cam },
      saved: new Map(app.model.nodes.map((n) => [n, { x: n.x, y: n.y, fx: n.fx, fy: n.fy }])) };
    const unfold = () => {
      infra.mode = "module";
      infra.expanded.add(mod.top);
      releaseLanes(app.model);
      applyFilters({ reheat: false });
      // lay the page out off screen, then start every block at the module and let it travel to its place
      const shown = app.model.nodes.filter((n) => n.visible);
      shown.forEach((n, i) => { if (n !== mod) { n.x = mod.x + 40 * Math.cos(i * 2.399963); n.y = mod.y + 40 * Math.sin(i * 2.399963); } n.vx = n.vy = 0; });
      app.layout.heat(1); app.layout.settle(500);
      const home = page.saved.get(mod), dx = home.x - mod.x, dy = home.y - mod.y; // the module stays where it was
      const target = new Map(shown.map((n) => [n, { x: n.x + dx, y: n.y + dy }]));
      renderInfraControls();
      const others = shown.filter((n) => n !== mod).sort((a, b) => Math.hypot(target.get(a).x - home.x, target.get(a).y - home.y) - Math.hypot(target.get(b).x - home.x, target.get(b).y - home.y));
      runTween({
        duration: UNFOLD_MS,
        moves: [{ n: mod, x0: home.x, y0: home.y, x1: home.x, y1: home.y },
          ...others.map((n, i) => ({ n, x0: home.x, y0: home.y, x1: target.get(n).x, y1: target.get(n).y, delay: (i / Math.max(1, others.length)) * 260 }))],
        fades: others.map((n, i) => ({ n, from: 0, to: 1, delay: 60 + (i / Math.max(1, others.length)) * 260, duration: 520 })),
        camera: boundsTarget([...target.values()]),
        onDone: () => { select(mod, { center: false }); },
      });
    };
    if (!motionOK()) { // no motion wanted: straight to the page
      unfold(); finishTween(); return;
    }
    runTween({
      duration: FOCUS_MS,
      fades: app.model.nodes.filter((n) => n.visible && n !== mod).map((n) => ({ n, from: 1, to: 0 })),
      camera: { k: clamp(app.cam.k * 1.2, 0.08, 2.2), x: viewW / 2 - mod.x * clamp(app.cam.k * 1.2, 0.08, 2.2), y: viewH / 2 - mod.y * clamp(app.cam.k * 1.2, 0.08, 2.2) },
      onDone: unfold,
    });
  }

  function leaveModule() {
    const page = infra.page;
    if (!page || app.tween) return;
    const mod = page.mod;
    const restore = () => {
      infra.page = null;
      infra.mode = page.from;
      infra.expanded.delete(mod.top);
      for (const [n, at] of page.saved) { n.x = at.x; n.y = at.y; n.fx = at.fx; n.fy = at.fy; n.vx = n.vy = 0; }
      applyFilters({ reheat: false });
      app.layout.alpha = 0; // the graph comes back as it was: no re-layout
      renderInfraControls();
      runTween({
        duration: FOLD_MS,
        fades: app.model.nodes.filter((n) => n.visible && n !== mod).map((n) => ({ n, from: 0, to: 1 })),
        camera: page.cam,
        onDone: () => select(mod, { center: false }),
      });
    };
    if (!motionOK()) { restore(); finishTween(); return; }
    const blocks = app.model.nodes.filter((n) => n.visible && n !== mod);
    runTween({
      duration: FOLD_MS,
      moves: blocks.map((n) => ({ n, x0: n.x, y0: n.y, x1: mod.x, y1: mod.y })),
      fades: blocks.map((n) => ({ n, from: 1, to: 0 })),
      camera: { k: app.cam.k, x: viewW / 2 - mod.x * app.cam.k, y: viewH / 2 - mod.y * app.cam.k },
      onDone: restore,
    });
  }

  // the camera that frames a set of points, as fit() frames the visible graph
  function boundsTarget(points) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const p of points) { x0 = Math.min(x0, p.x - 22); y0 = Math.min(y0, p.y - 22); x1 = Math.max(x1, p.x + 22); y1 = Math.max(y1, p.y + 22); }
    x0 -= 120; x1 += 140; // room for names beside the outermost nodes
    const top = 90, pad = Math.min(72, Math.min(viewW, viewH) * 0.1); // room for the module banner above
    const k = clamp(Math.min((viewW - 2 * pad) / (x1 - x0 || 1), (viewH - top - pad) / (y1 - y0 || 1)), 0.08, 2.2);
    return { k, x: viewW / 2 - ((x0 + x1) / 2) * k, y: top + (viewH - top - pad) / 2 - ((y0 + y1) / 2) * k };
  }

  // a timed glide: nodes move from x0,y0 to x1,y1 and fade between alphas, each with an optional delay; no physics
  // runs meanwhile. onDone fires once everything has arrived, after the fades are cleared.
  function runTween({ duration, moves = [], fades = [], camera = null, onDone = null }) {
    const start = performance.now();
    for (const m of moves) { m.n.x = m.x0; m.n.y = m.y0; m.n.vx = m.n.vy = 0; }
    for (const f of fades) f.n.fade = f.from;
    app.layout.alpha = 0;
    if (camera) app.camTween = { from: { ...app.cam }, to: camera, start, duration: Math.max(duration, 420) };
    app.tween = { start, duration, moves, fades, onDone };
    requestDraw();
  }
  const easeOut = (t) => 1 - Math.pow(1 - t, 3);
  function stepTween(now) {
    const tw = app.tween;
    if (!tw) return false;
    let done = true;
    for (const m of tw.moves) {
      const d = m.delay || 0, t = clamp((now - tw.start - d) / Math.max(1, tw.duration - d), 0, 1), e = easeOut(t);
      m.n.x = m.x0 + (m.x1 - m.x0) * e; m.n.y = m.y0 + (m.y1 - m.y0) * e;
      if (t < 1) done = false;
    }
    for (const f of tw.fades) {
      const t = clamp((now - tw.start - (f.delay || 0)) / (f.duration || tw.duration), 0, 1);
      f.n.fade = f.from + (f.to - f.from) * easeOut(t);
      if (t < 1) done = false;
    }
    if (done) finishTween();
    return !done;
  }
  function finishTween() {
    const tw = app.tween;
    app.tween = null;
    if (!tw) return;
    for (const m of tw.moves) { m.n.x = m.x1; m.n.y = m.y1; }
    for (const f of tw.fades) f.n.fade = undefined;
    if (tw.onDone) tw.onDone();
    requestDraw();
  }

  for (const b of document.querySelectorAll("#graph-mode button")) b.addEventListener("click", () => setInfraMode(b.dataset.mode));
  $("module-bar-back").addEventListener("click", leaveModule);

  function renderInfraControls() {
    $("view-section").hidden = !infra.on;
    $("graph-mode").hidden = !(infra.on && infra.switchable) || infra.mode === "module";
    const bar = $("module-bar");
    bar.hidden = !(infra.on && infra.mode === "module");
    if (!bar.hidden) {
      const m = infra.page.mod;
      const own = m.members.filter((n) => n.props.module_path === m.props.address && !n.plumbing && n.props.kind !== "module").length;
      const nested = m.members.filter((n) => n.props.kind === "module" && n.props.module_path === m.props.address);
      $("module-bar-name").textContent = nameOf(m);
      $("module-bar-meta").textContent = `Terraform module · ${plural(own, "block")}${nested.length ? ` · ${plural(nested.length, "nested module")} folded` : ""} · ${m.top.split("|")[0].split(":")[1] || ""}`;
    }
    if (!infra.on) return;
    for (const b of $("graph-mode").querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.mode === infra.mode));
    const m = app.model, plumbing = m.nodes.filter((n) => n.plumbing).length, mods = m.modules.size;
    const open = infra.expanded.size - (infra.mode === "module" ? 1 : 0); // a module's own page isn't "every module"
    $("view-controls").replaceChildren(
      el("li", {}, el("button", { class: "filter-row view-toggle", type: "button", "aria-pressed": String(infra.details),
        title: "Attachments, a secret's versions, a bucket's settings, data sources: wiring that completes another block",
        onclick: () => { infra.details = !infra.details; applyFilters(); renderInfraControls(); } },
        icon("0 0 16 16", "swatch glyph", RES_GLYPHS.gear), el("span", { class: "label", text: "Show wiring blocks" }),
        el("span", { class: "count", text: fmt(plumbing) }))),
      el("li", {}, el("button", { class: "filter-row view-toggle", type: "button", "aria-pressed": String(open > 0),
        onclick: () => {
          if (open) { app.slowmo = null; app.layout.maxStep = 0; infra.expanded.clear(); applyFilters(); renderInfraControls(); return; }
          openEveryModule();
        } },
        icon("0 0 16 16", "swatch glyph", RES_GLYPHS.folder),
        el("span", { class: "label", text: open ? "Fold every module" : "Open every module" }),
        el("span", { class: "count", text: fmt(mods) }))));
  }

  // Opens the modules one after another over a couple of seconds, biggest first, each one's blocks gliding out from
  // it at a capped speed: an unfolding you can follow, not one burst. Folding (or a second click) stops it.
  async function openEveryModule() {
    const run = app.slowmo = { factor: 6, owed: 0, opening: true };
    app.layout.maxStep = 2.5;
    // the order they sit in, left to right, so the unfolding sweeps across the graph
    const mods = [...app.model.modules.entries()].filter(([k, n]) => n.visible && !infra.expanded.has(k))
      .sort((a, b) => a[1].x - b[1].x);
    // paced by blocks, not modules: a steady stream of blocks over about four seconds
    const total = mods.reduce((sum, [, m]) => sum + m.blocks, 0) || 1;
    for (const [key, mod] of mods) {
      const step = Math.max(20, 4000 * mod.blocks / total);
      if (app.slowmo !== run) return;
      infra.expanded.add(key);
      mod.members.forEach((c, i) => { c.x = mod.x + 6 * Math.cos(i * 2.399963); c.y = mod.y + 6 * Math.sin(i * 2.399963); c.vx = c.vy = 0; });
      applyFilters({ reheat: false });
      if (key === mods[0][0]) renderInfraControls(); // the button reads "Fold every module" from the first one
      app.layout.heat(0.3);
      requestDraw();
      await new Promise((resolve) => setTimeout(resolve, step));
    }
    if (app.slowmo === run) run.opening = false;
    renderInfraControls();
  }

  function moduleSection(n) {
    const open = infra.expanded.has(n.top);
    const kinds = new Map();
    for (const c of n.members) if (!c.plumbing) kinds.set(c.glyph, (kinds.get(c.glyph) || 0) + 1);
    const summary = [...kinds.entries()].sort((a, b) => b[1] - a[1]).slice(0, 6)
      .map(([g, c]) => el("li", { class: "module-kind" }, icon("0 0 16 16", "swatch glyph", RES_GLYPHS[g] || RES_GLYPHS.folder),
        el("span", { text: `${fmt(c)} ${g === "folder" ? "nested module" : g}` })));
    const wiring = n.members.length - n.blocks;
    return el("section", { class: "inspector-section" },
      el("h3", { text: "Terraform module" }),
      el("p", { class: "seen", text: `${plural(n.blocks, "block")}${wiring ? `, plus ${fmt(wiring)} wiring` : ""}, in ${n.props.file || "its root"}.` }),
      summary.length ? el("ul", { class: "module-kinds" }, summary) : null,
      el("button", { class: "button small", type: "button", text: infra.mode === "module" && infra.page.mod === n ? "Back to the graph" : "Open the module",
        onclick: () => toggleModule(n) }));
  }

  // configuration that points at a provider (Discovery's config layer), on the block or cluster that holds it
  function configuredSection(n) {
    const links = (n.type === "inference" ? n.in : n.out).filter((l) => l.source === "discovery:config");
    if (!links.length) return null;
    return el("section", { class: "inspector-section" }, el("h3", { text: "Inference" }),
      links.map((l) => el("div", { class: "inference-call" },
        el("span", { class: "orb-dot", "aria-hidden": "true" }),
        el("span", { translate: "no" }, n.type === "inference" ? `Configured in ${nameOf(l.s)}` : `Configured for ${l.t.name}`,
          l.models && l.models.length ? `: ${l.models.join(", ")}` : ""),
        el("span", { class: "where id", translate: "no" }, `${plural(l.settings || 1, "setting")}. ${(l.evidence || [])[0] || ""}`))),
      el("p", { class: "seen", text: "Found by Discovery in configuration (Helm values, IAM grants), not in code. Review it under Phases." }));
  }

  // ---------------------------------------------------------------- presentation (#present)
  // A narrated, slowed-down unfolding of the infrastructure tab, to record for a deck: full-bleed, the modules
  // open one kind at a time with a caption for each step, then the inference path lights up. Only with #present
  // in the URL (on a page served with a graph view); nothing else changes.
  const present = { on: false, caption: null, highlight: null, done: false };
  const PRESENT_KINDS = {
    run: "EKS, load balancers, DNS, API gateways and the network",
    data: "databases, buckets, registries, queues and streams",
    access: "IAM roles and policies, keys, secrets, certificates and the WAF",
    observe: "alarms, logs, audit trails and budgets",
  };
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const caption = (title, text) => { present.caption = { title, text, at: performance.now() }; requestDraw(); };

  async function runPresentation() {
    present.on = true;
    document.body.classList.add("presenting");
    await wait(80);
    resize();
    select(null);
    infra.mode = "infrastructure"; infra.details = false; infra.expanded.clear();
    releaseLanes(app.model); app.layout.place();
    applyFilters({ reheat: false });
    app.layout.heat(1); app.layout.settle(700);
    Object.assign(app.cam, fitTarget());
    app.layout.alphaDecay = 1 - Math.pow(0.002, 1 / 1500); // settles over seconds, not a blink
    const mods = [...app.model.modules.values()].filter((m) => m.visible);
    const blocks = app.model.nodes.filter((n) => n.tf && !n.isRoot && n.props.kind !== "repository").length;
    caption("Aetherion's cloud, as its Terraform describes it", `${fmt(blocks)} Terraform blocks across AWS and GCP, folded into ${fmt(mods.length)} modules`);
    await wait(4200);
    for (const kind of ["run", "data", "access", "observe"]) {
      const wave = mods.filter((m) => m.cat === kind).sort((a, b) => b.members.length - a.members.length);
      if (!wave.length) continue;
      caption(`Opening ${CATEGORIES[kind].label.toLowerCase()}`,
        `${plural(wave.length, "module")}, ${fmt(wave.reduce((sum, m) => sum + m.blocks, 0))} blocks: ${PRESENT_KINDS[kind]}`);
      await wait(1400);
      const step = Math.max(160, 3600 / wave.length);
      for (const m of wave) {
        infra.expanded.add(m.top);
        m.members.forEach((c, i) => { c.x = m.x + 26 * Math.cos(i * 2.399963); c.y = m.y + 26 * Math.sin(i * 2.399963); c.vx = c.vy = 0; });
        applyFilters({ reheat: false });
        app.layout.heat(0.42);
        await wait(step);
      }
      await wait(2600);
    }
    const shown = app.model.nodes.filter((n) => n.visible).length, refs = app.model.links.filter((l) => l.visible).length;
    caption("Every module open, every reference drawn", `${fmt(shown)} entities and ${fmt(refs)} references, read from code: nothing in the cloud was touched`);
    await wait(4500);
    present.highlight = new Set(app.model.nodes.filter((n) => n.visible && n.inference));
    for (const l of app.model.links) if (l.visible && l.inference) { present.highlight.add(l.s); present.highlight.add(l.t); }
    const providers = [...present.highlight].filter((n) => n.type === "inference").map((n) => n.name);
    caption("And where inference lives", `EKS workloads and the app's IAM role reach ${listJoin(providers)}`);
    await wait(7000);
    present.done = true;
  }

  function drawCaption() {
    const T = app.theme, c = present.caption;
    if (!c) return;
    const fade = clamp((performance.now() - c.at) / 700, 0, 1);
    ctx.save();
    const band = ctx.createLinearGradient(0, 0, 0, 190); // the graph fades out under the caption
    const clear = /^#[0-9a-f]{6}$/i.test(T.well) ? `${T.well}00` : "transparent"; // the well's own color, see-through
    band.addColorStop(0, T.well); band.addColorStop(0.6, T.well); band.addColorStop(1, clear);
    ctx.fillStyle = band; ctx.fillRect(0, 0, viewW, 190);
    ctx.globalAlpha = fade;
    ctx.textBaseline = "alphabetic";
    ctx.textAlign = "left";
    ctx.fillStyle = T.ink;
    ctx.font = '600 38px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
    ctx.fillText(c.title, 64, 96);
    ctx.fillStyle = T.ink2;
    ctx.font = '400 21px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
    ctx.fillText(c.text, 64, 134);
    ctx.globalAlpha = 1;
    ctx.fillStyle = T.ink3;
    ctx.font = '600 13px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
    ctx.fillText("ORBIS  ·  IDENTITY GRAPH", 64, viewH - 48);
    ctx.restore();
  }

  // ---------------------------------------------------------------- filters

  function applyFilters({ reheat = true } = {}) {
    const h = app.hidden;
    for (const n of app.model.nodes) {
      n.visible = !h.types.has(n.type) && (n.sources.length === 0 || n.sources.some((s) => !h.sources.has(s)))
        && !(infra.on && (h.types.has(`cat:${n.cat}`) || infraHidden(n)));
    }
    if (infra.on) rebuildRollups(app.model);
    for (const l of app.model.links) l.visible = !h.classes.has(l.cls) && l.s.visible && l.t.visible;
    if (infra.on && infra.mode === "inference") { layInference(app.model); reheat = false; }
    if (infra.on && infra.mode === "infrastructure") hideLoose(app.model);
    if (app.selected && !app.selected.visible) select(null);
    app.layout.links = app.model.links;
    app.layout.refresh();
    if (reheat && !app.orbital) {
      if (motionOK()) app.layout.heat(0.35); else { app.layout.heat(0.35); app.layout.settle(); }
    }
    renderFilters();
    if (app.view === "list") renderList();
    updateCanvasLabel();
    syncHash();
    requestDraw();
  }

  function toggleFilter(kind, key) {
    const set = app.hidden[kind];
    if (set.has(key)) set.delete(key); else set.add(key);
    applyFilters();
  }

  function filterRow(kind, key, swatch, label, count, note) {
    const shown = !app.hidden[kind].has(key);
    return el("li", {},
      el("button", {
        class: "filter-row", type: "button", "aria-pressed": shown ? "true" : "false",
        title: note || null, onclick: () => toggleFilter(kind, key),
      }, swatch, el("span", { class: "label", text: label }),
      el("span", { class: "count", text: fmt(count) })));
  }

  function glyphSwatch(type) {
    return icon("0 0 16 16", "swatch glyph", GLYPHS[type] || GLYPHS.unknown);
  }

  function categorySwatch(c) { // the category's first glyph, ringed in its hue
    return svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" },
      svgEl("path", { d: "M15.4 6.6A7 7 0 1 0 15.4 11.4", stroke: `var(--cat-${c === "observe" ? "observe" : c})`, "stroke-width": "2", fill: "none" }),
      svgEl("path", { d: RES_GLYPHS[CATEGORIES[c].glyphs[0]], transform: "translate(4.4 4.4) scale(.55)", "stroke-width": "2.2", fill: "none" }));
  }

  function sourceSwatch(name) {
    const s = svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" },
      svgEl("path", { d: "M14.6 6.2A6.2 6.2 0 1 0 14.6 11.8", stroke: sourceVar(name), "stroke-width": "2.4" }));
    return s;
  }

  function classSwatch(cls) {
    const line = svgEl("path", { d: "M2 9h14", "stroke-width": "1.8" });
    if (CLASSES[cls].dash.length) line.setAttribute("stroke-dasharray", CLASSES[cls].dash.join(" "));
    return svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" }, line);
  }

  function renderFilters() {
    const m = app.model;
    const typeCounts = new Map(), sourceCounts = new Map(), classCounts = new Map();
    for (const n of m.nodes) {
      typeCounts.set(n.type, (typeCounts.get(n.type) || 0) + 1);
      for (const s of n.sources) sourceCounts.set(s, (sourceCounts.get(s) || 0) + 1);
    }
    for (const l of m.links) classCounts.set(l.cls, (classCounts.get(l.cls) || 0) + 1);

    if (infra.on) { // what a block is for, not one "infrastructure as code" row
      const catCounts = new Map();
      for (const n of m.nodes) if (!n.rollup) catCounts.set(n.cat, (catCounts.get(n.cat) || 0) + 1);
      $("types-heading").textContent = "Kinds of infrastructure";
      $("type-filters").replaceChildren(...CATEGORY_ORDER.filter((c) => catCounts.has(c)).map((c) =>
        filterRow("types", `cat:${c}`, categorySwatch(c), CATEGORIES[c].label, catCounts.get(c))));
    } else {
      $("type-filters").replaceChildren(...TYPE_ORDER.filter((t) => typeCounts.has(t)).map((t) =>
        filterRow("types", t, glyphSwatch(t), TYPE_LABELS[t], typeCounts.get(t))));
    }
    const sources = [...sourceCounts.entries()].sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1));
    $("source-filters").replaceChildren(...sources.map(([s, c]) =>
      filterRow("sources", s, sourceSwatch(s), s, c, SOURCE_HUES.has(sourceKey(s)) ? null : "Sources beyond AWS, Terraform and GitHub share the neutral color")));
    $("class-filters").replaceChildren(...CLASS_ORDER.filter((c) => classCounts.has(c)).map((c) =>
      filterRow("classes", c, classSwatch(c), CLASSES[c].label, classCounts.get(c), `${CLASSES[c].label}: ${CLASSES[c].note}`)));
  }

  // ---------------------------------------------------------------- run summary & review

  const STATUS = {
    COMPLETE: { cls: "good", label: "Complete", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    SUCCESS: { cls: "good", label: "Succeeded", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    INCOMPLETE: { cls: "warn", label: "Incomplete", d: "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01" },
    WARNING: { cls: "warn", label: "Warning", d: "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01" },
    INVALID: { cls: "critical", label: "Invalid", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM6 6l4 4M10 6l-4 4" },
    ERROR: { cls: "critical", label: "Failed", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM6 6l4 4M10 6l-4 4" },
  };
  const statusIcon = (status) => icon("0 0 16 16", `status-icon ${STATUS[status].cls}`, STATUS[status].d);

  function renderRun() {
    const p = app.model.payload, m = app.model;
    const box = $("run-summary");
    const parts = [];
    if (STATUS[p.status]) {
      const failed = (p.failed_connectors || []).length ? `: ${listJoin(p.failed_connectors)} failed` : "";
      parts.push(el("p", { class: "run-status" }, statusIcon(p.status), `${STATUS[p.status].label}${failed}`));
    }
    const when = formatDate(p.generated_at);
    const counts = `${plural(m.nodes.length, "entity", "entities")}, ${plural(m.links.length, "relationship")}`;
    parts.push(el("p", { class: "run-meta", text: p.label ? `Opened ${p.label}. ${counts}.` : when ? `Generated ${when}. ${counts}.` : `${counts}.` }));
    const connectors = (p.connectors || []).map((c) => {
      const st = STATUS[c.status] ? c.status : "SUCCESS";
      const note = c.error || (c.warnings && c.warnings.length ? c.warnings.join("; ") : "");
      return el("li", { class: "connector-row" },
        statusIcon(st),
        el("span", { translate: "no" }, c.name, el("span", { class: "visually-hidden", text: `: ${STATUS[st].label}` })),
        el("span", { class: "count", text: fmt(c.observations || 0) }),
        note ? el("span", { class: "connector-note", text: `${STATUS[st].label}: ${note}` }) : null);
    });
    if (connectors.length) parts.push(el("ul", { "aria-label": "Connectors" }, connectors));
    box.replaceChildren(...parts);
  }

  // A file path that wraps only after a slash, so "llm_client.py:126" stays whole
  const breakable = (path) => path.split(/(?<=\/)/).flatMap((part, i) => (i ? [document.createElement("wbr"), part] : [part]));

  const SITE_STATUS = { proposed: "proposed by Discovery", confirmed: "confirmed", corrected: "corrected",
                        added: "added by a person" };
  const endpointName = (c) => (app.model.byId.get(c.endpoint) || { name: c.provider }).name;

  function focusCallSite(c) {
    const n = app.model.byId.get(c.entity) || app.model.byId.get(c.endpoint);
    if (!n) return;
    if (app.view !== "graph") setView("graph");
    select(n, { focusInspector: false });
  }

  // How a call is used (tool calling, agent, extraction, ...), read from the code around it; the evidence on hover.
  const USE_TAGS = { tool_use: "tools", agent: "agent", structured_output: "JSON", classification: "classifier",
    retrieval: "RAG", multi_turn: "multi-turn", streaming: "streaming", interactive: "live", batch: "batch",
    vision: "images", reasoning: "reasoning", embedding: "embeddings" };
  function usageChips(usage) {
    const shown = (usage || []).filter((u) => u.strength !== "likely");
    return shown.length ? shown.map((u) => el("span", { class: `use-chip${u.strength === "measured" ? " measured" : ""}`,
      title: `${u.strength}: ${u.evidence}`, text: USE_TAGS[u.tag] || u.tag })) : el("span", { class: "seen", text: "—" });
  }

  function useChip(c) {
    const decided = (c.usage || []).filter((u) => u.strength !== "likely");
    const title = (c.usage || []).map((u) => `${USE_TAGS[u.tag] || u.tag} (${u.strength}): ${u.evidence}`).join("\n");
    return el("span", { class: "use-chip", title: title || "No usage signal in the code around this call" },
      c.use + (decided.length ? ` · ${decided.slice(0, 3).map((u) => USE_TAGS[u.tag] || u.tag).join(", ")}` : ""));
  }

  function renderInference() {
    const sites = app.model.callSites;
    $("inference-section").hidden = !sites;
    if (!sites) return;
    const configured = app.model.links.filter((l) => l.source === "discovery:config");
    if (!sites.length && configured.length) { // nothing in code, but configuration points at providers
      const byProvider = new Map();
      for (const l of configured) {
        const e = byProvider.get(l.t) || { holders: [], models: new Set(), settings: 0 };
        e.holders.push(l.s); (l.models || []).forEach((x) => e.models.add(x)); e.settings += l.settings || 1;
        byProvider.set(l.t, e);
      }
      $("inference").replaceChildren(
        el("p", { class: "inference-summary", text: `No model calls in code. Configuration points at ${listJoin([...byProvider.keys()].map((n) => n.name))}.` }),
        el("ul", { "aria-label": "Configured inference" }, [...byProvider.entries()].map(([endpoint, e]) => el("li", {},
          el("button", { class: "inference-item", type: "button", onclick: () => { if (app.view !== "graph") setView("graph"); select(endpoint); } },
            el("span", { class: "orb-dot", "aria-hidden": "true" }),
            el("span", { translate: "no" }, `${endpoint.name}${e.models.size ? `, ${[...e.models].slice(0, 3).join(", ")}${e.models.size > 3 ? ` +${e.models.size - 3}` : ""}` : ""}`),
            el("span", { class: "where id", translate: "no" }, `${plural(e.settings, "setting")} in ${listJoin(e.holders.map(nameOf))}`))))));
      return;
    }
    const frontier = sites.filter((c) => c.frontier);
    const providers = [...new Set(frontier.map(endpointName))];
    const services = [...new Set(frontier.map((c) => c.service))];
    const summary = frontier.length
      ? `${plural(frontier.length, "frontier model call")} to ${listJoin(providers)}, from ${listJoin(services)}.`
      : "Discovery found no frontier model calls.";
    $("inference").replaceChildren(
      el("p", { class: "inference-summary", text: summary }),
      el("ul", { "aria-label": "Model calls" }, sites.map((c) => el("li", {},
        el("button", { class: "inference-item", type: "button", onclick: () => focusCallSite(c) },
          el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
          el("span", { translate: "no" }, `${endpointName(c)}, ${c.model || "model unresolved"}`, c.use ? useChip(c) : null),
          el("span", { class: "where id", translate: "no" }, breakable(`${c.file}:${c.line}`)))))));
  }

  function renderReview() {
    const p = app.model.payload;
    const pairs = [];
    const seen = new Set();
    for (const n of app.model.nodes) {
      for (const c of n.candidates) {
        const key = [n.id, c.other.id].sort().join("|");
        if (seen.has(key)) continue;
        seen.add(key);
        pairs.push({ a: n, b: c.other, score: c.score });
      }
    }
    const unresolved = Array.isArray(p.unresolved) ? p.unresolved.length : Number(p.unresolved) || 0;
    const section = $("review-section");
    section.hidden = !pairs.length && !unresolved;
    if (section.hidden) return;
    pairs.sort((x, y) => y.score - x.score);
    const items = pairs.slice(0, 6).map(({ a, b, score }) =>
      el("li", {}, el("button", { class: "review-item", type: "button", onclick: () => select(a) },
        `${a.name} and ${b.name}`, el("br"), el("span", { class: "score", text: `Possible duplicate, score ${score}` }))));
    const parts = [];
    if (pairs.length) {
      parts.push(el("p", { class: "review-note", text: `${plural(pairs.length, "possible duplicate")}, kept separate until reviewed.` }));
      parts.push(el("ul", {}, items));
    }
    if (unresolved) {
      parts.push(el("p", { class: "review-note", text: `${plural(unresolved, "relationship")} ${unresolved === 1 ? "points" : "point"} at entities no connector collected.` }));
    }
    $("review").replaceChildren(...parts);
  }

  // ---------------------------------------------------------------- inspector

  const inspector = $("inspector");
  let returnFocus = null;

  function select(n, { center = true, announce = true, focusInspector = false } = {}) {
    if (n && !n.visible) return;
    if (n && !app.selected) returnFocus = document.activeElement;
    app.selected = n;
    $("hint").classList.add("is-hidden");
    renderInspector();
    syncHash();
    if (app.view === "list") markListSelection();
    if (n && center && app.view === "graph") requestAnimationFrame(() => centerOn(n));
    if (n && announce) {
      $("announcer").textContent = `${n.name}, ${TYPE_LABELS[n.type]}, ${plural(n.degree, "relationship")}`;
    }
    if (n && focusInspector) $("inspector-title").focus({ preventScroll: true });
    requestDraw();
  }

  function closeInspector() {
    select(null);
    if (returnFocus && document.contains(returnFocus)) returnFocus.focus();
    returnFocus = null;
  }

  function copyButton(value, what) {
    const button = el("button", { class: "icon-btn round small copy", type: "button", "aria-label": `Copy ${what}`, title: `Copy ${what}` },
      icon("0 0 16 16", null, "M5.5 5.5h7v7h-7ZM3.5 10.5v-7h7"));
    button.addEventListener("click", () => copyText(value).then(() => toast("Copied")));
    return button;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const area = el("textarea", { class: "visually-hidden" });
      area.value = text;
      document.body.append(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
  }

  function entityLink(n) {
    const a = el("a", { class: "entity-link", href: hashFor(n), translate: "no" }, n.name);
    const refresh = () => { a.href = hashFor(n); }; // filters may have changed since it was drawn
    a.addEventListener("pointerdown", refresh);
    a.addEventListener("focus", refresh);
    a.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return; // a new tab or window
      e.preventDefault();
      history.pushState(null, "", hashFor(n));
      select(n, { focusInspector: true, center: app.view === "graph" });
    });
    return a;
  }

  function lineSwatch(cls) {
    const p = svgEl("path", { d: "M1 2h20" });
    if (CLASSES[cls].dash.length) p.setAttribute("stroke-dasharray", CLASSES[cls].dash.join(" "));
    return svgEl("svg", { class: "line", viewBox: "0 0 22 4", "aria-hidden": "true", focusable: "false" }, p);
  }

  function relationshipRows(links, direction) {
    return links.map((l) => {
      const other = direction === "out" ? l.t : l.s;
      const text = direction === "out"
        ? [el("span", { class: "verb", text: `${verb(l.type)} ` }), entityLink(other)]
        : [entityLink(other), el("span", { class: "verb", text: ` ${verb(l.type)} this` })];
      const detail = `${CLASSES[l.cls].label}${l.source ? `, reported by ${l.source}` : ""}`;
      return el("li", { class: "rel" }, lineSwatch(l.cls),
        el("div", {}, el("div", {}, ...text), el("div", { class: "detail", text: detail })));
    });
  }

  function formatValue(v) {
    if (v === true) return "yes";
    if (v === false) return "no";
    if (Array.isArray(v)) return v.map(formatValue).join(", ");
    if (v && typeof v === "object") return Object.entries(v).map(([k, x]) => `${k}=${formatValue(x)}`).join(", ");
    return String(v);
  }
  const looksLikeId = (k, v) => typeof v === "string" && (/^(arn|provider_id|address|url|uri|id|external_id)$/.test(k) || /^arn:|^https?:\/\/|^[a-z]+-[0-9a-f]{6,}$/.test(v));

  function renderInspector() {
    const n = app.selected;
    inspector.hidden = !n;
    document.body.classList.toggle("has-inspector", Boolean(n));
    if (!n) return;
    $("inspector-type").replaceChildren(...(infra.on && n.glyph
      ? [icon("0 0 16 16", "swatch glyph", RES_GLYPHS[n.glyph]), n.isModule ? "Terraform module" : n.isRoot ? "Terraform root"
        : n.type === "inference" ? TYPE_LABELS.inference : String(n.props.type || TYPE_LABELS[n.type])]
      : [glyphSwatch(n.type), TYPE_LABELS[n.type]]));
    $("inspector-title").textContent = n.name;

    const sections = [];

    // Inference first: what this node calls, or what calls it
    if (n.inference && app.model.callSites && !(infra.on && configuredSection(n))) {
      const own = app.model.callSites.filter((c) => (n.type === "inference" ? c.endpoint === n.id : c.entity === n.id));
      const calls = own.map((c) => el("div", { class: "inference-call" },
        el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
        el("span", { translate: "no" }, n.type === "inference"
          ? `${c.model || "model unresolved"}, from ${c.service}`
          : `Calls ${endpointName(c)}, ${c.model || "model unresolved"}`, c.use ? useChip(c) : null),
        el("span", { class: "where id", translate: "no" }, breakable(`${c.file}:${c.line}`), `, ${SITE_STATUS[c.status] || c.status}`)));
      if (!calls.length) { // a service on the path: it runs code that calls a model
        for (const l of n.out) {
          for (const c of app.model.callSites.filter((x) => x.entity === l.t.id)) {
            calls.push(el("div", { class: "inference-call" },
              el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
              el("span", { translate: "no" }, `Runs ${l.t.name}, which calls ${endpointName(c)}, ${c.model || "model unresolved"}`),
              el("span", { class: "where id", translate: "no" }, breakable(`${c.file}:${c.line}`))));
          }
        }
      }
      sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "Inference" }),
        calls.length ? calls : el("p", { class: "seen", text: "A self-hosted model server on the inference path." }),
        el("p", { class: "seen", text: "Found by Discovery's static analysis of the code. Review it under Phases." })));
    }

    if (infra.on) {
      const configured = configuredSection(n);
      if (configured) sections.push(configured);
      if (n.isModule) sections.push(moduleSection(n));
      else if (n.module) {
        sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "In module" }), entityLink(n.module)));
      }
    }

    // Known as: the identities each source has for this one entity
    const identities = n.sources.map((src) => {
      const id = n.identities[src];
      return el("li", { class: "identity" }, sourceSwatch(src), el("span", { class: "source-name", text: src, translate: "no" }),
        id ? copyButton(id, `${src} ID`) : null,
        el("span", { class: "id", text: id || "no ID recorded", translate: id ? "no" : null }));
    });
    const known = [el("h3", { text: n.sources.length > 1 ? `Known to ${plural(n.sources.length, "source")}` : "Known as" }),
      el("ul", {}, identities)];
    if (n.sources.length > 1) {
      known.push(el("p", { class: "merge-note", text: n.confidence < 1
        ? `Merged on a combined evidence score of ${n.confidence}.`
        : "Merged on an exact ARN or provider ID match." }));
    }
    known.push(el("p", { class: "canonical" }, el("span", { text: "Orbis ID" }), el("span", { class: "id", text: n.id, translate: "no" })));
    sections.push(el("section", { class: "inspector-section" }, known));

    // Relationships
    const relGroup = (title, links, direction) => {
      const limit = 50;
      const ul = el("ul", {}, relationshipRows(links.slice(0, limit), direction));
      const parts = [el("h4", { text: `${title} (${fmt(links.length)})` }), ul];
      if (links.length > limit) {
        const more = el("button", { class: "text-btn", type: "button", text: `Show all ${fmt(links.length)}` });
        more.addEventListener("click", () => { ul.replaceChildren(...relationshipRows(links, direction)); more.remove(); });
        parts.push(more);
      }
      return el("div", { class: "rel-group" }, parts);
    };
    const groups = [];
    if (n.out.length) groups.push(relGroup("Outgoing", n.out, "out"));
    if (n.in.length) groups.push(relGroup("Incoming", n.in, "in"));
    sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "Relationships" }),
      groups.length ? groups : el("p", { class: "seen", text: "No relationships. Nothing in this run points to or from it." })));

    // Possible duplicates
    if (n.candidates.length) {
      sections.push(el("section", { class: "inspector-section" },
        el("h3", { text: "Possible duplicates" }),
        el("p", { class: "seen", text: "Kept separate: the evidence wasn't strong enough to merge them." }),
        el("ul", {}, n.candidates.map((c) => el("li", { class: "candidate" }, entityLink(c.other),
          el("div", { class: "reasons", text: `Score ${c.score}${c.reasons.length ? `: ${c.reasons.join(", ")}` : ""}` }))))));
    }

    // Properties
    const entries = Object.entries(n.props).filter(([k, v]) => k !== "name" && v !== null && v !== "" &&
      !(Array.isArray(v) && !v.length) && !(typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length));
    if (entries.length) {
      const limit = 10;
      const dl = el("dl", { class: "props" });
      const fill = (all) => dl.replaceChildren(...(all ? entries : entries.slice(0, limit)).flatMap(([k, v]) => [
        el("dt", { text: k.replaceAll("_", " ") }),
        el("dd", { class: looksLikeId(k, v) ? "id" : null, text: formatValue(v) })]));
      fill(false);
      const parts = [el("h3", { text: "Properties" }), dl];
      if (entries.length > limit) {
        const more = el("button", { class: "text-btn", type: "button", text: `Show all ${fmt(entries.length)} properties` });
        more.addEventListener("click", () => { fill(true); more.remove(); });
        parts.push(more);
      }
      sections.push(el("section", { class: "inspector-section" }, parts));
    }

    const first = formatDate(n.firstSeen), last = formatDate(n.lastSeen);
    if (first || last) {
      sections.push(el("section", { class: "inspector-section" }, el("p", { class: "seen",
        text: first && last && first !== last ? `First seen ${first}, last seen ${last}.` : `Seen ${last || first}.` })));
    }
    const body = $("inspector-body");
    body.replaceChildren(...sections);
    body.scrollTop = 0;
  }

  $("inspector-close").addEventListener("click", closeInspector);

  // ---------------------------------------------------------------- search

  const searchInput = $("search-input");
  const results = $("search-results");
  let matches = [];
  let active = -1;

  function search(q) {
    q = q.trim().toLowerCase();
    if (!q) return [];
    const out = [];
    for (const n of app.model.nodes) {
      const name = n.name.toLowerCase();
      const rank = name.startsWith(q) ? 0 : name.includes(q) ? 1 : n.search.includes(q) ? 2 : -1;
      if (rank >= 0) out.push([rank, n]);
    }
    out.sort((a, b) => a[0] - b[0] || b[1].degree - a[1].degree || (a[1].name < b[1].name ? -1 : 1));
    return out.map(([, n]) => n);
  }

  function renderResults() {
    const q = searchInput.value;
    app.query = q.trim().toLowerCase();
    if (app.view === "list") { renderList(); syncHash(); }
    if (!q.trim() || app.view === "list") { closeResults(); return; }
    matches = search(q).slice(0, 8);
    active = matches.length ? 0 : -1;
    results.replaceChildren(...(matches.length
      ? matches.map((n, i) => el("li", {
          id: `match-${i}`, role: "option", "aria-selected": i === active ? "true" : "false",
          onpointerdown: (e) => { e.preventDefault(); choose(i); },
        }, glyphSwatch(n.type), el("span", { class: "match-name", text: n.name, translate: "no" }),
        el("span", { class: "match-meta", text: `${TYPE_LABELS[n.type]}, ${listJoin(n.sources)}` })))
      : [el("li", { class: "search-empty", role: "presentation", text: `Nothing matches “${q.trim()}”.` })]));
    results.hidden = false;
    searchInput.setAttribute("aria-expanded", "true");
    searchInput.setAttribute("aria-activedescendant", active >= 0 ? `match-${active}` : "");
  }

  function closeResults() {
    results.hidden = true;
    searchInput.setAttribute("aria-expanded", "false");
    searchInput.removeAttribute("aria-activedescendant");
  }

  function moveActive(delta) {
    if (!matches.length) return;
    active = (active + delta + matches.length) % matches.length;
    [...results.children].forEach((li, i) => li.setAttribute("aria-selected", i === active ? "true" : "false"));
    searchInput.setAttribute("aria-activedescendant", `match-${active}`);
    results.children[active].scrollIntoView({ block: "nearest" });
  }

  function choose(i) {
    const n = matches[i];
    if (!n) return;
    if (!n.visible) { // reveal it rather than refuse
      app.hidden.types.delete(n.type);
      for (const s of n.sources) app.hidden.sources.delete(s);
      applyFilters();
    }
    closeResults();
    if (app.view === "phases") setView("graph");
    select(n, { focusInspector: false });
  }

  searchInput.addEventListener("input", renderResults);
  searchInput.addEventListener("focus", () => { if (searchInput.value.trim() && app.view === "graph") renderResults(); });
  searchInput.addEventListener("blur", () => setTimeout(closeResults, 120));
  searchInput.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); if (results.hidden) renderResults(); else moveActive(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); moveActive(-1); }
    else if (e.key === "Enter") { e.preventDefault(); if (active >= 0) choose(active); }
    else if (e.key === "Escape") {
      e.stopPropagation();
      if (!results.hidden) closeResults();
      else if (searchInput.value) { searchInput.value = ""; renderResults(); }
      else searchInput.blur();
    }
  });

  // ---------------------------------------------------------------- list view (the table twin)

  const COLUMNS = [
    { key: "name", label: "Name", value: (n) => n.name.toLowerCase() },
    { key: "type", label: "Type", value: (n) => TYPE_LABELS[n.type] },
    { key: "sources", label: "Sources", value: (n) => n.sources.join(",") },
    { key: "degree", label: "Relationships", value: (n) => n.degree, numeric: true },
  ];

  function renderListHead() {
    $("list-head").replaceChildren(...COLUMNS.map((c) => {
      const sorted = app.sort.key === c.key;
      const mark = sorted ? icon("0 0 10 10", "sort-mark", app.sort.dir > 0 ? "M2 6.5 5 3.5l3 3" : "M2 3.5 5 6.5l3-3") : null;
      return el("th", { scope: "col", class: c.numeric ? "num" : null,
        "aria-sort": sorted ? (app.sort.dir > 0 ? "ascending" : "descending") : null },
        el("button", { type: "button", onclick: () => {
          app.sort = { key: c.key, dir: sorted ? -app.sort.dir : c.numeric ? -1 : 1 };
          renderListHead();
          renderList();
        } }, c.label, mark));
    }));
  }

  function listRows() {
    const q = app.query;
    const col = COLUMNS.find((c) => c.key === app.sort.key);
    return app.model.nodes
      .filter((n) => n.visible && (!q || n.search.includes(q)))
      .sort((a, b) => {
        const va = col.value(a), vb = col.value(b);
        return (va < vb ? -1 : va > vb ? 1 : 0) * app.sort.dir || (a.name < b.name ? -1 : 1);
      });
  }

  function renderList() {
    const rows = listRows();
    const shown = rows.slice(0, app.listLimit);
    $("list-body").replaceChildren(...shown.map((n) => {
      const tr = el("tr", { "data-id": n.id, "aria-selected": n === app.selected ? "true" : "false",
        onclick: (e) => { if (!e.target.closest("a, button")) select(n, { center: false }); } },
      el("td", {}, el("div", { class: "name-cell" }, glyphSwatch(n.type), entityLink(n))),
      el("td", { text: TYPE_LABELS[n.type] }),
      el("td", {}, el("div", { class: "sources" }, n.sources.map((s) =>
        el("span", {}, el("span", { class: "dot", style: `background:${sourceVar(s)}` }), s)))),
      el("td", { class: "num", text: fmt(n.degree) }));
      return tr;
    }));
    const more = $("list-more");
    more.hidden = rows.length <= shown.length;
    more.textContent = `Show ${fmt(Math.min(100, rows.length - shown.length))} more of ${fmt(rows.length - shown.length)}`;
    if (!rows.length) {
      $("list-body").replaceChildren(el("tr", {}, el("td", { colspan: COLUMNS.length, class: "seen",
        text: app.query ? `Nothing matches “${searchInput.value.trim()}” with the current filters.` : "Every entity is hidden by the current filters." })));
    }
  }

  function markListSelection() {
    for (const tr of $("list-body").children) tr.setAttribute("aria-selected", tr.dataset.id === (app.selected && app.selected.id) ? "true" : "false");
  }

  $("list-more").addEventListener("click", () => { app.listLimit += 100; renderList(); });

  // ---------------------------------------------------------------- views, hash, canvas label

  function setView(view, { focus = false } = {}) {
    if (view === "phases" && !served.phases) return;
    if (view !== "phases" && !app.model) { // no graph: leaving the phases goes back to the empty state
      if (app.view === "phases") { app.view = "graph"; showView(); syncHash(); }
      return;
    }
    app.view = view;
    showView();
    if (view !== "phases") clearTimeout(phases.timer);
    if (view === "list") { closeResults(); renderListHead(); renderList(); }
    else if (view === "phases") { closeResults(); renderPhases(); }
    else {
      app.query = "";
      requestAnimationFrame(() => {
        resize();
        if (!app.framed) { app.framed = true; if (inferenceNodes().length) frameInference(false); else fit(false); }
      });
    }
    if (focus) (view === "list" ? $("list-view").querySelector("button") : view === "phases" ? $("phases-view") : canvas)?.focus?.();
    syncHash();
  }

  // The view switcher's highlight: one pill that slides onto the pressed button. A click animates it; anything
  // else that moves the buttons (first paint, the Phases button appearing, fonts loading, a narrower window, the
  // empty state hiding Graph and List) puts it in place without a slide.
  const segmented = $("view-graph").closest(".segmented");
  const thumb = segmented.querySelector(".segmented-thumb");

  function placeThumb(animate) {
    const pressed = segmented.querySelector('button[aria-pressed="true"]');
    if (!pressed || pressed.hidden || pressed.offsetParent === null || !pressed.offsetWidth) {
      thumb.classList.remove("is-placed");
      return;
    }
    const slide = animate && thumb.classList.contains("is-placed");  // never slide in from a stale spot
    if (!slide) segmented.classList.add("no-slide");
    // sub-pixel geometry (offsetLeft/offsetWidth round to whole pixels), relative to the pill's padding box
    const box = pressed.getBoundingClientRect(), track = segmented.getBoundingClientRect();
    thumb.style.width = `${box.width}px`;
    thumb.style.transform = `translateX(${box.left - track.left - segmented.clientLeft}px)`;
    thumb.classList.add("is-placed");
    if (!slide) {
      void thumb.offsetWidth;  // commit the jump before transitions come back
      segmented.classList.remove("no-slide");
    }
  }

  if ("ResizeObserver" in window) {
    const settle = new ResizeObserver(() => placeThumb(false));
    settle.observe(segmented);
    for (const b of segmented.querySelectorAll("button")) settle.observe(b);
  }
  addEventListener("resize", () => placeThumb(false));

  function showView() {
    const view = app.view;
    for (const [id, v] of [["view-graph", "graph"], ["view-list", "list"], ["view-phases", "phases"]]) {
      $(id).setAttribute("aria-pressed", view === v ? "true" : "false");
    }
    placeThumb(true);
    document.body.classList.toggle("is-phases", view === "phases");
    well.hidden = view !== "graph" || !app.model;
    $("list-view").hidden = view !== "list";
    $("phases-view").hidden = view !== "phases";
  }
  $("view-graph").addEventListener("click", () => setView("graph"));
  $("view-list").addEventListener("click", () => setView("list"));
  $("view-phases").addEventListener("click", () => setView("phases"));

  const HIDE_KINDS = ["types", "sources", "classes"];

  // The URL carries the selection, the view, the filters and the list search, so any state can be linked.
  function hashFor(entity) {
    const params = new URLSearchParams();
    if (entity) params.set("entity", entity.id);
    if (app.view !== "graph") params.set("view", app.view);
    if (app.view === "phases" && phases.selected) params.set("phase", String(phases.selected));
    const hide = HIDE_KINDS.flatMap((k) => [...app.hidden[k]].sort().map((v) => `${k}:${v}`));
    if (hide.length) params.set("hide", hide.join(","));
    if (app.view === "list" && searchInput.value.trim()) params.set("q", searchInput.value.trim());
    const hash = params.toString();
    return hash ? `#${hash}` : "";
  }

  function syncHash() {
    history.replaceState(null, "", hashFor(app.selected) || location.pathname + location.search);
  }

  function readHash() {
    const params = new URLSearchParams(location.hash.slice(1));
    const hidden = { types: new Set(), sources: new Set(), classes: new Set() };
    for (const token of (params.get("hide") || "").split(",")) {
      const i = token.indexOf(":");
      if (i > 0 && hidden[token.slice(0, i)] && token.slice(i + 1)) hidden[token.slice(0, i)].add(token.slice(i + 1));
    }
    return { entity: params.get("entity"), view: params.get("view"), q: params.get("q") || "", hidden,
             phase: Number(params.get("phase")) || null };
  }
  const hiddenKey = (hidden) => HIDE_KINDS.map((k) => [...hidden[k]].sort().join(",")).join("|");

  function updateCanvasLabel() {
    const visible = app.model.nodes.filter((n) => n.visible).length;
    canvas.setAttribute("aria-label",
      `Dependency graph showing ${plural(visible, "entity", "entities")}. Use search or the list view to reach any entity by keyboard.`);
  }

  // ---------------------------------------------------------------- theme

  const themeToggle = $("theme-toggle");
  const themeClicks = [];

  function updateThemeControls() {
    const dark = document.documentElement.dataset.theme === "dark";
    themeToggle.setAttribute("aria-checked", dark ? "true" : "false");
    document.querySelector('meta[name="theme-color"]').setAttribute("content", dark ? "#1D2129" : "#E6E4E0");
  }

  function setTheme(next, origin) {
    const apply = () => {
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem("orbis-theme", next); } catch { /* storage blocked: the choice lasts this visit */ }
      readThemeColors();
      updateThemeControls();
      if (app.model) draw();
    };
    if (!document.startViewTransition || !motionOK()) { apply(); return; }
    const rect = (origin || themeToggle).getBoundingClientRect();
    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
    const r = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    const root = document.documentElement.style;
    root.setProperty("--eclipse-x", `${x}px`);
    root.setProperty("--eclipse-y", `${y}px`);
    root.setProperty("--eclipse-r", `${r}px`);
    // A quick second switch skips the first transition; that's expected, not an error.
    const transition = document.startViewTransition(apply);
    transition.ready.catch(() => {});
    transition.finished.catch(() => {});
  }

  themeToggle.addEventListener("click", () => {
    setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark", themeToggle);
    // Easter egg: three switches in quick succession make a total eclipse.
    const now = performance.now();
    themeClicks.push(now);
    while (themeClicks.length && now - themeClicks[0] > 2000) themeClicks.shift();
    if (themeClicks.length >= 3) {
      themeClicks.length = 0;
      themeToggle.classList.remove("corona");
      void themeToggle.offsetWidth;
      themeToggle.classList.add("corona");
      toast("Total eclipse.");
    }
  });
  themeToggle.addEventListener("animationend", () => themeToggle.classList.remove("corona"));

  // ---------------------------------------------------------------- toast

  let toastTimer = 0;
  function toast(message) {
    const t = $("toast");
    t.textContent = message;
    t.classList.add("is-shown");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove("is-shown"), 3200);
  }

  // ---------------------------------------------------------------- logo easter eggs

  const brand = $("brand");
  const brandOrb = brand.querySelector(".orb");
  const brandPivot = brand.querySelector(".orb-pivot");
  const brandClicks = [];
  let orbiting = null;

  // Hover: the orb leans toward the pointer, a little gravity.
  brand.addEventListener("pointermove", (e) => {
    if (!motionOK()) return;
    const rect = brand.querySelector(".brand-mark").getBoundingClientRect();
    const dx = (e.clientX - (rect.left + rect.width * 0.88)) / rect.width;
    const dy = (e.clientY - (rect.top + rect.height * 0.47)) / rect.height;
    brandOrb.style.translate = `${clamp(dx * 70, -34, 34)}px ${clamp(dy * 70, -34, 34)}px`;
  });
  brand.addEventListener("pointerleave", () => { brandOrb.style.translate = ""; });

  // Click: the orb makes one full orbit of the ensō. Five quick clicks: a gravity well.
  brand.addEventListener("click", () => {
    if (app.model) { // what the logo does: back to the whole graph
      if (app.view === "phases") setView("graph");
      if (app.selected) select(null);
      if (app.view === "graph") fit(true);
    }
    const now = performance.now();
    brandClicks.push(now);
    while (brandClicks.length && now - brandClicks[0] > 1600) brandClicks.shift();
    if (brandClicks.length >= 5) { brandClicks.length = 0; gravityWell(); return; }
    if (!motionOK() || orbiting) return;
    orbiting = brandPivot.animate([{ rotate: "0deg" }, { rotate: "-360deg" }],
      { duration: 1500, easing: "cubic-bezier(.65,0,.35,1)" });
    orbiting.onfinish = orbiting.oncancel = () => { orbiting = null; };
  });

  function gravityWell() {
    toast("Gravity well. Everything here is connected to something.");
    brand.classList.remove("is-reinking");
    void brand.offsetWidth;
    brand.classList.add("is-reinking");
    if (!app.model || app.orbital || !motionOK()) return;
    const layout = app.layout;
    layout.center = 0.9;
    layout.heat(0.9);
    requestDraw();
    setTimeout(() => { layout.center = 0.07; layout.heat(0.7); app.pendingFit = true; requestDraw(); }, 650);
  }
  brand.addEventListener("animationend", () => brand.classList.remove("is-reinking"));

  // Konami code: an orbital view, one ring per entity type.
  function toggleOrbital() {
    if (!app.model) return;
    if (app.orbital) {
      app.orbital = false;
      for (const n of app.model.nodes) { n.fx = null; n.fy = null; }
      app.orbitalTween = null;
      app.layout.heat(0.6);
      app.pendingFit = true;
      requestDraw();
      return;
    }
    app.orbital = true;
    const groups = new Map();
    for (const n of app.model.nodes) if (n.visible) (groups.get(n.type) || groups.set(n.type, []).get(n.type)).push(n);
    const rings = [...groups.entries()].sort((a, b) => a[1].length - b[1].length);
    const targets = new Map();
    let radius = 0;
    app.orbitalRings = [];
    rings.forEach(([, members], i) => {
      radius = Math.max(radius + 70, (members.length * 30) / (Math.PI * 2), i === 0 ? 40 : 0);
      app.orbitalRings.push(radius);
      members.sort((a, b) => (a.name < b.name ? -1 : 1)).forEach((n, j) => {
        const angle = (j / members.length) * Math.PI * 2 + i * 0.4;
        targets.set(n, [radius * Math.cos(angle), radius * Math.sin(angle)]);
      });
    });
    const from = new Map([...targets.keys()].map((n) => [n, [n.x, n.y]]));
    app.orbitalTween = { targets, from, start: performance.now(), duration: motionOK() ? 1100 : 0 };
    toast("Orbital view: one ring per entity type. Press Esc to return.");
    requestDraw();
  }

  function stepOrbital(now) {
    const tw = app.orbitalTween;
    const t = tw.duration ? clamp((now - tw.start) / tw.duration, 0, 1) : 1, e = easeInOut(t);
    for (const [n, [tx, ty]] of tw.targets) {
      const [fx, fy] = tw.from.get(n);
      n.x = n.fx = fx + (tx - fx) * e;
      n.y = n.fy = fy + (ty - fy) * e;
    }
    dirty = true;
    if (t >= 1) { app.orbitalTween = null; app.pendingFit = true; return false; }
    return true;
  }

  // Type "enso" anywhere: zen mode.
  function setZen(on) {
    document.body.classList.toggle("zen", on);
    if (on) toast("Zen mode. Press Esc to return.");
  }

  const KONAMI = ["ArrowUp", "ArrowUp", "ArrowDown", "ArrowDown", "ArrowLeft", "ArrowRight", "ArrowLeft", "ArrowRight", "b", "a"];
  const keyTrail = [];

  // ---------------------------------------------------------------- keyboard

  document.addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const typing = isTyping(e.target);
    if (!typing) {
      keyTrail.push(e.key.length === 1 ? e.key.toLowerCase() : e.key);
      if (keyTrail.length > KONAMI.length) keyTrail.shift();
      if (KONAMI.every((k, i) => keyTrail[keyTrail.length - KONAMI.length + i] === k)) { keyTrail.length = 0; toggleOrbital(); return; }
      if (keyTrail.slice(-4).join("") === "enso") { keyTrail.length = 0; setZen(!document.body.classList.contains("zen")); return; }
    }
    if (e.key === "Escape") {
      if (document.body.classList.contains("zen")) { setZen(false); return; }
      if (infra.mode === "module") { leaveModule(); return; }
      if (app.orbital) { toggleOrbital(); return; }
      if (document.body.classList.contains("rail-open")) { setRail(false); return; }
      if (app.selected) { closeInspector(); return; }
      return;
    }
    if (typing || !app.model) return;
    const actions = {
      "/": () => searchInput.focus(),
      g: () => setView("graph"),
      l: () => setView("list"),
      p: () => setView("phases"),
      f: () => app.view === "graph" && fit(true),
      "+": () => zoomAt(viewW / 2, viewH / 2, 1.3, true),
      "=": () => zoomAt(viewW / 2, viewH / 2, 1.3, true),
      "-": () => zoomAt(viewW / 2, viewH / 2, 1 / 1.3, true),
      t: () => themeToggle.click(),
      "?": () => $("shortcuts").showModal(),
      ArrowUp: () => pan(0, 1, e.shiftKey),
      ArrowDown: () => pan(0, -1, e.shiftKey),
      ArrowLeft: () => pan(1, 0, e.shiftKey),
      ArrowRight: () => pan(-1, 0, e.shiftKey),
    };
    const action = actions[e.key.length === 1 ? e.key.toLowerCase() : e.key];
    if (action) { e.preventDefault(); action(); }
  });

  function pan(dx, dy, far) {
    if (app.view !== "graph") return;
    const step = far ? 240 : 80;
    moveCamera({ k: app.cam.k, x: app.cam.x + dx * step, y: app.cam.y + dy * step }, true);
  }

  $("shortcuts-open").addEventListener("click", () => $("shortcuts").showModal());
  $("zoom-in").addEventListener("click", () => zoomAt(viewW / 2, viewH / 2, 1.3, true));
  $("zoom-out").addEventListener("click", () => zoomAt(viewW / 2, viewH / 2, 1 / 1.3, true));
  $("zoom-fit").addEventListener("click", () => fit(true));

  // ---------------------------------------------------------------- filters drawer (small screens)

  const railToggle = $("rail-toggle");
  function setRail(open) {
    document.body.classList.toggle("rail-open", open);
    railToggle.setAttribute("aria-expanded", open ? "true" : "false");
    railToggle.setAttribute("aria-label", open ? "Hide filters" : "Show filters");
    if (open) $("rail").querySelector("button")?.focus();
  }
  railToggle.addEventListener("click", () => setRail(!document.body.classList.contains("rail-open")));
  document.addEventListener("pointerdown", (e) => {
    if (document.body.classList.contains("rail-open") && !e.target.closest("#rail, #rail-toggle")) setRail(false);
  });

  // ---------------------------------------------------------------- opening files

  const dropOverlay = $("drop-overlay");
  let dragDepth = 0;
  const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes("Files");

  window.addEventListener("dragenter", (e) => { if (hasFiles(e)) { dragDepth++; dropOverlay.hidden = false; } });
  window.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) dropOverlay.hidden = true; });
  window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    dropOverlay.hidden = true;
    const file = e.dataTransfer.files[0];
    if (file) openFile(file);
  });
  $("file-input").addEventListener("change", (e) => { if (e.target.files[0]) openFile(e.target.files[0]); });

  function openFile(file) {
    file.text().then((text) => {
      load(normalizePayload(JSON.parse(text), file.name));
    }).catch((err) => {
      const message = err instanceof SyntaxError
        ? `${file.name} isn't valid JSON. Open graph/system_graph.json from an orbis-connect output directory.`
        : err.message;
      const box = $("empty-error");
      box.textContent = message;
      box.hidden = false;
      if (app.model) toast(message);
    });
  }


  // ---------------------------------------------------------------- phases (served by the Orbis app)

  // The phases of IMPLEMENTATION_PLAN.md, each gating the next. Discovery runs locally, before the
  // server starts; the rest run here, in the server's worker, once their milestone has built them.
  const served = { phases: false, project: null, graphView: null, hideRoots: [] };
  const phases = { selected: null, timer: 0, token: 0 };
  const PHASES = [
    { n: 1, title: "Discovery", stages: ["discovered"],
      text: "Maps the system and finds every model call in the code. It runs when orbis-serve starts." },
    { n: 2, title: "Traffic fingerprint", stages: ["profiled"], milestone: "M2",
      text: "Your real volume, token sizes and traffic shape, read from logs and usage exports you already have." },
    { n: 3, title: "Breakeven gate", stages: ["roi_assessed"], milestone: "M3",
      text: "Is moving off the API worth it? Today's spend against the full cost of each alternative." },
    { n: 4, title: "Shortlist, then lock", stages: ["shortlisted", "locked"], milestone: "M4",
      text: "The best few options across clouds, GPUs and hosted endpoints, then one locked as the decision." },
    { n: 5, title: "Measure", stages: ["registered"], milestone: "M5",
      text: "One short benchmark on the locked GPU, priced first, that replaces the speed estimate with a measurement." },
    { n: 6, title: "Size and configure", stages: ["simulated"], milestone: "M5",
      text: "How to run it: replicas, GPUs, precision and batch size, written out as launch settings." },
    { n: 7, title: "Canary", stages: ["canaried"], milestone: "M6", hidden: true,
      text: "Shadow, then weighted canary traffic on the recommended configuration. Predicted versus measured " +
            "results earn the calibrated tier, and verified savings become the invoice." },
    { n: 8, title: "Drift watch", stages: ["monitored"], milestone: "M7", hidden: true,
      text: "Usage, prices and model releases watched over time, with an alert only when the recommendation " +
            "changes, the SLO is at risk, or cost moves." },
  ];
  const SHOWN_PHASES = PHASES.filter((ph) => !ph.hidden);  // Canary and Drift watch are left out of the UI for now
  const PHASE_STATE = {
    local: { cls: "good", label: "Done locally", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    complete: { cls: "good", label: "Complete", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    running: { cls: "active", label: "Running", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    queued: { cls: "active", label: "Queued", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    ready: { cls: "neutral", label: "Ready", d: "M8 3.5a4.5 4.5 0 1 1 0 9a4.5 4.5 0 1 1 0-9Z" },
    blocked: { cls: "neutral", label: "Waiting", d: "M5.5 7.5v-2a2.5 2.5 0 0 1 5 0v2M4.5 7.5h7v5.5h-7Z" },
    stale: { cls: "warn", label: "Stale", d: "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01" },
    gated: { cls: "warn", label: "Gated", d: "M5.5 7.5v-2a2.5 2.5 0 0 1 5 0v2M4.5 7.5h7v5.5h-7Z" },
    failed: { cls: "critical", label: "Failed", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM6 6l4 4M10 6l-4 4" },
    unavailable: { cls: "neutral", label: "Not built yet", d: "M4 8h8" },
    notrun: { cls: "neutral", label: "Not run", d: "M4 8h8" },
  };
  const PROVIDER_NAMES = {
    openai: "OpenAI", anthropic: "Anthropic", google: "Google", bedrock: "Bedrock", azure_openai: "Azure OpenAI",
    vllm: "vLLM", sglang: "SGLang", tgi: "TGI", triton: "Triton", self_hosted: "Self-hosted", unknown: "Unknown",
  };
  const FRONTIER = new Set(["openai", "anthropic", "google", "bedrock", "azure_openai"]);

  function phaseState(s) {
    if (s.stage === "discovered") return !s.latest_run ? "notrun" : s.status === "complete" ? "local" : s.status;
    return !s.available && !s.latest_run ? "unavailable" : s.status;
  }
  function stateBadge(key) {
    const st = PHASE_STATE[key] || PHASE_STATE.ready;
    return el("span", { class: "phase-state" }, icon("0 0 16 16", `status-icon ${st.cls}`, st.d), st.label);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      credentials: "same-origin", headers: { Accept: "application/json", "Content-Type": "application/json" },
      ...options,
    });
    if (res.status === 401) throw Object.assign(new Error("Sign in to see this project's phases."), { signIn: true });
    const body = res.status === 204 ? null : await res.json().catch(() => null);
    if (!res.ok) throw new Error(body && typeof body.detail === "string" ? body.detail : `The server answered ${res.status}.`);
    return body;
  }

  const phasesMessage = (title, text, action = null) => el("div", { class: "phases-message" },
    el("h2", { class: "empty-title", text: title }), el("p", { class: "empty-text", text }), action);

  // Phases read as plain sentences: whatever renders (much of it arrives from the server, later than the page),
  // prose loses its "(asides)" and a long footnote shows its first sentence, the rest on hover. Code, ids,
  // commands, inputs and tables keep their text exactly.
  const KEEP_EXACT = "pre, code, textarea, input, select, option, .id, .copy-box, .field, svg";
  function tidyPhases(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    for (let t = walker.nextNode(); t; t = walker.nextNode()) if (t.nodeValue.includes("(")) nodes.push(t);
    for (const t of nodes) if (!t.parentElement.closest(KEEP_EXACT)) t.nodeValue = plain(t.nodeValue);
    for (const li of root.querySelectorAll(".notes li, .bill-note, .phase-note")) {
      if (li.children.length || li.dataset.full) continue;
      const text = li.textContent.trim(), first = text.match(/^.{40,}?[.;](?=\s+[A-Z])/);
      if (first && text.length > first[0].length + 20) { li.dataset.full = "1"; li.title = text; li.textContent = first[0].replace(/;$/, "."); }
    }
  }
  new MutationObserver((records) => {
    for (const r of records) for (const n of r.addedNodes) if (n.nodeType === 1) tidyPhases(n);
  }).observe($("phases-view"), { childList: true, subtree: true });

  async function renderPhases() {
    clearTimeout(phases.timer);
    const box = $("phases-view");
    const token = ++phases.token;
    try {
      if (!served.project) served.project = (await api("/api/projects")).projects[0] || null;
      if (!served.project) {
        box.replaceChildren(phasesMessage("No project yet",
          "Start Orbis with orbis-serve: it runs discovery on this machine first, then opens here."));
        return;
      }
      const id = served.project.id;
      const optional = (path) => api(`/api/projects/${id}/${path}`).catch(() => null); // a phase not run yet has nothing
      const [{ project, rail }, { runs }, detections, roi, fingerprints, shortlist, lock, registration, simulation] = await Promise.all([
        api(`/api/projects/${id}`), api(`/api/projects/${id}/runs`), api(`/api/projects/${id}/detections`),
        optional("roi"), optional("fingerprints"), optional("shortlist"), optional("lock"), optional("registration"), optional("simulation")]);
      if (token !== phases.token || app.view !== "phases") return;
      box.replaceChildren(phasesContent(project, rail, runs, detections, { roi, fingerprints, shortlist, lock, registration, simulation }));
      if (rail.some((st) => st.status === "running" || st.status === "queued")) phases.timer = setTimeout(renderPhases, 1500);
    } catch (err) {
      if (token !== phases.token) return;
      box.replaceChildren(phasesMessage(err.signIn ? "Sign in first" : "The phases didn't load", err.message,
        err.signIn ? el("a", { class: "button", href: "/auth/login/github" }, "Sign in") : null));
    }
  }

  // ---------------------------------------------------------------- phases, as dashboards
  // Each phase leads with what it found: a few numbers and pictures, drawn from the same APIs as the full results.
  // The full results (runs, settings, uploads, every table) wait under Workings, unchanged. Charts are plain HTML
  // and SVG: the page loads nothing from anywhere.

  const PV_HOURS = 730; // hours in an average month
  const usdk = (n) => (n == null || !Number.isFinite(n) ? "n/a" : Math.abs(n) >= 1e6 ? `$${(n / 1e6).toFixed(2)}M`
    : Math.abs(n) >= 1e4 ? `$${(n / 1e3).toFixed(1)}k` : usd(n));
  const usdc = (n) => (n == null || !Number.isFinite(n) ? "n/a" : Math.abs(n) < 100 ? `$${n.toFixed(2)}` : usd(n));
  const share = (a, b) => (b ? `${Math.round((a / b) * 100)}%` : "n/a");
  const amt = (q) => (q && Number.isFinite(q.amount) ? q.amount : 0);
  const routeParts = (name) => {
    const [svc, rest = ""] = String(name).split(": ");
    return { svc, model: rest.replace(/^[a-z_]+\//, "") };
  };

  // ---- the parts every dashboard is made of

  const pvEmpty = (text) => el("div", { class: "pv-empty" }, el("p", { text }));

  function pvKpis(items) {
    const shown = items.filter(Boolean);
    return el("div", { class: "pv-kpis", style: `--n:${shown.length}` }, shown.map((k) => el("div", {
      class: `pv-kpi${k.hot ? " hot" : ""}`, "data-tip": k.tip || null },
      el("span", { class: "pv-kpi-label", text: k.label }),
      el("span", { class: "pv-kpi-value", text: k.value }),
      k.sub ? el("span", { class: "pv-kpi-sub", text: k.sub }) : null)));
  }

  const pvCard = (title, sub, body, span = 3, cls = "") => el("section", { class: `pv-card span-${span} ${cls}` },
    el("header", { class: "pv-card-head" }, el("h3", { text: title }), sub ? el("span", { class: "pv-card-sub", text: sub }) : null),
    body);

  // horizontal bars, scaled to the longest; an optional marker (a threshold) on every track
  function pvBars(rows, { max, marker, markerLabel } = {}) {
    const top = max || Math.max(...rows.map((r) => r.value || 0), 1e-9);
    const at = (v) => `${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(1)}%`;
    return el("div", { class: "pv-bars" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" },
        el("span", { class: `pv-bar ${r.tone || "ink"}`, style: `width:${r.value > 0 ? `max(3px, ${at(r.value)})` : "0"}` }),
        marker != null ? el("span", { class: "pv-bar-marker", style: `left:${at(marker)}`, title: markerLabel || null }) : null),
      el("span", { class: `pv-bar-value${r.tone === "hot" ? " hot" : ""}`, text: r.text }))));
  }

  // two bars a row: before (ink) and after (the accent), with the difference
  function pvPairs(rows) {
    const top = Math.max(...rows.map((r) => Math.max(r.before, r.after)), 1e-9);
    const w = (v) => `max(3px, ${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(1)}%)`;
    return el("div", { class: "pv-bars pv-pairs" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-pair" },
        el("span", { class: "pv-bar-track" }, el("span", { class: "pv-bar ink", style: `width:${w(r.before)}` })),
        el("span", { class: "pv-bar-track" }, el("span", { class: `pv-bar ${r.after < r.before ? "hot" : "muted"}`, style: `width:${w(r.after)}` }))),
      el("span", { class: `pv-bar-value${r.after < r.before ? " hot" : ""}`, text: r.text }))));
  }

  // a range per row: a bar to the typical value, a whisker across the range
  function pvLadder(rows) {
    const top = Math.max(...rows.map((r) => r.hi || r.mid || 0), 1e-9);
    const at = (v) => `${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(2)}%`;
    return el("div", { class: "pv-bars pv-ladder" }, rows.map((r) => el("div", { class: `pv-bar-row${r.tone === "hot" ? " is-hot" : ""}`, "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" },
        el("span", { class: `pv-bar ${r.tone || "muted"}`, style: `width:max(3px, ${at(r.mid)})` }),
        r.hi > r.lo ? el("span", { class: "pv-whisker", style: `left:${at(r.lo)};width:calc(${at(r.hi)} - ${at(r.lo)})` }) : null),
      el("span", { class: `pv-bar-value${r.tone === "hot" ? " hot" : ""}`, text: r.text }))));
  }

  // stacked parts per row, each a share of the row's total
  function pvStack(rows) {
    const top = Math.max(...rows.map((r) => r.parts.reduce((a, p) => a + p.value, 0)), 1e-9);
    return el("div", { class: "pv-bars pv-stack" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" }, el("span", { class: "pv-stack-fill" }, r.parts.map((p) => el("span", {
        class: `pv-bar ${p.tone}`, style: `width:${((p.value / top) * 100).toFixed(2)}%` })))),
      el("span", { class: "pv-bar-value", text: r.text }))));
  }

  function pvDonut(segments, center, sub) {
    const total = segments.reduce((a, s) => a + s.value, 0) || 1, R = 46, C = 2 * Math.PI * R;
    let offset = 0;
    const arcs = segments.map((s) => {
      const len = (s.value / total) * C;
      const arc = svgEl("circle", { cx: 60, cy: 60, r: R, class: `pv-arc ${s.tone}`,
        "stroke-dasharray": `${Math.max(0, len - 1.5).toFixed(2)} ${C.toFixed(2)}`, "stroke-dashoffset": (-offset).toFixed(2),
        transform: "rotate(-90 60 60)" });
      offset += len;
      return arc;
    });
    return el("div", { class: "pv-donut" },
      el("div", { class: "pv-donut-ring" },
        svgEl("svg", { viewBox: "0 0 120 120", role: "img", "aria-label": segments.map((s) => `${s.label} ${share(s.value, total)}`).join(", ") },
          svgEl("circle", { cx: 60, cy: 60, r: R, class: "pv-arc-track" }), ...arcs),
        el("div", { class: "pv-donut-center" }, el("strong", { text: center }), el("span", { text: sub }))),
      el("ul", { class: "pv-legend" }, segments.map((s) => el("li", {},
        el("i", { class: s.tone }), el("span", { text: s.label }), el("b", { text: s.text || share(s.value, total) })))));
  }

  function pvGauge(value, label, sub) {
    const len = Math.PI * 50, v = Math.max(0, Math.min(1, value));
    return el("div", { class: "pv-gauge" },
      svgEl("svg", { viewBox: "0 0 120 68", role: "img", "aria-label": `${label}, ${sub}` },
        svgEl("path", { d: "M10 62 A50 50 0 0 1 110 62", class: "pv-gauge-track" }),
        svgEl("path", { d: "M10 62 A50 50 0 0 1 110 62", class: "pv-gauge-fill", "stroke-dasharray": `${(len * v).toFixed(1)} ${len.toFixed(1)}` })),
      el("strong", { class: "pv-gauge-value", text: label }), el("span", { class: "pv-gauge-sub", text: sub }));
  }

  // a 24-hour heat strip per row (shares of the day), shaded by each row's own busiest hour
  function pvHeat(rows) {
    return el("div", { class: "pv-heat" },
      rows.map((r) => {
        const top = Math.max(...r.values, 1e-9);
        return el("div", { class: "pv-heat-row" }, el("span", { class: "pv-heat-label", translate: "no" }, el("span", { text: r.label }), r.sub ? el("small", { text: r.sub }) : null),
          el("span", { class: "pv-heat-cells" }, r.values.map((v, h) => el("i", { style: `--v:${(v / top).toFixed(3)}`,
            "data-tip": `${r.label} · ${String(h).padStart(2, "0")}:00 UTC · ${(v * 100).toFixed(1)}% of the day's requests` }))));
      }),
      el("div", { class: "pv-heat-row pv-heat-axis" }, el("span"), el("span", { class: "pv-heat-cells" },
        [...Array(24)].map((_, h) => el("b", { text: h % 6 === 0 ? `${String(h).padStart(2, "0")}:00` : "" })))));
  }

  // money over the next 12 months: staying on the API against switching, the gap between them shaded
  function pvCumulative(stay, after, lo, hi) {
    const W = 680, H = 250, L = 58, R = 108, T = 16, B = 30, n = 12;
    const months = [...Array(n)].map((_, i) => { const d = new Date(); d.setDate(1); d.setMonth(d.getMonth() + i + 1); return d.toLocaleString(undefined, { month: "short" }); });
    const s = months.map((_, i) => stay * (i + 1)), a = months.map((_, i) => after * (i + 1));
    const max = s[n - 1] * 1.08 || 1;
    const x = (i) => L + (i / (n - 1)) * (W - L - R), y = (v) => T + (1 - v / max) * (H - T - B);
    const path = (arr) => arr.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
    const gap = `${path(s)} ${a.map((_, k) => `L${x(n - 1 - k).toFixed(1)} ${y(a[n - 1 - k]).toFixed(1)}`).join(" ")} Z`;
    const grid = [0.25, 0.5, 0.75, 1].map((f) => max * f / 1.08);
    const parts = [
      ...grid.map((v) => svgEl("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "pv-grid-line" })),
      ...grid.map((v) => svgEl("text", { x: L - 8, y: y(v) + 4, class: "pv-axis", "text-anchor": "end" }, usdk(v))),
      ...months.map((m, i) => (i % 2 === 1 ? svgEl("text", { x: x(i), y: H - 8, class: "pv-axis", "text-anchor": "middle" }, m) : null)).filter(Boolean),
      svgEl("path", { d: gap, class: "pv-gap" }),
      svgEl("path", { d: path(s), class: "pv-line stay" }),
      svgEl("path", { d: path(a), class: "pv-line after" }),
      svgEl("circle", { cx: x(n - 1), cy: y(s[n - 1]), r: 4, class: "pv-dot stay" }),
      svgEl("circle", { cx: x(n - 1), cy: y(a[n - 1]), r: 4.5, class: "pv-dot after" }),
      svgEl("text", { x: x(n - 1) + 10, y: y(s[n - 1]) + 4, class: "pv-end stay" }, usdk(s[n - 1])),
      svgEl("text", { x: x(n - 1) + 10, y: y(a[n - 1]) + 4, class: "pv-end after" }, usdk(a[n - 1])),
      svgEl("text", { x: x(7), y: (y(s[7]) + y(a[7])) / 2 + 6, class: "pv-gap-label", "text-anchor": "middle" }, `${usdk(s[n - 1] - a[n - 1])} left on the table`),
    ];
    return el("div", { class: "pv-chart" },
      svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Over 12 months: ${usdk(s[n - 1])} staying on the API, ${usdk(a[n - 1])} after switching` }, ...parts),
      el("div", { class: "pv-chart-key" },
        el("span", { class: "k stay", text: "Stay on the API" }), el("span", { class: "k after", text: "Switch" }),
        lo != null && hi != null ? el("span", { class: "k range", text: `Saving range ${usdk(lo * 12)} – ${usdk(hi * 12)} a year` }) : null));
  }

  // money that counts up as the page is read: the figure lands from zero, the ticker never stops
  function pvCountUp(node, value, fmtv) {
    if (!motionOK()) { node.textContent = fmtv(value); return; }
    const t0 = performance.now(), dur = 1100;
    const step = (now) => {
      if (!node.isConnected) return;
      const t = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - t, 3);
      node.textContent = fmtv(value * e);
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  function pvTicker(node, perMonth) {
    const t0 = performance.now(), perMs = perMonth / (PV_HOURS * 3600 * 1000);
    let shown = false; // built before it's on the page: stop only once it has been shown and is gone again
    const tick = () => {
      if (node.isConnected) shown = true; else if (shown) { clearInterval(id); return; }
      node.textContent = `$${((performance.now() - t0) * perMs).toFixed(2)}`;
    };
    const id = setInterval(tick, 90);
    tick();
  }

  // one tooltip for every [data-tip] in the phases view
  const pvTip = el("div", { class: "pv-tip", role: "tooltip", hidden: true });
  document.body.append(pvTip);
  $("phases-view").addEventListener("mouseover", (e) => {
    const t = e.target.closest("[data-tip]");
    if (!t) return;
    pvTip.textContent = t.dataset.tip;
    pvTip.hidden = false;
  });
  $("phases-view").addEventListener("mousemove", (e) => {
    if (pvTip.hidden) return;
    pvTip.style.left = `${Math.min(e.clientX + 14, innerWidth - pvTip.offsetWidth - 12)}px`;
    pvTip.style.top = `${e.clientY + 18}px`;
  });
  $("phases-view").addEventListener("mouseout", (e) => {
    if (e.target.closest("[data-tip]") && !(e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest("[data-tip]") === e.target.closest("[data-tip]"))) pvTip.hidden = true;
  });

  function pvGo(n) {
    phases.selected = n;
    syncHash();
    $("phases-view").scrollTop = 0;
    renderPhases();
  }

  // ---- the shell: a journey across the top, the phase's dashboard, its workings folded beneath

  function journeyMetric(ph, bundle, detections) {
    const { roi, fingerprints: fp, shortlist, lock, registration, simulation } = bundle;
    if (ph.n === 1) {
      const live = (detections.services || []).flatMap((s) => s.detections.filter((d) => d.status !== "rejected"));
      const models = new Set(live.map((d) => d.effective.model).filter(Boolean));
      return live.length ? { text: `${plural(models.size, "model")} · ${fmt(live.length)} references` } : { text: "Nothing found yet" };
    }
    if (ph.n === 2 && fp && fp.routes && fp.routes.length) {
      return { text: `${big(fp.routes.reduce((a, r) => a + amt(r.requests_per_month), 0) / 30)} requests a day` };
    }
    if (ph.n === 3 && roi && roi.roi) {
      const leak = roi.roi.totals.saving_usd_per_month_p50 || 0;
      return leak > 0 ? { text: `${usdk(leak)} a month leaking`, hot: true } : { text: "No leak worth fixing" };
    }
    if (ph.n === 4) {
      if (lock && lock.lock) return { text: `Locked: ${lock.lock.record.decision.model}` };
      if (shortlist && shortlist.shortlist) return { text: `${plural(shortlist.shortlist.groups.reduce((a, g) => a + g.candidates.length - 1, 0), "option")} ranked` };
    }
    if (ph.n === 5 && registration && registration.plan) {
      const p = registration.plan;
      const q = (p.benchmark || {}).quote_usd;
      return { text: p.measured ? "Measured" : `Ready to measure · ${q ? usdc(q) : "no extra cost"}` };
    }
    if (ph.n === 6 && simulation && simulation.result) {
      const r = simulation.result;
      return { text: !r.available ? "No GPUs to size" : r.deployment ? `${r.deployment.safe_replicas * (r.deployment.tp || 1)} × ${r.gpu}` : "Sized" };
    }
    return { text: "Not run yet" };
  }

  function journeyBar(byStage, current, bundle, detections) {
    return el("nav", { class: "pv-journey", "aria-label": "Phases" }, SHOWN_PHASES.map((ph) => {
      const states = ph.stages.map((st) => phaseState(byStage[st]));
      const done = states.every((k) => k === "complete" || k === "local");
      const m = journeyMetric(ph, bundle, detections);
      return el("button", {
        class: `pv-step${ph === current ? " on" : ""}${done ? " done" : ""} st-${states[0]}`, type: "button",
        "aria-current": ph === current ? "step" : null, onclick: () => pvGo(ph.n) },
        el("span", { class: "pv-step-num", "aria-hidden": "true" }, done ? icon("0 0 16 16", "", "M3.5 8.5 6.5 11.5 12.5 4.5") : String(ph.n)),
        el("span", { class: "pv-step-body" },
          el("span", { class: "pv-step-title", text: ph.title }),
          el("span", { class: `pv-step-metric${m.hot ? " hot" : ""}`, text: m.text })));
    }));
  }

  function pvHead(ph, byStage, labels) {
    const stages = ph.stages.map((st) => byStage[st]);
    const runs = ph.n === 1 ? [] : stages.map((s) => {
      const gated = s.status === "gated";
      const button = s.stage === "locked" ? null : el("button", {
        class: "button small", type: "button", disabled: !(s.available && s.can_start) || gated,
        onclick: async () => { button.disabled = true; await startStage(s); } }, s.latest_run ? "Run again" : "Run");
      return el("div", { class: "pv-run" }, el("span", { class: "pv-run-label", text: s.label }), stateBadge(phaseState(s)), button);
    });
    const problems = stages.map((s) => (s.latest_run ? runProblems(s.latest_run, labels, byStage) : null));
    return el("header", { class: "pv-head" },
      el("div", { class: "pv-head-text" },
        el("p", { class: "pv-eyebrow", text: `Phase ${ph.n} of ${SHOWN_PHASES.length}` }),
        el("h2", { class: "pv-title", id: "pv-phase-title", text: ph.title }),
        el("p", { class: "pv-lede", text: ph.text })),
      runs.length ? el("div", { class: "pv-head-runs" }, runs) : null,
      ...problems.filter(Boolean).map((p) => el("div", { class: "pv-problems" }, p)));
  }

  function pvWorkings(ph, byStage, runs, labels, detections) {
    const card = ph.n === 1 ? discoveryCard(ph, byStage.discovered, detections) : phaseCard(ph, byStage, runs, labels);
    return el("details", { class: "pv-workings" },
      el("summary", {}, chevron(), el("span", { text: "Workings" }), el("small", { text: "every run, setting, table and upload behind this page" })),
      card);
  }

  function pvDashboard(ph, byStage, bundle, detections) {
    try {
      return ph.n === 1 ? pvDiscovery(detections)
        : ph.n === 2 ? pvTraffic(bundle)
        : ph.n === 3 ? pvBreakeven(bundle)
        : ph.n === 4 ? pvShortlist(bundle, byStage)
        : ph.n === 5 ? pvMeasure(bundle)
        : ph.n === 6 ? pvSize(bundle) : null;
    } catch (err) { // a dashboard that can't read its data never hides the workings
      return pvEmpty(`This summary couldn't be drawn: ${err.message}. Everything is under Workings.`);
    }
  }

  // ---- Phase 1: what's calling models

  function pvDiscovery(detections) {
    const live = (detections.services || []).flatMap((s) => s.detections.filter((d) => d.status !== "rejected"));
    if (!live.length) return pvEmpty("Discovery hasn't found any model calls or settings yet.");
    const count = (key) => { const m = new Map(); for (const d of live) { const k = key(d); m.set(k, (m.get(k) || 0) + 1); } return [...m.entries()].sort((a, b) => b[1] - a[1]); };
    const models = count((d) => d.effective.model || "not named");
    const providers = count((d) => PROVIDER_NAMES[d.effective.provider] || d.effective.provider);
    const dirs = count((d) => d.file.split("/").slice(0, -1).join("/") || d.file);
    const inCode = live.filter((d) => d.layer === "call_site").length;
    const unnamed = live.filter((d) => !d.effective.model).length;
    const tones = ["hot", "ink", "muted", "faint"];
    return el("div", { class: "pv-grid" },
      pvKpis([
        { label: "Model references found", value: fmt(live.length), sub: `${fmt(inCode)} in code · ${fmt(live.length - inCode)} in config` },
        { label: "Models in use", value: String(models.filter(([m]) => m !== "not named").length), sub: models.filter(([m]) => m !== "not named").slice(0, 2).map(([m]) => m).join(", ") },
        { label: "Providers", value: String(providers.length), sub: providers.map(([p]) => p).join(", ") },
        { label: "Places they're set", value: fmt(dirs.length), sub: "folders across the repos" },
        unnamed ? { label: "Settings with no model named", value: String(unnamed), sub: "resolved only at deploy time", hot: true } : null,
      ]),
      pvCard("Models found", `${fmt(live.length)} references`, pvBars(models.slice(0, 6).map(([m, n], i) => ({
        label: m, value: n, text: fmt(n), tone: i === 0 ? "hot" : "ink", tip: `${m}: ${plural(n, "reference")}` }))), 3),
      pvCard("Providers", null, pvDonut(providers.slice(0, 4).map(([p, n], i) => ({ label: p, value: n, tone: tones[i], text: fmt(n) })),
        share(providers[0][1], live.length), providers[0][0]), 3),
      pvCard("Where they're set", "the folders with the most", pvBars(dirs.slice(0, 6).map(([d, n]) => ({
        label: d.split("/").slice(-2).join("/"), sub: d.split("/").slice(0, -2).join("/"), value: n, text: fmt(n), tip: `${d}: ${plural(n, "reference")}` }))), 6));
  }

  // ---- Phase 2: the traffic, measured

  function pvTraffic(bundle) {
    const fp = bundle.fingerprints;
    if (!fp || !fp.routes || !fp.routes.length) return pvEmpty("Run Profiled with a usage export or gateway logs to see your traffic.");
    const routes = fp.routes;
    const req = routes.reduce((a, r) => a + amt(r.requests_per_month), 0);
    const tin = routes.reduce((a, r) => a + amt(r.input_tokens_per_month), 0), tout = routes.reduce((a, r) => a + amt(r.output_tokens_per_month), 0);
    const hours = [...Array(24)].map((_, h) => routes.reduce((a, r) => a + (r.diurnal ? r.diurnal[h] : 0) * amt(r.requests_per_month), 0));
    const busiest = hours.indexOf(Math.max(...hours));
    const week = [...Array(7)].map((_, d) => routes.reduce((a, r) => a + (r.weekly ? r.weekly[d] : 0) * amt(r.requests_per_month), 0));
    const spiky = routes.reduce((b, r) => (amt(r.peak_to_mean) > amt(b.peak_to_mean) ? r : b), routes[0]);
    const logged = (fp.sources || []).reduce((a, s) => a + (s.records || 0), 0);
    const name = (r) => `${r.service || r.provider} · ${r.model}`;
    return el("div", { class: "pv-grid" },
      pvKpis([
        { label: "Requests a month", value: big(req), sub: `${big(req / 30)} a day` },
        { label: "Tokens a day", value: big((tin + tout) / 30), sub: `${Math.round(tin / (tout || 1))} prompt tokens per answer token` },
        { label: "Busiest hour", value: `${String(busiest).padStart(2, "0")}:00 UTC`, sub: `${share(hours[busiest], req)} of the day's requests` },
        { label: "Sharpest spike", value: `${amt(spiky.peak_to_mean).toFixed(1)}×`, sub: `its average · ${spiky.service || spiky.model}`, hot: amt(spiky.peak_to_mean) > 5 },
        { label: "Measured from", value: fmt(logged), sub: `logged requests · ${plural((fp.sources || []).length, "source")}` },
      ]),
      pvCard("When requests arrive", "share of each route's day, by hour", pvHeat(routes.map((r) => ({ label: r.service || r.model, sub: r.model, values: r.diurnal || Array(24).fill(0) }))), 4),
      pvCard("By weekday", null, pvBars(["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].map((d, i) => ({
        label: d, value: week[i], text: share(week[i], req), tone: week[i] === Math.max(...week) ? "hot" : "ink" }))), 2),
      pvCard("Prompts against answers", "tokens a month", el("div", {},
        pvStack(routes.map((r) => ({ label: r.service || r.model, sub: r.model,
          text: amt(r.output_tokens_per_month) > 0 ? `${Math.round(amt(r.input_tokens_per_month) / amt(r.output_tokens_per_month))}:1` : "prompt only",
          tip: `${name(r)}: ${big(amt(r.input_tokens_per_month))} in, ${big(amt(r.output_tokens_per_month))} out`,
          parts: [{ value: amt(r.input_tokens_per_month), tone: "ink" }, { value: amt(r.output_tokens_per_month), tone: "hot" }] }))),
        el("div", { class: "pv-key" }, el("span", { class: "k ink", text: "prompt" }), el("span", { class: "k hot", text: "answer" }))), 3),
      pvCard("Request size", "prompt tokens · typical bar, the largest 5% as a whisker", pvLadder(routes.filter((r) => r.input_tokens).map((r) => ({
        label: r.service || r.model, sub: r.model, lo: r.input_tokens.p50, mid: r.input_tokens.p50, hi: r.input_tokens.p95, tone: "ink",
        text: `${fmt(Math.round(r.input_tokens.p50))} · ${fmt(Math.round(r.input_tokens.p95))}`,
        tip: `${name(r)}: typical ${fmt(Math.round(r.input_tokens.p50))} prompt tokens, largest 5% above ${fmt(Math.round(r.input_tokens.p95))}` }))), 3));
  }

  // ---- Phase 3: the breakeven gate, read as the money leaking out of the bill

  function pvBreakeven(bundle) {
    const roi = bundle.roi && bundle.roi.roi;
    if (!roi) return pvEmpty("Run ROI-assessed to see what your AI bill is really costing you.");
    const priced = roi.routes.filter((r) => r.api_cost_usd_per_month);
    const spend = roi.totals.api_usd_per_month_p50 || priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50, 0);
    const save = (r, q = "p50") => Math.max(0, ((r.savings_usd_per_month || {})[q]) || 0);
    const leak = roi.totals.saving_usd_per_month_p50 != null ? Math.max(0, roi.totals.saving_usd_per_month_p50) : priced.reduce((a, r) => a + save(r), 0);
    const leakLo = priced.reduce((a, r) => a + save(r, "p10"), 0), leakHi = priced.reduce((a, r) => a + save(r, "p90"), 0);
    const leaking = priced.filter((r) => save(r) > 0).sort((a, b) => save(b) - save(a));
    const best = (r) => Object.entries(r.categories || {}).sort((a, b) => a[1].cost_usd_per_month.p50 - b[1].cost_usd_per_month.p50)[0];
    const chance = priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50 * (r.savings_probability || 0), 0) / (priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50, 0) || 1);
    const pastBe = priced.filter((r) => r.breakeven_tokens_per_day && r.breakeven_tokens_per_day.p50 && r.tokens_per_day >= r.breakeven_tokens_per_day.p50);

    // the hero: what's leaking, how fast, and a counter that keeps running while you read
    const figure = el("span", { class: "pv-hero-num" });
    const ticker = el("b", { class: "pv-hero-tick" });
    pvCountUp(figure, leak, usd);
    pvTicker(ticker, leak);
    const hero = leak > 0 ? el("section", { class: "pv-hero span-6" },
      el("div", { class: "pv-hero-main" },
        el("p", { class: "pv-hero-eyebrow" }, el("span", { class: "pv-pulse", "aria-hidden": "true" }), "Money leaking from your AI bill"),
        el("p", { class: "pv-hero-figure" }, figure, el("span", { class: "pv-hero-unit", text: "a month" })),
        el("p", { class: "pv-hero-line", text: `${share(leak, spend)} of your ${usd(spend)} monthly API spend buys nothing a cheaper option wouldn't.` }),
        el("p", { class: "pv-hero-meta" }, `${usdc(leak / PV_HOURS)} an hour · ${usd(leak / 30.4)} a day · `, ticker, " since you opened this page")),
      el("div", { class: "pv-hero-side" },
        el("button", { class: "pv-cta", type: "button", onclick: () => pvGo(4) }, "See the way out", icon("0 0 16 16", "", "M3 8h10M9 4l4 4-4 4")),
        el("p", { class: "pv-fine", text: "If an open model holds your quality bar: Phase 5 checks it before anything moves." })))
      : el("section", { class: "pv-hero calm span-6" },
        el("div", { class: "pv-hero-main" },
          el("p", { class: "pv-hero-eyebrow", text: "Your AI bill" }),
          el("p", { class: "pv-hero-figure" }, el("span", { class: "pv-hero-num", text: usd(spend) }), el("span", { class: "pv-hero-unit", text: "a month" })),
          el("p", { class: "pv-hero-line", text: "Nothing leaking worth a migration: staying on the API is the cheapest way to run this today." })));

    // what's exposed: the inefficiencies, worst first, each with what it costs
    const exposures = [];
    const overkill = leaking.filter((r) => { const q = ((r.categories || {}).managed_endpoint || {}).quality_profile; return q && (q.verdict === "better" || q.verdict === "on_par"); });
    if (overkill.length) {
      const sp = overkill[0].switch_point || {};
      exposures.push({ sev: "critical", title: "Frontier prices for work an open model already matches",
        text: `${plural(overkill.length, "route")} on ${listJoin([...new Set(overkill.map((r) => routeParts(r.name).model))])}. A hosted open model scores as well or better on public benchmarks${sp.managed_usd_per_mtok != null ? `, at $${sp.managed_usd_per_mtok.toFixed(2)} instead of $${sp.api_usd_per_mtok.toFixed(2)} per million tokens` : ""}.`,
        impact: overkill.reduce((a, r) => a + save(r), 0) });
    }
    let promptUsd = 0, cacheCeiling = 0;
    for (const r of priced) {
      const line = ((r.api_bill || {}).lines || []).find((l) => /input/i.test(l.label));
      const p = (r.price || {}).chosen || {};
      if (!line) continue;
      promptUsd += line.usd;
      if (p.cached_input_usd_per_mtok && p.input_usd_per_mtok) cacheCeiling += line.usd * (1 - p.cached_input_usd_per_mtok / p.input_usd_per_mtok);
    }
    const fp = bundle.fingerprints;
    const cacheSeen = fp && (fp.routes || []).some((x) => amt(x.cached_input_tokens_per_month) > 0);
    if (cacheCeiling > 0 && !cacheSeen) {
      exposures.push({ sev: "high", title: "Every prompt billed at full price",
        text: `${usd(promptUsd)} a month goes on prompt tokens and your logs show no cached reads. Repeated prompt prefixes bill at a discount when they're cached.`,
        impact: cacheCeiling, ceiling: true });
    }
    const untraced = (fp && fp.unmatched && fp.unmatched.traffic_without_detection) || [];
    if (untraced.length) {
      const key = (p, m, s) => `${p}|${m}|${s}`;
      const spendOf = new Map(priced.map((r) => [key(r.route.provider, r.route.model, r.route.service), r.api_cost_usd_per_month.p50]));
      const allReq = (fp.routes || []).reduce((a, r) => a + amt(r.requests_per_month), 0);
      const reqs = untraced.reduce((a, u) => a + (u.requests_per_month || 0), 0);
      exposures.push({ sev: "high", title: "Spend no code owns",
        text: `${plural(untraced.length, "route")} carry ${share(reqs, allReq)} of your traffic, yet the code scan found nothing that calls them: no owner to ask, nothing to review.`,
        impact: untraced.reduce((a, u) => a + (spendOf.get(key(u.provider, u.model, u.service)) || 0), 0), exposed: true });
    }
    const byProvider = new Map();
    for (const r of priced) byProvider.set(r.route.provider, (byProvider.get(r.route.provider) || 0) + r.api_cost_usd_per_month.p50);
    const [topProvider, topSpend] = [...byProvider.entries()].sort((a, b) => b[1] - a[1])[0] || [];
    if (topProvider && topSpend / spend >= 0.8) {
      const pname = PROVIDER_NAMES[topProvider] || topProvider;
      exposures.push({ sev: "medium", title: `${pname} carries ${share(topSpend, spend)} of the bill`,
        text: `A price rise, an outage or a rate limit at ${pname} reaches every route at once. Nothing is set up to fail over.`,
        impact: topSpend, exposed: true });
    }
    if (fp && (fp.routes || []).length) {
      const spiky = fp.routes.reduce((b, r) => (amt(r.peak_to_mean) > amt(b.peak_to_mean) ? r : b), fp.routes[0]);
      if (amt(spiky.peak_to_mean) > 3) {
        exposures.push({ sev: "medium", title: `Traffic spikes to ${amt(spiky.peak_to_mean).toFixed(1)}× its average`,
          text: `${spiky.service || spiky.model} bursts far above its mean rate. Shared rate limits throttle the busiest minute first, and capacity sized for the average falls over.` });
      }
    }
    const unpriced = roi.routes.filter((r) => !r.api_cost_usd_per_month);
    if (unpriced.length) {
      exposures.push({ sev: "low", title: "Spend Orbis couldn't price",
        text: `${listJoin(unpriced.map((r) => routeParts(r.name).svc))}: ${plain(unpriced[0].reason)}.` });
    }
    const SEV = { critical: "Critical", high: "High", medium: "Medium", low: "Low" };
    const exposureList = el("ol", { class: "pv-exposures" }, exposures.map((x) => el("li", { class: `sev-${x.sev}` },
      el("span", { class: `pv-sev ${x.sev}`, text: SEV[x.sev] }),
      el("div", { class: "pv-exp-body" }, el("strong", { text: x.title }), el("p", { text: x.text })),
      x.impact ? el("span", { class: "pv-exp-impact" }, el("b", { text: `${x.ceiling ? "up to " : ""}${usdk(x.impact)}` }), el("small", { text: x.exposed ? "a month exposed" : "a month" })) : el("span"))));

    // the bill: prompts against answers
    let tin = 0, tout = 0;
    for (const r of priced) for (const l of ((r.api_bill || {}).lines || [])) { if (/input/i.test(l.label)) tin += l.usd; else if (/output/i.test(l.label)) tout += l.usd; }

    // breakeven for your own GPUs, route by route
    const beRows = priced.filter((r) => r.breakeven_tokens_per_day && r.breakeven_tokens_per_day.p50 && r.tokens_per_day).map((r) => {
      const ratio = r.tokens_per_day / r.breakeven_tokens_per_day.p50, p = routeParts(r.name);
      return { label: p.svc, sub: p.model, value: ratio, tone: ratio >= 1 ? "hot" : "muted", text: `${Math.round(ratio * 100)}%`,
        tip: `${r.name}: ${big(r.tokens_per_day)} tokens a day against a typical break-even of ${big(r.breakeven_tokens_per_day.p50)}` };
    }).sort((a, b) => b.value - a.value);

    // what free calculators leave out, on the biggest route
    const big1 = [...priced].sort((a, b) => b.api_cost_usd_per_month.p50 - a.api_cost_usd_per_month.p50)[0];
    const steps = (big1 && big1.calculator_spread) || [];
    const first = steps.length ? steps[0].breakeven_tokens_per_day : null, last = steps.length ? steps[steps.length - 1].breakeven_tokens_per_day : null;

    return el("div", { class: "pv-grid" },
      hero,
      pvKpis([
        { label: "Monthly API spend", value: usd(spend), sub: `${plural(roi.routes.length, "route")} · ${PROVIDER_NAMES[topProvider] || topProvider || ""}` },
        { label: "Leaking every month", value: usd(leak), sub: `${share(leak, spend)} of the bill`, hot: true, tip: `Typical case. Cautious ${usd(leakLo)}, best ${usd(leakHi)} a month.` },
        { label: "Gone in a year", value: usdk(leak * 12), sub: "if nothing changes" },
        { label: "Routes leaking", value: `${leaking.length} of ${roi.routes.length}`, sub: unpriced.length ? `${unpriced.length} couldn't be priced` : "every route priced" },
        { label: "Bill after the fix", value: usd(spend - leak), sub: `${share(leak, spend)} lower` },
        { label: "Odds it pays off", value: `${Math.round(chance * 100)}%`, sub: "of 2,000 simulated months" },
      ]),
      leak > 0 ? pvCard("The next 12 months", "money out, staying against switching", pvCumulative(spend, spend - leak, leakLo, leakHi), 4) : null,
      pvCard("Will it pay off?", null, el("div", { class: "pv-payoff" },
        pvGauge(chance, `${Math.round(chance * 100)}%`, "of simulated months save money"),
        el("dl", { class: "pv-mini" },
          el("dt", { text: "Cautious month" }), el("dd", { text: usd(leakLo) }),
          el("dt", { text: "Typical month" }), el("dd", { class: "hot", text: usd(leak) }),
          el("dt", { text: "Good month" }), el("dd", { text: usd(leakHi) }))), leak > 0 ? 2 : 6),
      exposures.length ? pvCard("What's exposed", `${plural(exposures.length, "finding")}, worst first`, exposureList, 6, "pv-exposure-card") : null,
      pvCard("Where it leaks", "today against the cheapest alternative, a month", pvPairs(priced.map((r) => {
        const b = best(r), p = routeParts(r.name), after = b ? b[1].cost_usd_per_month.p50 : r.api_cost_usd_per_month.p50;
        return { label: p.svc, sub: p.model, before: r.api_cost_usd_per_month.p50, after,
          text: after < r.api_cost_usd_per_month.p50 ? `−${usdk(r.api_cost_usd_per_month.p50 - after)}` : "no saving",
          tip: `${r.name}: ${usd(r.api_cost_usd_per_month.p50)} today, ${usd(after)} on ${b ? plain(b[1].label) : "the API"}` };
      }).sort((a, b) => (b.before - b.after) - (a.before - a.after))), 4),
      tin + tout > 0 ? pvCard("Your bill is mostly prompt", null, pvDonut([
        { label: "Prompt tokens", value: tin, tone: "hot", text: usdk(tin) },
        { label: "Answer tokens", value: tout, tone: "ink", text: usdk(tout) }], share(tin, tin + tout), "pays for prompts"), 2) : null,
      beRows.length ? pvCard("Past break-even for your own GPUs?", "today's volume as a share of the typical break-even", el("div", {},
        pvBars(beRows, { max: Math.max(1.25, ...beRows.map((r) => r.value)) * 1.05, marker: 1, markerLabel: "break-even" }),
        el("p", { class: "pv-note", text: pastBe.length ? `${plural(pastBe.length, "route")} already past it. Hosted endpoints have no threshold: they're cheaper from the first token.` : "None past it yet. Hosted endpoints have no threshold: they're cheaper from the first token." })), 3) : null,
      steps.length ? pvCard("What free calculators leave out", `break-even on ${routeParts(big1.name).svc}`, el("div", {},
        pvBars(steps.map((s, i) => ({ label: CALC_STEP(s.assumptions), tip: plain(s.assumptions), value: s.breakeven_tokens_per_day || 0,
          tone: i === steps.length - 1 ? "hot" : "muted", text: s.breakeven_tokens_per_day == null ? "never" : `${big(s.breakeven_tokens_per_day)}/day` }))),
        first && last ? el("p", { class: "pv-note", text: `The real break-even is ${Math.round(last / first)}× what a GPU-only calculator says. That's the gap that sinks self-hosting plans.` }) : null), 3) : null);
  }

  // ---- Phase 4: the way out

  function pvShortlist(bundle, byStage) {
    const sl = bundle.shortlist && bundle.shortlist.shortlist;
    if (!sl || !sl.groups.length) return pvEmpty("Run Shortlisted to rank every way out of today's bill.");
    const lock = bundle.lock && bundle.lock.lock;
    const recOf = (g) => g.candidates.find((c) => g.recommendation && c.id === g.recommendation.candidate_id);
    const baseOf = (g) => g.candidates.find((c) => c.kind === "frontier_api");
    const today = sl.groups.reduce((a, g) => a + ((baseOf(g) || {}).cost_usd_per_month || { total: { p50: 0 } }).total.p50, 0);
    const after = sl.groups.reduce((a, g) => { const r = recOf(g) || baseOf(g); return a + (r ? r.cost_usd_per_month.total.p50 : 0); }, 0);
    const offers = Math.max(...sl.groups.map((g) => (g.considered || {}).offers || 0));
    const providers = Math.max(...sl.groups.map((g) => (g.considered || {}).providers || 0));
    const g0 = sl.groups[0], rec0 = recOf(g0);
    const parity = g0.candidates.filter((c) => c.kind !== "frontier_api" && atParity(c)).length;
    if (!pvShortlist.group || !sl.groups.some((g) => g.workload === pvShortlist.group)) pvShortlist.group = g0.workload;
    const g = sl.groups.find((x) => x.workload === pvShortlist.group);

    const decision = lock ? el("div", { class: `pv-decision${lock.verified ? "" : " bad"}` },
      el("span", { class: "pv-decision-mark", "aria-hidden": "true" }, icon("0 0 16 16", "", lock.verified ? "M3.5 8.5 6.5 11.5 12.5 4.5" : "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01")),
      el("div", {}, el("strong", { text: `Locked: ${lock.record.decision.model} on ${lock.record.decision.provider}` }),
        el("p", { text: `${usd(lock.record.decision.cost_usd_per_month.total.p50)} a month · ${lock.verified ? "signed and verified" : "signature does not verify"} · ${formatDate(lock.record.locked_at)}` })))
      : rec0 ? el("div", { class: "pv-decision open" },
        el("div", {}, el("strong", { text: `Recommended: ${rec0.model} on ${rec0.provider}` }), el("p", { text: `${usd(rec0.cost_usd_per_month.total.p50)} a month · nothing locked yet` })),
        el("button", { class: "pv-cta small", type: "button", disabled: !(byStage.locked && byStage.locked.can_start), onclick: async () => {
          if (!confirm(`Lock ${rec0.model} on ${rec0.provider}? This writes a signed decision record.`)) return;
          await startStage(byStage.locked, { candidate_id: rec0.id });
        } }, "Lock it")) : null;

    const options = g.candidates.filter((c) => c.kind !== "frontier_api").sort((a, b) => a.cost_usd_per_month.total.p50 - b.cost_usd_per_month.total.p50);
    const base = baseOf(g), rec = recOf(g);
    const rows = [...options.slice(0, 7), ...(base ? [base] : [])].map((c) => ({
      label: c.kind === "frontier_api" ? `${c.model} · today` : `${c.model} · ${c.provider}`,
      sub: c.kind === "frontier_api" ? "staying on the API" : OPTION_LABEL(c),
      lo: c.cost_usd_per_month.total.p10, mid: c.cost_usd_per_month.total.p50, hi: c.cost_usd_per_month.total.p90,
      tone: c.kind === "frontier_api" ? "ink" : rec && c.id === rec.id ? "hot" : "muted",
      text: usdk(c.cost_usd_per_month.total.p50),
      tip: `${c.model} on ${c.provider}: ${usd(c.cost_usd_per_month.total.p50)} a month, range ${range(c.cost_usd_per_month.total)}` }));
    const tabs = sl.groups.length > 1 ? el("div", { class: "pv-tabs", role: "group", "aria-label": "Workload" }, sl.groups.map((x) => el("button", {
      type: "button", "aria-pressed": String(x.workload === g.workload), onclick: () => { pvShortlist.group = x.workload; renderPhases(); } }, `${x.frontier_model} traffic`))) : null;
    const hvo = g.hosted_vs_own;
    return el("div", { class: "pv-grid" },
      pvKpis([
        { label: "Options priced", value: fmt(offers), sub: `across ${plural(providers, "provider")}` },
        { label: "Recommended", value: rec0 ? rec0.model : "Stay", sub: rec0 ? rec0.provider : "on the API" },
        { label: "Bill after", value: usd(after), sub: `was ${usd(today)}` },
        { label: "Saved every month", value: usd(today - after), sub: `${share(today - after, today)} less`, hot: today - after > 0,
          tip: "A little more than the leak in Phase 3: here routes on the same model share one endpoint, so the integration cost counts once instead of per route." },
        { label: "Match today's quality", value: String(parity), sub: `options for ${g0.frontier_model} traffic` },
      ]),
      decision ? el("div", { class: "span-6" }, decision) : null,
      pvCard("Every way out, by monthly cost", g.workload ? plain(g.workload) : null, el("div", {}, tabs, pvLadder(rows),
        el("div", { class: "pv-key" }, el("span", { class: "k hot", text: "recommended" }), el("span", { class: "k ink", text: "today" }), el("span", { class: "k whisker", text: "likely range" }))), 4),
      hvo && hvo.available ? pvCard("Hosted or your own GPUs?", null, el("div", { class: "pv-versus" },
        el("div", { class: "pv-vs hot" }, el("small", { text: "Hosted" }), el("b", { text: usdk(hvo.hosted.usd_per_month) }), el("span", { text: hvo.hosted.candidate })),
        el("div", { class: "pv-vs" }, el("small", { text: "Your own GPUs" }), el("b", { text: usdk(hvo.own.usd_per_month) }), el("span", { text: plain(hvo.own.candidate) })),
        el("p", { class: "pv-note", text: hvo.crossover && hvo.crossover.p50 ? `Your own GPUs only win above about ${Math.round(hvo.crossover.p50)}× today's volume. Until then, hosted is the cheaper way out.` : plain(hvo.text) })), 2) : null);
  }
  // the calculator steps, said short; the full wording on hover
  const CALC_STEP = (t) => (/one GPU/i.test(t) ? "One GPU, flat out" : /redundan|headroom/i.test(t) ? "+ spare capacity"
    : /engineer|on-call/i.test(t) ? "+ engineers, on-call" : /burst|utiliz|Orbis/i.test(t) ? "+ real-world use · Orbis" : plain(t));
  const OPTION_LABEL = (c) => (c.kind === "managed_endpoint" ? "hosted, per token" : c.acquisition === "serverless" ? "serverless GPUs"
    : `${ACQ_WORDS[c.acquisition] || c.acquisition}${(c.hardware || []).length ? ` · ${c.hardware.map((h) => `${h.tp}× ${h.gpu}`).join(" + ")}` : ""}`);

  // ---- Phase 5: prove it before anything moves

  function pvMeasure(bundle) {
    const plan = bundle.registration && bundle.registration.plan;
    if (!plan) return pvEmpty("Lock an option in Phase 4, then run Registered to plan the measurement.");
    const b = plan.benchmark || {}, s = plan.selected || {}, hw = (plan.hardware || [])[0];
    const pts = b.load_points || ((b.pools || [])[0] || {}).load_points || [];
    const gpuHours = (b.pools || []).reduce((a, p) => a + (p.gpu_hours || 0), 0);
    const minutes = pts.reduce((a, p) => a + (p.duration_min || 0), 0), reqs = pts.reduce((a, p) => a + (p.requests || 0), 0);
    const owned = s.acquisition === "buy";
    const where = hw ? `${owned ? "your own " : ""}${hw.gpu}${hw.instance_type ? ` · ${hw.instance_type}` : ""}` : s.provider;
    const stake = plan.cost && plan.cost.saving_vs_api_usd_per_month ? plan.cost.saving_vs_api_usd_per_month.p50 : null;
    const checks = (plan.constraints && plan.constraints.checks) || [];
    const CHECK = { pass: ["good", "Passes"], fail: ["critical", "Fails"], unknown: ["neutral", "Pending"] };
    return el("div", { class: "pv-grid" },
      pvKpis([
        { label: "Cost to find out", value: b.quote_usd ? usdc(b.quote_usd) : "$0", hot: true,
          sub: b.kind === "probe" ? "one short probe" : owned ? `on GPUs you own · ${gpuHours.toFixed(2)} GPU-hours` : `${gpuHours.toFixed(2)} GPU-hours` },
        { label: "Run time", value: `${minutes.toFixed(1)} min`, sub: `${plural(pts.length, "load level")}` },
        { label: "Requests sent", value: fmt(reqs), sub: "replayed from your own traffic" },
        stake != null ? { label: "What it protects", value: usdk(stake), sub: "a month of saving" } : null,
        { label: "Status", value: plan.measured ? "Measured" : "Not run yet", sub: plan.measured ? "the estimate is replaced" : "estimates until then" },
      ]),
      pts.length ? pvCard("The load plan", "requests a second at each level", pvBars(pts.map((p, i) => ({
        label: p.label.replace(/: where it breaks$/, ""), sub: i === pts.length - 1 ? "where it breaks" : null, value: p.rps, tone: i === pts.length - 1 ? "hot" : "ink",
        text: `${p.rps.toFixed(1)}/s · ${p.duration_min} min` }))), 4) : null,
      pvCard("On trial", s.replaces ? `replacing ${s.replaces}` : null, el("dl", { class: "pv-mini wide" },
        el("dt", { text: "Model" }), el("dd", { text: s.model || "n/a" }),
        el("dt", { text: "Where" }), el("dd", { text: where || "n/a" }),
        el("dt", { text: "Size" }), el("dd", { text: s.params_total_b ? `${s.params_total_b}B${s.mixture_of_experts ? ` · ${s.params_active_b}B active` : ""}` : "n/a" }),
        el("dt", { text: "Context" }), el("dd", { text: s.context_tokens ? `${fmt(s.context_tokens)} tokens` : "n/a" }),
        el("dt", { text: "License" }), el("dd", { text: s.license || "n/a" })), 2),
      checks.length ? pvCard("What it has to pass", null, el("ul", { class: "pv-checks" }, checks.map((c) => {
        const [cls, word] = CHECK[c.status] || ["neutral", c.status];
        return el("li", {}, el("span", { text: c.label }), el("small", { text: c.limit != null ? `limit ${fmt(c.limit)} ${c.unit || ""}` : "" }), el("span", { class: `pill ${cls}`, text: word }));
      })), 6) : null);
  }

  // ---- Phase 6: how to run it

  // The same deployment four ways, one tab each: what it runs, copy it, download it.
  const QUICK_ICONS = {
    server: "M3 3h10v4.5H3ZM3 8.5h10V13H3ZM5.5 5.25h.01M5.5 10.75h.01M8 5.25h3M8 10.75h3",
    docker: RES_GLYPHS.registry,
    kubernetes: RES_GLYPHS.k8s,
    fleet: RES_GLYPHS.vpc,
  };
  function pvQuickStart(dep, res) {
    const L = dep.launch, fleet = L.fleet || {};
    const tabs = [
      { key: "server", title: "Server", sub: "vLLM, one replica", text: L.vllm, file: "serve.sh",
        about: `Starts one replica of ${res.model} on this machine's GPUs and serves an OpenAI-compatible API on port 8000.` },
      { key: "docker", title: "Docker", sub: "one container", text: L.docker, file: "docker-run.sh",
        about: "The same server in a container: nothing to install but Docker and the GPU driver." },
      { key: "kubernetes", title: "Kubernetes", sub: `${plural(dep.safe_replicas, "replica")}${dep.autoscale ? `, autoscaled from ${dep.autoscale_min}` : ""}`, text: L.kubernetes, file: "deployment.yaml",
        about: `A Deployment and Service for the full fleet. Apply it with kubectl apply -f deployment.yaml.` },
      { key: "fleet", title: "Cloud servers", sub: fleet.instances ? `${fleet.instances} × ${fleet.instance_type}` : "startup script", text: L.startup_script, file: "startup.sh",
        about: `The ${L.startup_script_title || "startup script"}${fleet.replicas_per_instance ? `: ${plural(fleet.replicas_per_instance, "replica")} on each server` : ""}. Paste it as the server's user data.` },
    ].filter((t) => t.text);
    if (!tabs.length) return null;
    if (!tabs.some((t) => t.key === pvQuickStart.tab)) pvQuickStart.tab = tabs[0].key;
    const panel = el("div", { class: "pv-qs-panel", role: "tabpanel" });
    const bar = el("div", { class: "pv-qs-tabs", role: "tablist", "aria-label": "Quick start" });
    const show = (t) => {
      pvQuickStart.tab = t.key;
      for (const b of bar.children) b.setAttribute("aria-selected", String(b.dataset.key === t.key));
      panel.replaceChildren(
        el("div", { class: "pv-qs-head" },
          el("div", {}, el("strong", { text: t.title }), el("p", { text: t.about })),
          el("div", { class: "pv-qs-actions" },
            el("button", { class: "button small", type: "button", onclick: () => copyText(t.text).then(() => toast(`${t.title} copied`)) },
              icon("0 0 16 16", "", "M5.5 5.5h7v7h-7ZM3.5 10.5v-7h7"), "Copy"),
            el("button", { class: "button small", type: "button", onclick: () => {
              const a = el("a", { href: URL.createObjectURL(new Blob([t.text.endsWith("\n") ? t.text : `${t.text}\n`], { type: "text/plain" })), download: t.file });
              document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
            } }, icon("0 0 16 16", "", "M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13h10"), t.file))),
        el("pre", { class: "pv-qs-code", translate: "no" }, el("code", { text: t.text })));
    };
    for (const t of tabs) {
      bar.append(el("button", { class: "pv-qs-tab", type: "button", role: "tab", "data-key": t.key, "aria-selected": "false", onclick: () => show(t) },
        el("span", { class: "pv-qs-icon", "aria-hidden": "true" }, icon("0 0 16 16", "", QUICK_ICONS[t.key])),
        el("span", { class: "pv-qs-label" }, el("b", { text: t.title }), el("small", { text: t.sub }))));
    }
    show(tabs.find((t) => t.key === pvQuickStart.tab));
    return pvCard("Quick start", `${res.hf_id || res.model} downloads from Hugging Face on first start`, el("div", { class: "pv-qs" },
      bar, panel, L.note ? el("p", { class: "pv-qs-note", text: plain(L.note) }) : null), 6);
  }

  function pvSize(bundle) {
    const res = bundle.simulation && bundle.simulation.result;
    if (!res) return pvEmpty("Run Simulated to size and configure the locked option.");
    const lock = bundle.lock && bundle.lock.lock, plan = bundle.registration && bundle.registration.plan;
    if (!res.available) {
      const d = lock && lock.record.decision;
      return el("div", { class: "pv-grid" },
        el("section", { class: "pv-hero calm span-6" }, el("div", { class: "pv-hero-main" },
          el("p", { class: "pv-hero-eyebrow", text: "Nothing to size" }),
          el("p", { class: "pv-hero-line big", text: d ? `${d.model} on ${d.provider} runs per token: no GPUs, no replicas, no batch limits to set.` : plain(res.reason) }),
          el("p", { class: "pv-hero-meta", text: "Switch the model your gateway calls, keep your prompts, and watch the bill drop." }))),
        d ? pvKpis([
          { label: "New monthly bill", value: usd(d.cost_usd_per_month.total.p50), sub: `range ${range(d.cost_usd_per_month.total)}` },
          plan && plan.cost && plan.cost.saving_vs_api_usd_per_month ? { label: "Saved every month", value: usd(plan.cost.saving_vs_api_usd_per_month.p50), sub: "against today", hot: true } : null,
          { label: "GPUs to run", value: "0", sub: "the provider runs them" },
          { label: "How you pay", value: "Per token", sub: "nothing reserved, nothing idle" },
        ]) : null);
    }
    if (res.refused) return pvEmpty(`No setting meets your requirements: ${plain(res.refusal.reason)}. The fixes are under Workings.`);
    const dep = res.deployment, r = res.roi || {}, cost = r.deployment_usd_per_month || {};
    const saving = r.saving_usd_per_month ? r.saving_usd_per_month.safe : null;
    return el("div", { class: "pv-grid" },
      pvKpis([
        { label: "Deploy", value: `${dep.safe_replicas * (dep.tp || 1)} × ${res.gpu}`, sub: `${plural(dep.safe_replicas, "replica")} of ${plural(dep.tp || 1, "GPU")} · ${res.model} · ${dep.precision}` },
        { label: "Monthly cost", value: usd(cost.p50), sub: cost.p10 != null ? `range ${range(cost)}` : "" },
        r.api_today_usd_per_month != null ? { label: "Today on the API", value: usd(r.api_today_usd_per_month), sub: "for the same traffic" } : null,
        saving != null ? { label: saving >= 0 ? "Saved every month" : "Costs more", value: usd(Math.abs(saving)), sub: "at the safe size", hot: saving > 0 } : null,
        { label: "Batch limit", value: String(dep.per_replica ? dep.per_replica.max_batch : "n/a"), sub: "sequences per replica" },
      ]),
      dep.launch ? pvQuickStart(dep, res) : null,
      (res.scenarios || []).length ? pvCard("Sized for", "replicas and cost as traffic changes", pvBars(res.scenarios.map((x) => ({
        label: x.label, sub: `${x.safe_replicas} replicas · ${x.gpus} GPUs`, value: x.cost_usd_per_month.p50, tone: "ink", text: usdk(x.cost_usd_per_month.p50) }))), 6) : null);
  }

  function phasesContent(project, rail, runs, detections, bundle = {}) {
    const byStage = Object.fromEntries(rail.map((st) => [st.stage, st]));
    const labels = Object.fromEntries(rail.map((st) => [st.stage, st.label]));
    const current = SHOWN_PHASES.find((ph) => ph.n === phases.selected)
      || (byStage.discovered.status !== "complete" ? SHOWN_PHASES[0] : null)
      || SHOWN_PHASES.find((ph) => ph.n > 1 && ph.stages.some((st) => byStage[st].status !== "complete"))
      || SHOWN_PHASES[SHOWN_PHASES.length - 1];
    return el("div", { class: "phases-inner pv" },
      el("div", { class: "phases-head" },
        el("div", {}, el("h2", { class: "phases-title", text: project.name, translate: "no" }),
          el("p", { class: "phases-sub", text: project.repo_url || "A local checkout", translate: "no" }))),
      journeyBar(byStage, current, bundle, detections),
      el("article", { class: "pv-phase", "aria-labelledby": "pv-phase-title" },
        pvHead(current, byStage, labels),
        pvDashboard(current, byStage, bundle, detections),
        pvWorkings(current, byStage, runs, labels, detections)));
  }

  function cardHead(ph, ...extra) {
    return el("div", { class: "phase-card-head" },
      el("p", { class: "inspector-type", text: `Phase ${ph.n} of ${SHOWN_PHASES.length}` }),
      el("h2", { class: "inspector-title", id: "phase-title", text: ph.title }), ...extra);
  }

  function discoveryCard(ph, s, detections) {
    const run = s.latest_run;
    const groups = detections.services
      .map((g) => ({ service: g.service, calls: g.detections.filter((d) => d.layer === "call_site" && d.status !== "rejected") }))
      .filter((g) => g.calls.length);
    const frontier = groups.flatMap((g) => g.calls.filter((d) => FRONTIER.has(d.effective.provider)));
    let summary;
    if (!run) summary = "Discovery hasn't run for this project. Start Orbis with orbis-serve to run it.";
    else if (s.status === "complete") {
      const commit = run.inputs.commit_sha ? ` on commit ${run.inputs.commit_sha.slice(0, 12)}` : "";
      const found = frontier.length
        ? `It found ${plural(frontier.length, "frontier model call")}, shown in the orb's color on the graph.`
        : "It found no frontier model calls.";
      summary = `Ran on this machine${commit}, ${formatDate(run.finished_at)}. The identity graph is its map of the system. ${found}`;
    } else if (s.status === "failed") summary = "Discovery failed. Fix the cause below, then restart orbis-serve to run it again.";
    else summary = "Discovery is running.";
    const showPath = app.model && inferenceNodes().length
      ? el("button", { class: "button", type: "button", onclick: () => { setView("graph"); frameInference(true); } }, "Show the inference path")
      : null;
    const runtime = el("div", { class: "phase-results" });
    fillRuntime(runtime);
    return el("article", { class: "phase-card", "aria-labelledby": "phase-title" },
      cardHead(ph),
      el("div", { class: "phase-card-body" },
        el("section", { class: "phase-stage" },
          el("div", { class: "phase-stage-head" }, stateBadge(phaseState(s)), showPath),
          el("p", { class: "phase-text", text: summary }),
          run && run.error ? el("p", { class: "phase-error", text: run.error }) : null,
          groups.length ? el("div", { class: "phase-calls" }, groups.map((g) => [
            el("h4", { text: g.service, translate: "no" }),
            ...g.calls.map((d) => {
              const site = app.model && app.model.callSites && app.model.callSites.find((c) => c.id === d.id);
              const provider = d.effective.provider;
              return el("button", { class: "inference-item", type: "button", onclick: () => site && focusCallSite(site),
                disabled: !site },
                el("span", { class: `orb-dot${FRONTIER.has(provider) ? "" : " self-hosted"}`, "aria-hidden": "true" }),
                el("span", { translate: "no" }, `${PROVIDER_NAMES[provider] || provider}, ${d.effective.model || "model unresolved"}`,
                  d.use ? useChip(d) : null),
                el("span", { class: "where id", translate: "no" }, breakable(`${d.file}:${d.line}`)));
            })])) : null),
        runtime));
  }

  function phaseCard(ph, byStage, runs, labels) {
    const results = el("div", { class: "phase-results" });
    fillResults(ph, byStage, results);
    return el("article", { class: "phase-card", "aria-labelledby": "phase-title" },
      cardHead(ph),
      el("div", { class: "phase-card-body" },
        el("section", { class: "inspector-section" }, el("p", { class: "phase-text", text: ph.text })),
        ph.stages.map((st) => stageBlock(byStage[st], ph, runs, labels, byStage)),
        results));
  }

  function stageNote(s, ph) {
    if (!s.available) return `Arrives with ${ph.milestone}. Until then this phase can't run.`;
    switch (s.status) {
      case "complete": return `Its current run finished ${formatDate(s.latest_run && s.latest_run.finished_at)}. Re-running it marks the later phases stale.`;
      case "running": return "Running now. This view updates when it finishes.";
      case "queued": return "Queued. The worker picks it up shortly.";
      case "stale": return "Stale: an earlier phase re-ran after it. Run it again to bring it up to date.";
      case "failed": return "The last run failed. The error is below.";
      case "ready": return "Ready to run.";
      case "gated": return `${s.reason}.`;
      default: return `${s.reason}.`;
    }
  }

  async function startStage(s, params = {}) {
    if (s.stage === "registered" && !("config" in params) && pendingConfig.registered) params = { ...params, config: pendingConfig.registered };
    // Same reason as the config above: the header's generic "Run Simulated again" must reuse whichever mode
    // (single vs compare, and its candidate count) was last looked at for THIS lock, not silently fall back to
    // single mode and make a compare result look like it vanished.
    if (s.stage === "simulated" && !("mode" in params) && pendingConfig.simulated) params = { ...params, ...pendingConfig.simulated };
    try {
      await api(`/api/projects/${served.project.id}/stages/${s.stage}/runs`,
        { method: "POST", body: JSON.stringify({ params }) });
      toast(`${s.label} queued.`);
    } catch (err) { toast(err.message); }
    renderPhases();
  }

  function stageBlock(s, ph, runs, labels, byStage) {
    const gated = s.status === "gated";
    const button = el("button", {
      class: "button", type: "button", disabled: !(s.available && s.can_start) || gated || s.stage === "locked",
      title: s.stage === "locked" ? "Lock a candidate from the shortlist below" : null,
      onclick: async () => { button.disabled = true; await startStage(s); },
    }, s.latest_run ? `Run ${s.label} again` : `Run ${s.label}`);
    const recent = runs.filter((r) => r.stage === s.stage).slice(0, 3);
    let override = null;
    if (gated && s.override) {
      const reason = el("input", { class: "field", type: "text", placeholder: "Why go ahead anyway?",
        "aria-label": "Reason for overriding the gate", maxlength: "500" });
      override = el("form", { class: "override", onsubmit: async (e) => {
        e.preventDefault();
        if (!reason.value.trim()) { toast("Give a reason: the run records it."); return; }
        await startStage(s, { [s.override]: reason.value.trim() });
      } }, reason, el("button", { class: "button", type: "submit" }, "Run anyway"));
    }
    const note = s.status === "complete" && s.available ? null : stageNote(s, ph);
    const latest = recent[0];
    return el("section", { class: "phase-stage" },
      el("div", { class: "phase-stage-head" }, el("h3", {}, `${s.label} `, stateBadge(phaseState(s))), button),
      note ? el("p", { class: "phase-note", text: note }) : null,
      override,
      latest ? runProblems(latest, labels, byStage) : null,
      latest ? el("details", { class: "bill subtle run-history" },
        el("summary", {}, chevron(), el("span", { text: `Last run ${formatDate(latest.created_at)}` })),
        el("ol", { class: "phase-runs", "aria-label": `${s.label}: runs, newest first` },
          recent.map((r) => runItem(r, labels, byStage)))) : null);
  }

  // Which of a run's recorded upstream runs are no longer the stage's current one -- derived from the run ids
  // themselves, never a guess from an error message.
  function outdatedUpstream(r, byStage) {
    if (!byStage) return [];
    return Object.entries(r.inputs.upstream_run_ids).filter(([st, id]) => {
      const current = byStage[st] && byStage[st].current_run_id;
      return current && current !== id;
    });
  }

  // what's wrong with a run, kept in view: a replaced input, an error, a stale reason
  function runProblems(r, labels, byStage) {
    const outdated = outdatedUpstream(r, byStage);
    const parts = [
      outdated.length ? el("p", { class: "phase-stale", text: `Built on an older ${listJoin(outdated.map(([st]) => labels[st] || st))} run. ${r.status === "failed" ? "This error may no longer apply: run it again." : "Run it again to bring it up to date."}` }) : null,
      r.error ? el("p", { class: "phase-error", text: r.error }) : null,
      r.stale && !outdated.length ? el("p", { class: "phase-stale", text: r.stale_reason }) : null,
    ].filter(Boolean);
    return parts.length ? el("div", {}, parts) : null;
  }

  function runItem(r, labels, byStage) {
    const key = r.stale ? "stale" : r.status === "succeeded" ? "complete" : r.status;
    const upstream = Object.entries(r.inputs.upstream_run_ids);
    const outdated = outdatedUpstream(r, byStage);
    return el("li", { class: "phase-run" },
      el("div", { class: "phase-run-head" }, stateBadge(key),
        el("span", { class: "seen" }, "Run ", el("span", { class: "id", text: r.id.slice(0, 8) })),
        el("span", { class: "seen", text: `Started ${formatDate(r.created_at)}` })),
      outdated.length ? el("p", { class: "seen", text: `Used ${outdated.map(([st, id]) => `${labels[st] || st} run ${id.slice(0, 8)}`).join(", ")}, since replaced.` }) : null,
      el("dl", { class: "props" },
        el("dt", { text: "commit" }), el("dd", { class: "id", text: r.inputs.commit_sha ? r.inputs.commit_sha.slice(0, 12) : "none recorded" }),
        el("dt", { text: "upstream runs" }), el("dd", { class: upstream.length ? "id" : null,
          text: upstream.length ? upstream.map(([st, id]) => `${labels[st] || st} ${id.slice(0, 8)}`).join(", ") : "none" }),
        el("dt", { text: "code version" }), el("dd", { class: "id", text: r.inputs.code_version })));
  }


  // ---------------------------------------------------------------- phase results (Stages 1-4)

  // server labels carry asides in brackets ("gpt-oss-20b on darkbloom (per token, fp8)"); shown, they read as
  // "gpt-oss-20b on darkbloom · per token, fp8". Prose keeps its words, without the brackets
  const plain = (t) => {
    if (typeof t !== "string") return t;
    for (let i = 0; i < 4 && t.includes("("); i++) t = t.replace(/\s*\(([^()]*)\)/g, (m, inner) => (inner.trim() ? ` · ${inner.trim()}` : ""));
    return t;
  };
  const usd = (n) => (n === null || n === undefined || Number.isNaN(n) ? "n/a"
    : `$${Math.round(n).toLocaleString()}`);
  const range = (q) => (q ? `${usd(q.p10)} – ${usd(q.p90)}` : "n/a");
  const big = (n) => (n === null || n === undefined ? "n/a" : n >= 1e9 ? `${(n / 1e9).toFixed(1)}B`
    : n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${(n / 1e3).toFixed(1)}k` : fmt(Math.round(n)));
  const VERDICTS = {
    evaluate_alternatives: ["good", "Worth evaluating alternatives"], stay_on_api: ["neutral", "Stay on the API"],
    inconclusive: ["warn", "Inconclusive"], insufficient_evidence: ["warn", "Not enough evidence"],
    not_assessed: ["neutral", "Nothing to assess"],
  };

  function tierBadge(tier, title) {
    const cls = tier === "T2_calibrated" ? "good" : tier === "T1_profiled" ? "active" : "neutral";
    return el("span", { class: `tier ${cls}`, title: title || null, text: (tier || "T0").split("_")[0] });
  }
  function valueText(v, fn = big) { return v ? fn(v.amount) : "unknown"; }
  function provenance(v) {
    return v ? `${v.method}, ${v.confidence_tier}: ${v.source}` : "no source measured it";
  }
  function table(head, rows, cls = "") {
    return el("div", { class: `table-wrap ${cls}` }, el("table", { class: "table" },
      el("thead", {}, el("tr", {}, head.map((h) => el("th", { scope: "col", text: h })))),
      el("tbody", {}, rows.map((r) => el("tr", {}, r.map((c) => el("td", {}, c)))))));
  }
  function staleBanner(freshness) {
    return freshness && freshness.stale ? el("p", { class: "callout warn", text: "These results are from a stale run" +
      (freshness.reason ? ` (${freshness.reason})` : "") + ". Run the stage again to bring them up to date." }) : null;
  }
  function section(title, ...children) {
    return el("section", { class: "result-section" }, el("h4", { class: "result-title", text: title }), ...children);
  }

  function uploader(kinds, note) {
    const select = el("select", { class: "field", "aria-label": "Evidence kind" },
      kinds.map(([k, label]) => el("option", { value: k, text: label })));
    const file = el("input", { class: "field", type: "file", "aria-label": "Evidence file" });
    const form = el("form", { class: "uploader", onsubmit: async (e) => {
      e.preventDefault();
      const f = file.files && file.files[0];
      if (!f) { toast("Choose a file first."); return; }
      try {
        const res = await fetch(`/api/projects/${served.project.id}/evidence/${select.value}?name=${encodeURIComponent(f.name)}`,
          { method: "PUT", credentials: "same-origin", body: f });
        const body = await res.json().catch(() => null);
        if (!res.ok) throw new Error(body && body.detail ? String(body.detail) : `The server answered ${res.status}.`);
        toast(`${f.name} added. Run the stage again to read it.`);
        renderPhases();
      } catch (err) { toast(err.message); }
    } }, select, file, el("button", { class: "button", type: "submit" }, "Add evidence"));
    return section("Evidence", el("p", { class: "phase-note", text: note }), form);
  }

  async function evidenceList(kinds) {
    const { evidence } = await api(`/api/projects/${served.project.id}/evidence`);
    const mine = evidence.filter((e) => kinds.includes(e.kind));
    if (!mine.length) return null;
    return el("ul", { class: "evidence-list" }, mine.map((e) => el("li", {},
      el("span", { translate: "no", text: e.name }), el("span", { class: "seen", text: ` ${e.kind}, ${big(e.size)} bytes` }),
      el("button", { class: "link", type: "button", onclick: async () => {
        try { await api(`/api/projects/${served.project.id}/evidence/${e.id}`, { method: "DELETE" }); renderPhases(); }
        catch (err) { toast(err.message); }
      } }, "remove"))));
  }

  async function fillResults(ph, byStage, box) {
    const token = phases.token;
    try {
      const parts = ph.n === 2 ? await fingerprintResults()
        : ph.n === 3 ? await roiResults()
        : ph.n === 4 ? await shortlistResults(byStage)
        : ph.n === 5 ? await registrationResults(byStage)
        : ph.n === 6 ? await simulationResults(byStage)
        : ph.n === 7 ? await canaryResults(byStage)
        : ph.n === 8 ? await monitoringResults(byStage) : [];
      if (token === phases.token) box.replaceChildren(...parts.filter(Boolean));
    } catch (err) {
      if (token === phases.token) box.replaceChildren(el("p", { class: "phase-error", text: err.message }));
    }
  }


  // Stage 1, the runtime layer ----------------------------------------------------------
  const RUNTIME_KINDS = [["otel_traces", "OpenTelemetry traces"], ["service_graph", "OTel service-graph metrics"],
    ["dns_logs", "DNS query logs (Route 53 Resolver, CoreDNS)"], ["egress_logs", "Egress / proxy logs (Envoy, Squid)"],
    ["terraform_json", "Terraform plan or state JSON"], ["service_aliases", "Service aliases (IP or pod -> service)"],
    ["cost_allocation", "Cost allocation (which services are allocated)"]];
  const EDGE_STATUS = { matched: "In code and in traffic", in_code_no_traffic: "In code, no traffic seen",
    traffic_no_code: "Traffic, no code found", not_covered: "In code; the runtime evidence doesn't cover it",
    no_runtime_evidence: "In code; no runtime evidence yet" };

  async function fillRuntime(box) {
    const token = phases.token;
    try {
      const doc = await api(`/api/projects/${served.project.id}/runtime`);
      const out = [];
      const sum = doc.summary || {};
      if (doc.run) {
        if (sum.unallocated_frontier_services) out.push(el("div", { class: "verdict warn" },
          el("strong", { text: `${plural(sum.unallocated_frontier_services, "service")} calling a frontier API ${sum.unallocated_frontier_services === 1 ? "is" : "are"} not in your cost allocation` }),
          el("span", { text: (doc.findings.unallocated || []).map((u) => `${u.service} (${u.providers.map((pv) => PROVIDER_NAMES[pv] || pv).join(", ")})`).join(", ") })));
        const edges = doc.edges || [];
        if (edges.length) out.push(section("Who calls which provider, and how we know",
          el("p", { class: "phase-note", text: (doc.notes || [])[0] || "" }),
          table(["Service", "Provider", "Status", "Evidence"], edges.map((e) => [
            el("span", { translate: "no", text: e.service }), PROVIDER_NAMES[e.provider] || e.provider,
            EDGE_STATUS[e.status] || e.status,
            el("span", { title: (e.evidence || []).slice(0, 6).join("\n") }, (e.sources || []).join(", "),
              e.runtime_count ? ` · ${big(e.runtime_count)} seen` : "", e.allocated === false ? " · unallocated" : ""),
          ]))));
        if ((doc.findings && doc.findings.unattributed_clients || []).length) out.push(section("Clients we couldn't attribute",
          el("p", { class: "phase-note", text: "Add a service-aliases file mapping these IPs or pods to services." }),
          el("ul", { class: "plain" }, doc.findings.unattributed_clients.slice(0, 12).map((c) =>
            el("li", { translate: "no", text: `${c.client} -> ${PROVIDER_NAMES[c.provider] || c.provider} (${c.host}, ${big(c.count)} via ${c.kind})` })))));
        if ((doc.evidence || []).length) out.push(section("Runtime evidence read", table(["File", "Kind", "Parsed", "Malformed", "Provider hits"],
          doc.evidence.map((e) => [el("span", { translate: "no", text: e.name }), e.kind, fmt(e.parsed || 0), fmt(e.malformed || 0), fmt(e.provider_hits || 0)]))));
      }
      out.push(uploader(RUNTIME_KINDS, "Runtime and infrastructure evidence, read-only. Discovery reads it on its next " +
        "run: restart orbis-serve (or pass --evidence KIND=PATH to it)."));
      out.push(await evidenceList(RUNTIME_KINDS.map(([k]) => k)));
      if (token === phases.token) box.replaceChildren(...out.filter(Boolean));
    } catch (err) {
      if (token === phases.token) box.replaceChildren(el("p", { class: "phase-error", text: err.message }));
    }
  }

  // Stage 2 ------------------------------------------------------------------------------
  const TRAFFIC_KINDS = [["usage_export", "Usage or cost export · OpenAI, Anthropic, CSV"],
    ["gateway_logs", "Gateway logs · LiteLLM, Helicone, Portkey, Langfuse"], ["otel_traces", "OpenTelemetry traces"]];

  async function fingerprintResults() {
    const doc = await api(`/api/projects/${served.project.id}/fingerprints`);
    const out = [uploader(TRAFFIC_KINDS, "Read from what your system already emits; nothing new to install."),
      await evidenceList(TRAFFIC_KINDS.map(([k]) => k))];
    if (!doc.run) return out;
    out.push(staleBanner({ stale: doc.run.stale, reason: doc.run.stale_reason }));
    if (doc.no_traffic) out.push(el("p", { class: "callout warn", text: "No traffic evidence yet: every route is T0, " +
      "with no volume. Add a usage export or gateway logs to measure it." }));
    out.push(section("Routes", table(["Route", "Used as", "Requests / month", "Tokens in / out", "Spend / month", "Peak / mean",
      "Arrivals", "Tier"], doc.routes.map((r) => [
      el("span", { translate: "no" }, `${PROVIDER_NAMES[r.provider] || r.provider} ${r.model}`,
        el("br"), el("span", { class: "seen", text: r.service || "all services" })),
      el("span", { class: "chips-inline" }, usageChips(r.usage)),
      el("span", { title: provenance(r.requests_per_month), text: valueText(r.requests_per_month) }),
      `${valueText(r.input_tokens_per_month)} / ${valueText(r.output_tokens_per_month)}`,
      el("span", { title: provenance(r.spend_usd_per_month), text: r.spend_usd_per_month ? usd(r.spend_usd_per_month.amount) : "not measured" }),
      r.peak_to_mean ? `${r.peak_to_mean.amount.toFixed(1)}x${r.peak_to_mean.method === "prior" ? " · assumed" : ""}` : "n/a",
      // a word in the cell; the fitted numbers on hover
      r.arrival_cv ? el("span", { title: `CV ${r.arrival_cv.amount.toFixed(2)}` + (Object.keys(r.arrival_family_mix || {}).length ? ` · ${Object.entries(r.arrival_family_mix)
          .sort((a, b) => b[1] - a[1]).map(([f, w]) => `${f} ${Math.round(w * 100)}%`).join(", ")}` : ""),
        text: `${r.arrival_cv.amount > 1.2 ? "bursty" : r.arrival_cv.amount < 0.8 ? "steady" : "random"}${r.arrival_cv.method === "prior" ? " · assumed" : ""}` }) : "not measured",
      tierBadge(r.tier, (r.tier_reasons || []).join("; ")),
    ]))));
    out.push(section("Sources", table(["File", "Kind", "Read", "Rejected", "Notes"], doc.sources.map((src) => [
      el("span", { translate: "no", text: src.name || src.kind }), src.kind, fmt(src.records || 0), fmt(src.rejected || 0),
      [src.legacy_otel_attributes ? `${src.legacy_otel_attributes} spans used legacy GenAI attribute names (normalized)` : null,
        ...(src.notes || [])].filter(Boolean).join("; ") || "",
    ]))));
    const um = doc.unmatched || {};
    if ((um.detected_without_traffic || []).length || (um.traffic_without_detection || []).length) {
      out.push(section("Code and traffic, reconciled",
        el("p", { class: "phase-note", text: "Both are findings, neither is a bug: code that's never called, and traffic from code the scan didn't see." }),
        el("ul", { class: "plain" },
          (um.detected_without_traffic || []).map((d) => el("li", { text: `In code, no traffic: ${d.provider || ""} ${d.model || ""} ${d.service ? `(${d.service})` : ""}` })),
          (um.traffic_without_detection || []).map((d) => el("li", { text: `Traffic, no code found: ${d.provider || ""} ${d.model || ""}${d.service ? ` · ${d.service}` : ""}` })))));
    }
    return out;
  }

  // Stage 3 ------------------------------------------------------------------------------
  // A costing report on what the customer runs today, and the point at which a switch would pay. The specific
  // options (which provider, which GPU, which way to pay) are Stage 4's job; Stage 3 names only the three ways
  // to replace an API, and the cheapest of each, to decide whether that's worth looking at.
  const CATEGORY_LABELS = { managed_endpoint: "Hosted open model", dedicated: "Your own GPUs", serverless: "Serverless GPUs" };
  const CATEGORY_HINTS = {
    managed_endpoint: "an open-weight model on a provider's API, paid per token: nothing to run",
    dedicated: "rented, reserved or bought GPUs you run: the cost includes everything it takes",
    serverless: "your own model on per-second GPUs: you pay only while requests run",
  };

  const chevron = () => icon("0 0 16 16", "chev", "M6 4l4 4-4 4");

  function billDetails(bill, title = "Cost breakdown") {
    if (!bill || !(bill.lines || []).length) return null;
    const rows = bill.lines.map((l) => el("tr", {},
      el("th", { scope: "row" }, el("span", { class: "bill-label", text: l.label }), el("span", { class: "bill-why", text: plain(l.why) })),
      el("td", { class: "num", text: usd(l.usd) })));
    const foot = [el("tr", { class: "bill-total" }, el("th", { scope: "row", text: "Typical month" }),
      el("td", { class: "num", text: usd(bill.typical_usd_per_month) }))];
    const extra = [];
    if (bill.utilization !== undefined && bill.utilization !== null) {
      extra.push(el("p", { class: "bill-note", text: `GPUs are busy about ${Math.round(bill.utilization * 100)}% of the time` +
        (bill.idle_usd_per_month ? `. About ${usd(bill.idle_usd_per_month)} a month of the total pays for idle time.` : ".") }));
    }
    if (bill.per_gpu_month) {
      const g = bill.per_gpu_month;
      extra.push(el("p", { class: "bill-note", text: `Each owned GPU per month: ${usd(g.purchase_amortized)} purchase, spread over its life · ${usd(g.power)} power · ${usd(g.colocation)} colocation.` }));
    }
    return el("details", { class: "bill" },
      el("summary", {}, chevron(), el("span", { text: title })),
      el("table", { class: "bill-table" }, el("tbody", {}, rows), el("tfoot", {}, foot)), ...extra);
  }

  // A win rate reads as a quality score ("56% = 44% worse"); it isn't one. Badges say it in words; the number, with
  // what 50% means, is in the tooltip and the details.
  function savedIn(p) {
    const pct = Math.round((p || 0) * 100);
    return pct >= 100 ? "cheaper in every scenario" : pct <= 0 ? "cheaper in no scenario" : `cheaper in ${pct}% of scenarios`;
  }
  const QUALITY_WORDS = { "likely better": "better", "about the same": "on par", "noticeably weaker": "noticeably weaker",
    "much weaker": "much weaker" };
  const qualityWord = (p) => (p >= 0.55 ? "better" : p >= 0.45 ? "on par" : p >= 0.35 ? "noticeably weaker" : "much weaker");

  function qualityPill(q) {
    if (!q) return null;
    if (!q.available) return el("span", { class: "pill neutral", title: q.why || "", text: "quality: no public data" });
    const cls = q.band === "likely better" || q.band === "about the same" ? "good" : q.band === "noticeably weaker" ? "warn" : "critical";
    return el("span", { class: `pill ${cls}`, title: `${q.text} 50% means people can't tell them apart.`,
      text: `quality: ${QUALITY_WORDS[q.band] || q.band}` });
  }

  function measuredPill(m) {
    const cls = m.win_rate >= 0.45 ? "good" : m.win_rate >= 0.35 ? "warn" : "critical";
    return el("span", { class: `pill ${cls} strong`, title: `Preferred in ${Math.round(m.win_rate * 100)}% of ${m.n} blind comparisons on your prompts (50% = no difference). ${m.note}`,
      text: `spot check: ${qualityWord(m.win_rate)} (n=${m.n})` });
  }

  function measuredBlock(m) {
    return el("div", { class: "measured" },
      el("p", { class: "bill-note strong-note", text: `Spot check on ${m.n} of your sample prompts: preferred ${Math.round(m.win_rate * 100)}% of the time ` +
        `(${Math.round(m.low * 100)}–${Math.round(m.high * 100)}%, 95% interval) · ${m.wins} wins, ${m.ties} ties, ${m.losses} losses against ${m.current_id}.` }),
      el("p", { class: "bill-note" }, `${m.note}. Debiased as in `, cite(m.judge_citation),
        `. Checked ${formatDate(m.finished_at) || m.finished_at}.` + (m.failed ? ` ${m.failed} samples couldn't be judged.` : "")));
  }

  function dataPill(dp) {
    if (!dp) return null;
    const map = { meets: ["good", "data terms OK"], does_not_meet: ["critical", "data terms fail"], unknown: ["warn", "data terms unknown"] };
    const [cls, text] = map[dp.status] || ["neutral", dp.status];
    return el("span", { class: `pill ${cls}`, title: dp.summary, text });
  }

  function rangeNote(rb) {
    if (!rb) return null;
    return el("details", { class: "bill subtle" },
      el("summary", {}, chevron(), el("span", { text: "How these ranges are made" })),
      el("p", { class: "bill-note", text: plain(`Each range is ${rb.reading}.`) }),
      el("p", { class: "bill-note", text: plain(`Varied each time: ${rb.varied.join("; ")}.`) }));
  }

  const stat = (label, value, sub, ...extra) => el("div", { class: "stat" },
    el("span", { class: "stat-label", text: label }),
    el("span", { class: "stat-value num" }, value.replace(/ \/mo$/, ""), / \/mo$/.test(value) ? el("span", { class: "stat-unit", text: " /mo" }) : null),
    sub ? el("span", { class: "stat-sub", text: sub }) : null, ...extra);

  async function roiResults() {
    const [{ roi, freshness }, { assumptions }] = await Promise.all([
      api(`/api/projects/${served.project.id}/roi`), api(`/api/projects/${served.project.id}/assumptions`)]);
    const out = [];
    if (roi) {
      out.push(staleBanner(freshness));
      const [cls, label] = VERDICTS[roi.verdict] || ["neutral", roi.verdict];
      const t = roi.totals || {};
      const saving = roi.routes.filter((r) => r.verdict === "evaluate_alternatives").length;
      out.push(el("div", { class: `verdict ${cls}` }, el("strong", { text: label }),
        el("span", { text: saving ? `${saving} of ${roi.routes.length} routes could save money.` : plain(roi.reason) }),
        t.api_usd_per_month_p50 ? el("span", { class: "verdict-figures" },
          `${usd(t.api_usd_per_month_p50)} a month on APIs today`,
          t.saving_usd_per_month_p50 ? ` · typical saving ${usd(t.saving_usd_per_month_p50)} a month` : "") : null,
        el("span", { class: "seen", text: "GPU speeds are estimates until Phase 5 measures them." })));
      for (const r of roi.routes) out.push(routeReport(r));
      if ((roi.price_review || []).length) out.push(section("Prices that disagree",
        el("ul", { class: "plain" }, roi.price_review.map((p) => el("li", { text: `${p.provider} ${p.model}: sources differ by ${Math.round(p.spread_pct * 100)}%` })))));
      if ((roi.notes || []).length) out.push(el("ul", { class: "plain notes" }, roi.notes.map((n) => el("li", { text: plain(n) }))));
    }
    out.push(assumptionsEditor(assumptions));
    out.push(el("details", { class: "bill section-details" },
      el("summary", {}, chevron(), el("span", { text: "Contracted rates" })),
      uploader([["contracted_rates", "Contracted per-token rates, JSON or CSV"]],
        "Negotiated rates replace list prices."),
      await evidenceList(["contracted_rates", "assumptions"])));
    return out;
  }

  function routeReport(r) {
    const [vcls, vlabel] = r.verdict === "evaluate_alternatives" ? ["good", "Could save"] : VERDICTS[r.verdict] || ["neutral", r.verdict];
    const head = el("div", { class: "route-head" },
      el("h4", { class: "result-title", translate: "no", text: r.name }), el("span", { class: `pill ${vcls}`, text: vlabel }));
    if (!r.api_cost_usd_per_month) {
      return el("section", { class: "result-section route" }, head, el("p", { class: "phase-text", text: plain(r.reason) }),
        r.cheapest_experiment ? el("p", { class: "callout", text: `Cheapest way to find out: ${plain(r.cheapest_experiment)}.` }) : null);
    }
    const sp = r.switch_point || {};
    const cats = r.categories || {};
    const order = ["managed_endpoint", "dedicated", "serverless"].filter((k) => cats[k]);
    const best = order.map((k) => [k, cats[k]]).sort((a, b) => a[1].cost_usd_per_month.p50 - b[1].cost_usd_per_month.p50)[0];
    const saving = best ? best[1].saving_usd_per_month : null;

    // The three numbers that answer the question
    const summary = el("div", { class: "summary-row" },
      stat("You pay today", usd(r.api_cost_usd_per_month.p50) + " /mo",
        `${big(sp.tokens_per_day_today)} tokens a day${sp.api_usd_per_mtok != null ? ` · $${sp.api_usd_per_mtok.toFixed(2)} per million` : ""}`),
      best ? stat("Cheapest alternative", `${range(best[1].cost_usd_per_month)} /mo`, `${CATEGORY_LABELS[best[0]]} · ${String(best[1].label).replace(/\s*\([^()]*\)\s*$/, "")}`,
        profilePill(best[1].quality_profile, best[1].quality_estimate)) : null,
      saving ? stat(saving.p90 <= 0 ? "It would cost" : "Saving", saving.p90 <= 0 ? `${usd(-saving.p50)} more` : `${range(saving)} /mo`,
        `in ${Math.round((best[1].cheaper_probability || 0) * 100)}% of simulations`) : null);

    // When to switch: one row per way of paying, because they pay off differently
    const be = r.breakeven_tokens_per_day || {};
    const today = sp.tokens_per_day_today || 0;
    const rows = [];
    if (cats.managed_endpoint && sp.managed_usd_per_mtok != null && sp.api_usd_per_mtok != null) {
      const cheaper = sp.managed_usd_per_mtok < sp.api_usd_per_mtok;
      rows.push([CATEGORY_LABELS.managed_endpoint, cheaper ? "Now, if quality holds" : "Never at today's prices",
        `$${sp.managed_usd_per_mtok.toFixed(2)} vs $${sp.api_usd_per_mtok.toFixed(2)} per million tokens`, null]);
    }
    if (be.p50) {
      const status = today >= (be.p90 || Infinity) ? "Now, even on cautious assumptions"
        : today >= be.p50 ? "Now: past the typical break-even"
        : today >= be.p10 ? "Borderline"
        : `At about ${sp.dedicated_multiple_of_today}× today's volume`;
      const max = Math.max(be.p90 || be.p50 * 2, today) * 1.15;
      const pos = (x) => `${Math.min(100, (x / max) * 100).toFixed(1)}%`;
      rows.push([CATEGORY_LABELS.dedicated, status,
        `Break-even about ${big(be.p50)} tokens a day · range ${big(be.p10)} to ${be.p90 ? big(be.p90) : "never"}`,
        el("div", { class: "meter", role: "img", "aria-label": `Break-even ${big(be.p10)} to ${be.p90 ? big(be.p90) : "never"}, today ${big(today)}` },
          el("span", { class: "meter-zone", style: `left:${pos(be.p10)};width:calc(${pos(be.p90 || max)} - ${pos(be.p10)})` }),
          el("span", { class: "meter-mark be", style: `left:${pos(be.p50)}`, title: `typical break-even ${big(be.p50)}` }),
          el("span", { class: "meter-mark today", style: `left:${pos(today)}`, title: `today ${big(today)}` }))]);
    }
    const when = rows.length ? el("div", { class: "panel" }, el("h5", { class: "panel-title", text: "When to switch" }),
      el("div", { class: "switch-table" }, rows.map(([name, answer, figures, meter]) => el("div", { class: "switch-row" },
        el("div", {}, el("span", { class: "cat-name", text: name })),
        el("div", {}, el("span", { class: "switch-answer", text: answer }), el("span", { class: "cat-hint", text: figures }), meter)))),
      rows.length > 1 && be.p50 ? el("div", { class: "meter-legend" }, el("span", { class: "lg today", text: "today" }),
        el("span", { class: "lg be", text: "typical break-even" }), el("span", { class: "lg zone", text: "break-even range" })) : null) : null;

    // Everything behind the numbers, folded away
    const altRows = order.map((k) => {
      const c = cats[k];
      const s = c.saving_usd_per_month || {};
      return el("div", { class: "cat-row" },
        el("div", { class: "cat-main" }, el("span", { class: "cat-name", text: CATEGORY_LABELS[k] }),
          el("span", { class: "cat-example", translate: "no", text: plain(c.label) })),
        el("div", { class: "cat-figs" }, el("span", { class: "num cat-cost", text: `${range(c.cost_usd_per_month)} /mo` }),
          el("span", { class: `num cat-saving ${s.p10 > 0 ? "good" : s.p90 <= 0 ? "bad" : "mixed"}`,
            text: s.p90 <= 0 ? `costs ${usd(-s.p50)} more` : `saves ${range(s)}` })),
        el("div", { class: "cat-more" }, billDetails(c.bill)));
    });
    let calc = null;
    if ((r.calculator_spread || []).length) {
      const top = Math.max(...r.calculator_spread.map((c) => c.breakeven_tokens_per_day || 0), 1);
      calc = el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Why free calculators disagree" }),
        el("p", { class: "phase-note", text: "Your own GPUs' break-even, as each cost calculators leave out is added back." }),
        el("ol", { class: "steps" }, r.calculator_spread.map((c, i) => el("li", {},
          el("span", { class: "step-label", text: plain(c.assumptions) }),
          el("span", { class: "step-track" }, el("span", { class: `step-fill${i === r.calculator_spread.length - 1 ? " ours" : ""}`, style: `width:${((c.breakeven_tokens_per_day || 0) / top * 100).toFixed(1)}%` })),
          el("span", { class: "step-value num", text: c.breakeven_tokens_per_day === null ? "never" : `${big(c.breakeven_tokens_per_day)}/day` })))));
    }
    const moves = (r.sensitivity || []).length ? el("div", { class: "detail-block" },
      el("h5", { class: "panel-title", text: "What would change the answer" }),
      table(["Assumption", "Saving if low", "Saving if high", "Flips it?"], r.sensitivity.slice(0, 4).map((x) => [
        el("span", { title: x.assumption, text: x.why || x.assumption }), usd(x.saving_p50_at_low), usd(x.saving_p50_at_high), x.flips ? "yes" : "no"]))) : null;
    const details = el("details", { class: "bill more" },
      el("summary", {}, chevron(), el("span", { text: "Details" })),
      el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Today's bill" }), billTable(r.api_bill)),
      altRows.length ? el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Cheapest of each alternative" }), altRows) : null,
      calc, moves, rangeNote(r.range_basis),
      el("ul", { class: "plain notes" }, (r.caveats || []).map((c) => el("li", { text: plain(c) }))));
    return el("section", { class: "result-section route" }, head,
      r.cheapest_experiment ? el("p", { class: "callout", text: `Cheapest way to settle it: ${plain(r.cheapest_experiment)}.` }) : null,
      summary, when, details);
  }

  function assumptionsEditor(assumptions) {
    const editable = {};
    for (const k of (assumptions.overridden || [])) {
      const v = assumptions[k];
      editable[k] = v && typeof v === "object" && !Array.isArray(v) && "mode" in v ? { mode: v.mode, low: v.low, high: v.high } : v;
    }
    const area = el("textarea", { class: "field code", rows: "6", spellcheck: "false", "aria-label": "Assumption overrides (JSON)" });
    area.value = JSON.stringify(editable, null, 2);
    const shown = ["ops_fte", "fte_cost_usd_per_year", "utilization_ceiling", "headroom", "throughput_efficiency",
      "min_replicas", "slo_ttft_ms", "slo_tpot_ms", "amortization_years", "egress_usd_per_gb",
      "require_no_training", "max_retention_days", "require_zero_retention", "quality_focus", "min_quality_win_rate"];
    const show = (v) => (v === null || v === undefined ? "any" : Array.isArray(v) ? (v.length ? v.join(", ") : "none") : String(v));
    return el("details", { class: "bill section-details" },
      el("summary", {}, chevron(), el("span", { text: "Assumptions" })),
      el("p", { class: "phase-note", text: "Change any of these as JSON, then run the phase again." }),
      table(["Assumption", "Value", "Range"], shown.filter((k) => k in assumptions).map((k) => {
        const v = assumptions[k];
        const ranged = v && typeof v === "object" && !Array.isArray(v);
        return [el("span", { title: ranged && v.why ? v.why : null, text: k }), ranged ? String(v.mode) : show(v), ranged ? `${v.low} – ${v.high}` : "fixed"];
      })),
      el("form", { class: "assumptions", onsubmit: async (e) => {
        e.preventDefault();
        let body;
        try { body = JSON.parse(area.value || "{}"); } catch (err) { toast(`That isn't JSON: ${err.message}`); return; }
        try {
          await api(`/api/projects/${served.project.id}/assumptions`, { method: "PUT", body: JSON.stringify(body) });
          toast("Assumptions saved. Run the stage again to use them.");
          renderPhases();
        } catch (err) { toast(err.message); }
      } }, area, el("button", { class: "button", type: "submit" }, "Save assumptions")));
  }

  // Stage 4 ------------------------------------------------------------------------------
  // Every specific option, browsable: filter by kind, sort by cost, saving or quality, and open any option's
  // bill, quality estimate and data terms. The baseline (stay on the API) stays pinned on top.
  const OPTION_KINDS = { all: "All", parity: "Same quality or better", managed_endpoint: "Hosted open models", dedicated: "Your own GPUs",
    serverless: "Serverless", cloud: "AWS · Azure · GCP" };
  const atParity = (c) => {
    if (c.quality_measured) return c.quality_measured.win_rate >= 0.45;
    const p = c.quality_profile;
    if (p && p.verdict !== "not_measured") return p.verdict === "better" || p.verdict === "on_par";
    return !!(c.quality_estimate && c.quality_estimate.available && c.quality_estimate.win_rate >= 0.45);
  };
  function profilePill(p, q) {
    if (!p || p.verdict === "not_measured") return qualityPill(q);
    const weakOn = (p.rows || []).filter((r) => r.counted && r.benchmark !== "eci" && (r.verdict === "weaker" || r.verdict === "much_weaker"));
    const [cls, text] = {
      better: ["good", "quality: better"], on_par: ["good", "quality: on par"],
      mixed: ["warn", `quality: weaker on ${weakOn.length ? weakOn[0].capability.toLowerCase() : "some tasks"}${weakOn.length > 1 ? ` +${weakOn.length - 1}` : ""}`],
      weaker: ["warn", "quality: weaker"], much_weaker: ["critical", "quality: much weaker"] }[p.verdict] || ["neutral", p.verdict];
    return el("span", { class: `pill ${cls}`, title: p.text, text });
  }
  // A model a real serving simulator (Vidur or LLMServingSim) can exercise is kept visible under every filter --
  // it has no quality rating at all, so it can never pass the "parity" chip on its own merits, and hiding it there
  // (the default whenever any rated option exists) would defeat the whole reason it's offered: to always be
  // lockable for Stage 5/6, whatever else ranks ahead of it.
  const inFilter = (c, f) => f === "all" ||
    (f === "parity" ? atParity(c) : f === "cloud" ? !!c.cloud : optionKind(c) === f);
  const listStates = new Map();  // workload -> {filter, sort}: kept across re-renders, separate per workload
  const optionKind = (c) => (c.kind === "managed_endpoint" ? "managed_endpoint" : c.kind === "self_host"
    ? (c.acquisition === "serverless" ? "serverless" : "dedicated") : "baseline");
  const ACQ_WORDS = { per_token: "per token", on_demand: "rented on demand", autoscaled: "rented, autoscaled", spot: "spot (interruptible)",
    reserved_1y: "reserved 1 year", reserved_3y: "reserved 3 years", serverless: "per second", buy: "bought", hybrid: "owned base + rented peaks", api: "today's API" };

  // Polls a job until it finishes. Events (the pipeline's step log) are committed by the worker only once the job
  // ends, so while it runs this can only report elapsed time, never live steps -- the step log appears all at once
  // when `onDone` fires. Returns a stop() to cancel if the view is torn down first.
  function pollJob(jobId, { onTick, onDone }) {
    let stopped = false;
    const started = Date.now();
    const tick = async () => {
      if (stopped) return;
      try {
        const job = await api(`/api/jobs/${jobId}`);
        if (job.status === "succeeded" || job.status === "failed") { onDone(job); return; }
        onTick({ elapsed_s: (Date.now() - started) / 1000, status: job.status });
        setTimeout(tick, 1500);
      } catch (err) { if (!stopped) onDone(null, err); }
    };
    tick();
    return () => { stopped = true; };
  }
  async function lastJob(stageView) {
    if (!stageView || !stageView.latest_run || !stageView.latest_run.job_id) return null;
    if (!["succeeded", "failed"].includes(stageView.latest_run.status)) return null;
    try { return await api(`/api/jobs/${stageView.latest_run.job_id}`); } catch { return null; }
  }
  function runningBanner(elapsed_s, note) {
    return el("div", { class: "verdict active" },
      el("strong", { text: `Running… ${elapsed_s.toFixed(0)}s` }),
      el("span", { text: note }));
  }
  // The pipeline's step log, from the job's events (visible once the run has finished).
  function pipelineLog(job) {
    if (!job || !(job.events || []).length) return null;
    const steps = job.events.filter((e) => e.kind === "progress");
    return el("details", { class: "bill subtle" },
      el("summary", {}, chevron(), el("span", { text: "Pipeline log" })),
      el("ol", { class: "plain phase-runs" }, steps.map((e) =>
        el("li", { class: "phase-run" }, el("div", { class: "phase-run-head" },
          el("span", { class: "seen", text: formatDate(e.at) }), el("span", { text: e.message }))))));
  }

  // Stage 5: the locked decision picked up automatically, with every setting the registration run will use.
  function runningPanel(stageView, note) {
    if (!stageView || !stageView.latest_run || !["queued", "running"].includes(stageView.latest_run.status) || !stageView.latest_run.job_id) return null;
    const banner = runningBanner(0, note);
    pollJob(stageView.latest_run.job_id, {
      onTick: ({ elapsed_s }) => { banner.querySelector("strong").textContent = `Running… ${elapsed_s.toFixed(0)}s`; },
      onDone: () => renderPhases(),
    });
    return banner;
  }
  async function registrationResults(byStage) {
    const running = runningPanel(byStage.registered, "Registering, sizing your configuration to the traffic peak…");
    const first = await api(`/api/projects/${served.project.id}/registration`);
    if (!first.plan) return [running, el("p", { class: "callout warn", text: first.reason || "Lock a candidate in phase 4 first: registration uses what was locked." })];
    if (first.plan.path === "hardware" && first.plan.measurement && !first.plan.configured_by) {
      pendingConfig.registered = null;
      return [running, staleBanner(first.freshness), await constraintsPanel(first.plan.constraints && first.plan.constraints.applied),
        ...measurementView(first.plan, byStage), pipelineLog(await lastJob(byStage.registered))];
    }
    const box = el("div", { class: "reg" });
    const candidateId = first.plan.selected && first.plan.selected.candidate_id;
    if (candidateId !== pendingConfig.for) { pendingConfig.registered = null; pendingConfig.for = candidateId; }
    if (first.plan.path !== "hardware") pendingConfig.registered = null;  // nothing to configure; never carry a stale one
    const state = { config: first.plan.config || null };
    if (first.plan.config) { pendingConfig.registered = first.plan.config; pendingConfig.for = candidateId; }
    const show = (d) => box.replaceChildren(...registrationView(d, byStage, state, async (config) => {
      try {
        state.config = config;
        pendingConfig.registered = config;
        pendingConfig.for = candidateId;
        show(config ? await api(`/api/projects/${served.project.id}/registration/estimate`, { method: "POST", body: JSON.stringify({ config }) })
          : await api(`/api/projects/${served.project.id}/registration`));
      } catch (err) { toast(err.message); }
    }).filter(Boolean));
    show(first);
    return [running, await constraintsPanel(first.plan.constraints && first.plan.constraints.applied), box,
      pipelineLog(await lastJob(byStage.registered))];
  }
  function registrationView(d, byStage, state, estimate) {
    const p = d.plan, s = p.selected;
    const stat = (label, value, sub = "", cls = "") => el("div", { class: `rt-stat ${cls}` },
      el("span", { class: "rt-label", text: label }), el("span", { class: "num rt-value", text: value ?? "n/a" }), sub ? el("span", { class: "rt-sub", text: sub }) : null);
    const n1 = (v, f = 1) => (typeof v === "number" ? v.toFixed(f) : "n/a");
    const out = [staleBanner(d.freshness),
      el("div", { class: "verdict good" },
        el("strong", { text: `Auto-selected from your Stage 4 lock: ${s.model} on ${s.provider}` }),
        el("span", { text: `${optionTitle(s)} · ${ACQ_WORDS[s.acquisition] || s.acquisition} · replaces ${s.replaces || "your current model"}` }),
        el("span", { class: "seen id", text: `Locked ${formatDate(p.from_lock.locked_at)} · signature verified · ${p.measured ? "measured" : "planned: nothing has been run on hardware"} · tier ${String(p.tier).split("_")[0]}` }))];
    out.push(section("Model",
      el("div", { class: "rt-stats" },
        stat("Model", s.model, s.hf_id || ""),
        stat("Parameters", s.params_total_b ? `${s.params_total_b}B` : "n/a", s.mixture_of_experts ? `${s.params_active_b}B active · mixture of experts` : "dense"),
        stat("Context window", s.context_tokens ? `${s.context_tokens.toLocaleString()} tokens` : "n/a", s.license ? `license: ${s.license}` : ""),
        stat("Traffic", `${big(p.traffic.requests_per_month)}`, `requests a month · ${plain(s.workload || "")}`))));
    if (p.path === "hardware") {
      out.push(gpuConfigForm(p, byStage, state, estimate));
      out.push(section(`Hardware${p.configured_by ? " (your configuration)" : " (as locked)"}: up to ${p.max_gpus} GPU${p.max_gpus === 1 ? "" : "s"} at peak`,
        ...p.hardware.map((h) => el("article", { class: "option" },
          el("div", { class: "option-top" }, el("div", { class: "option-title" },
            el("span", { class: "option-kind", text: `${h.acquisition} · ${h.provider}` }),
            el("span", { class: "option-name", translate: "no", text: `${h.gpus_per_replica}× ${h.gpu} · ${h.precision}` }),
            el("span", { class: "option-how", text: [h.instance_type, h.region, h.vendor].filter(Boolean).join(" · ") }))),
          el("div", { class: "rt-stats" },
            stat("GPU", h.gpu, `${h.vram_gb || "?"} GB each · ${h.gpus_per_replica} per replica`),
            stat("Max GPUs at peak", String(h.max_gpus ?? "n/a"), `${h.peak_replicas ?? "?"} replicas`),
            stat("Price", h.usd_per_gpu_hour != null ? `$${h.usd_per_gpu_hour}/GPU-hour` : "n/a", h.acquisition),
            stat("Batch size", h.serving.batch_size != null ? String(h.serving.batch_size) : "n/a", `memory allows up to ${h.serving.max_batch_size ?? "?"}`),
            stat("TTFT (p95 prompt)", h.serving.ttft_ms != null ? `${n1(h.serving.ttft_ms, 0)} ms` : "n/a", `SLO ${p.slo.ttft_ms} ms`),
            stat("TPOT", h.serving.tpot_ms != null ? `${n1(h.serving.tpot_ms)} ms/token` : "n/a", `SLO ${p.slo.tpot_ms} ms`),
            stat("Throughput per replica", h.serving.requests_per_s_per_replica != null ? `${n1(h.serving.requests_per_s_per_replica, 2)} req/s` : "n/a", `${n1(h.serving.output_tokens_per_s_per_replica, 0)} output tokens/s`),
            stat("Memory", `${n1(h.serving.weights_gb)} GB weights`, `${n1(h.serving.kv_gb_per_sequence, 3)} GB KV cache per sequence`)),
          el("p", { class: "phase-note", text: `Replicas: ${h.replicas_basis}. ${h.serving.fits === false ? `Doesn't fit: ${h.serving.reason}` : ""}` })))));
    }
    const cost = p.cost.usd_per_month, lat = p.latency;
    out.push(section("Cost and latency",
      el("div", { class: "rt-stats" },
        stat("Monthly cost", cost && cost.p50 != null ? usd(cost.p50) : "n/a", cost ? `range ${range(cost)}` : "", "accent"),
        stat("Of which hardware / tokens", p.cost.infra_usd_per_month != null ? usd(p.cost.infra_usd_per_month) : "n/a", `engineering and ops ${p.cost.ops_usd_per_month != null ? usd(p.cost.ops_usd_per_month) : "n/a"}`),
        stat("Saving vs the API", p.cost.saving_vs_api_usd_per_month ? usd(p.cost.saving_vs_api_usd_per_month.p50) : "n/a", "a month, at the middle estimate", "good"),
        p.path === "hardware"
          ? stat("Latency (estimate)", lat.e2e_p50_ms != null ? `${(lat.e2e_p50_ms / 1000).toFixed(1)} s end to end` : "n/a", `TTFT ${n1(lat.ttft_p95_ms, 0)} ms · TPOT ${n1(lat.tpot_ms)} ms${lat.meets_slo === null ? "" : lat.meets_slo ? " · meets SLO" : " · misses SLO"}`)
          : stat("Latency", "Not yet", "the benchmark measures it"))));
    if (p.constraints) out.push(section("Against your constraints", constraintChecks(p.constraints, "This plan"),
      el("p", { class: "phase-note", text: p.constraints.basis })));
    const b = p.benchmark;
    const quote = el("p", { class: "callout", text: b.quote_usd != null ? `Estimated cost of the ${b.kind === "probe" ? "probe" : "registration run"}: ${usd(b.quote_usd)}.` : "No quote: a price or a rate is missing." });
    const points = b.kind === "probe"
      ? table(["Load point", "Requests/s", "Requests", "Minutes"], b.load_points.map((r) => [r.label, n1(r.rps, 2), String(r.requests), n1(r.duration_min, 2)]))
      : (b.pools || []).map((pool) => el("div", {}, el("p", { class: "phase-note", text: `${pool.gpu}: ${n1(pool.gpu_hours, 2)} GPU-hours${pool.usd != null ? `, ${usd(pool.usd)}` : ""}` }),
        table(["Load point", "Total req/s", "Per replica req/s", "Replica busy", "Requests", "Minutes"], pool.load_points.map((r) => [r.label, n1(r.rps, 2), n1(r.per_replica_rps, 2),
          r.busy_share != null ? `${Math.round(r.busy_share * 100)}%` : "n/a", String(r.requests), n1(r.duration_min, 2)]))));
    out.push(section(b.kind === "probe" ? "Probe plan" : "Benchmark plan", quote, points, el("p", { class: "phase-note", text: `Trace: ${b.trace}. Load points are quartiles of your own hourly load curve, up to the peak.` })));
    out.push(el("ul", { class: "plain notes" }, p.caveats.map((c) => el("li", { text: c }))));
    return out;
  }
  // The GPU configuration, editable: pick the accelerator, how many per replica, precision, batch size and GPU cap; the
  // plan re-estimates serving, sizing and cost for it. "Register with this" starts the stage with it.
  function gpuConfigForm(p, byStage, state, estimate) {
    const opts = p.gpu_options || [];
    const locked = (p.locked_hardware || [])[0] || {};
    const cur = p.config || {};
    const gpu = cur.gpu || locked.gpu, prec = cur.precision || locked.precision;
    const gpuSel = el("select", { class: "field", "aria-label": "GPU" }, opts.map((o) =>
      el("option", { value: o.id, selected: o.id === gpu ? true : null,
        text: `${o.id} · ${o.vram_gb} GB · ${o.vendor}${o.id === locked.gpu ? " (locked)" : ""}${o.vidur_ready ? " · Vidur-ready" : ""}${o.allowed === false ? " · not allowed by your constraints" : ""}` })));
    const precSel = el("select", { class: "field", "aria-label": "Precision" });
    const fillPrec = () => {
      const o = opts.find((x) => x.id === gpuSel.value);
      const keep = precSel.value || prec;
      precSel.replaceChildren(...((o && o.precisions) || ["bf16"]).map((x) => el("option", { value: x, text: x, selected: x === keep ? true : null })));
    };
    gpuSel.addEventListener("change", fillPrec); fillPrec();
    const num = (label, key, ph, val) => {
      const input = el("input", { class: "field", type: "number", min: "1", step: key === "usd_per_gpu_hour" ? "0.01" : "1", placeholder: ph, value: val ?? "", "aria-label": label });
      return [el("label", { class: "rt-field" }, el("span", { text: label }), input), input, key];
    };
    const fields = [
      num("GPUs per replica", "gpus_per_replica", "1", cur.gpus_per_replica ?? locked.gpus_per_replica),
      num("Max batch size", "batch_size", `up to ${locked.serving ? locked.serving.max_batch_size : "?"}`, cur.batch_size),
      num("Max GPUs (cap)", "max_gpus", "sized to the peak", cur.max_gpus),
      num("Price per GPU-hour", "usd_per_gpu_hour", "cheapest on-demand", cur.usd_per_gpu_hour)];
    const read = () => {
      const c = { gpu: gpuSel.value, precision: precSel.value };
      for (const [, input, key] of fields) if (input.value !== "") c[key] = Number(input.value);
      return c;
    };
    const canRun = byStage.registered && byStage.registered.can_start;
    const sug = p.suggested_config;
    const applySuggestion = () => {
      gpuSel.value = sug.gpu; fillPrec(); precSel.value = sug.precision;
      for (const [, input, key] of fields) input.value = key === "gpus_per_replica" ? sug.gpus_per_replica : "";
      estimate(read());
    };
    const suggestion = sug ? el("div", { class: "verdict good" },
      el("strong", { text: `Suggested: ${sug.gpus_per_replica}× ${sug.gpu} · ${sug.precision}` }),
      el("span", { text: `$${sug.usd_per_gpu_hour}/GPU-hour (${sug.rate_source}) · TTFT ${sug.ttft_ms} ms · TPOT ${sug.tpot_ms} ms · ${sug.why}` }),
      sug.constraints && sug.constraints.checks.length ? el("span", { text: sug.constraints.unverified.length
        ? `Meets every constraint it can be checked against (can't tell: ${sug.constraints.unverified.join(", ")}).`
        : "Meets all of your constraints." }) : null,
      el("div", {}, el("button", { class: "button small", type: "button", onclick: applySuggestion }, "Use this")))
      : p.suggestion_refusal ? refusalBlock(p.suggestion_refusal)
      : el("p", { class: "phase-note", text: "No suggestion: no priced GPU both fits this model and has a known rate in the locked snapshots." });
    return el("details", { class: "bill section-details", open: true },
      el("summary", {}, chevron(), el("span", { text: "GPU configuration: change it and see the cost and latency" })),
      el("p", { class: "phase-note", text: "Starts from what you locked. Change any setting and the serving speed, GPUs needed, latency and cost are re-estimated. Leave a box empty to let Orbis size it. A GPU marked “Vidur-ready” means Stage 6 can really simulate this model there — nothing is picked for you; pick it yourself to try it." }),
      suggestion,
      el("div", { class: "rt-controls" },
        el("label", { class: "rt-field" }, el("span", { text: "GPU" }), gpuSel),
        el("label", { class: "rt-field" }, el("span", { text: "Precision" }), precSel),
        ...fields.map((f) => f[0])),
      el("div", { class: "rt-controls" },
        el("button", { class: "button small", type: "button", onclick: () => estimate(read()) }, "Estimate"),
        el("button", { class: "button small", type: "button", disabled: !canRun, title: canRun ? null : "Registration can start once the lock is current",
          onclick: async () => { try { await startStage(byStage.registered, { config: read() }); } catch (err) { toast(err.message); } } }, "Register with this configuration"),
        p.configured_by ? el("button", { class: "button small", type: "button", onclick: () => estimate(null) }, "Back to what was locked") : null),
      el("p", { class: "phase-note", text: p.configured_by ? "This configuration is what \u201cRun Registered again\u201d above will use." : "\u201cRun Registered again\u201d above uses what was locked, unless you estimate a configuration here first." }),
      p.configured_by ? configCompare(p) : null);
  }
  // The person's configuration beside what was locked.
  function configCompare(p) {
    const a = p.locked_hardware[0], b = p.hardware[0];
    if (!a || !b) return null;
    const f = (v, d = 0, unit = "") => (typeof v === "number" ? `${v.toFixed(d)}${unit}` : "n/a");
    const rows = [
      ["GPU", `${a.gpus_per_replica}× ${a.gpu} ${a.precision}`, `${b.gpus_per_replica}× ${b.gpu} ${b.precision}`],
      ["Batch size", `${a.serving.batch_size ?? "n/a"} of ${a.serving.max_batch_size ?? "?"}`, `${b.serving.batch_size ?? "n/a"} of ${b.serving.max_batch_size ?? "?"}`],
      ["TTFT", f(a.serving.ttft_ms, 0, " ms"), f(b.serving.ttft_ms, 0, " ms")],
      ["TPOT", f(a.serving.tpot_ms, 1, " ms"), f(b.serving.tpot_ms, 1, " ms")],
      ["Requests/s per replica", f(a.serving.requests_per_s_per_replica, 2), f(b.serving.requests_per_s_per_replica, 2)],
      ["GPUs at peak", String(a.max_gpus ?? "n/a"), `${b.max_gpus ?? "n/a"} (${b.needed_replicas_for_peak ?? "?"} replicas needed for the peak)`],
      ["Price per GPU-hour", a.usd_per_gpu_hour != null ? `$${a.usd_per_gpu_hour}` : "n/a", b.usd_per_gpu_hour != null ? `$${b.usd_per_gpu_hour} (${b.rate_source})` : b.rate_source],
      ["Monthly cost", usd(p.cost.usd_per_month.p50) + " (shortlist, as locked)", b.usd_per_month_always_on != null ? `${usd(b.usd_per_month_always_on)} (always on)` : "n/a"]];
    const notes = [];
    if (b.serving.fits === false) notes.push(el("p", { class: "callout warn", text: `This configuration can't run the model: ${b.serving.reason}.` }));
    if (b.carries_peak === false) notes.push(el("p", { class: "callout warn", text: `The GPU cap carries ${f(b.capacity_rps, 1)} requests/s, short of the ${f(b.peak_rps, 1)} peak (with headroom): requests would queue at peak.` }));
    notes.push(el("p", { class: "phase-note", text: `Cost for your configuration: ${b.cost_basis}. It isn't directly comparable with the shortlist's figure, which prices the locked way of buying (${a.acquisition}).` }));
    return el("div", {}, table(["", "As locked", "Your configuration"], rows), ...notes);
  }

  // --- Phase 5: what measuring is worth, the plan, the kit, and what came back ------------------------------------
  const ms0 = (v) => (typeof v === "number" && Number.isFinite(v) ? `${Math.round(v).toLocaleString()} ms` : "n/a");
  const ms1 = (v) => (typeof v === "number" && Number.isFinite(v) ? `${v.toFixed(1)} ms` : "n/a");
  const rps = (v) => (typeof v === "number" && Number.isFinite(v) ? `${v < 10 ? v.toFixed(2) : v.toFixed(1)} req/s` : "n/a");
  const statBox = (label, value, sub = "", cls = "") => el("div", { class: `rt-stat ${cls}` },
    el("span", { class: "rt-label", text: label }), el("span", { class: "num rt-value", text: value ?? "n/a" }),
    sub ? el("span", { class: "rt-sub", text: sub }) : null);
  function requirementsTable(req, sources) {
    const src = sources || {};
    return table(["Requirement", "Value", "Set by"], [
      ["First token (p95)", `≤ ${ms0(req.ttft_ms)}`, src.ttft_ms || "the lock"],
      ["Time per output token (p95)", `≤ ${ms1(req.tpot_ms)}`, src.tpot_ms || "the lock"],
      ["Traffic to plan for", req.growth === 1 ? "today's peak" : `${req.growth}× today's peak`, src.growth || "the lock"],
      ["Spare capacity", `at least ${req.min_replicas} replicas, one spare (N+1)`, "the lock"],
      ["Precisions allowed", (req.precisions || []).join(", "), "the lock"],
      ["Monthly budget", req.max_budget_usd_per_month ? usd(req.max_budget_usd_per_month) : "no limit", "constraints panel"]]);
  }
  function fixesBlock(title, reason, fixes) {
    return el("div", { class: "verdict warn" }, el("strong", { text: title }), el("span", { text: reason }),
      fixes && fixes.length ? el("ul", { class: "plain" }, fixes.map((f) => el("li", { text: f }))) : null);
  }
  function resultsUploader(byStage) {
    const file = el("input", { class: "field", type: "file", accept: ".jsonl,.json", "aria-label": "Benchmark results file" });
    return el("form", { class: "uploader", onsubmit: async (e) => {
      e.preventDefault();
      const f = file.files && file.files[0];
      if (!f) { toast("Choose orbis-benchmark.jsonl first."); return; }
      try {
        const res = await fetch(`/api/projects/${served.project.id}/evidence/registration_results?name=${encodeURIComponent(f.name)}`,
          { method: "PUT", credentials: "same-origin", body: f });
        const body = await res.json().catch(() => null);
        if (!res.ok) throw new Error(body && body.detail ? String(body.detail) : `The server answered ${res.status}.`);
        toast(`${f.name} uploaded. Re-running Measure with it…`);
        if (byStage.registered && byStage.registered.can_start) await startStage(byStage.registered, {});
        else renderPhases();
      } catch (err) { toast(err.message); }
    } }, file, el("button", { class: "button small", type: "submit" }, "Upload results"));
  }
  function measurementView(p, byStage) {
    const m = p.measurement, s = p.selected;
    const head = el("div", { class: `verdict ${m.measured ? "good" : "neutral"}` },
      el("strong", { text: m.measured ? `Measured: ${s.model} on ${m.hardware.gpu}` : `Measure before you commit: ${s.model} on ${m.hardware.gpu}` }),
      el("span", { text: `${m.hardware.provider} · ${ACQ_WORDS[m.hardware.acquisition] || m.hardware.acquisition} · ${m.hardware.instance_type || ""} · replaces ${s.replaces || "your current model"}` }),
      el("span", { class: "seen id", text: `Locked ${formatDate(p.from_lock.locked_at)} · signature verified · ${m.measured ? "speed measured on your benchmark (T1)" : "speed is still an estimate (T0)"}` }));
    if (!m.available) return [head, el("p", { class: "callout warn", text: m.reason })];
    const out = [head];
    if (m.refused) out.push(fixesBlock("Refused: this GPU can't meet your requirements", m.reason, m.fixes));
    const v = m.value_of_measuring, kit = m.kit, adv = m.advice;
    if (adv) out.push(el("div", { class: `verdict ${adv.recommended ? "good" : "neutral"}` },
      el("strong", { text: adv.recommended ? "Recommended: measure before you commit" : "Optional: measuring won't change what you deploy" }),
      ...(adv.recommended ? adv.reasons : adv.already_fine).map((r) => el("span", { text: r.charAt(0).toUpperCase() + r.slice(1) + "." })),
      adv.recommended ? null : el("span", { text: "Run it anyway if you want the latency confirmed on hardware before going live." })));
    if (v && kit) {
      const months = v.commitment_months;
      out.push(section("What measuring is worth",
        el("div", { class: "rt-stats" },
          statBox("Safe size today", `${v.gpus_now} GPUs`, `${v.safe_replicas_now} replicas · ${usd(v.safe_cost_now)}/month`),
          statBox("Safe size after measuring", `${v.gpus_after} GPUs`, `${v.safe_replicas_after} replicas · ${usd(v.safe_cost_after)}/month`),
          statBox("Expected saving", `${usd(v.saving_usd_per_month)}/month`, months ? `${usd(v.saving_over_commitment_usd)} over the ${months}-month commitment` : `${usd(v.saving_usd_per_month * 12)} a year`, v.saving_usd_per_month > 0 ? "good" : ""),
          statBox("Cost of measuring", kit.quote_usd != null ? usd(kit.quote_usd) : "n/a", `${kit.gpu_hours} GPU-hours${v.payback_days != null ? ` · pays back in ${v.payback_days < 1 ? "under a day" : `${Math.ceil(v.payback_days)} days`}` : ""}`, "accent")),
        el("p", { class: "phase-note", text: `${v.basis}. The saving assumes the measurement lands on today's middle estimate; if the GPU turns out faster the saving grows, if slower you learn it before signing. Test GPU priced at ${m.test_rate_basis}.` })));
    }
    out.push(section("Your requirements", requirementsTable(m.requirements, m.requirement_sources),
      el("p", { class: "phase-note", text: "Set at the lock; change the latency targets or budget in the constraints panel above, then run Measure again." })));
    if (m.tests && m.tests.length) {
      out.push(section("What gets measured",
        table(["Setting", "Estimated per replica", "First token (p95 prompt)", "Per output token"],
          m.tests.map((t, i) => [`${i === 0 ? "★ " : ""}${t.label}`, rps(t.predicted.requests_per_s), ms0(t.predicted.ttft_ms), ms1(t.predicted.tpot_ms)])),
        table(["Setting", "Load levels (requests/s)", "Requests", "Minutes"], m.tests.map((t) => {
          const ls = kit.levels.filter((l) => l.setting === t.key);
          return [t.label, ls.map((l) => (l.rate_rps < 10 ? l.rate_rps.toFixed(2) : l.rate_rps.toFixed(1))).join(" · "),
            ls.reduce((a, l) => a + l.requests, 0).toLocaleString(), String(Math.round(ls.reduce((a, l) => a + l.minutes, 0)))];
        })),
        el("p", { class: "phase-note", text: `★ is what Stage 6 would deploy today; the others are its nearest alternatives. Load levels run at 50%, 75%, 100%, 125% and 150% of the estimate, to find where it really breaks, each at your traffic's burstiness (gamma shape ${kit.burstiness}, burstier than Poisson when under 1) with ${kit.sizes.basis}. Quote: ${kit.quote_basis}.` })));
      out.push(section(`Run it on one ${m.hardware.gpu}`,
        el("p", { class: "phase-note", text: "On a machine with the locked GPU (your account, or a rented one), with vLLM installed. Run each step, then upload the collected file; Measure re-runs with it. Nothing here touches your production." }),
        el("details", { class: "bill subtle", open: !!(adv && adv.recommended) || null },
          el("summary", {}, chevron(), el("span", { text: `The benchmark kit: ${kit.steps.length} setting${kit.steps.length > 1 ? "s" : ""}, ${kit.levels.length} load runs` })),
          ...kit.steps.flatMap((st, i) => [copyBox(`${i + 1}. Start the server: ${st.label}`, st.server),
            copyBox(`${i + 1}b. Replay the load levels (in a second shell)`, st.load_runs.join("\n\n"))]),
          copyBox("Last: collect the results", kit.collect)),
        resultsUploader(byStage)));
    }
    if (m.uploads && m.uploads.problems && m.uploads.problems.length) out.push(el("p", { class: "callout warn", text: `Some results couldn't be read: ${m.uploads.problems.slice(0, 3).join("; ")}` }));
    if (m.levels && m.levels.length) {
      const c = m.calibration;
      out.push(section("What was measured",
        c ? el("div", { class: "rt-stats" },
          statBox("Capacity per replica", rps(c.capacity_rps), `within your latency targets · ${c.passing_levels} of ${c.levels} levels passed`, "good"),
          statBox("Against the estimate", `${c.efficiency}×`, `estimated ${rps(c.predicted_rps)} at full speed`),
          statBox("Speed range now", `±${Math.round(c.tolerance * 100)}%`, "was 0.6×–1.3× before measuring")) : null,
        table(["Setting", "Offered", "Served", "First token p95", "Per token p95", "Failed", ""],
          m.levels.map((l) => [l.setting, rps(l.rate), rps(l.achieved_rps), `${ms0(l.ttft_p95_ms)} (est. ${ms0(l.predicted_ttft_ms)})`,
            `${ms1(l.tpot_p95_ms)} (est. ${ms1(l.predicted_tpot_ms)})`, l.failed != null ? String(l.failed) : "n/a",
            el("span", { class: `pill ${l.meets ? "good" : "critical"}`, text: l.meets ? "meets" : "misses" })])),
        el("p", { class: "phase-note", text: "Capacity is the highest load that kept up (served 95% of what was offered, under 1% failed) with both latency percentiles inside your targets. Stage 6 now sizes on it." })));
    }
    if (m.notes && m.notes.length) out.push(el("ul", { class: "plain notes" }, m.notes.map((n) => el("li", { text: n }))));
    return out;
  }

  // --- Phase 6: the deployment ------------------------------------------------------------------------------------
  function deployView(d, byStage) {
    const r = d.result;
    if (!r.available) return [el("div", { class: "verdict neutral" }, el("strong", { text: "Nothing to size" }), el("span", { text: r.reason }))];
    if (r.refused) return [fixesBlock("Refused: no setting on this GPU meets your requirements", r.refusal.reason, r.refusal.fixes),
      section("Your requirements", requirementsTable(r.requirements, r.requirement_sources))];
    const dep = r.deployment, roi = r.roi, conf = r.confidence, today = roi.deployment_usd_per_month;
    const measured = r.tier === "T1_profiled";
    const out = [
      d.preview ? el("p", { class: "callout", text: "Preview: run Size and configure to record it as this stage's result." }) : null,
      el("div", { class: "verdict good" },
        el("strong", { text: `Deploy ${dep.safe_replicas} × ${r.model} on ${r.gpu}${dep.tp > 1 ? ` (${dep.tp} GPUs per replica)` : ""}, ${dep.precision}` }),
        el("span", { text: `${r.provider} · ${ACQ_WORDS[r.acquisition] || r.acquisition} · ${r.instance_type}${dep.autoscale ? ` · autoscale ${dep.autoscale_min}–${dep.safe_replicas} replicas` : " · fixed size"} · batch limit ${dep.max_num_seqs} · ${dep.gpus} GPUs billed` }),
        el("span", { class: "seen id", text: `${measured ? "Speed measured in Stage 5 (T1)" : "Speed estimated (T0): sized for the slow end"} · ${formatDate(r.generated_at)}` })),
      el("div", { class: "rt-stats" },
        statBox("Today on the API", roi.api_today_usd_per_month != null ? `${usd(roi.api_today_usd_per_month)}/mo` : "n/a", r.workload || ""),
        statBox("This deployment", `${usd(today.p50)}/mo`, `range ${range(today)} · ±${roi.range_pct ?? "?"}%`, "accent"),
        roi.saving_usd_per_month && roi.saving_usd_per_month.safe < 0
          ? statBox("Costs more than the API", `${usd(-roi.saving_usd_per_month.safe)}/mo`, "at the safe size: self-hosting this workload doesn't pay", "warn")
          : statBox("Saving", roi.saving_usd_per_month ? `${usd(roi.saving_usd_per_month.safe)}/mo` : "n/a", roi.saving_usd_per_month ? `at the safe size · ${usd(roi.saving_usd_per_year_safe)} a year · typical ${usd(roi.saving_usd_per_month.typical)}/mo` : "", "good"),
        statBox("Stage 4 estimated", roi.stage4_estimate_usd_per_month && roi.stage4_estimate_usd_per_month.p50 != null ? `${usd(roi.stage4_estimate_usd_per_month.p50)}/mo` : "n/a", roi.stage4_range_pct != null ? `±${roi.stage4_range_pct}% before sizing` : "")),
      el("p", { class: `callout ${measured ? "" : "warn"}`, text: `${conf.basis}. Next: ${conf.next_step}.` }),
      section("Launch it",
        el("p", { class: "phase-note", text: `The same deployment four ways. ${r.hf_id} is downloaded from Hugging Face on first start.` }),
        copyBox("vLLM (one replica)", dep.launch.vllm),
        copyBox("Docker", dep.launch.docker),
        copyBox(`Kubernetes (${dep.safe_replicas} replicas${dep.autoscale ? `, autoscaled from ${dep.autoscale_min}` : ""})`, dep.launch.kubernetes),
        copyBox(`${dep.launch.startup_script_title}: ${dep.launch.fleet.instances} × ${dep.launch.fleet.instance_type}, ${dep.launch.fleet.replicas_per_instance} replica${dep.launch.fleet.replicas_per_instance > 1 ? "s" : ""} each`, dep.launch.startup_script),
        dep.launch.note ? el("p", { class: "callout warn", text: dep.launch.note }) : null),
      section("Why these settings", table(["Setting", "Value", "Why"],
        dep.flags.map((f) => [el("code", { text: f.flag }), f.value === null ? "on" : String(f.value), f.why]))),
      section("One replica, as sized",
        el("div", { class: "rt-stats" },
          statBox("Serves", rps(dep.per_replica.requests_per_s), `at full estimated speed · ${Math.round(dep.per_replica.output_tokens_per_s)} output tokens/s`),
          statBox("First token", ms0(dep.per_replica.ttft_ms), `a p95-length prompt · target ${ms0(r.requirements.ttft_ms)}`),
          statBox("Per output token", ms1(dep.per_replica.tpot_ms), `target ${ms1(r.requirements.tpot_ms)}`),
          statBox("Memory", `${dep.per_replica.weights_gb} GB weights`, `${dep.per_replica.batch} of up to ${dep.per_replica.max_batch} sequences`)),
        el("p", { class: "phase-note", text: `Replicas needed: ${dep.replicas.p10}–${dep.replicas.p90} across the speed range (${r.speed_range[0]}×–${r.speed_range[1]}× the estimate), including one spare; sized for 9 cases out of 10.${(dep.notes || []).length ? " " + dep.notes.join(". ") + "." : ""}` })),
      section("Sized for", table(["Traffic", "Peak", "Replicas", "GPUs", "Monthly cost"],
        r.scenarios.map((x) => [x.label, rps(x.peak_rps), String(x.safe_replicas), String(x.gpus), range(x.cost_usd_per_month)]))),
      section("What faster would cost",
        new Set(r.tradeoff.filter((x) => x.feasible).map((x) => Math.round(x.safe_cost_usd_per_month))).size === 1
          ? el("p", { class: "callout", text: "Tighter latency costs nothing extra here: every setting below still fits in the GPUs you pay for." }) : null,
        table(["Tighten", "First token", "Per output token", "Cheapest safe deployment", "Setting"],
        r.tradeoff.map((x) => [x.is_requirement ? el("strong", { text: "your targets" }) : x.metric, ms0(x.ttft_ms), ms1(x.tpot_ms),
          x.feasible ? `${usd(x.safe_cost_usd_per_month)}/mo` : "not possible on this GPU", x.setting || "–"]))),
      section(`Settings compared (${r.considered})`, table(["", "Setting", "Sizing", "Replicas", "GPUs", "Monthly (P10–P90)", "Per replica"],
        r.options.map((o, i) => [i === 0 ? el("strong", { text: "★" }) : String(i + 1), o.label, o.autoscale ? `autoscaled from ${o.autoscale_min}` : "fixed",
          String(o.safe_replicas), String(o.gpus), range(o.cost_usd_per_month), rps(o.per_replica.requests_per_s)]))),
    ];
    if (r.ruled_out && r.ruled_out.length) out.push(el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: `Ruled out (${r.ruled_out.length})` })),
      el("ul", { class: "plain" }, r.ruled_out.map((x) => el("li", { text: x })))));
    const cc = r.cross_check || {};
    out.push(el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: "Cross-check with a simulator (optional)" })),
      el("p", { class: "phase-note", text: cc.reason || "No simulator profile for this model and GPU." }),
      cc.available && byStage.simulated && byStage.simulated.can_start ? el("button", { class: "button small", type: "button",
        onclick: async () => { try { await startStage(byStage.simulated, { mode: "single" }); } catch (err) { toast(err.message); } } }, "Run the cross-check") : null));
    if (r.notes && r.notes.length) out.push(el("ul", { class: "plain notes" }, r.notes.map((n) => el("li", { text: n }))));
    return out;
  }
  // Stage 6: runs Vidur (github.com/microsoft/vidur, MIT) on the locked model/GPU, on a trace sampled from this
  // workload's own measured request sizes. Refuses honestly when Vidur has no real profile for the exact model and
  // GPU rather than approximate one; never invents a number.
  // The source string carries its github.com URL for data/API provenance; the UI shows attribution without a
  // clickable/visible link, per the person's own call on what their frontend shows.
  function shortSource(s) { return (s || "").replace(/,\s*github\.com\/\S+,/, ","); }
  async function simulationResults(byStage) {
    const running = runningPanel(byStage.simulated, "Running Vidur: a few minutes the first time it sees this model/GPU pair, seconds after.");
    const d = await api(`/api/projects/${served.project.id}/simulation`);
    const job = await lastJob(byStage.simulated);
    const canRun = byStage.simulated && byStage.simulated.can_start;
    const reg = await api(`/api/projects/${served.project.id}/registration`);
    const regC = reg.plan && reg.plan.constraints;
    const cp = regC ? constraintsSummary(regC.applied, regC.set_by, d.result && d.result.constraints && d.result.constraints.applied) : null;
    const compareBtn = (n) => el("button", { class: "button small", type: "button", disabled: !canRun,
      title: canRun ? null : "Simulated can start once Registered is current",
      onclick: async () => { try { await startStage(byStage.simulated, { mode: "compare", limit: n }); } catch (err) { toast(err.message); } } },
      `Compare top ${n}`);
    const compareBtns = el("div", { class: "rt-controls" }, compareBtn(3), compareBtn(10),
      el("span", { class: "phase-note", text: "Each new (model, GPU) pair costs real CPU minutes the first time; more candidates on the same GPU (different precision/TP) stay cheap." }));
    if (d.result && d.result.mode === "deploy") {
      pendingConfig.simulated = null; pendingConfig.simulatedFor = null;
      return [running, staleBanner(d.freshness), ...deployView(d, byStage), pipelineLog(job)];
    }
    if (!d.result) {
      pendingConfig.simulated = null; pendingConfig.simulatedFor = null;
      const head = el("p", { class: "callout warn", text: d.reason || "Run Registered first: Simulated picks it up." });
      return [running, cp, head, compareBtns, pipelineLog(job)];
    }
    const r = d.result;
    // Remember this result's mode/limit for the header's generic "Run again" button, but only while it's for the
    // same locked candidate -- a new lock invalidates it, same rule as the registered config above.
    if (r.candidate_id !== pendingConfig.simulatedFor) {
      pendingConfig.simulated = r.mode === "compare" ? { mode: "compare", limit: r.limit } : null;
      pendingConfig.simulatedFor = r.candidate_id;
    }
    if (!r.available) {
      return [running, cp,
        el("div", { class: "verdict warn" }, el("strong", { text: `Not simulated: ${r.model} on ${r.provider || ""}` }), el("span", { text: r.reason })),
        compareBtns, pipelineLog(job)];
    }
    if (r.mode === "compare") return [running, cp, ...compareResults(r, job), compareBtns];
    const res = r.results, slo = r.slo;
    const ms = (v) => (v ? `${v.p50.toFixed(0)} ms (p10 ${v.p10.toFixed(0)} – p90 ${v.p90.toFixed(0)})` : "n/a");
    const s2 = (v) => (v ? `${v.p50.toFixed(2)} s (p10 ${v.p10.toFixed(2)} – p90 ${v.p90.toFixed(2)})` : "n/a");
    const stat = (label, value, sub = "") => el("div", { class: "rt-stat" },
      el("span", { class: "rt-label", text: label }), el("span", { class: "num rt-value", text: value }), sub ? el("span", { class: "rt-sub", text: sub }) : null);
    const tone = (slo && slo.meets_slo === false) || (r.constraints && r.constraints.verdict === "violates") || r.capacity_note ? "warn" : "good";
    const cmp = r.compared_to;
    return [running, cp,
      el("div", { class: `verdict ${tone}` },
        el("strong", { text: `Simulated: ${r.model} on ${r.provider}${r.workload ? ` (${r.workload})` : ""}` }),
        el("span", { text: `${r.vidur_model} on ${r.vidur_device}, TP${r.tensor_parallel}, ${r.replicas} replica(s) — ${res.requests} requests replayed` }),
        el("span", { class: "seen id", text: `${shortSource(r.source)} · ${formatDate(r.generated_at)}` })),
      cmp ? el("p", { class: `callout ${cmp.is_suggested ? "" : "warn"}`, text: cmp.is_suggested
        ? "This is Stage 5's own recommended configuration (cheapest that fits and meets your SLO, by the roofline estimate)."
        : cmp.note }) : null,
      slo ? el("p", { class: `callout ${slo.meets_slo === false ? "warn" : ""}`, text:
        `${slo.meets_slo === false ? "Misses" : "Meets"} your SLO on the simulated p90` +
        (slo.ttft_ok === false ? ` — TTFT p90 exceeds ${slo.slo_ttft_ms} ms` : "") +
        (slo.tpot_ok === false ? ` — TPOT p90 exceeds ${slo.slo_tpot_ms} ms` : "") + `. ${slo.basis}.` }) : null,
      r.capacity_note ? el("p", { class: "callout warn", text: r.capacity_note + "." }) : null,
      constraintChecks(r.constraints, "This configuration against your constraints"),
      el("div", { class: "rt-stats" },
        stat("TTFT", ms(res.ttft_ms), "time to first token"),
        stat("TPOT", ms(res.tpot_ms), "time per output token"),
        stat("End to end", s2(res.e2e_s), "arrival to last token"),
        stat("Scheduling delay", s2(res.scheduling_delay_s), "queued before it started")),
      res.throughput || res.resource_behavior ? el("div", { class: "rt-stats" },
        res.throughput ? stat("Throughput", `${res.throughput.output_tokens_per_s.toLocaleString()} output tok/s`, `${res.throughput.requests_per_s.toFixed(2)} req/s · ${res.throughput.basis}`) : null,
        res.resource_behavior && res.resource_behavior.gpu_memory_pct ? stat("Peak GPU memory", `${res.resource_behavior.gpu_memory_pct.max}%`, "of device VRAM, Vidur's own figure") : null,
        res.resource_behavior && res.resource_behavior.model_flops_utilization_pct ? stat("Peak MFU", `${res.resource_behavior.model_flops_utilization_pct.max}%`, "model FLOPs utilization") : null,
        res.resource_behavior && res.resource_behavior.gpu_busy_pct ? stat("Peak GPU busy", `${res.resource_behavior.gpu_busy_pct.max}%`, "share of time serving a batch") : null) : null,
      res.sample_requests.length ? el("details", { class: "bill subtle" },
        el("summary", {}, chevron(), el("span", { text: `Sample requests (${res.sample_requests.length} of ${res.requests})` })),
        table(["Prefill tokens", "Decode tokens", "TTFT (ms)", "End to end (s)"],
          res.sample_requests.map((x) => [String(x.prefill_tokens), String(x.decode_tokens), x.ttft_ms.toFixed(1), x.e2e_s.toFixed(2)]))) : null,
      el("p", { class: "phase-note", text: `${r.trace_basis}. ${r.caveat}` }),
      compareBtns,
      pipelineLog(job)];
  }
  // Compare mode: up to MAX_COMPARE_CANDIDATES configurations, each really run through Vidur, ranked by cost among
  // those that meet the SLO on Vidur's own numbers.
  function limitsPill(c) {
    const failed = (c.checks || []).filter((x) => x.status === "fail").map((x) => x.label);
    if (c.verdict === "violates") return el("span", { class: "pill critical", title: `Breaks: ${failed.join(", ")}`, text: `breaks ${failed.length}` });
    if (c.verdict === "unverified") return el("span", { class: "pill warn", title: "Nothing it was checked against fails, but some limits couldn't be checked", text: "unverified" });
    return el("span", { class: "pill good", text: "meets" });
  }
  function compareResults(r, job) {
    if (!r.candidates.length) return [el("p", { class: "callout warn", text: "No candidates were generated." })];
    const ms = (v) => (v ? `${v.p50.toFixed(0)} ms (p10 ${v.p10.toFixed(0)} – p90 ${v.p90.toFixed(0)})` : "n/a");
    const s2 = (v) => (v ? `${v.p50.toFixed(2)} s (p10 ${v.p10.toFixed(2)} – p90 ${v.p90.toFixed(2)})` : "n/a");
    const stat = (label, value, sub = "") => el("div", { class: "rt-stat" },
      el("span", { class: "rt-label", text: label }), el("span", { class: "num rt-value", text: value }), sub ? el("span", { class: "rt-sub", text: sub }) : null);
    const head = ["", "Config", "Engine", "$/month", "TTFT p50", "TPOT p50", "Throughput", "Peak mem", "Your limits", "Capacity"];
    const rows = r.candidates.map((c, i) => {
      const res = c.available ? c.results : null;
      const t = res && res.throughput, rb = res && res.resource_behavior;
      return [c.recommended ? el("strong", { text: "★ best" }) : String(i + 1),
        `${c.gpus_per_replica}× ${c.gpu} · ${c.precision} (${c.replicas ?? "?"} replicas)`,
        c.engine === "llmservingsim" ? "LLMServingSim" : "Vidur",
        c.usd_per_month != null ? usd(c.usd_per_month) : "n/a",
        res && res.ttft_ms ? `${res.ttft_ms.p50.toFixed(0)} ms` : "n/a",
        res && res.tpot_ms ? `${res.tpot_ms.p50.toFixed(1)} ms` : "n/a",
        t ? `${t.output_tokens_per_s.toLocaleString()} tok/s` : "n/a",
        rb && rb.gpu_memory_pct ? `${rb.gpu_memory_pct.max}%` : "n/a",
        c.available ? limitsPill(c)
          : el("span", { class: "pill critical", title: c.reason, text: "failed" }),
        c.available && c.capacity_note ? el("span", { class: "pill warn", title: c.capacity_note, text: "under-provisioned" }) : (c.available ? "ok" : "–")];
    });
    // The full performance matrix per candidate, same shape as the single-run view -- not just the summary
    // columns above -- so comparing doesn't trade away the detail a single simulation gives you.
    const details = r.candidates.map((c, i) => {
      const res = c.available ? c.results : null;
      const label = `${c.recommended ? "★ " : ""}${i + 1}. ${c.gpus_per_replica}× ${c.gpu} · ${c.precision}`;
      if (!c.available) return el("details", { class: "bill subtle" },
        el("summary", {}, chevron(), el("span", { text: label })),
        el("p", { class: "callout warn", text: c.reason }));
      return el("details", { class: "bill subtle" },
        el("summary", {}, chevron(), el("span", { text: label })),
        constraintChecks({ checks: c.checks, verdict: c.verdict }, "Against your constraints"),
        el("div", { class: "rt-stats" },
          stat("TTFT", ms(res.ttft_ms), "time to first token"),
          stat("TPOT", ms(res.tpot_ms), "time per output token"),
          stat("End to end", s2(res.e2e_s), "arrival to last token"),
          stat("Scheduling delay", s2(res.scheduling_delay_s), "queued before it started")),
        res.throughput || res.resource_behavior ? el("div", { class: "rt-stats" },
          res.throughput ? stat("Throughput", `${res.throughput.output_tokens_per_s.toLocaleString()} output tok/s`, `${res.throughput.requests_per_s.toFixed(2)} req/s · ${res.throughput.basis}`) : null,
          res.resource_behavior && res.resource_behavior.gpu_memory_pct ? stat("Peak GPU memory", `${res.resource_behavior.gpu_memory_pct.max}%`, "of device VRAM, Vidur's own figure") : null,
          res.resource_behavior && res.resource_behavior.model_flops_utilization_pct ? stat("Peak MFU", `${res.resource_behavior.model_flops_utilization_pct.max}%`, "model FLOPs utilization") : null,
          res.resource_behavior && res.resource_behavior.gpu_busy_pct ? stat("Peak GPU busy", `${res.resource_behavior.gpu_busy_pct.max}%`, "share of time serving a batch") : null) : null,
        res.sample_requests.length ? table(["Prefill tokens", "Decode tokens", "TTFT (ms)", "End to end (s)"],
          res.sample_requests.map((x) => [String(x.prefill_tokens), String(x.decode_tokens), x.ttft_ms.toFixed(1), x.e2e_s.toFixed(2)])) : null);
    });
    return [
      r.refusal ? refusalBlock(r.refusal) : null,
      el("div", { class: `verdict ${r.refusal ? "warn" : "good"}` },
        el("strong", { text: `Configuration comparison: ${r.model}${r.workload ? ` (${r.workload})` : ""}` }),
        el("span", { text: `${r.candidates.length} of up to ${r.limit} requested candidate(s) actually run through real Vidur simulation -- the cheapest configurations for this model among the GPUs and providers you allow, by the roofline pre-filter (orbis.platform.registration.rank_configs)` }),
        el("span", { class: "seen id", text: `${shortSource(r.source)} · ${formatDate(r.generated_at)}` })),
      table(head, rows),
      el("div", { class: "result-section" }, el("h4", { class: "result-title", text: "Performance matrix per candidate" }), ...details),
      el("p", { class: "phase-note", text: `${r.ranking_basis}. ${r.caveat}` }),
      pipelineLog(job)];
  }


  // --- the constraints panel: the limits Stages 5 and 6 hold every configuration to ---------------------------------
  // Saved as assumptions (PUT /constraints), shown beside each result with the verdict per limit. A configuration that
  // breaks one is never recommended; when none holds, the result says so and names the nearest miss.
  const CHECK_PILL = { pass: ["good", "holds"], fail: ["critical", "breaks"], unknown: ["warn", "can't tell"] };
  const CONSTRAINT_KEYS = ["slo_ttft_ms", "slo_tpot_ms", "max_budget_usd_per_month", "min_throughput_rps", "allowed_gpus",
    "allowed_providers", "excluded_providers", "objective"];
  const sameConstraints = (a, b) => CONSTRAINT_KEYS.every((k) => JSON.stringify(a[k] ?? null) === JSON.stringify(b[k] ?? null));
  function checkValue(r, v) {
    if (v === null || v === undefined) return "n/a";
    if (typeof v !== "number") return String(v);
    if (r.constraint === "budget") return `${usd(v)}/month`;
    return `${(Math.round(v * 100) / 100).toLocaleString()}${r.unit ? ` ${r.unit}` : ""}`;
  }
  // One row per constraint the customer set: the limit, what this configuration comes to, and whether it holds.
  function constraintChecks(block, title = "Your constraints") {
    if (!block || !block.checks || !block.checks.length) return null;
    const tone = block.verdict === "violates" ? "warn" : "";
    return el("div", { class: "constraint-checks" },
      el("h5", { class: "result-title", text: title }),
      table(["Constraint", "Your limit", "This configuration", ""], block.checks.map((r) => {
        const [cls, word] = CHECK_PILL[r.status];
        return [r.label, r.constraint === "allowed_gpus" || r.constraint === "providers" ? String(r.limit) : checkValue(r, r.limit),
          checkValue(r, r.actual), el("span", { class: `pill ${cls}`, title: r.basis || null, text: word })];
      })),
      block.verdict === "violates" ? el("p", { class: `callout ${tone}`, text: "This configuration breaks at least one of your constraints, so it won't be recommended." }) : null);
  }
  // Nothing met every constraint: say so, and which candidate came closest and what would let it pass.
  function refusalBlock(refusal) {
    const near = refusal.nearest;
    return el("div", { class: "verdict warn" },
      el("strong", { text: "Refused: nothing meets all of your constraints" }),
      el("span", { text: refusal.reason }),
      near ? el("span", { text: `Closest: ${near.config || "one candidate"} breaks ${near.breaks.join(", ")}.` }) : null,
      near && near.would_pass_if && near.would_pass_if.length
        ? el("ul", { class: "plain notes" }, near.would_pass_if.map((t) => el("li", { text: t }))) : null);
  }
  async function constraintsPanel(applied) {
    const d = await api(`/api/projects/${served.project.id}/constraints`);
    const c = d.constraints, by = d.set_by;
    const pill = (k) => el("span", { class: `pill ${by[k] === "you" ? "active" : "neutral"}`, text: by[k] === "you" ? "set by you" : "default" });
    const num = (key, label, hint, step = "any") => {
      const input = el("input", { class: "field", type: "number", min: "0", step, "aria-label": label,
        placeholder: hint, value: c[key] ?? "" });
      return { key, input, node: el("label", { class: "rt-field" }, el("span", {}, label, " ", pill(key)), input) };
    };
    const nums = [num("max_budget_usd_per_month", "Monthly budget, USD", "no limit"),
      num("slo_ttft_ms", "Time to first token, ms", "default"), num("slo_tpot_ms", "Time per output token, ms", "default"),
      num("min_throughput_rps", "Minimum throughput, requests/s", "no limit")];
    const gpuBoxes = d.gpus.map((g) => {
      const box = el("input", { type: "checkbox", value: g, checked: c.allowed_gpus.includes(g) ? true : null });
      return { g, box, node: el("label", { class: "chip" }, box, ` ${g}`) };
    });
    const list = (key, label) => {
      const input = el("input", { class: "field", type: "text", "aria-label": label, placeholder: "any, e.g. aws, gcp",
        value: (c[key] || []).join(", ") });
      return { key, input, node: el("label", { class: "rt-field" }, el("span", {}, label, " ", pill(key)), input) };
    };
    const lists = [list("allowed_providers", "Only these providers"), list("excluded_providers", "Never these providers")];
    const objective = el("select", { class: "field", "aria-label": "Objective" }, d.objectives.map((o) =>
      el("option", { value: o, selected: o === c.objective ? true : null,
        text: o === "cost" ? "Cheapest that meets every limit" : "Fastest that meets every limit" })));
    const body = () => {
      const out = {};
      for (const { key, input } of nums) out[key] = input.value === "" ? null : Number(input.value);
      const chosen = gpuBoxes.filter((x) => x.box.checked).map((x) => x.g);
      out.allowed_gpus = chosen.length ? chosen : null;
      for (const { key, input } of lists) {
        const v = input.value.split(",").map((x) => x.trim()).filter(Boolean);
        out[key] = v.length ? v : null;
      }
      out.objective = objective.value === "cost" ? null : objective.value;
      return out;
    };
    const save = async (payload, done) => {
      try { await api(`/api/projects/${served.project.id}/constraints`, { method: "PUT", body: JSON.stringify(payload) }); toast(done); renderPhases(); }
      catch (err) { toast(err.message); }
    };
    const changed = applied && !sameConstraints(applied, c);
    const anySet = Object.values(by).includes("you");
    return el("details", { class: "bill section-details constraints-panel", open: changed || null },
      el("summary", {}, chevron(), el("span", { text: anySet ? "Your constraints" : "Your constraints · defaults" })),
      el("p", { class: "phase-note", text: "No option that breaks one is recommended. Leave a field blank for the default, then run the phase again." }),
      changed ? el("p", { class: "callout warn", text: "You've changed your constraints since this plan was produced. Run Registered again to judge against the new ones." }) : null,
      el("div", { class: "rt-controls" }, nums.map((n) => n.node)),
      el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: `Allowed GPUs · ${by.allowed_gpus === "you" ? `${c.allowed_gpus.length} chosen` : "any"}` })),
        el("div", { class: "chips" }, gpuBoxes.map((x) => x.node))),
      el("div", { class: "rt-controls" }, lists.map((n) => n.node),
        el("label", { class: "rt-field" }, el("span", {}, "Objective ", pill("objective")), objective)),
      el("div", { class: "rt-controls" },
        el("button", { class: "button small", type: "button", onclick: () => save(body(), "Constraints saved. Run Registered again to apply them.") }, "Save constraints"),
        anySet ? el("button", { class: "button small", type: "button",
          onclick: () => save(Object.fromEntries(CONSTRAINT_KEYS.map((k) => [k, null])), "Constraints reset to defaults.") }, "Reset to defaults") : null));
  }

  // Stage 6 doesn't edit the constraints: it judges against the ones Stage 5 registered, and says which they are.
  function constraintsSummary(applied, set_by, resultApplied) {
    const by = set_by || {}, a = applied || {};
    const mine = (k) => by[k] === "you";
    const parts = [];
    if (a.max_budget_usd_per_month != null) parts.push(`budget ${usd(a.max_budget_usd_per_month)}/month`);
    if (a.slo_ttft_ms != null) parts.push(`first token ≤ ${a.slo_ttft_ms} ms${mine("slo_ttft_ms") ? "" : " (default)"}`);
    if (a.slo_tpot_ms != null) parts.push(`per token ≤ ${a.slo_tpot_ms} ms${mine("slo_tpot_ms") ? "" : " (default)"}`);
    if (a.min_throughput_rps != null) parts.push(`at least ${a.min_throughput_rps} requests/s`);
    if ((a.allowed_gpus || []).length) parts.push(`only ${a.allowed_gpus.join(", ")}`);
    if ((a.allowed_providers || []).length) parts.push(`only providers ${a.allowed_providers.join(", ")}`);
    if ((a.excluded_providers || []).length) parts.push(`never ${a.excluded_providers.join(", ")}`);
    parts.push(a.objective === "latency" ? "fastest that meets them" : "cheapest that meets them");
    const differs = resultApplied && !sameConstraints(resultApplied, a);
    return el("div", { class: "constraints-summary" },
      el("p", { class: "phase-note" }, el("strong", { text: "Judged against your constraints: " }), parts.join(" · "), ". "),
      differs ? el("p", { class: "callout warn", text: "Registration's constraints have changed since this simulation ran. Run Simulated again to judge against them." }) : null,
      el("button", { class: "button small", type: "button", onclick: () => { phases.selected = 5; syncHash(); renderPhases(); } },
        "Change constraints in Registration"));
  }


  // --- Stage 7: Canary ------------------------------------------------------------------------------------------
  // Orbis never deploys. It emits the manifest, the customer runs shadow or weighted traffic and uploads what they
  // measured, and the prediction is graded against it. The calibrated tier is earned here and nowhere else.
  const CANARY_KINDS = [["canary_requests", "Canary requests (JSONL, one row per request, both arms)"],
    ["canary_bill", "Canary bill (JSON: the real infrastructure cost per period)"]];
  const num = (v, d = 1) => (typeof v === "number" && Number.isFinite(v) ? v.toFixed(d) : "n/a");
  const pct = (v, d = 0) => (typeof v === "number" && Number.isFinite(v) ? `${(v * 100).toFixed(d)}%` : "n/a");
  const tierName = { T0_prior: "T0 prior", T1_profiled: "T1 profiled", T2_calibrated: "T2 calibrated" };
  function tierLine(t, uncalibrated = "Not calibrated: the prediction hasn't been graded against enough held-out measurements. The reasons are below.") {
    if (!t || !t.earned) return null;
    const stands = t.now === t.earned;
    return el("div", { class: `verdict ${t.now === "T2_calibrated" ? "good" : "warn"}` },
      el("strong", { text: `Confidence: ${tierName[t.now] || t.now}${stands ? "" : ` (earned ${tierName[t.earned] || t.earned})`}` }),
      t.invalidated ? el("span", { text: `Taken back by the drift watch: ${t.invalidated.reason}. Run a new canary to earn it again.` })
        : el("span", { text: t.earned === "T2_calibrated" ? "The prediction was graded against measured traffic it wasn't calibrated on."
          : uncalibrated }));
  }
  function copyBox(label, text) {
    const pre = el("pre", { class: "code-block", text });
    return el("div", { class: "copy-box" }, el("div", { class: "rt-controls" }, el("strong", { text: label }),
      el("button", { class: "button small", type: "button", onclick: async () => {
        try { await navigator.clipboard.writeText(text); toast("Copied."); } catch { toast("Select the text and copy it."); }
      } }, "Copy")), pre);
  }
  function manifestView(m) {
    const out = [el("ul", { class: "plain notes" }, m.notes.map((n) => el("li", { text: n })))];
    if (m.kind === "hardware") out.push(copyBox("vLLM command", m.vllm_command), copyBox("Helm values", m.helm_values_yaml));
    out.push(el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: "LiteLLM router config, one per rollout step (frontier holdout kept throughout)" })),
      ...m.litellm_steps.map((st) => copyBox(`${st.weight_pct}% to the canary, ${100 - st.weight_pct}% holdout`, st.yaml))));
    return out;
  }
  const byMetric = (rowsP, bucket, key) => {
    const v = rowsP.filter((r) => r.bucket === bucket && r.predicted[key] != null && r.measured[key] != null);
    if (!v.length) return [null, null];
    const med = (a) => { const x = [...a].sort((p, q) => p - q); return x[Math.floor(x.length / 2)]; };
    return [med(v.map((r) => r.predicted[key])), med(v.map((r) => r.measured[key]))];
  };
  function calibrationView(cal) {
    if (!cal.engine) return el("p", { class: "callout warn", text: (cal.reasons || [])[0] || "Nothing was graded." });
    const g = cal.graded, th = cal.thresholds;
    const rows = cal.constrained.map((m) => {
      const x = g.metrics[m];
      return [m.replace("_p90", " p90").replace("ttft", "TTFT").replace("tpot", "TPOT"),
        `${x.heldout_pairs} of ${th.min_heldout_pairs}`,
        x.coverage != null ? `${pct(x.coverage)} of ${pct(th.nominal_coverage)}` : "n/a",
        x.mape != null ? `${pct(x.mape, 1)} (limit ${pct(th.max_mape)})` : "n/a",
        x.decision_agreement != null ? pct(x.decision_agreement) : "n/a"];
    });
    const buckets = g.by_bucket.map((b) => {
      const [pt, mt] = byMetric(cal.pair_rows, b.bucket, "ttft_p90");
      const [pp, mp] = byMetric(cal.pair_rows, b.bucket, "tpot_p90");
      return [`${b.bucket + 1}`, b.role, `${num(b.load_rps, 3)} req/s${b.load_fraction_of_capacity != null ? ` (${pct(b.load_fraction_of_capacity)} of capacity)` : ""}`,
        String(b.windows), `${num(pt, 0)} → ${num(mt, 0)} ms`, b.ttft_p90_mape != null ? pct(b.ttft_p90_mape, 1) : "n/a",
        `${num(pp, 1)} → ${num(mp, 1)} ms`, b.tpot_p90_mape != null ? pct(b.tpot_p90_mape, 1) : "n/a"];
    });
    return el("div", {},
      el("p", { class: "phase-note", text: `Predicted by ${cal.engine} (${cal.vidur_model} on ${cal.vidur_device}, ${cal.requests_per_prediction} requests per load bucket) at the load each window actually saw; ${cal.pairs} window(s) in ${g.buckets} load bucket(s). Whole buckets are held out; the interval comes from the others.` }),
      table(["Metric", "Held-out pairs", "Coverage of the 90% interval", "Held-out error (MAPE)", "SLO call matched"], rows),
      el("h5", { class: "result-title", text: "Predicted → measured, by load (never pooled)" }),
      table(["Bucket", "Role", "Load", "Windows", "TTFT p90", "Error", "TPOT p90", "Error"], buckets),
      (cal.reasons || []).length ? el("div", { class: "callout warn" }, el("strong", { text: "Why not T2: " }),
        el("ul", { class: "plain notes" }, cal.reasons.map((r) => el("li", { text: r })))) : null);
  }
  function savingsView(sv) {
    if (!sv || !sv.available) return el("p", { class: "callout warn", text: (sv && sv.reason) || "No saving statement." });
    const lines = sv.periods.filter((p) => !p.skipped).map((p) => [p.start.slice(0, 10), String(p.canary_requests), usd(p.baseline_usd), usd(p.infra_usd),
      usd(p.residual_api_usd + p.ops_usd), el("strong", { text: usd(p.saving_usd) })]);
    return el("div", {},
      el("div", { class: "rt-stats" },
        el("div", { class: "rt-stat" }, el("span", { class: "rt-label", text: "Measured saving" }), el("span", { class: "num rt-value", text: sv.mean_saving_usd_per_month != null ? `${usd(sv.mean_saving_usd_per_month)}/month` : "n/a" }), el("span", { class: "rt-sub", text: `over ${sv.counted_periods} bill period(s), at the canary's share of traffic` })),
        el("div", { class: "rt-stat accent" }, el("span", { class: "rt-label", text: "Billable floor" }), el("span", { class: "num rt-value", text: sv.floor_usd_per_month != null ? `${usd(sv.floor_usd_per_month)}/month` : "none yet" }), el("span", { class: "rt-sub", text: sv.floor_basis || sv.floor_reason }))),
      table(["Period", "Canary requests", "Counterfactual (API)", "Real bill", "Fallback + ops", "Saving"], lines),
      el("p", { class: "phase-note", text: `${sv.basis}. Rates: ${sv.rates.model} at $${sv.rates.input_usd_per_mtok}/M in, $${sv.rates.output_usd_per_mtok}/M out, from the lock's pinned snapshot.` }));
  }
  async function canaryResults(byStage) {
    const running = runningPanel(byStage.canaried, "Grading the prediction against your measurements. Vidur re-runs once per load level.");
    const d = await api(`/api/projects/${served.project.id}/canary`);
    const job = await lastJob(byStage.canaried);
    const r = d.result;
    const have = (k) => (d.evidence[k] || []).length > 0;
    const step = (n, done, text) => el("li", { class: done ? "step-done" : "" }, el("span", { class: `pill ${done ? "good" : "neutral"}`, text: done ? "done" : String(n) }), ` ${text}`);
    const out = [running, staleBanner(d.freshness), tierLine(d.tier),
      section("How a canary works",
        el("ol", { class: "plain notes" },
          step(1, !!r, "Run Canaried. Orbis writes the manifest for what you registered. It never applies it."),
          step(2, r && r.status === "measured", "You apply it, run shadow or weighted traffic with the frontier API kept as a holdout, and upload what you measured."),
          step(3, r && r.status === "measured", "Run Canaried again: the prediction is graded, the tier is decided and the saving is written line by line.")))];
    if (r) out.push(section("Manifest", ...manifestView(r.manifest)));
    const windowS = el("input", { class: "field", type: "number", min: "60", max: "86400", step: "60",
      value: (r && r.window_s) || 900, "aria-label": "Window length in seconds" });
    const canRunCanary = byStage.canaried && byStage.canaried.can_start;
    out.push(section("Window length",
      el("p", { class: "phase-note", text: "Each window is one predicted-versus-measured comparison, and needs at least 50 successful requests. Use the window your trace was made for (the trace helper prints it); shorter windows give more comparisons in less time, with noisier p90s. T2 needs at least 20 held-out windows." }),
      el("div", { class: "rt-controls" }, el("label", { class: "rt-field" }, el("span", { text: "Window length (seconds)" }), windowS),
        el("button", { class: "button small", type: "button", disabled: !canRunCanary, title: canRunCanary ? null : "Canaried can start once Simulated is current",
          onclick: async () => { await startStage(byStage.canaried, { window_s: Number(windowS.value) }); } }, "Run with this window"))));
    out.push(uploader(CANARY_KINDS, "Per-request measurements for both arms, and the real infrastructure bill. " +
      "Rows: ts, arm (canary | holdout), input_tokens, output_tokens, e2e_ms, ttft_ms, status, weight_pct, fallback."));
    out.push(await evidenceList(CANARY_KINDS.map(([k]) => k)));
    if (!r) return [...out.filter(Boolean), pipelineLog(job)];
    if (r.status === "awaiting_measurements") {
      out.push(el("p", { class: "callout", text: `${r.message} ${have("canary_requests") ? "" : "No measurements are uploaded yet."}` }));
      return [...out.filter(Boolean), pipelineLog(job)];
    }
    const a = r.arms, cm = a.canary.metrics || {}, hm = a.holdout.metrics || {};
    const armRow = (name, x, m) => [name, big(x.requests), `${x.errors} (${pct(x.requests ? x.errors / x.requests : 0, 1)})`, big(x.input_tokens + x.output_tokens),
      m.ttft_p90 != null ? `${num(m.ttft_p90, 0)} ms` : "n/a", m.tpot_p90 != null ? `${num(m.tpot_p90, 1)} ms` : "n/a", m.e2e_p90 != null ? `${num(m.e2e_p90 / 1000, 2)} s` : "n/a"];
    out.push(section("What was measured", table(["Arm", "Requests", "Errors", "Tokens", "TTFT p90", "TPOT p90", "End to end p90"],
      [armRow("Canary (self-hosted)", a.canary, cm), armRow("Holdout (frontier API)", a.holdout, hm)]),
      el("p", { class: "phase-note", text: `${r.windows.count} window(s) of ${r.window_s / 60} minutes had enough requests${r.windows.dropped.too_few_requests ? `; ${r.windows.dropped.too_few_requests} were too sparse and dropped` : ""}. Latency is over successful requests; errors are counted, not averaged in.` })));
    if (r.rollout.length) out.push(section("Rollout: is each step safe to widen?", table(["Weight", "Requests", "Errors (canary vs holdout)", "TTFT p90", "TPOT p90", "Call"],
      r.rollout.map((s2) => [`${s2.weight_pct}%`, big(s2.requests), `${s2.errors}/${s2.requests} vs ${s2.holdout_errors}/${s2.holdout_requests}`,
        s2.metrics.ttft_p90 != null ? `${num(s2.metrics.ttft_p90, 0)} ms` : "n/a", s2.metrics.tpot_p90 != null ? `${num(s2.metrics.tpot_p90, 1)} ms` : "n/a",
        el("span", { class: `pill ${s2.call === "go" ? "good" : "critical"}`, title: s2.reasons.join("; "), text: s2.call })]))));
    out.push(section("Predicted against measured", calibrationView(r.calibration)));
    out.push(section("Against your constraints", constraintChecks(r.constraint_checks, "Measured by the canary")));
    out.push(section("Verified savings", savingsView(r.savings)));
    out.push(el("ul", { class: "plain notes" }, r.limits.map((l) => el("li", { text: l }))));
    return [...out.filter(Boolean), pipelineLog(job)];
  }

  // --- Stage 8: Drift watch -----------------------------------------------------------------------------------------
  // Decision monitoring, not observability: it speaks only when the decision would change.
  const SEVERITY = { critical: "critical", warn: "warn", info: "neutral" };
  const CHECK_STATUS = { checked: ["good", "checked"], no_new_data: ["neutral", "no new traffic"], insufficient_data: ["warn", "too little data"], failed: ["critical", "failed"] };
  function signalRows(signals) {
    return signals.map((s2) => {
      if (!s2.assessable) return [s2.label, "–", "–", "–", el("span", { class: "pill neutral", title: s2.why, text: "not assessable" })];
      const detail = s2.median_before != null ? ` (median ${num(s2.median_before, 0)} → ${num(s2.median_after, 0)})`
        : s2.level_change != null ? ` (${(s2.level_change * 100).toFixed(0)}% per day)` : "";
      return [el("span", { title: s2.method || null, text: s2.label + detail }), num(s2.effect, 3), num(s2.floor, 3), s2.ratio != null ? `${num(s2.ratio, 1)}×` : "n/a",
        el("span", { class: `pill ${s2.material ? "critical" : "good"}`, text: s2.material ? "beats the noise" : "within noise" })];
    });
  }
  function decisionView(dec) {
    if (!dec) return null;
    const w = dec.would_change;
    const row = (label, changed, text) => [label, el("span", { class: `pill ${changed ? "critical" : "good"}`, text: changed ? "would change" : "unchanged" }), text];
    const rec = dec.recommendation;
    const rows = [
      row("Recommended configuration", w.recommendation, rec ? `${rec.before_label} → ${rec.now_label}` : "a managed endpoint has no configuration to change"),
      row("Latency and capacity", w.slo_or_capacity, !dec.capacity ? "measured by the probe"
        : dec.slo && dec.slo.cannot_serve ? `deployed ${dec.capacity.deployed_replicas} replica(s); they can't serve the new request sizes`
        : `deployed ${dec.capacity.deployed_replicas} replica(s); the new peak needs ${dec.capacity.needed_replicas_at_new_peak ?? "n/a"}`),
      row("Cost", w.cost, dec.cost.now_usd_per_month == null ? "can't be priced: the deployed configuration can't serve the new request sizes"
        : `${usd(dec.cost.before_usd_per_month)} → ${usd(dec.cost.now_usd_per_month)} a month (${dec.cost.change_pct != null ? `${dec.cost.change_pct >= 0 ? "+" : ""}${dec.cost.change_pct.toFixed(0)}%` : "n/a"}; threshold ${dec.cost.threshold_pct}%)`),
      row("Your constraints", w.constraints, dec.constraints && dec.constraints.newly_broken.length ? `newly broken: ${dec.constraints.newly_broken.join(", ")}` : "none newly broken")];
    return el("div", {}, table(["Would the decision change?", "", "On the new traffic"], rows),
      dec.reasons.length ? el("ul", { class: "plain notes" }, dec.reasons.map((x) => el("li", { text: x }))) : null,
      el("p", { class: "phase-note", text: `New traffic: ${dec.traffic_basis}. The same roofline Stage 5 prices with (T0): it asks whether the answer differs, not what the latency will be.` }));
  }
  async function monitoringResults(byStage) {
    const running = runningPanel(byStage.monitored, "Setting up the watch and running its first check…");
    const d = await api(`/api/projects/${served.project.id}/monitoring`);
    const job = await lastJob(byStage.monitored);
    const m = d.monitor;
    const out = [running, staleBanner(d.freshness), tierLine(d.tier, "Not calibrated: run a canary and read its reasons to earn the calibrated tier. Drift can only take it back once earned.")];
    const interval = el("input", { class: "field", type: "number", min: "0.25", step: "any", value: m ? m.interval_hours : d.defaults.interval_hours, "aria-label": "Check every (hours)" });
    const costPct = el("input", { class: "field", type: "number", min: "1", max: "100", step: "any", value: m ? m.cost_alert_pct : d.defaults.cost_alert_pct, "aria-label": "Cost alert threshold (percent)" });
    const canStart = byStage.monitored && byStage.monitored.can_start;
    const settings = el("div", { class: "rt-controls" },
      el("label", { class: "rt-field" }, el("span", { text: "Check every (hours)" }), interval),
      el("label", { class: "rt-field" }, el("span", { text: "Alert when cost moves more than (%)" }), costPct),
      m ? el("button", { class: "button small", type: "button", onclick: async () => {
        try { await api(`/api/projects/${served.project.id}/monitoring`, { method: "PUT", body: JSON.stringify({ interval_hours: Number(interval.value), cost_alert_pct: Number(costPct.value) }) }); toast("Saved."); renderPhases(); }
        catch (err) { toast(err.message); }
      } }, "Save settings")
        : el("button", { class: "button", type: "button", disabled: !canStart, title: canStart ? null : "Drift watch starts once Canaried is current",
          onclick: async () => { await startStage(byStage.monitored, { interval_hours: Number(interval.value), cost_alert_pct: Number(costPct.value) }); } }, "Start watching"));
    if (!m) {
      out.push(section("Start the watch", el("p", { class: "phase-note", text: "Baselined on the traffic the decision was made on. After each check Orbis re-runs the cheap simulator on the new traffic and speaks only if the recommendation, the SLO or the cost would change. Upload new gateway logs or usage exports as traffic accrues." }), settings));
      out.push(el("ul", { class: "plain notes" }, d.limits.map((l) => el("li", { text: l }))));
      return [...out.filter(Boolean), pipelineLog(job)];
    }
    const onOff = el("button", { class: "button small", type: "button", onclick: async () => {
      try { await api(`/api/projects/${served.project.id}/monitoring`, { method: "PUT", body: JSON.stringify({ enabled: !m.enabled }) }); renderPhases(); } catch (err) { toast(err.message); }
    } }, m.enabled ? "Switch off" : "Switch on");
    const now = el("button", { class: "button small", type: "button", disabled: !m.enabled, onclick: async () => {
      try { await api(`/api/projects/${served.project.id}/monitoring/check`, { method: "POST" }); toast("Checking now…"); setTimeout(renderPhases, 2500); } catch (err) { toast(err.message); }
    } }, "Check now");
    out.push(section("The watch",
      el("div", { class: "rt-stats" },
        el("div", { class: "rt-stat" }, el("span", { class: "rt-label", text: "Status" }), el("span", { class: "num rt-value", text: m.enabled ? "Watching" : "Off" }), el("span", { class: "rt-sub", text: `every ${m.interval_hours} h` })),
        el("div", { class: "rt-stat" }, el("span", { class: "rt-label", text: "Last check" }), el("span", { class: "num rt-value", text: m.last_checked_at ? formatDate(m.last_checked_at) : "never" }), el("span", { class: "rt-sub", text: m.next_check_at ? `next ${formatDate(m.next_check_at)}` : "" })),
        el("div", { class: "rt-stat" }, el("span", { class: "rt-label", text: "Calibration" }), el("span", { class: "num rt-value", text: m.calibration_valid ? "Standing" : "Taken back" }), el("span", { class: "rt-sub", text: m.invalidated_reason || "no drift has invalidated it" }))),
      settings, el("div", { class: "rt-controls" }, now, onOff),
      el("p", { class: "phase-note", text: d.webhook ? "New alerts are also posted to your webhook." : "Alerts stay in the app (set ORBIS_ALERT_WEBHOOK_URL to also post them to Slack or a webhook)." })));
    // alerts first: they're what the person came for
    const open = d.alerts.filter((a) => !a.acknowledged_at), done = d.alerts.filter((a) => a.acknowledged_at);
    const alertCard = (a) => el("article", { class: `option alert-${a.severity}` },
      el("div", { class: "option-top" }, el("div", { class: "option-title" },
        el("span", { class: `pill ${SEVERITY[a.severity] || "neutral"}`, text: a.severity }), el("span", { class: "option-name", text: a.title }),
        el("span", { class: "option-how", text: `${formatDate(a.created_at)} · ${a.kind.replaceAll("_", " ")}` }))),
      el("p", { text: a.message }),
      el("div", { class: "rt-controls" },
        a.redecide_stage && byStage[a.redecide_stage] ? el("button", { class: "button small", type: "button", disabled: !byStage[a.redecide_stage].can_start,
          onclick: async () => { await startStage(byStage[a.redecide_stage]); } }, `Re-decide: run ${byStage[a.redecide_stage].label}`) : null,
        a.acknowledged_at ? el("span", { class: "seen", text: `acknowledged ${formatDate(a.acknowledged_at)}` })
          : el("button", { class: "button small", type: "button", onclick: async () => {
            try { await api(`/api/projects/${served.project.id}/monitoring/alerts/${a.id}/ack`, { method: "POST" }); renderPhases(); } catch (err) { toast(err.message); }
          } }, "Acknowledge"),
        a.delivery_error ? el("span", { class: "seen", text: `webhook failed: ${a.delivery_error}` }) : null));
    out.push(section(open.length ? `Alerts (${open.length} open)` : "Alerts",
      open.length ? open.map(alertCard) : el("p", { class: "callout", text: "Nothing needs your attention: no alert is open." }),
      done.length ? el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: `Acknowledged (${done.length})` })), ...done.map(alertCard)) : null));
    const L = d.latest;
    if (L) {
      const [cls, word] = CHECK_STATUS[L.status] || ["neutral", L.status];
      const verdict = L.material && L.decision_changes ? ["warn", "The traffic moved and the decision would change."]
        : L.material ? ["", "The traffic moved, but nothing you decided would change."] : ["good", L.status === "checked" ? "The traffic is within the noise of the baseline." : "Nothing to compare yet."];
      out.push(section("Latest check",
        el("div", { class: `verdict ${verdict[0]}` }, el("strong", { text: verdict[1] }), el("span", { class: "seen", text: `${formatDate(L.checked_at)} · compared as ${L.summary.basis}${L.summary.new_evidence.files.length ? ` · ${L.summary.new_evidence.records} new record(s) from ${L.summary.new_evidence.files.length} file(s)` : ""}` })),
        L.report ? table(["Signal", "Effect", "Noise floor", "× floor", ""], signalRows(L.report.signals)) : el("p", { class: "callout", text: "No new traffic since the baseline: upload gateway logs or a usage export to compare." }),
        L.report ? el("p", { class: "phase-note", text: "Each floor is the largest the same statistic reached between random halves (or resamples) of the baseline: the noise this customer's own traffic makes. Only request sizes together, the request rate and burstiness can trigger; the single-length views say what moved." }) : null,
        decisionView(L.decision),
        L.exogenous && L.exogenous.available && L.exogenous.cost_now != null ? el("p", { class: "phase-note", text: `Prices: the registered configuration costs ${usd(L.exogenous.cost_then)} → ${usd(L.exogenous.cost_now)} a month at today's snapshots (${L.exogenous.price_change_pct != null ? `${L.exogenous.price_change_pct >= 0 ? "+" : ""}${L.exogenous.price_change_pct.toFixed(0)}%` : "n/a"}).` }) : null));
    }
    if (d.checks.length) out.push(el("details", { class: "bill subtle" }, el("summary", {}, chevron(), el("span", { text: `Check history (${d.checks.length})` })),
      table(["When", "Result", "Moved", "Decision", "New alerts"], d.checks.map((c) => {
        const [k, w2] = CHECK_STATUS[c.status] || ["neutral", c.status];
        return [formatDate(c.checked_at), el("span", { class: `pill ${k}`, title: c.summary.error || null, text: w2 }), c.material ? "yes" : "no", c.decision_changes ? "would change" : "same", (c.summary.alerts || []).join(", ") || "–"];
      }))));
    out.push(uploader(TRAFFIC_KINDS, "New traffic since the baseline: gateway logs or a usage export. The next check compares it with the baseline (Check now to see it straight away). Remove a file to take it out of the comparison."));
    out.push(await evidenceList(TRAFFIC_KINDS.map(([k]) => k)));
    out.push(el("ul", { class: "plain notes" }, d.limits.map((l) => el("li", { text: l }))));
    return [...out.filter(Boolean), pipelineLog(job)];
  }

  const routingStates = new Map();  // workload -> { model, share }: the routing view's choices
  // The GPU configuration last estimated/run in Stage 5, so the header's generic "Run again" button doesn't
  // silently drop it -- but only while it's for the SAME locked candidate; a new lock invalidates it (a config
  // chosen for one model/GPU means nothing against a different, possibly managed-endpoint, decision).
  const pendingConfig = { registered: null, for: null, simulated: null, simulatedFor: null };
  async function shortlistResults(byStage) {
    const [{ shortlist, freshness }, { lock }, checks] = await Promise.all([
      api(`/api/projects/${served.project.id}/shortlist`), api(`/api/projects/${served.project.id}/lock`),
      api(`/api/projects/${served.project.id}/quality-checks`)]);
    const out = [];
    if (lock) {
      const d = lock.record.decision;
      const lockClass = !lock.verified ? "critical" : lock.freshness && lock.freshness.stale ? "warn" : "good";
      out.push(el("div", { class: `verdict ${lockClass}` },
        el("strong", { text: (lock.verified ? "Locked, signature verifies" : "Locked, but the signature does NOT verify") +
          (lock.freshness && lock.freshness.stale ? " · stale, the shortlist changed after this lock" : "") }),
        el("span", { text: `${optionTitle(d)}: ${d.model} on ${d.provider}, ${range(d.cost_usd_per_month.total)} / month` }),
        el("span", { class: "seen id", text: `Locked ${formatDate(lock.record.locked_at)} · HMAC-SHA256 ${lock.signature.slice(0, 16)}…` })));
    }
    if (!shortlist) return out;
    out.push(staleBanner(freshness));
    if (shortlist.gate && shortlist.gate.override_reason) out.push(el("p", { class: "callout warn",
      text: `Run past the breakeven gate, which said ${shortlist.gate.roi_verdict}. Reason given: ${shortlist.gate.override_reason}` }));
    const canLock = byStage.locked && byStage.locked.can_start;
    out.push(await hostingPanel(byStage));
    out.push(qualityCheckPanel(shortlist, checks));
    for (const g of shortlist.groups) { out.push(optionGroup(g, canLock, byStage)); out.push(taskPanel(g)); out.push(routingPanel(g)); out.push(flipPanel(g)); }
    if ((shortlist.notes || []).length) out.push(el("ul", { class: "plain notes" }, shortlist.notes.map((n) => el("li", { text: plain(n) }))));
    return out;
  }

  // Which models suit the task this workload does, and where each option is strong or weak.
  function taskPanel(g) {
    const t = g.task;
    if (!t) return el("div");
    const pct = (p) => (typeof p !== "number" ? null : p < 0.5 ? `bottom ${Math.max(1, Math.round(p * 100) || 1)}%` : `top ${Math.max(1, Math.round((1 - p) * 100))}%`);
    const rows = t.suggestions.map((s) => [
      s.label,
      s.models.length ? s.models.map((m) => [el("span", { translate: "no", text: m.model }), pct(m.percentile) ? ` (${pct(m.percentile)})` : "", " "]).flat()
        : "no option on this shortlist is measured for it",
      pct(s.today_percentile) ? `${g.frontier_model}: ${pct(s.today_percentile)}` : "–"]);
    return el("details", { class: "bill section-details" },
      el("summary", {}, chevron(), el("span", { text: "Best models for this workload" })),
      el("p", { class: "phase-note", text: `${t.why}.` }),
      table(["Use case", "Best on this shortlist", "What you run today"], rows),
      el("p", { class: "phase-note", text: `${t.caveat} "Top N%" is the share of tracked models that score higher.` }));
  }
  // Smart routing: a cascade that sends the easy share of requests to a cheap model and keeps the rest on today's.
  // Everything shown comes from the server's plan: measured sizes, benchmark parity, priced sources. Nothing is a fixed grid.
  function routingPanel(g) {
    const r = g.routing;
    if (!r) return el("div");
    const head = el("summary", {}, chevron(), el("span", { text: "Smart routing: easy requests to a cheaper model" }));
    if (!r.available) {
      return el("details", { class: "bill section-details" }, head,
        el("p", { class: "callout warn", text: `No routing plan: ${r.reason}.` }),
        r.instead ? el("div", { class: "rt-stats" },
          el("div", { class: "rt-stat" }, el("span", { class: "rt-label", text: "Today" }), el("span", { class: "num rt-value", text: usd(r.today_usd_per_month) }), el("span", { class: "rt-sub", text: "per month" })),
          el("div", { class: "rt-stat good" }, el("span", { class: "rt-label", text: "Switch everything to the cheapest option" }), el("span", { class: "num rt-value", text: usd(r.best_single_usd_per_month) }),
            el("span", { class: "rt-sub", text: `saves ${usd(r.today_usd_per_month - r.best_single_usd_per_month)} per month` }))) : null,
        r.instead ? el("p", { class: "phase-note", text: r.instead }) : null,
        (r.skipped || []).length ? el("ul", { class: "plain notes" }, r.skipped.map((n) => el("li", { text: n }))) : null);
    }
    const state = routingStates.get(g.workload) || routingStates.set(g.workload, { model: r.recommended, pct: null }).get(g.workload);
    const body = el("div", { class: "rt" });
    const draw = () => {
      const opt = r.options.find((o) => o.model === state.model) || r.options[0];
      if (state.pct === null || state.pct > opt.parity.max_share_pct || state.model !== opt.model) state.pct = opt.recommended_pct;
      state.model = opt.model;
      const step = opt.curve.find((s) => s.pct === state.pct) || opt.curve[opt.curve.length - 1];
      const pct = step.pct;
      const stat = (label, value, sub, cls = "") => el("div", { class: `rt-stat ${cls}` },
        el("span", { class: "rt-label", text: label }), el("span", { class: "num rt-value", text: value }), el("span", { class: "rt-sub", text: sub }));
      const worse = r.best_single_usd_per_month !== null && step.total_usd > r.best_single_usd_per_month;
      const slider = el("input", { class: "rt-slider", type: "range", min: String(opt.curve[0].pct), max: String(opt.curve[opt.curve.length - 1].pct), step: "1",
        value: String(pct), "aria-label": "Share of requests sent to the cheap model",
        oninput: (e) => { state.pct = Number(e.target.value); draw(); } });
      const tone = ["better", "on_par"].includes(opt.verdict) ? "good" : opt.verdict === "mixed" ? "warn" : "critical";
      const evidence = [...r.evidence.map((e) => [e.what, e.value, e.source]),
        ["Cheap model's price", `${opt.model} on ${opt.provider}: $${opt.price.input_usd_per_mtok} in / $${opt.price.output_usd_per_mtok} out per M tokens`,
          `${opt.price.source}, snapshot ${opt.price.snapshot_id}, read ${opt.price.retrieved_at}`],
        ["Most that can move", `${opt.parity.max_share_pct}% of requests`, `${opt.model} matches or beats today's model on ${opt.parity.matching} of ${opt.parity.counted} counted benchmarks; ${opt.parity.basis}${opt.quality_sources.length ? ` (${opt.quality_sources.join("; ")})` : ""}`],
        ["Cheap share", `${pct}% of requests = ${(step.token_share * 100).toFixed(1)}% of input tokens`, "integrated from the fitted size distribution; output tokens assumed independent of input size"],
        ["Cheap model cost", usd(step.easy_usd), "cheap share of tokens x the cheap model's price, plus ops"],
        ["Cost left on today's model", usd(step.hard_usd), "today's cost x (1 - the cheap share's cost at today's prices)"],
        ["Saving", `${usd(step.saving_usd)} (${step.saving_pct}%)`, `today ${usd(r.today_usd_per_month)} - routed ${usd(step.total_usd)}`]];
      body.replaceChildren(...[
        el("div", { class: "rt-controls" },
          el("label", { class: "rt-field" }, el("span", { text: "Cheap model" }),
            el("select", { class: "field", "aria-label": "Cheap model", onchange: (e) => { state.model = e.target.value; state.pct = null; draw(); } },
              r.options.map((o) => el("option", { value: o.model, text: `${o.model} · ${o.provider}`, selected: o.model === opt.model ? true : null })))),
          el("div", { class: "rt-field rt-grow" }, el("span", { text: `Requests sent to it: ${pct}%${pct === opt.recommended_pct ? " (most the evidence supports)" : ""}` }), slider),
          el("span", { class: `pill ${tone}`, title: opt.quality_summary || "", text: `matches today's on ${opt.parity.matching} of ${opt.parity.counted} benchmarks` })),
        routingCurve(opt, step, r.today_usd_per_month),
        el("div", { class: "rt-bar", role: "img", "aria-label": `${pct}% of requests to ${opt.model}, ${100 - pct}% stay on ${r.hard_model}` },
          el("div", { class: "rt-seg easy", style: `flex:${pct}` }, el("span", { text: `${pct}% → ${opt.model}` })),
          el("div", { class: "rt-seg hard", style: `flex:${100 - pct}` }, el("span", { text: `${100 - pct}% stay on ${r.hard_model}` }))),
        el("p", { class: "rt-cut", text: `Rule: requests up to about ${step.input_tokens_up_to.toLocaleString()} input tokens go to the cheap model (your median is ${r.request_sizes.input_p50.toLocaleString()}, p95 ${r.request_sizes.input_p95.toLocaleString()}, measured on ${r.request_sizes.n.toLocaleString()} requests). They are ${pct}% of requests but ${(step.token_share * 100).toFixed(1)}% of input tokens.` }),
        el("div", { class: "rt-stats" },
          stat("Today", usd(r.today_usd_per_month), `all on ${r.hard_model}`),
          stat("With routing", usd(step.total_usd), `${usd(step.easy_usd)} cheap + ${usd(step.hard_usd)} ${r.hard_model}`, "accent"),
          stat("You save", usd(step.saving_usd), `${step.saving_pct}% per month`, "good"),
          r.best_single_usd_per_month !== null ? stat("Switch everything to the cheapest option", usd(r.best_single_usd_per_month), "no routing") : null),
        worse ? el("p", { class: "callout", text: "A full switch to the cheapest option costs less than this cascade. Routing is the lower-risk path: your hardest requests stay on the model you trust and only the easy share moves." }) : null,
        benchmarkMatrix(r),
        (r.skipped || []).length ? el("p", { class: "phase-note", text: `Not offered: ${r.skipped.join("; ")}.` }) : null,
        el("details", { class: "bill subtle rt-evidence" },
          el("summary", {}, chevron(), el("span", { text: "Evidence behind this saving" })),
          table(["Input", "Value", "Where it comes from"], evidence)),
        el("p", { class: "phase-note", text: `${r.method} ${r.assumptions.join(" ")} ${r.caveat}` })].filter(Boolean));
    };
    draw();
    return el("details", { class: "bill section-details" }, head,
      el("p", { class: "phase-note", text: "Hard requests stay on today's model; the easy share moves to a cheaper one." }),
      body);
  }
  // What would change the pick: the traffic and price thresholds where a different option becomes the cheapest.
  function flipPanel(g) {
    const f = g.flips;
    if (!f) return el("div");
    const head = el("summary", {}, chevron(), el("span", { text: "What would change the pick" }));
    if (!f.available) return el("details", { class: "bill section-details" }, head, el("p", { class: "phase-note", text: plain(f.reason) || "Not enough to price the what-ifs." }));
    const name = (o) => (o.kind === "frontier_api" ? `staying on ${o.model}` : `${o.model} on ${o.provider}`);
    const rps = (v) => (v >= 10 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v.toPrecision(2));
    const lo = Math.log10(f.horizon[0]), hi = Math.log10(f.horizon[1]);
    const down = f.traffic.find((t) => t.direction === "down"), up = f.traffic.find((t) => t.direction === "up");
    const W = 640, H = 92, padX = 14, y = 40, x = (k) => padX + ((Math.log10(k) - lo) / (hi - lo)) * (W - 2 * padX);
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("class", "fl-ruler"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Your traffic is ${rps(f.current.requests_per_second)} requests per second. ` +
      [down ? `Below ${rps(down.requests_per_second)} requests per second, ${name(down.to)} is cheapest.` : "", up ? `Above ${rps(up.requests_per_second)} requests per second, ${name(up.to)} is cheapest.` : ""].join(" "));
    const add = (tag, attrs, text) => { const n = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); if (text) n.textContent = text; svg.appendChild(n); return n; };
    const segs = [[f.horizon[0], down ? down.factor : null, down ? down.to : null], [down ? down.factor : f.horizon[0], up ? up.factor : f.horizon[1], f.pick], [up ? up.factor : null, f.horizon[1], up ? up.to : null]];
    for (const [a, b, o] of segs) {
      if (a === null || b === null || o === null) continue;
      const isPick = o === f.pick;
      add("rect", { x: x(a), y: y - 11, width: Math.max(x(b) - x(a), 1), height: 22, rx: 6, class: isPick ? "fl-seg pick" : "fl-seg other" });
      if (x(b) - x(a) > 90) { // as much of the name as fits its segment, about 6.5px a character
        const room = Math.floor((x(b) - x(a) - 16) / 6.5), label = name(o);
        add("text", { x: (x(a) + x(b)) / 2, y: y + 4, class: "fl-seg-label", "text-anchor": "middle" }, label.length > room ? `${label.slice(0, room - 1)}…` : label);
      }
    }
    for (const t of f.traffic) {
      add("line", { x1: x(t.factor), x2: x(t.factor), y1: y - 18, y2: y + 18, class: "fl-flip" });
      add("text", { x: x(t.factor), y: y + 36, class: "fl-tick", "text-anchor": "middle" }, `${rps(t.requests_per_second)} req/s`);
    }
    add("line", { x1: x(1), x2: x(1), y1: y - 22, y2: y + 22, class: "fl-now" });
    add("circle", { cx: x(1), cy: y - 22, r: 4, class: "fl-now-dot" });
    add("text", { x: x(1), y: y - 28, class: "fl-now-label", "text-anchor": "middle" }, `you: ${rps(f.current.requests_per_second)} req/s`);
    add("text", { x: padX, y: H - 4, class: "fl-tick" }, `${rps(f.current.requests_per_second * f.horizon[0])}`);
    add("text", { x: W - padX, y: H - 4, class: "fl-tick", "text-anchor": "end" }, `${rps(f.current.requests_per_second * f.horizon[1])} req/s`);
    const lines = [];
    for (const t of f.traffic) lines.push(el("li", {}, el("strong", { text: t.direction === "down" ? "If traffic falls below " : "If traffic rises above " }),
      `${rps(t.requests_per_second)} requests/s (${Math.round(t.requests_per_month).toLocaleString()} a month, ${t.factor < 1 ? `${(t.factor * 100).toPrecision(2)}%` : `${t.factor.toPrecision(3)}×`} of today): ${name(t.to)} becomes the cheapest.`));
    if (!down) lines.push(el("li", { text: `No flip as traffic falls, down to ${f.horizon[0]}× of today.` }));
    if (!up) lines.push(el("li", { text: `No flip as traffic grows, up to ${f.horizon[1].toLocaleString()}× of today.` }));
    for (const p of f.prices) lines.push(el("li", {}, el("strong", { text: p.what === "api_falls" ? `If ${p.model}'s API price falls ${Math.abs(p.change_pct)}%: ` : `If ${p.model} on ${p.provider} gets ${p.change_pct}% more expensive: ` }),
      `${name(p.to)} costs the same.`));
    return el("details", { class: "bill section-details" }, head,
      el("p", { class: "phase-note" }, "Pick today: ", el("strong", { text: `${name(f.pick)} at ${usd(f.pick.cost_usd_per_month)} a month` }), "."),
      el("figure", { class: "fl-fig" }, svg, el("figcaption", { text: "Average requests per second, log scale. The bar shows which option is cheapest at each traffic level." })),
      el("ul", { class: "plain fl-list" }, lines),
      el("p", { class: "phase-note", text: `${f.method} ${f.caveat}` }));
  }
  // Every benchmark, every suggested model beside the model you run today. Counted ones decide the share that can move.
  function benchmarkMatrix(r) {
    const first = r.options.find((o) => (o.benchmarks || []).length);
    if (!first) return null;
    const names = new Map();  // benchmark id -> its row (labels, today's score), from any option that has it
    for (const o of r.options) for (const b of o.benchmarks || []) if (!names.has(b.benchmark)) names.set(b.benchmark, b);
    const head = ["Benchmark", `${r.hard_model} (today)`, ...r.options.map((o) => o.model)];
    const rows = [...names.values()].map((b) => [
      el("span", { class: b.counted ? "bm-counted" : "bm-dim", title: b.counted ? "Counted for this workload" : "Not counted for this workload's use cases" },
        el("strong", { text: b.capability }), el("span", { class: "bm-name", text: ` ${b.name}` })),
      el("span", { class: "num", text: b.today.toFixed(1) }),
      ...r.options.map((o) => {
        const m = (o.benchmarks || []).find((x) => x.benchmark === b.benchmark);
        if (!m) return el("span", { class: "bm-na", title: "Not measured", text: "–" });
        return el("span", { class: `bm-cell ${m.verdict}${m.counted ? "" : " bm-dim"}`, title: `${VERDICT_WORDS[m.verdict] || m.verdict}: ${m.gap > 0 ? "+" : ""}${m.gap} points vs today` },
          el("span", { class: "num", text: m.candidate.toFixed(1) }), el("span", { class: "bm-gap", text: ` ${m.gap > 0 ? "+" : ""}${m.gap}` }));
      })]);
    const counts = ["Counted and matched", "", ...r.options.map((o) => `${o.parity.matching} of ${o.parity.counted}`)];
    return el("details", { class: "bill subtle rt-evidence" },
      el("summary", {}, chevron(), el("span", { text: "Benchmarks beside your current model" })),
      table(head, [...rows, counts.map((c) => el("strong", { text: c }))], "bm-table"),
      el("p", { class: "phase-note", text: "Scores are published results (Epoch AI, BFCL), shown with the gap against your current model. Most are on a 0-100 scale; the overall capability index has its own scale. A gap counts only beyond 2 points or the benchmark's own error bars. Bold rows are counted for this workload's use cases and decide how much traffic can move; dimmed rows are shown but not counted. Green is better or on par, amber weaker, red much weaker. A dash means the model wasn't measured." }));
  }
  // Saving against the share of requests moved: the curve the slider walks along.
  function routingCurve(opt, step, today) {
    const W = 600, H = 120, pad = 6, pts = opt.curve;
    const maxPct = pts[pts.length - 1].pct, maxSave = Math.max(...pts.map((p) => p.saving_usd), 1);
    const x = (pct) => pad + (pct / maxPct) * (W - 2 * pad);
    const y = (v) => H - pad - (v / maxSave) * (H - 2 * pad);
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", `0 0 ${W} ${H}`); svg.setAttribute("class", "rt-curve"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", `Monthly saving rises from ${usd(pts[0].saving_usd)} at ${pts[0].pct}% of requests to ${usd(maxSave)} at ${maxPct}%`);
    const add = (tag, attrs) => { const n = document.createElementNS(ns, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); svg.appendChild(n); };
    add("path", { d: `M${x(pts[0].pct)},${y(0)} ${pts.map((p) => `L${x(p.pct)},${y(p.saving_usd)}`).join(" ")} L${x(maxPct)},${y(0)} Z`, class: "rt-area" });
    add("path", { d: pts.map((p, i) => `${i ? "L" : "M"}${x(p.pct)},${y(p.saving_usd)}`).join(" "), class: "rt-line" });
    add("line", { x1: x(step.pct), x2: x(step.pct), y1: pad, y2: H - pad, class: "rt-mark" });
    add("circle", { cx: x(step.pct), cy: y(step.saving_usd), r: 4.5, class: "rt-dot" });
    return el("figure", { class: "rt-fig" }, svg,
      el("figcaption", { text: `Monthly saving by share of requests moved (1% to ${maxPct}%, the most this model's benchmark evidence supports)` }));
  }
  function useCasePills(c) {
    const u = c.use_cases;
    if (!u) return [];
    return [...(u.best_for || []).slice(0, 3).map((b) => el("span", { class: "pill good", title: "Where this model ranks high among tracked models on public benchmarks", text: `best for: ${b.label.toLowerCase().replace(/\s*\([^()]*\)/g, "")}` })),
      ...(u.weaker_at || []).slice(0, 2).map((b) => el("span", { class: "pill warn", title: "Ranks in the bottom third of tracked models on public benchmarks", text: `weaker at: ${b.label.toLowerCase().replace(/\s*\([^()]*\)/g, "")}` }))];
  }

  function qualityCheckPanel(shortlist, checks) {
    const supported = new Set(checks.supported_models || []);
    const running = new Set(checks.running || []);
    if (running.size) watchQualityChecks(running);
    const steps = [];
    steps.push(el("li", { class: checks.samples.length ? "done" : "" },
      el("strong", { text: "Share sample prompts. " }),
      checks.samples.length ? `${checks.samples[checks.samples.length - 1].name} is shared.` : "A JSON-lines file of real requests, one per line: {\"prompt\": \"...\"} or {\"messages\": [...]}, optionally with \"reference\": the answer your current model gave. 30–100 is enough.",
      uploaderInline("eval_samples")));
    const key = el("input", { class: "field", type: "password", placeholder: "sk-or-…", autocomplete: "off", "aria-label": "OpenRouter API key" });
    steps.push(el("li", { class: checks.has_key ? "done" : "" },
      el("strong", { text: "Add an OpenRouter key. " }),
      checks.has_key ? "A key is stored (encrypted; every use is audit-logged)." : "It runs the candidate and your current model; it's stored encrypted and every use is audit-logged.",
      checks.has_key ? null : el("form", { class: "uploader", onsubmit: async (e) => {
        e.preventDefault();
        if (!key.value.trim()) return;
        try {
          await api("/api/credentials", { method: "POST", body: JSON.stringify({ kind: "openrouter_api_key", name: `openrouter-${Date.now()}`, secret: key.value.trim() }) });
          toast("Key stored."); renderPhases();
        } catch (err) { toast(err.message); }
      } }, key, el("button", { class: "button small", type: "submit" }, "Store key"))));
    const ready = checks.samples.length && checks.has_key;
    const groups = shortlist.groups.map((g) => {
      const models = [...new Set(g.candidates.filter((c) => c.kind !== "frontier_api").map((c) => c.model))].filter((m) => supported.has(m));
      if (!models.length) return null;
      return el("div", { class: "qc-group" }, el("p", { class: "qc-against", translate: "no", text: `Against ${g.frontier_model}` }),
        el("div", { class: "qc-models" }, models.map((m) => {
          const k = `${m}|${g.frontier_model}`;
          const r = (checks.results || {})[k];
          return el("div", { class: "qc-model" },
            el("span", { class: "qc-name", translate: "no", text: m }),
            running.has(k) ? el("span", { class: "pill neutral", text: "checking…" })
              : r && r.win_rate !== undefined ? [measuredPill(r), r.last_error ? el("span", { class: "pill warn", title: r.last_error, text: "re-check failed" }) : null]
              : r && r.error ? el("span", { class: "pill critical", title: r.error, text: "check failed" }) : null,
            el("button", { class: "button small", type: "button", disabled: !ready || running.has(k), onclick: async () => {
              try {
                await api(`/api/projects/${served.project.id}/quality-checks`, { method: "POST", body: JSON.stringify({ model: m, frontier_model: g.frontier_model }) });
                toast(`Checking ${m} against ${g.frontier_model}…`); renderPhases();
              } catch (err) { toast(err.message); }
            } }, r ? "Check again" : "Check"));
        })));
    }).filter(Boolean);
    steps.push(el("li", {}, el("strong", { text: "Run a check per model. " }),
      "Each prompt goes to the candidate and to the model it would replace; a judge from a third vendor compares the two answers blind, in both orders, and only verdicts that hold either way count. Only verdicts are kept.",
      groups));
    const measuredAny = Object.values(checks.results || {}).some((r) => r.win_rate !== undefined);
    return el("details", { class: "bill section-details qc", open: measuredAny || running.size ? true : null },
      el("summary", {}, chevron(), el("span", { text: "Spot-check quality on your own prompts" })),
      el("p", { class: "phase-note", text: "Quality figures on each option are a public prior. A spot check runs your sample prompts through a candidate and your current model and compares the answers blind. It catches big gaps; it isn't a full eval of your production calls (system prompts, tools, retrieved context), which your own eval tooling should do before you switch. Prompts go through OpenRouter to the candidate's host and your current provider." }),
      el("ol", { class: "qc-steps" }, steps));
  }

  // While checks run, poll their status quietly and redraw only when one finishes: a redraw every few seconds
  // would close whatever the reader has opened.
  function watchQualityChecks(running) {
    clearTimeout(phases.qcTimer);
    const token = phases.token;
    phases.qcTimer = setTimeout(async () => {
      if (token !== phases.token || app.view !== "phases") return;
      try {
        const now = new Set((await api(`/api/projects/${served.project.id}/quality-checks`)).running || []);
        if ([...running].some((k) => !now.has(k))) renderPhases(); else watchQualityChecks(running);
      } catch { watchQualityChecks(running); }
    }, 3000);
  }

  function uploaderInline(kind) {
    const file = el("input", { class: "field", type: "file", accept: ".jsonl,.json,.txt", "aria-label": "Sample prompts file" });
    return el("form", { class: "uploader", onsubmit: async (e) => {
      e.preventDefault();
      const f = file.files && file.files[0];
      if (!f) { toast("Choose a file first."); return; }
      try {
        const res = await fetch(`/api/projects/${served.project.id}/evidence/${kind}?name=${encodeURIComponent(f.name)}`,
          { method: "PUT", credentials: "same-origin", body: f });
        const body = await res.json().catch(() => null);
        if (!res.ok) throw new Error(body && body.detail ? String(body.detail) : `The server answered ${res.status}.`);
        toast(`${f.name} shared.`); renderPhases();
      } catch (err) { toast(err.message); }
    } }, file, el("button", { class: "button small", type: "submit" }, "Share"));
  }

  function optionTitle(c) {
    return c.kind === "frontier_api" ? "Stay on the API" : c.kind === "managed_endpoint" ? "Hosted open model"
      : c.acquisition === "serverless" ? "Serverless GPUs" : "Your own GPUs";
  }

  function optionGroup(g, canLock, byStage) {
    if (!listStates.has(g.workload)) {  // open on the options that keep today's quality, when there are any
      const any = g.candidates.some((c) => c.kind !== "frontier_api" && atParity(c));
      listStates.set(g.workload, { filter: any ? "parity" : "all", sort: "cost" });
    }
    const listState = listStates.get(g.workload);
    const baseline = g.candidates.find((c) => c.kind === "frontier_api");
    const options = g.candidates.filter((c) => c.kind !== "frontier_api");
    const list = el("div", { class: "options" });
    const counts = Object.fromEntries(Object.keys(OPTION_KINDS).map((k) => [k, options.filter((c) => inFilter(c, k)).length]));
    const draw = () => {
      const shown = options.filter((c) => inFilter(c, listState.filter));
      const key = { cost: (c) => c.cost_usd_per_month.total.p50, saving: (c) => -((c.saving_vs_api_usd_per_month || {}).p50 || 0),
        quality: (c) => -((c.quality_estimate && c.quality_estimate.available) ? c.quality_estimate.win_rate : -1) }[listState.sort];
      shown.sort((a, b) => key(a) - key(b));
      const recId = g.recommendation && g.recommendation.candidate_id;
      const top = listState.all ? shown : shown.slice(0, 5);
      const more = shown.length - top.length;
      list.replaceChildren(...(shown.length ? top.map((c) => optionCard(c, canLock, byStage, false, c.id === recId))
        : [el("p", { class: "phase-note", text: "No options of this kind made the shortlist." })]),
        ...(more > 0 ? [el("button", { class: "text-btn", type: "button", text: `Show ${more} more`, onclick: () => { listState.all = true; draw(); } })] : []));
    };
    const chips = el("div", { class: "chips", role: "group", "aria-label": "Show" }, Object.entries(OPTION_KINDS).map(([k, label]) =>
      el("button", { class: "chip", type: "button", "aria-pressed": listState.filter === k ? "true" : "false", disabled: !counts[k],
        onclick: (e) => { listState.filter = k; for (const b of e.currentTarget.parentNode.children) b.setAttribute("aria-pressed", b === e.currentTarget ? "true" : "false"); draw(); } },
        `${label} `, el("span", { class: "chip-count", text: String(counts[k]) }))));
    const sort = el("select", { class: "field", "aria-label": "Sort by", onchange: (e) => { listState.sort = e.target.value; draw(); } },
      [["cost", "Sort: lowest cost"], ["saving", "Sort: biggest saving"], ["quality", "Sort: best quality"]].map(([v, t]) =>
        el("option", { value: v, text: t, selected: listState.sort === v ? true : null })));
    draw();
    const req = g.requirements || {};
    const reqText = [req.require_no_training ? "no training on your data" : null,
      req.max_retention_days !== null && req.max_retention_days !== undefined ? `retention ≤ ${req.max_retention_days} days` : null,
      req.require_zero_retention ? "zero retention available" : null,
      (req.required_certifications || []).length ? req.required_certifications.join(", ") : null,
      req.min_quality_win_rate ? `quality ≥ ${Math.round(req.min_quality_win_rate * 100)}%` : null].filter(Boolean).join(" · ");
    const parity = options.filter(atParity).sort((a, b) => a.cost_usd_per_month.total.p50 - b.cost_usd_per_month.total.p50);
    const closest = options.filter((c) => c.quality_estimate && c.quality_estimate.available)
      .sort((a, b) => b.quality_estimate.win_rate - a.quality_estimate.win_rate)[0];
    const verdictLine = parity.length
      ? el("p", { class: "group-summary good-text" }, el("strong", { text: `${plural(parity.length, "option")} match today's quality` }),
        `, from ${usd(parity[0].cost_usd_per_month.total.p50)} a month.`)
      : el("p", { class: "group-summary warn-text" }, el("strong", { text: "No option matches today's quality" }),
        closest ? `. The closest is ${closest.model} at about ${Math.round(closest.quality_estimate.win_rate * 100)}%; staying on the API may be the right call.` : ".");
    const u = g.usage || {};
    const usageLine = (u.usage || []).length ? el("p", { class: "group-summary" }, el("strong", { text: "How it's used: " }),
      el("span", { class: "chips-inline" }, usageChips(u.usage)),
      (u.effects || []).length ? ` → ${u.effects.join("; ")}.` : "") : null;
    return el("section", { class: "result-section" },
      el("div", { class: "route-head" }, el("h4", { class: "result-title", translate: "no", text: `${g.frontier_model} · ${plain(g.workload)}` })),
      recommendationLine(g), verdictLine, usageLine, hostedVsOwnPanel(g),
      el("p", { class: "phase-note", text: `The best of ${plural(g.considered.options_priced || 0, "option")} priced across ${plural(g.considered.providers || 0, "provider")}.${reqText ? ` Requires ${reqText}.` : ""}` }),
      baseline ? optionCard(baseline, false, byStage, true) : null,
      el("div", { class: "toolbar" }, chips, sort), list, rangeNote(g.range_basis),
      (g.notes || []).length ? el("ul", { class: "plain notes" }, g.notes.map((n) => el("li", { text: plain(n) }))) : null);
  }


  // --- where the model may run, the recommendation, and hosted against your own GPUs --------------------------------
  const HOSTING_QUESTIONS = [
    ["own_weights", "We serve fine-tuned or custom weights", "No hosted endpoint offers your weights."],
    ["data_in_own_account", "Prompts and outputs must stay in our own cloud account", "Rules out every third-party endpoint."],
    ["dedicated_capacity", "We need dedicated capacity", "No shared rate limits; capacity and latency you control."]];
  async function hostingPanel(byStage) {
    const { assumptions } = await api(`/api/projects/${served.project.id}/assumptions`);
    const boxes = HOSTING_QUESTIONS.map(([key, label, sub]) => {
      const box = el("input", { type: "checkbox", id: `hosting-${key}`, checked: assumptions[key] ? true : null });
      return [key, box, el("label", { class: "check-row", for: `hosting-${key}` }, box,
        el("span", {}, el("strong", { text: label }), el("span", { class: "rt-sub", text: ` ${sub}` })))];
    });
    const any = HOSTING_QUESTIONS.some(([k]) => assumptions[k]);
    const save = async () => {
      const body = {};
      for (const k of assumptions.overridden || []) body[k] = assumptions[k];  // keep what was set before
      for (const [key, box] of boxes) body[key] = box.checked;
      try {
        await api(`/api/projects/${served.project.id}/assumptions`, { method: "PUT", body: JSON.stringify(body) });
        if (byStage.roi_assessed && byStage.roi_assessed.can_start) await startStage(byStage.roi_assessed, {});
        toast("Saved. Phase 3 is re-running; then run Shortlisted again to see the options it allows.");
      } catch (err) { toast(err.message); }
    };
    return el("details", { class: "bill section-details", open: any || null },
      el("summary", {}, chevron(), el("span", { text: any ? "Where it may run: hosted endpoints ruled out" : "Where it may run: anywhere, hosted endpoints allowed" })),
      el("p", { class: "phase-note", text: "Hosted per-token endpoints are usually cheapest. These are the reasons a team runs its own GPUs anyway; tick any that apply and the recommendation follows." }),
      ...boxes.map((b) => b[2]),
      el("div", { class: "rt-controls" }, el("button", { class: "button small", type: "button", onclick: save }, "Save and re-assess")));
  }
  const REC_WORDS = { hosted: "a hosted endpoint", own_gpus: "your own GPUs", stay_on_api: "stay on the API" };
  function recommendationLine(g) {
    const r = g.recommendation;
    if (!r) return null;
    return el("div", { class: `verdict ${r.kind === "stay_on_api" ? "neutral" : "good"}` },
      el("strong", { text: `Recommended: ${REC_WORDS[r.kind]}${r.kind === "stay_on_api" ? "" : ` · ${r.label}`}` }),
      el("span", { text: plain(r.why.charAt(0).toUpperCase() + r.why.slice(1)) }));
  }
  function costChart(curve, today) {
    const W = 560, H = 190, L = 58, R = 12, T = 12, B = 34;
    const xs = curve.map((p) => Math.log10(p.volume)), ys = curve.flatMap((p) => [p.hosted_usd_per_month, p.own_usd_per_month]);
    const x0 = Math.min(...xs), x1 = Math.max(...xs), y1 = Math.max(...ys) * 1.05;
    const X = (v) => L + ((Math.log10(v) - x0) / (x1 - x0)) * (W - L - R), Y = (v) => T + (1 - v / y1) * (H - T - B);
    const NS = "http://www.w3.org/2000/svg";
    const svg = (tag, attrs, text) => { const n = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v); if (text) n.textContent = text; return n; };
    const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, class: "cost-chart", role: "img", "aria-label": "Monthly cost against volume: hosted and your own GPUs" });
    for (const f of [0, 0.5, 1]) {
      const y = Y(y1 * f / 1.05);
      root.append(svg("line", { x1: L, x2: W - R, y1: y, y2: y, class: "grid" }), svg("text", { x: L - 6, y: y + 4, "text-anchor": "end", class: "axis" }, usd(y1 * f / 1.05)));
    }
    for (const p of curve) root.append(svg("text", { x: X(p.volume), y: H - 14, "text-anchor": "middle", class: "axis" }, `${p.volume}×`));
    root.append(svg("line", { x1: X(1), x2: X(1), y1: T, y2: H - B, class: "today" }), svg("text", { x: X(1) + 4, y: T + 10, class: "axis" }, "today"));
    for (const [key, cls] of [["hosted_usd_per_month", "line-hosted"], ["own_usd_per_month", "line-own"]])
      root.append(svg("polyline", { points: curve.map((p) => `${X(p.volume)},${Y(p[key])}`).join(" "), class: cls, fill: "none" }));
    root.append(svg("text", { x: W / 2, y: H - 2, "text-anchor": "middle", class: "axis" }, "your traffic volume, times today's"));
    return root;
  }
  function hostedVsOwnPanel(g) {
    const c = g.hosted_vs_own;
    if (!c || !c.available) return null;
    const share = c.own.fixed_usd_per_month / Math.max(c.own.usd_per_month, 1);
    const cross = c.crossover_tokens_per_day;
    return el("details", { class: "bill section-details", open: c.verdict === "own_cheaper" || null },
      el("summary", {}, chevron(), el("span", { text: `Hosted vs your own GPUs: ${c.verdict === "own_cheaper" ? "your own GPUs are cheaper" : c.verdict === "hosted_always" ? "hosted stays cheaper at any volume" : "hosted is cheaper until about " + (c.crossover.p50 >= 10 ? Math.round(c.crossover.p50) : c.crossover.p50.toFixed(1)) + "× your volume"}` })),
      el("div", { class: "rt-stats" },
        statBox("Hosted today", `${usd(c.hosted.usd_per_month)}/mo`, `${c.hosted.candidate} · $${c.hosted.usd_per_mtok} per million tokens`),
        statBox("Your own GPUs today", `${usd(c.own.usd_per_month)}/mo`, `${c.own.candidate}`),
        statBox("Of which fixed", `${usd(c.own.fixed_usd_per_month)}/mo`, `${Math.round(share * 100)}% is engineering and on-call, paid at any volume`),
        statBox("GPUs busy", c.own.utilization != null ? `${Math.round(c.own.utilization * 100)}%` : "n/a", "sized for your peak, with a spare")),
      el("p", { class: "phase-note", text: `${c.text.charAt(0).toUpperCase() + c.text.slice(1)}. Today: ${big(c.tokens_per_day_today)} tokens a day${cross.p50 ? `; across the assumptions the crossover is ${cross.p10 ? big(cross.p10) : "never"} tokens a day at best${cross.p90 ? `, ${big(cross.p90)} at worst` : ", never at worst"}` : ""}.` }),
      costChart(c.curve),
      el("div", { class: "chart-legend" }, el("span", { class: "key-hosted", text: "hosted, per token" }), el("span", { class: "key-own", text: "your own GPUs, in steps" })),
      section("What would make owning pay", table(["If", "Then", "Tokens a day"],
        c.levers.map((l) => [l.lever, l.text, l.tokens_per_day ? big(l.tokens_per_day) : "–"]))),
      el("p", { class: "phase-note", text: c.basis + "." }));
  }

  function optionCard(c, canLock, byStage, baseline = false, recommended = false) {
    const cost = c.cost_usd_per_month.total;
    const s = c.saving_vs_api_usd_per_month;
    const hw = (c.hardware || []).map((h) => `${h.tp}× ${h.gpu} ${h.precision}`).join(" + ");
    const lockBtn = baseline ? null : el("button", { class: "button small", type: "button", disabled: !canLock,
      title: canLock ? null : "Locked can start once this shortlist is current",
      onclick: async () => {
        if (!confirm(`Lock ${c.model} on ${c.provider} (${ACQ_WORDS[c.acquisition] || c.acquisition})? This writes a signed decision record.`)) return;
        await startStage(byStage.locked, { candidate_id: c.id });
      } }, "Lock this");
    const quality = baseline ? null : c.quality_measured ? measuredPill(c.quality_measured) : profilePill(c.quality_profile, c.quality_estimate);
    const details = el("details", { class: "bill more" },
      el("summary", {}, chevron(), el("span", { text: "Details" })),
      el("div", { class: "detail-grid" },
        el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Cost breakdown" }), billTable(c.bill)),
        baseline ? null : el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Quality" }), qualityBody(c.quality_estimate, c.quality_measured, c.quality_profile)),
        el("div", { class: "detail-block" }, el("h5", { class: "panel-title", text: "Data handling" }), dataBody(c.data_policy))));
    return el("article", { class: `option${baseline ? " baseline" : ""}` },
      el("div", { class: "option-top" },
        el("div", { class: "option-title" },
          el("span", { class: "option-kind", text: optionTitle(c) }),
          el("span", { class: "option-name", translate: "no", text: baseline ? `${c.model} · what you run today`
            : c.kind === "self_host" ? `${c.model} on ${[...new Set((c.hardware || []).map((h) => h.gpu))].join(" + ")} · ${c.provider === "quote" ? "bought server" : c.provider}`
            : `${c.model} · ${c.provider}` }),
          el("span", { class: "option-how", text: [ACQ_WORDS[c.acquisition] || c.acquisition, hw].filter(Boolean).join(" · ") })),
        el("div", { class: "option-figs" },
          el("span", { class: "num option-cost", text: cost.p10 === cost.p90 ? usd(cost.p50) : range(cost) }),
          el("span", { class: "option-per", text: "per month" }),
          s ? el("span", { class: `num option-saving ${s.p10 > 0 ? "good" : s.p90 <= 0 ? "bad" : "mixed"}`,
            title: "Share of the 2,000 simulated scenarios (prices, traffic, utilization drawn from their ranges) in which this option costs less than today's API",
            text: s.p90 <= 0 ? `${usd(-s.p50)} more than today` : `saves ${usd(s.p50)} · ${savedIn(c.cheaper_than_api_probability)}` }) : null),
        lockBtn),
      el("div", { class: "option-foot" },
        el("div", { class: "option-tags" }, recommended ? el("span", { class: "pill good", text: "recommended" }) : null, quality, ...useCasePills(c), dataPill(c.data_policy), c.cloud ? el("span", { class: "pill neutral", text: `in ${c.cloud}` }) : null,
          c.simulatable ? el("span", { class: "pill neutral",
            title: "No quality rating exists for this model, but it's kept on the shortlist because a real serving simulator can run it -- lock it to measure real hardware performance (Stage 5/6), not to compare its quality.",
            text: c.simulatable === "vidur" ? "Vidur-ready" : "LLMServingSim-ready" }) : null,
          c.features_unconfirmed ? el("span", { class: "pill warn", title: (c.notes || []).find((n) => n.startsWith("support for")) || "", text: "feature support unconfirmed" }) : null,
          c.stale_prices ? el("span", { class: "pill warn", text: "stale prices" }) : null),
        details));
  }

  function billTable(bill) {
    if (!bill || !(bill.lines || []).length) return el("p", { class: "bill-note", text: "No itemized bill for this option." });
    const extra = [];
    if (bill.utilization != null) extra.push(el("p", { class: "bill-note", text: `GPUs busy about ${Math.round(bill.utilization * 100)}% of the time` +
      (bill.idle_usd_per_month ? `. About ${usd(bill.idle_usd_per_month)} a month of the total pays for idle time.` : ".") }));
    if (bill.per_gpu_month) extra.push(el("p", { class: "bill-note", text: `Each owned GPU per month: ${usd(bill.per_gpu_month.purchase_amortized)} purchase, spread over its life · ${usd(bill.per_gpu_month.power)} power · ${usd(bill.per_gpu_month.colocation)} colocation.` }));
    return el("div", {}, el("table", { class: "bill-table" },
      el("tbody", {}, bill.lines.map((l) => el("tr", {},
        el("th", { scope: "row" }, el("span", { class: "bill-label", text: l.label }), el("span", { class: "bill-why", text: plain(l.why) })),
        el("td", { class: "num", text: usd(l.usd) })))),
      el("tfoot", {}, el("tr", { class: "bill-total" }, el("th", { scope: "row", text: "Typical month" }), el("td", { class: "num", text: usd(bill.typical_usd_per_month) })))),
      ...extra);
  }

  const VERDICT_WORDS = { better: "better", on_par: "on par", weaker: "weaker", much_weaker: "much weaker" };
  const cite = (c) => (c ? el("a", { href: c.url, target: "_blank", rel: "noopener noreferrer", text: `${c.by} (${c.year})`, title: c.title }) : null);

  function qualityBody(q, measured, p) {
    const parts = [];
    if (measured) parts.push(measuredBlock(measured));
    if (p && (p.rows || []).length) {
      parts.push(el("p", { class: "bill-note strong-note", text: p.text }),
        el("div", { class: "table-wrap" }, el("table", { class: "table bench" },
          el("thead", {}, el("tr", {}, ["Capability", "Benchmark", "Today", "This model", "", "Source"].map((h) => el("th", { scope: "col", text: h })))),
          el("tbody", {}, p.rows.map((r) => el("tr", { class: r.counted ? null : "uncounted", title: r.counted ? null : "Not counted for this workload" },
            el("td", { text: r.capability }), el("td", { text: r.name }),
            el("td", { class: "num" }, r.today_link ? el("a", { href: r.today_link, target: "_blank", rel: "noopener noreferrer", text: String(r.today), title: r.today_entry }) : String(r.today)),
            el("td", { class: "num" }, r.candidate_link ? el("a", { href: r.candidate_link, target: "_blank", rel: "noopener noreferrer", text: String(r.candidate), title: r.candidate_entry }) : String(r.candidate)),
            el("td", {}, el("span", { class: `verdict-word ${r.verdict}`, text: VERDICT_WORDS[r.verdict] || r.verdict })),
            el("td", {}, cite(r.citation))))))),
        el("p", { class: "bill-note", text: `${p.method} Rows in grey aren't counted for this workload (${p.focus_reason}). Each score links to the run or leaderboard it came from.` }));
    }
    if (q && q.available) {
      parts.push(el("p", { class: "bill-note" }, `Human preference: people preferred it over today's model in ${Math.round(q.win_rate * 100)}% of blind comparisons (50% = no difference) · `,
        cite(q.citation), ` · LMArena, ${q.published}.`));
    }
    if (!parts.length) parts.push(el("p", { class: "bill-note", text: "Not on the public benchmarks yet. Test it on your own prompts before relying on it." }));
    parts.push(el("p", { class: "bill-note", text: (p && p.caveat) || (q && q.caveat) || "" }));
    return el("div", {}, ...parts);
  }

  function dataBody(dp) {
    if (!dp) return el("p", { class: "bill-note", text: "Not reviewed." });
    const rows = [["Trains on your data", { no: "No", opt_in: "Only if you opt in", opt_out: "Unless you opt out", yes: "Yes", unknown: "Not stated" }[dp.trains_on_api_data] || dp.trains_on_api_data],
      ["Prompt retention", dp.retention || "Not stated"],
      ["Zero-retention option", dp.zero_retention_available === true ? "Yes" : dp.zero_retention_available === false ? "No" : "Not stated"]];
    if ((dp.certifications || []).length) rows.push(["Certifications", dp.certifications.join(", ")]);
    return el("div", {}, el("dl", { class: "props wide" }, rows.flatMap(([k, v]) => [el("dt", { text: k }), el("dd", { text: v })])),
      (dp.reasons || []).length ? el("p", { class: "bill-note", text: dp.reasons.join("; ") + "." }) : null,
      (dp.sources || []).length ? el("p", { class: "bill-note" }, "Source: ",
        dp.sources.slice(0, 2).flatMap((u, i) => [i ? ", " : "", el("a", { href: u, target: "_blank", rel: "noopener noreferrer", text: new URL(u).hostname })]),
        ` (${dp.basis}).`) : el("p", { class: "bill-note", text: dp.basis ? `${dp.basis}.` : "" }));
  }

  // ---------------------------------------------------------------- loading

  function showEmpty(title, text) {
    if (title) { $("empty-title").textContent = title; $("empty-text").textContent = text; }
    document.body.classList.add("is-empty");
    $("empty").hidden = false;
    well.hidden = true;
    $("list-view").hidden = true;
    inspector.hidden = true;
  }

  function load(payload) {
    if (!payload.entities.length) {
      showEmpty("This graph is empty",
        "The run collected no entities. reports/summary.txt in the output directory says what each connector reported.");
      return;
    }
    app.model = buildModel(payload);
    infra.on = Boolean(served.graphView) && app.model.nodes.some((n) => n.sources.some((s) => sourceKey(s) === "terraform"));
    infra.switchable = served.graphView === "toggle";
    infra.mode = served.graphView === "infrastructure" ? "infrastructure" : "inference";
    if (infra.on) prepareInfra(app.model);
    app.layout = new Layout(app.model.nodes, app.model.links);
    if (infra.on) app.layout.charge = -420;
    app.selected = app.hovered = null;
    app.orbital = false;
    app.hidden = { types: new Set(), sources: new Set(), classes: new Set() };
    document.body.classList.remove("is-empty");
    $("empty").hidden = true;
    $("empty-error").hidden = true;
    renderInference();
    renderRun();
    renderReview();
    renderInfraControls();
    const presenting = new URLSearchParams(location.hash.slice(1)).has("present"); // before the hash is rewritten
    const hash = readHash();
    app.hidden = hash.hidden;
    applyFilters({ reheat: false });
    if (hash.q) { searchInput.value = hash.q; app.query = hash.q.toLowerCase(); }
    phases.selected = hash.phase;
    app.framed = false;
    setView(hash.view === "list" ? "list" : hash.view === "phases" && served.phases ? "phases" : "graph");
    requestAnimationFrame(() => {
      resize();
      // Most of the settling happens out of sight; the last of it plays as the page arrives.
      app.layout.settle(motionOK() ? 160 : 600);
      const target = hash.entity && app.model.byId.get(hash.entity);
      const lead = !target && inferenceNodes().length > 0 && !(infra.on && infra.mode === "infrastructure"); // served: open on the inference path
      if (!well.hidden) { app.framed = true; if (lead) frameInference(false); else fit(false); }
      // where the inspector floats over the graph, keep the linked entity in view instead of fitting
      const overlaid = Boolean(target) && getComputedStyle(inspector).position === "fixed";
      if (target) select(target, { center: overlaid });
      if (motionOK() && !well.hidden) app.pendingFit = overlaid ? target : lead ? "inference" : true;
      if (infra.on && presenting) {
        app.pendingFit = false;
        window.orbisPresentation = runPresentation().then(() => true);
      }
      requestDraw();
    });
  }

  // Follow the URL: an edited link, or Back and Forward through earlier selections.
  function followLocation() {
    const h = readHash();
    const want = h.view === "list" ? "list" : h.view === "phases" && served.phases ? "phases" : "graph";
    if (want === "phases" && h.phase !== phases.selected) {
      phases.selected = h.phase;
      if (app.view === "phases") renderPhases();
    }
    if (!app.model) { if (want !== app.view) setView(want); return; }
    if (hiddenKey(h.hidden) !== hiddenKey(app.hidden)) { app.hidden = h.hidden; applyFilters(); }
    if (want !== app.view) setView(want);
    if (app.view === "list" && h.q !== searchInput.value.trim()) {
      searchInput.value = h.q;
      app.query = h.q.toLowerCase();
      renderList();
    }
    const n = h.entity ? app.model.byId.get(h.entity) : null;
    if (n !== app.selected) select(n || null, { focusInspector: Boolean(n) });
  }
  window.addEventListener("hashchange", followLocation);
  window.addEventListener("popstate", followLocation);

  // with no saved choice, follow the OS when it switches between light and dark
  matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", (e) => {
    let saved = null;
    try { saved = localStorage.getItem("orbis-theme"); } catch { /* storage blocked */ }
    if (saved !== "light" && saved !== "dark") {
      document.documentElement.dataset.theme = e.matches ? "dark" : "light";
      readThemeColors();
      updateThemeControls();
      requestDraw();
    }
  });

  function init() {
    readThemeColors();
    updateThemeControls();
    new ResizeObserver(() => { if (app.model && !well.hidden) resize(); }).observe(well);
    document.fonts?.ready.then(() => {
      if (!app.model) return;
      for (const n of app.model.nodes) n.labelW = null;
      requestDraw();
    });
    reducedMotion.addEventListener?.("change", requestDraw);
    setTimeout(() => document.body.classList.remove("is-loading"), 2200);

    let payload = null;
    try {
      payload = readEmbedded();
    } catch {
      $("empty-error").textContent = "The graph embedded in this page couldn't be read. Open graph/system_graph.json instead.";
      $("empty-error").hidden = false;
    }
    // Served by the Orbis app, the page has the Phases view too.
    if (payload && payload.app && payload.app.phases) {
      served.phases = true;
      served.project = payload.app.project || null;
      served.graphView = payload.app.graph_view || null;
      served.hideRoots = Array.isArray(payload.app.graph_hide_roots) ? payload.app.graph_hide_roots : [];
      $("view-phases").hidden = false;
      $("view-phases").closest(".segmented").classList.add("has-phases");
      placeThumb(false);
      for (const e of document.querySelectorAll(".served-only")) e.hidden = false;
    }
    if (payload) load(normalizePayload(payload)); else showEmpty();
    if (!app.model && served.phases && readHash().view === "phases") setView("phases");

    console.log(
      "%c◌ Orbis%c  Read-only, all the way down. Try clicking the logo, or typing “enso”.",
      "font:600 13px sans-serif;color:#E5633F", "font:12px sans-serif;color:inherit");
  }

  init();
})();
