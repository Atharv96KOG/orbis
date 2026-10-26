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
