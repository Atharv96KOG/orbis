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
        l.distance = l.type === "CONTAINS" ? 46 : 66;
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
      edge: v("--edge"), ring: v("--ring"), orb: v("--orb"), shadeDark: v("--shade-dark"), shadeLight: v("--shade-light"),
      src: { aws: v("--src-aws"), terraform: v("--src-terraform"), github: v("--src-github"),
             discovery: v("--src-discovery"), other: v("--src-other") },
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
  const inferenceNodes = () => (app.model ? app.model.nodes.filter((n) => n.inference && n.visible) : []);
  function frameInference(animate = true) {
    const nodes = inferenceNodes();
    if (!nodes.length) { fit(animate); return; }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r);
      x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
    }
    const pad = Math.min(viewW, viewH) * 0.28;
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

  function frame(now) {
    frameRequested = false;
    let again = false;
    const layout = app.layout;
    if (layout && layout.running && !app.orbital) {
      const budget = performance.now() + 9;
      do { layout.tick(); } while (layout.running && performance.now() < budget);
      dirty = true;
      again = layout.running;
    }
    if (app.orbitalTween) again = stepOrbital(now) || again;
    if (app.camTween) {
      const t = clamp((now - app.camTween.start) / app.camTween.duration, 0, 1), e = easeInOut(t);
      const { from, to } = app.camTween;
      app.cam.k = from.k + (to.k - from.k) * e;
      app.cam.x = from.x + (to.x - from.x) * e;
      app.cam.y = from.y + (to.y - from.y) * e;
      if (t >= 1) app.camTween = null; else again = true;
      dirty = true;
    }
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
    const n = app.hovered || app.selected;
    if (!n) return null;
    const set = new Set([n]);
    for (const l of n.out) set.add(l.t);
    for (const l of n.in) set.add(l.s);
    if (app.selected && app.hovered && app.hovered !== app.selected) set.add(app.selected);
    return set;
  }

  function draw() {
    if (!app.model) return;
    const T = app.theme, k = app.cam.k;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, viewW, viewH);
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

    // edges: one stroke per class, dimmed ones first, then the ones around the focus
    ctx.lineCap = "round";
    const passes = focus ? [false, true] : [false];
    for (const highlighted of passes) {
      for (const cls of CLASS_ORDER) {
        ctx.beginPath();
        let any = false;
        for (const l of app.model.links) {
          if (!l.visible || l.cls !== cls || l.s === l.t || l.inference) continue;
          const touches = focusNode && (l.s === focusNode || l.t === focusNode);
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
        ctx.globalAlpha = highlighted ? 0.95 : focus ? 0.14 : app.orbital ? 0.22 : 0.62;
        ctx.lineWidth = highlighted ? 1.6 : 1.1;
        ctx.stroke();
      }
    }
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;

    // inference: the model calls and the code that makes them, in the orb's color
    ctx.beginPath();
    let anyInference = false;
    for (const l of app.model.links) {
      if (!l.visible || !l.inference || l.s === l.t || (!onScreen(l.s) && !onScreen(l.t))) continue;
      const p = edgeGeometry(l);
      if (!p) continue;
      ctx.moveTo(p[0], p[1]);
      ctx.lineTo(p[2], p[3]);
      if (k > 0.3) arrowHead(p);
      anyInference = true;
    }
    if (anyInference) {
      ctx.strokeStyle = T.orb;
      ctx.lineWidth = 2.2;
      ctx.globalAlpha = focusNode && !focusNode.inference ? 0.3 : 0.95;
      ctx.stroke();
      ctx.globalAlpha = 1;
    }

    // nodes
    let visibleCount = 0;
    for (const n of app.model.nodes) if (n.visible) visibleCount++;
    const shadows = visibleCount <= 700 && k * 9 >= 6;
    for (const n of app.model.nodes) {
      if (!n.visible || !onScreen(n)) continue;
      drawNode(n, focus && !focus.has(n), shadows);
    }

    // labels last, so they sit above everything
    drawLabels(focus, visibleCount);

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
    if (n.inference) { // a halo of the orb's color: inference leads the picture
      ctx.globalAlpha = dim ? 0.06 : 0.2;
      ctx.fillStyle = T.orb;
      ctx.beginPath(); ctx.arc(x, y, r + 11, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = dim ? 0.2 : 1;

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
      ctx.lineWidth = 1; ctx.strokeStyle = T.edge; ctx.globalAlpha *= 0.5; ctx.stroke(); ctx.globalAlpha = dim ? 0.2 : 1;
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
      ctx.strokeStyle = n.type === "inference" ? T.orb : T.ink2;
      ctx.stroke(GLYPH_PATHS[n.type] || GLYPH_PATHS.unknown);
      ctx.restore();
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
      n.label = n.name.length > 34 ? `${n.name.slice(0, 32)}…` : n.name;
      n.labelW = null;
    }
    if (n.labelW === null) { ctx.font = LABEL_FONT; n.labelW = ctx.measureText(n.label).width; }
    return n.label;
  }

  function drawLabels(focus, visibleCount) {
    const T = app.theme, k = app.cam.k;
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

  // ---------------------------------------------------------------- filters

  function applyFilters({ reheat = true } = {}) {
    const h = app.hidden;
    for (const n of app.model.nodes) {
      n.visible = !h.types.has(n.type) && (n.sources.length === 0 || n.sources.some((s) => !h.sources.has(s)));
    }
    for (const l of app.model.links) l.visible = !h.classes.has(l.cls) && l.s.visible && l.t.visible;
    if (app.selected && !app.selected.visible) select(null);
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

    $("type-filters").replaceChildren(...TYPE_ORDER.filter((t) => typeCounts.has(t)).map((t) =>
      filterRow("types", t, glyphSwatch(t), TYPE_LABELS[t], typeCounts.get(t))));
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

  function renderInference() {
    const sites = app.model.callSites;
    $("inference-section").hidden = !sites;
    if (!sites) return;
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
          el("span", { translate: "no" }, `${endpointName(c)}, ${c.model || "model unresolved"}`),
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
    $("inspector-type").replaceChildren(glyphSwatch(n.type), TYPE_LABELS[n.type]);
    $("inspector-title").textContent = n.name;

    const sections = [];

    // Inference first: what this node calls, or what calls it
    if (n.inference && app.model.callSites) {
      const own = app.model.callSites.filter((c) => (n.type === "inference" ? c.endpoint === n.id : c.entity === n.id));
      const calls = own.map((c) => el("div", { class: "inference-call" },
        el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
        el("span", { translate: "no" }, n.type === "inference"
          ? `${c.model || "model unresolved"}, from ${c.service}`
          : `Calls ${endpointName(c)}, ${c.model || "model unresolved"}`),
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

  function showView() {
    const view = app.view;
    for (const [id, v] of [["view-graph", "graph"], ["view-list", "list"], ["view-phases", "phases"]]) {
      $(id).setAttribute("aria-pressed", view === v ? "true" : "false");
    }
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
  const served = { phases: false, project: null };
  const phases = { selected: null, timer: 0, token: 0 };
  const PHASES = [
    { n: 1, title: "Discovery", stages: ["discovered"],
      text: "Maps the system into the identity graph and finds every model call in the code. It runs on this " +
            "machine before the server starts: restart orbis-serve to run it again." },
    { n: 2, title: "Traffic fingerprint", stages: ["profiled"], milestone: "M2",
      text: "A fingerprint of each model call's real traffic. Volume and seasonality come from the provider's " +
            "usage and cost APIs; request shape comes from existing telemetry or a metadata-only capture point." },
    { n: 3, title: "Would self-hosting save money?", stages: ["roi_assessed"], milestone: "M3",
      text: "Current spend measured from the customer's own bills, API prices reconciled across independent " +
            "sources, and the full cost of self-hosting. If it doesn't pay, the project stops here with an honest no." },
    { n: 4, title: "Shortlist, then lock", stages: ["shortlisted", "locked"], milestone: "M4",
      text: "Open models matched to each frontier model and tested on the customer's own prompts, hardware " +
            "ranked from live catalogs, then one model, hardware and provider locked as a signed decision." },
    { n: 5, title: "Registration run", stages: ["registered"], milestone: "M5",
      text: "The one hardware touch: the locked model profiled on the locked GPU and benchmarked against a " +
            "replay of real traffic, under a hard budget cap." },
    { n: 6, title: "Simulation", stages: ["simulated"], milestone: "M5",
      text: "The simulator calibrated against the registration's measurements, then thousands of " +
            "configurations around the lock, each with its own confidence." },
    { n: 7, title: "Canary", stages: ["canaried"], milestone: "M6",
      text: "Shadow, then weighted canary traffic on the recommended configuration. Predicted versus measured " +
            "results earn the calibrated tier, and verified savings become the invoice." },
    { n: 8, title: "Drift watch", stages: ["monitored"], milestone: "M7",
      text: "Usage, prices and model releases watched over time, with an alert only when the recommendation " +
            "changes, the SLO is at risk, or cost moves." },
  ];
  const PHASE_STATE = {
    local: { cls: "good", label: "Done locally", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    complete: { cls: "good", label: "Complete", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    running: { cls: "active", label: "Running", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    queued: { cls: "active", label: "Queued", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    ready: { cls: "neutral", label: "Ready", d: "M8 3.5a4.5 4.5 0 1 1 0 9a4.5 4.5 0 1 1 0-9Z" },
    blocked: { cls: "neutral", label: "Waiting", d: "M5.5 7.5v-2a2.5 2.5 0 0 1 5 0v2M4.5 7.5h7v5.5h-7Z" },
    stale: { cls: "warn", label: "Stale", d: "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01" },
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
      const [{ project, rail }, { runs }, detections] = await Promise.all([
        api(`/api/projects/${id}`), api(`/api/projects/${id}/runs`), api(`/api/projects/${id}/detections`)]);
      if (token !== phases.token || app.view !== "phases") return;
      box.replaceChildren(phasesContent(project, rail, runs, detections));
      if (rail.some((st) => st.status === "running" || st.status === "queued")) phases.timer = setTimeout(renderPhases, 1500);
    } catch (err) {
      if (token !== phases.token) return;
      box.replaceChildren(phasesMessage(err.signIn ? "Sign in first" : "The phases didn't load", err.message,
        err.signIn ? el("a", { class: "button", href: "/auth/login/github" }, "Sign in") : null));
    }
  }

  function phasesContent(project, rail, runs, detections) {
    const byStage = Object.fromEntries(rail.map((st) => [st.stage, st]));
    const labels = Object.fromEntries(rail.map((st) => [st.stage, st.label]));
    const current = PHASES.find((ph) => ph.n === phases.selected)
      || (byStage.discovered.status !== "complete" ? PHASES[0] : null)
      || PHASES.find((ph) => ph.n > 1 && ph.stages.some((st) => byStage[st].status !== "complete")) || PHASES[0];
    const list = el("ol", { class: "phase-list", "aria-label": "Phases" }, PHASES.map((ph) => el("li", {},
      el("button", {
        class: "phase-row", type: "button", "aria-current": ph === current ? "true" : "false",
        onclick: () => { phases.selected = ph.n; syncHash(); renderPhases(); },
      },
        el("span", { class: "number", text: String(ph.n) }),
        el("span", { class: "name", text: ph.title }),
        el("span", { class: "states" }, ph.stages.map((st) => (ph.stages.length > 1
          ? el("span", {}, `${byStage[st].label} `, stateBadge(phaseState(byStage[st])))
          : stateBadge(phaseState(byStage[st])))))))));
    const card = current.n === 1 ? discoveryCard(current, byStage.discovered, detections)
      : phaseCard(current, byStage, runs, labels);
    return el("div", { class: "phases-inner" },
      el("div", { class: "phases-head" },
        el("div", {}, el("h2", { class: "phases-title", text: project.name, translate: "no" }),
          el("p", { class: "phases-sub", text: project.repo_url || "A local checkout", translate: "no" })),
        el("p", { class: "phases-sub", text: "Each phase needs the one before it. Re-running a phase marks the later ones stale." })),
      el("div", { class: "phases-grid" }, list, card));
  }

  function cardHead(ph, ...extra) {
    return el("div", { class: "phase-card-head" },
      el("p", { class: "inspector-type", text: `Phase ${ph.n} of ${PHASES.length}` }),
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
                el("span", { translate: "no" }, `${PROVIDER_NAMES[provider] || provider}, ${d.effective.model || "model unresolved"}`),
                el("span", { class: "where id", translate: "no" }, breakable(`${d.file}:${d.line}`)));
            })])) : null)));
  }

  function phaseCard(ph, byStage, runs, labels) {
    return el("article", { class: "phase-card", "aria-labelledby": "phase-title" },
      cardHead(ph),
      el("div", { class: "phase-card-body" },
        el("section", { class: "inspector-section" }, el("p", { class: "phase-text", text: ph.text })),
        ph.stages.map((st) => stageBlock(byStage[st], ph, runs, labels))));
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
      default: return `${s.reason}.`;
    }
  }

  function stageBlock(s, ph, runs, labels) {
    const button = el("button", {
      class: "button", type: "button", disabled: !(s.available && s.can_start),
      onclick: async () => {
        button.disabled = true;
        try {
          await api(`/api/projects/${served.project.id}/stages/${s.stage}/runs`, { method: "POST", body: "{}" });
          toast(`${s.label} queued.`);
        } catch (err) { toast(err.message); }
        renderPhases();
      },
    }, s.latest_run ? `Run ${s.label} again` : `Run ${s.label}`);
    const recent = runs.filter((r) => r.stage === s.stage).slice(0, 3);
    return el("section", { class: "phase-stage" },
      el("div", { class: "phase-stage-head" }, el("h3", {}, `${s.label} `, stateBadge(phaseState(s))), button),
      el("p", { class: "phase-note", text: stageNote(s, ph) }),
      recent.length ? el("ol", { class: "phase-runs", "aria-label": `${s.label} runs, newest first` },
        recent.map((r) => runItem(r, labels))) : null);
  }

  function runItem(r, labels) {
    const key = r.stale ? "stale" : r.status === "succeeded" ? "complete" : r.status;
    const upstream = Object.entries(r.inputs.upstream_run_ids);
    return el("li", { class: "phase-run" },
      el("div", { class: "phase-run-head" }, stateBadge(key),
        el("span", { class: "seen" }, "Run ", el("span", { class: "id", text: r.id.slice(0, 8) })),
        el("span", { class: "seen", text: `Started ${formatDate(r.created_at)}` })),
      r.error ? el("p", { class: "phase-error", text: r.error }) : null,
      r.stale ? el("p", { class: "phase-stale", text: r.stale_reason }) : null,
      el("dl", { class: "props" },
        el("dt", { text: "commit" }), el("dd", { class: "id", text: r.inputs.commit_sha ? r.inputs.commit_sha.slice(0, 12) : "none recorded" }),
        el("dt", { text: "upstream runs" }), el("dd", { class: upstream.length ? "id" : null,
          text: upstream.length ? upstream.map(([st, id]) => `${labels[st] || st} ${id.slice(0, 8)}`).join(", ") : "none" }),
        el("dt", { text: "code version" }), el("dd", { class: "id", text: r.inputs.code_version })));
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
    app.layout = new Layout(app.model.nodes, app.model.links);
    app.selected = app.hovered = null;
    app.orbital = false;
    app.hidden = { types: new Set(), sources: new Set(), classes: new Set() };
    document.body.classList.remove("is-empty");
    $("empty").hidden = true;
    $("empty-error").hidden = true;
    renderInference();
    renderRun();
    renderReview();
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
      const lead = !target && inferenceNodes().length > 0; // served: open on the inference path
      if (!well.hidden) { app.framed = true; if (lead) frameInference(false); else fit(false); }
      // where the inspector floats over the graph, keep the linked entity in view instead of fitting
      const overlaid = Boolean(target) && getComputedStyle(inspector).position === "fixed";
      if (target) select(target, { center: overlaid });
      if (motionOK() && !well.hidden) app.pendingFit = overlaid ? target : lead ? "inference" : true;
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
      $("view-phases").hidden = false;
      $("view-phases").closest(".segmented").classList.add("has-phases");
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
