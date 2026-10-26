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
