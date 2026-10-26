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
