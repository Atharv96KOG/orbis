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
