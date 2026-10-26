  function phasesContent(project, projects, rail, runs, detections, bundle = {}) {
    const byStage = Object.fromEntries(rail.map((st) => [st.stage, st]));
    const labels = Object.fromEntries(rail.map((st) => [st.stage, st.label]));
    const current = SHOWN_PHASES.find((ph) => ph.n === phases.selected)
      || (byStage.discovered.status !== "complete" ? SHOWN_PHASES[0] : null)
      || SHOWN_PHASES.find((ph) => ph.n > 1 && ph.stages.some((st) => byStage[st].status !== "complete"))
      || SHOWN_PHASES[SHOWN_PHASES.length - 1];
    return el("div", { class: "phases-inner pv" },
      el("div", { class: "phases-head" },
        el("div", {}, el("h2", { class: "phases-title", text: project.name, translate: "no" }),
          el("p", { class: "phases-sub", text: repositoriesLine(bundle.sources), translate: "no" })),
        projectBar(project, projects)),
      journeyBar(byStage, current, bundle, detections),
      el("article", { class: "pv-phase", "aria-labelledby": "pv-phase-title" },
        pvHead(current, byStage, labels),
        pvDashboard(current, byStage, bundle, detections),
        pvWorkings(current, byStage, runs, labels, detections)));
  }

  function repositoriesLine(listing) {
    const names = ((listing && listing.sources) || []).map((src) => src.name);
    return names.length ? `${plural(names.length, "repository", "repositories")}: ${names.join(", ")}` : "No repositories connected yet";
  }

  function cardHead(ph, ...extra) {
    return el("div", { class: "phase-card-head" },
      el("p", { class: "inspector-type", text: `Phase ${ph.n} of ${SHOWN_PHASES.length}` }),
      el("h2", { class: "inspector-title", id: "phase-title", text: ph.title }), ...extra);
  }

  function discoveryCard(ph, s, detections) {
    const run = s.latest_run;
    const groups = detections.services
      .map((g) => ({ service: g.service, calls: g.detections.filter((d) => d.layer === "call_site" && d.status !== "rejected") }))
      .filter((g) => g.calls.length);
    const frontier = groups.flatMap((g) => g.calls.filter((d) => FRONTIER.has(d.effective.provider)));
    let summary;
    if (!run) summary = "Discovery hasn't run for this project. Connect its repositories above, then run it.";
    else if (s.status === "complete") {
      const pins = run.inputs.snapshot_ids.filter((id) => id.startsWith("repo:"));
      const read = pins.length === 1 && run.inputs.commit_sha ? `one repository at commit ${run.inputs.commit_sha.slice(0, 12)}`
        : plural(pins.length, "repository", "repositories");
      const found = frontier.length
        ? `It found ${plural(frontier.length, "frontier model call")}, shown in the orb's color on the graph.`
        : "It found no frontier model calls.";
      summary = `Read ${read}, ${formatDate(run.finished_at)}. The System Graph is its map of the system. ${found}`;
    } else if (s.status === "failed") summary = "Discovery failed. Fix the cause below, then run it again.";
    else summary = "Discovery is fetching and reading the repositories.";
    const showPath = app.model && inferenceNodes().length
      ? el("button", { class: "button", type: "button", onclick: () => { setView("graph"); frameInference(true); } }, "Show the inference path")
      : null;
    const runtime = el("div", { class: "phase-results" });
    fillRuntime(runtime);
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
                el("span", { translate: "no" }, `${PROVIDER_NAMES[provider] || provider}, ${d.effective.model || "model unresolved"}`,
                  d.use ? useChip(d) : null),
                el("span", { class: "where id", translate: "no" }, breakable(`${d.file}:${d.line}`)));
            })])) : null),
        runtime));
  }

  function phaseCard(ph, byStage, runs, labels) {
    const results = el("div", { class: "phase-results" });
    fillResults(ph, byStage, results);
    return el("article", { class: "phase-card", "aria-labelledby": "phase-title" },
      cardHead(ph),
      el("div", { class: "phase-card-body" },
        el("section", { class: "inspector-section" }, el("p", { class: "phase-text", text: ph.text })),
        ph.stages.map((st) => stageBlock(byStage[st], ph, runs, labels, byStage)),
        results));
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
      case "gated": return `${s.reason}.`;
      default: return `${s.reason}.`;
    }
  }

  async function startStage(s, params = {}) {
    if (s.stage === "registered" && !("config" in params) && pendingConfig.registered) params = { ...params, config: pendingConfig.registered };
    // Same reason as the config above: the header's generic "Run Simulated again" must reuse whichever mode
    // (single vs compare, and its candidate count) was last looked at for THIS lock, not silently fall back to
    // single mode and make a compare result look like it vanished.
    if (s.stage === "simulated" && !("mode" in params) && pendingConfig.simulated) params = { ...params, ...pendingConfig.simulated };
    try {
      await api(`/api/projects/${served.project.id}/stages/${s.stage}/runs`,
        { method: "POST", body: JSON.stringify({ params }) });
      toast(`${s.label} queued.`);
    } catch (err) { toast(err.message); }
    renderPhases();
  }

  function stageBlock(s, ph, runs, labels, byStage) {
    const gated = s.status === "gated";
    const button = el("button", {
      class: "button", type: "button", disabled: !(s.available && s.can_start) || gated || s.stage === "locked",
      title: s.stage === "locked" ? "Lock a candidate from the shortlist below" : null,
      onclick: async () => { button.disabled = true; await startStage(s); },
    }, s.latest_run ? `Run ${s.label} again` : `Run ${s.label}`);
    const recent = runs.filter((r) => r.stage === s.stage).slice(0, 3);
    let override = null;
    if (gated && s.override) {
      const reason = el("input", { class: "field", type: "text", placeholder: "Why go ahead anyway?",
        "aria-label": "Reason for overriding the gate", maxlength: "500" });
      override = el("form", { class: "override", onsubmit: async (e) => {
        e.preventDefault();
        if (!reason.value.trim()) { toast("Give a reason: the run records it."); return; }
        await startStage(s, { [s.override]: reason.value.trim() });
      } }, reason, el("button", { class: "button", type: "submit" }, "Run anyway"));
    }
    const note = s.status === "complete" && s.available ? null : stageNote(s, ph);
    const latest = recent[0];
    return el("section", { class: "phase-stage" },
      el("div", { class: "phase-stage-head" }, el("h3", {}, `${s.label} `, stateBadge(phaseState(s))), button),
      note ? el("p", { class: "phase-note", text: note }) : null,
      override,
      latest ? runProblems(latest, labels, byStage) : null,
      latest ? el("details", { class: "bill subtle run-history" },
        el("summary", {}, chevron(), el("span", { text: `Last run ${formatDate(latest.created_at)}` })),
        el("ol", { class: "phase-runs", "aria-label": `${s.label}: runs, newest first` },
          recent.map((r) => runItem(r, labels, byStage)))) : null);
  }

  // Which of a run's recorded upstream runs are no longer the stage's current one -- derived from the run ids
  // themselves, never a guess from an error message.
  function outdatedUpstream(r, byStage) {
    if (!byStage) return [];
    return Object.entries(r.inputs.upstream_run_ids).filter(([st, id]) => {
      const current = byStage[st] && byStage[st].current_run_id;
      return current && current !== id;
    });
  }

  // what's wrong with a run, kept in view: a replaced input, an error, a stale reason
  function runProblems(r, labels, byStage) {
    const outdated = outdatedUpstream(r, byStage);
    const parts = [
      outdated.length ? el("p", { class: "phase-stale", text: `Built on an older ${listJoin(outdated.map(([st]) => labels[st] || st))} run. ${r.status === "failed" ? "This error may no longer apply: run it again." : "Run it again to bring it up to date."}` }) : null,
      r.error ? el("p", { class: "phase-error", text: r.error }) : null,
      r.stale && !outdated.length ? el("p", { class: "phase-stale", text: r.stale_reason }) : null,
    ].filter(Boolean);
    return parts.length ? el("div", {}, parts) : null;
  }

  function runItem(r, labels, byStage) {
    const key = r.stale ? "stale" : r.status === "succeeded" ? "complete" : r.status;
    const upstream = Object.entries(r.inputs.upstream_run_ids);
    const outdated = outdatedUpstream(r, byStage);
    return el("li", { class: "phase-run" },
      el("div", { class: "phase-run-head" }, stateBadge(key),
        el("span", { class: "seen" }, "Run ", el("span", { class: "id", text: r.id.slice(0, 8) })),
        el("span", { class: "seen", text: `Started ${formatDate(r.created_at)}` })),
      outdated.length ? el("p", { class: "seen", text: `Used ${outdated.map(([st, id]) => `${labels[st] || st} run ${id.slice(0, 8)}`).join(", ")}, since replaced.` }) : null,
      el("dl", { class: "props" },
        el("dt", { text: "commit" }), el("dd", { class: "id", text: r.inputs.commit_sha ? r.inputs.commit_sha.slice(0, 12) : "none recorded" }),
        el("dt", { text: "upstream runs" }), el("dd", { class: upstream.length ? "id" : null,
          text: upstream.length ? upstream.map(([st, id]) => `${labels[st] || st} ${id.slice(0, 8)}`).join(", ") : "none" }),
        el("dt", { text: "code version" }), el("dd", { class: "id", text: r.inputs.code_version })));
  }
