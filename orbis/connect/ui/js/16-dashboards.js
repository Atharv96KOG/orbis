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

  // ---- Phase 3: the breakeven gate: what the same traffic would cost elsewhere

  function pvBreakeven(bundle) {
    const roi = bundle.roi && bundle.roi.roi;
    if (!roi) return pvEmpty("Run ROI-assessed to compare your API bill with what the same traffic costs elsewhere.");
    const priced = roi.routes.filter((r) => r.api_cost_usd_per_month);
    const spend = roi.totals.api_usd_per_month_p50 || priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50, 0);
    const save = (r, q = "p50") => Math.max(0, ((r.savings_usd_per_month || {})[q]) || 0);
    const saving = roi.totals.saving_usd_per_month_p50 != null ? Math.max(0, roi.totals.saving_usd_per_month_p50) : priced.reduce((a, r) => a + save(r), 0);
    const savingLo = priced.reduce((a, r) => a + save(r, "p10"), 0), savingHi = priced.reduce((a, r) => a + save(r, "p90"), 0);
    const savers = priced.filter((r) => save(r) > 0).sort((a, b) => save(b) - save(a));
    const best = (r) => Object.entries(r.categories || {}).sort((a, b) => a[1].cost_usd_per_month.p50 - b[1].cost_usd_per_month.p50)[0];
    const chance = priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50 * (r.savings_probability || 0), 0) / (priced.reduce((a, r) => a + r.api_cost_usd_per_month.p50, 0) || 1);
    const samples = (roi.range_basis || {}).samples;
    const pastBe = priced.filter((r) => r.breakeven_tokens_per_day && r.breakeven_tokens_per_day.p50 && r.tokens_per_day >= r.breakeven_tokens_per_day.p50);

    // the hero: the typical monthly saving, and how much of today's bill it is
    const figure = el("span", { class: "pv-hero-num" });
    pvCountUp(figure, saving, usd);
    const hero = saving > 0 ? el("section", { class: "pv-hero span-6" },
      el("div", { class: "pv-hero-main" },
        el("p", { class: "pv-hero-eyebrow", text: "Possible saving on your AI bill" }),
        el("p", { class: "pv-hero-figure" }, figure, el("span", { class: "pv-hero-unit", text: "a month" })),
        el("p", { class: "pv-hero-line", text: `${share(saving, spend)} of your ${usd(spend)} monthly API spend, in the typical case.` }),
        el("p", { class: "pv-hero-meta", text: `Cautious ${usd(savingLo)} · best ${usd(savingHi)} a month` })),
      el("div", { class: "pv-hero-side" },
        el("button", { class: "pv-cta", type: "button", onclick: () => pvGo(4) }, "See the way out", icon("0 0 16 16", "", "M3 8h10M9 4l4 4-4 4")),
        el("p", { class: "pv-fine", text: "If an open model holds your quality bar: Phase 5 checks it before anything moves." })))
      : el("section", { class: "pv-hero calm span-6" },
        el("div", { class: "pv-hero-main" },
          el("p", { class: "pv-hero-eyebrow", text: "Your AI bill" }),
          el("p", { class: "pv-hero-figure" }, el("span", { class: "pv-hero-num", text: usd(spend) }), el("span", { class: "pv-hero-unit", text: "a month" })),
          el("p", { class: "pv-hero-line", text: "No saving worth a migration: staying on the API is the cheapest way to run this today." })));

    // what's exposed: the inefficiencies, worst first, each with what it costs
    const exposures = [];
    const overkill = savers.filter((r) => { const q = ((r.categories || {}).managed_endpoint || {}).quality_profile; return q && (q.verdict === "better" || q.verdict === "on_par"); });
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
        { label: "Saving a month", value: usd(saving), sub: `${share(saving, spend)} of the bill`, hot: true, tip: `Typical case. Cautious ${usd(savingLo)}, best ${usd(savingHi)} a month.` },
        { label: "Saving a year", value: usdk(saving * 12), sub: "in the typical case" },
        { label: "Routes that would save", value: `${savers.length} of ${roi.routes.length}`, sub: unpriced.length ? `${unpriced.length} couldn't be priced` : "every route priced" },
        { label: "Bill after the fix", value: usd(spend - saving), sub: `${share(saving, spend)} lower` },
        { label: "Odds it pays off", value: `${Math.round(chance * 100)}%`, sub: samples ? `of ${fmt(samples)} simulated months` : "of the simulated months" },
      ]),
      saving > 0 ? pvCard("The next 12 months", "money out, staying against switching", pvCumulative(spend, spend - saving, savingLo, savingHi), 4) : null,
      pvCard("Will it pay off?", null, el("div", { class: "pv-payoff" },
        pvGauge(chance, `${Math.round(chance * 100)}%`, "of simulated months save money"),
        el("dl", { class: "pv-mini" },
          el("dt", { text: "Cautious month" }), el("dd", { text: usd(savingLo) }),
          el("dt", { text: "Typical month" }), el("dd", { class: "hot", text: usd(saving) }),
          el("dt", { text: "Good month" }), el("dd", { text: usd(savingHi) }))), saving > 0 ? 2 : 6),
      exposures.length ? pvCard("What's exposed", `${plural(exposures.length, "finding")}, worst first`, exposureList, 6, "pv-exposure-card") : null,
      pvCard("Where the saving is", "today against the cheapest alternative, a month", pvPairs(priced.map((r) => {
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
          tip: "A little more than the saving in Phase 3: here routes on the same model share one endpoint, so the integration cost counts once instead of per route." },
        { label: "Match today's quality", value: String(parity), sub: `options for ${g0.frontier_model} traffic` },
      ]),
      decision ? el("div", { class: "span-6" }, decision) : null,
      pvCard("Every way out, by monthly cost", g.workload ? plain(g.workload) : null, el("div", {}, tabs, pvLadder(rows),
        el("div", { class: "pv-key" }, el("span", { class: "k hot", text: "recommended" }), el("span", { class: "k ink", text: "today" }), el("span", { class: "k whisker", text: "likely range" }))), 4),
      pvCard("Where to rent these GPUs", "Vast.ai · RunPod · every price source, free-to-rent first", gpuMarketPanel(sl), 6),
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

  // GPUs run out: the locked provider, then up to three backups for the same GPU, and a SkyPilot file that starts
  // the replicas on the first with free machines (GET /api/projects/{id}/backup-plan, from today's prices).
  function pvBackupPlan() {
    const body = el("div", { class: "market" }, el("p", { class: "phase-note", text: "Checking which providers have free machines…" }));
    const rentable = (c) => (c.available === false ? el("span", { class: "pill warn", text: "all rented right now" })
      : c.available ? el("span", { class: "pill good", text: "free to rent now" }) : el("span", { class: "pill neutral", text: "not reported" }));
    api(`/api/projects/${served.project.id}/backup-plan`).then(({ plan, reason }) => {
      if (!plan) { body.replaceChildren(el("p", { class: "phase-note", text: plain(reason || "No backup plan yet.") })); return; }
      const rows = [...(plan.primary ? [["Main", plan.primary]] : []), ...plan.backups.map((b, i) => [`Backup ${i + 1}`, b])];
      const yaml = plan.skypilot_yaml;
      body.replaceChildren(
        rows.length ? el("table", { class: "bill-table market-table" },
          el("thead", {}, el("tr", {}, ["", "Provider", "Machine", "Pricing", "Per GPU-hour", "All replicas, per hour", "Full time, per month", "Can you rent it now?"]
            .map((h) => el("th", { scope: "col", text: h })))),
          el("tbody", {}, rows.map(([role, c]) => el("tr", { title: [c.notes, c.data && c.data.summary].filter(Boolean).join(" · ") },
            el("th", { scope: "row" }, el("strong", { text: role })),
            el("td", {}, el("strong", { text: GPU_HOSTS[c.provider] || c.provider })),
            el("td", { translate: "no", text: `${c.machines} × ${c.instance_type}` }),
            el("td", { text: ACQ_WORDS[c.acquisition] || c.acquisition }),
            el("td", { class: "num", text: `$${c.usd_per_gpu_hour.toFixed(2)}` }),
            el("td", { class: "num", text: usd(c.usd_per_hour_all_running) }),
            el("td", { class: "num", text: c.usd_per_month_full_time == null ? "only while busy" : usd(c.usd_per_month_full_time) }),
            el("td", {}, rentable(c), c.stale ? el("span", { class: "pill warn", text: "old price" }) : null,
              c.data && c.data.basis === "marketplace host" ? el("span", { class: "pill warn", title: c.data.summary, text: "individual host" }) : null)))))
          : null,
        ...(plan.notes || []).map((n) => el("p", { class: "bill-note", text: plain(n.charAt(0).toUpperCase() + n.slice(1)) + "." })),
        yaml ? el("div", { class: "pv-qs-head" },
          el("div", {}, el("strong", { text: "SkyPilot file" }),
            el("p", { text: "Starts the replicas on the first provider above with free machines, and moves down the list when one is full." })),
          el("div", { class: "pv-qs-actions" },
            el("button", { class: "button small", type: "button", onclick: () => copyText(yaml).then(() => toast("SkyPilot file copied")) },
              icon("0 0 16 16", "", "M5.5 5.5h7v7h-7ZM3.5 10.5v-7h7"), "Copy"),
            el("button", { class: "button small", type: "button", onclick: () => {
              const a = el("a", { href: URL.createObjectURL(new Blob([yaml], { type: "text/yaml" })), download: "orbis-backup.yaml" });
              document.body.append(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(a.href), 1000);
            } }, icon("0 0 16 16", "", "M8 2.5v8M4.5 7 8 10.5 11.5 7M3 13h10"), "orbis-backup.yaml"))) : null,
        yaml ? el("pre", { class: "pv-qs-code", translate: "no" }, el("code", { text: yaml })) : null,
        el("p", { class: "bill-note", text: "A rented machine bills every hour it's on; serverless bills only while it works. Free-to-rent status is from each source's latest check and changes by the hour." }));
    }).catch((err) => body.replaceChildren(el("p", { class: "phase-note", text: err.message })));
    return pvCard("Backup plan: if your GPU has no free machines", "same GPU, other providers, free-to-rent first", body, 6);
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
      pvBackupPlan(),
      (res.scenarios || []).length ? pvCard("Sized for", "replicas and cost as traffic changes", pvBars(res.scenarios.map((x) => ({
        label: x.label, sub: `${x.safe_replicas} replicas · ${x.gpus} GPUs`, value: x.cost_usd_per_month.p50, tone: "ink", text: usdk(x.cost_usd_per_month.p50) }))), 6) : null);
  }
