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
