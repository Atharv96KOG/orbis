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
