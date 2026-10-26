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
