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
        await putEvidence(kind, f);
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
    ["dedicated_capacity", "We need dedicated capacity", "No shared rate limits; capacity and latency you control."],
    ["no_marketplace_hosts", "Our data can't run on machines owned by individual hosts",
      "Rules out GPU marketplaces (Vast.ai, RunPod Community Cloud), where the host controls the machine."]];
  async function hostingPanel(byStage) {
    const { assumptions } = await api(`/api/projects/${served.project.id}/assumptions`);
    const boxes = HOSTING_QUESTIONS.map(([key, label, sub]) => {
      const box = el("input", { type: "checkbox", id: `hosting-${key}`, checked: assumptions[key] ? true : null });
      return [key, box, el("label", { class: "check-row", for: `hosting-${key}` }, box,
        el("span", {}, el("strong", { text: label }), el("span", { class: "rt-sub", text: ` ${sub}` })))];
    });
    const any = HOSTING_QUESTIONS.some(([k]) => assumptions[k]);
    const noEndpoints = HOSTING_QUESTIONS.some(([k]) => k !== "no_marketplace_hosts" && assumptions[k]);
    const ruledOut = [noEndpoints ? "hosted endpoints" : null, assumptions.no_marketplace_hosts ? "marketplace hosts" : null]
      .filter(Boolean).join(" and ");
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
      el("summary", {}, chevron(), el("span", { text: any ? `Where it may run: ${ruledOut} ruled out` : "Where it may run: anywhere, hosted endpoints allowed" })),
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
            title: "Share of the simulated months (prices, traffic, utilization drawn from their ranges) in which this option costs less than today's API",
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

  // Where the shortlist's GPUs can be rented today: every rent offer the price sources hold (Vast.ai, RunPod,
  // Shadeform's neoclouds, the hyperscalers), in-stock first, from GET /api/prices/gpu-market.
  const GPU_HOSTS = { vastai: "Vast.ai", runpod: "RunPod", lambdalabs: "Lambda", aws: "AWS", azure: "Azure", gcp: "Google Cloud" };
  const MARKET_ACQ = [["", "On-demand and spot"], ["on_demand", "On-demand"], ["spot", "Spot (interruptible)"],
    ["reserved_1y", "Reserved 1 year"], ["reserved_3y", "Reserved 3 years"]];
  const perHour = (v) => `$${v < 10 ? v.toFixed(2) : v.toFixed(0)}`;

  function gpuMarketPanel(shortlist) {
    const used = [...new Set(shortlist.groups.flatMap((g) => g.candidates.flatMap((c) => (c.hardware || []).map((h) => h.gpu))))];
    const rec = shortlist.groups.map((g) => g.candidates.find((c) => g.recommendation && c.id === g.recommendation.candidate_id)).find(Boolean);
    const state = { gpu: ((rec && rec.hardware) || [])[0]?.gpu || used[0] || "A100-80GB", gpus: "", acquisition: "", in_stock: false };
    const body = el("div", { class: "market-body" }, el("p", { class: "phase-note", text: "Loading GPU prices…" }));
    const gpuSelect = el("select", { class: "field", "aria-label": "GPU" });
    const draw = async () => {
      const q = new URLSearchParams({ gpu: state.gpu, limit: "10" });
      if (state.gpus) q.set("gpus", state.gpus);
      if (state.acquisition) q.set("acquisition", state.acquisition);
      if (state.in_stock) q.set("in_stock", "true");
      try {
        const { gpus } = await api(`/api/prices/gpu-market?${q}`);
        const m = gpus[0];
        if (!m) { body.replaceChildren(el("p", { class: "phase-note", text: "No rent offers match. Try another size or pricing, or refresh prices." })); return; }
        const best = m.cheapest_in_stock;
        body.replaceChildren(
          el("p", { class: "group-summary" }, el("strong", { text: `${m.offers} offers from ${m.providers.length} providers` }),
            ` · ${m.in_stock} free to rent now · ${perHour(m.usd_per_gpu_hour.p10)}–${perHour(m.usd_per_gpu_hour.p90)} per GPU-hour (median ${perHour(m.usd_per_gpu_hour.p50)})`,
            best ? el("span", {}, " · cheapest you can rent now: ", el("strong", { text: `${GPU_HOSTS[best.provider] || best.provider} ${perHour(best.usd_per_gpu_hour)}` })) : ""),
          el("table", { class: "bill-table market-table" },
            el("thead", {}, el("tr", {}, ["Provider", "Machine", "Pricing", "Per GPU-hour", "Machine per month", "Can you rent it now?"].map((h) => el("th", { scope: "col", text: h })))),
            el("tbody", {}, m.top.map((o) => el("tr", { title: o.notes || "" },
              el("th", { scope: "row" }, el("strong", { text: GPU_HOSTS[o.provider] || o.provider })),
              el("td", { translate: "no", text: `${o.gpus_per_instance}× · ${o.instance_type}` }),
              el("td", { text: ACQ_WORDS[o.acquisition] || o.acquisition }),
              el("td", { class: "num", text: perHour(o.usd_per_gpu_hour) }),
              el("td", { class: "num", text: usd(o.usd_per_instance_month) }),
              el("td", {}, o.available === false ? el("span", { class: "pill warn", text: "all rented right now", title: "Every machine of this type is being used by other customers right now. The provider still offers it: check again later, or pick another." })
                : o.available ? el("span", { class: "pill good", text: "free to rent now" }) : el("span", { class: "pill neutral", text: "not reported" }),
                o.stale ? el("span", { class: "pill warn", text: "stale" }) : null))))),
          el("p", { class: "bill-note", text: "Prices per GPU-hour for a whole machine of that size, from each source's latest snapshot. Vast.ai is the median of reliable host listings; RunPod reports live how many are free to rent for each machine size. Hover a row for its source notes." }));
      } catch (err) { body.replaceChildren(el("p", { class: "phase-note", text: err.message })); }
    };
    api("/api/prices/gpu-market?limit=1").then(({ gpus }) => {
      const all = gpus.map((g) => g.gpu).sort();
      const order = [...used.filter((g) => all.includes(g)), ...all.filter((g) => !used.includes(g))];
      if (!order.includes(state.gpu) && order.length) state.gpu = order[0];
      gpuSelect.replaceChildren(...order.map((g) => el("option", { value: g, text: used.includes(g) ? `${g} (on the shortlist)` : g, selected: g === state.gpu ? true : null })));
      draw();
    }).catch((err) => body.replaceChildren(el("p", { class: "phase-note", text: err.message })));
    gpuSelect.addEventListener("change", (e) => { state.gpu = e.target.value; draw(); });
    const sizeSelect = el("select", { class: "field", "aria-label": "GPUs per machine", onchange: (e) => { state.gpus = e.target.value; draw(); } },
      [["", "Any machine size"], ["1", "1 GPU"], ["2", "2 GPUs"], ["4", "4 GPUs"], ["8", "8 GPUs"]].map(([v, t]) => el("option", { value: v, text: t })));
    const acqSelect = el("select", { class: "field", "aria-label": "Pricing", onchange: (e) => { state.acquisition = e.target.value; draw(); } },
      MARKET_ACQ.map(([v, t]) => el("option", { value: v, text: t })));
    const stock = el("input", { type: "checkbox", id: "market-in-stock", onchange: (e) => { state.in_stock = e.target.checked; draw(); } });
    return el("div", { class: "market" },
      el("div", { class: "toolbar" }, gpuSelect, sizeSelect, acqSelect,
        el("label", { class: "check-row", for: "market-in-stock" }, stock, el("span", { text: "Only machines free to rent now" }))),
      body);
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
