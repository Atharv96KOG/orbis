  // ---------------------------------------------------------------- phases (served by the Orbis app)

  // The phases, each gating the next; every one runs here, in the server's worker.
  const served = { phases: false, project: null, graphRun: null };
  const phases = { selected: null, timer: 0, token: 0, discovering: false };
  const PHASES = [
    { n: 1, title: "Discovery", stages: ["discovered"],
      text: "Fetches your repositories read-only, maps the System Graph from them, and finds every model call in the code." },
    { n: 2, title: "Traffic fingerprint", stages: ["profiled"], milestone: "M2",
      text: "Your real volume, token sizes and traffic shape, read from logs and usage exports you already have." },
    { n: 3, title: "Breakeven gate", stages: ["roi_assessed"], milestone: "M3",
      text: "Is moving off the API worth it? Today's spend against the full cost of each alternative." },
    { n: 4, title: "Shortlist, then lock", stages: ["shortlisted", "locked"], milestone: "M4",
      text: "The best few options across clouds, GPUs and hosted endpoints, then one locked as the decision." },
    { n: 5, title: "Measure", stages: ["registered"], milestone: "M5",
      text: "One short benchmark on the locked GPU, priced first, that replaces the speed estimate with a measurement." },
    { n: 6, title: "Size and configure", stages: ["simulated"], milestone: "M5",
      text: "How to run it: replicas, GPUs, precision and batch size, written out as launch settings." },
    { n: 7, title: "Canary", stages: ["canaried"], milestone: "M6",
      text: "Shadow, then weighted canary traffic on the recommended configuration. Predicted versus measured " +
            "results earn the calibrated tier, and verified savings become the invoice." },
    { n: 8, title: "Drift watch", stages: ["monitored"], milestone: "M7",
      text: "Usage, prices and model releases watched over time, with an alert only when the recommendation " +
            "changes, the SLO is at risk, or cost moves." },
  ];
  const SHOWN_PHASES = PHASES;
  const PHASE_STATE = {
    complete: { cls: "good", label: "Complete", d: "M3.5 8.5 6.5 11.5 12.5 4.5" },
    running: { cls: "active", label: "Running", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    queued: { cls: "active", label: "Queued", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM8 5v3.2l2 1.3" },
    ready: { cls: "neutral", label: "Ready", d: "M8 3.5a4.5 4.5 0 1 1 0 9a4.5 4.5 0 1 1 0-9Z" },
    blocked: { cls: "neutral", label: "Waiting", d: "M5.5 7.5v-2a2.5 2.5 0 0 1 5 0v2M4.5 7.5h7v5.5h-7Z" },
    stale: { cls: "warn", label: "Stale", d: "M8 2.5 14 13H2ZM8 6.5v3M8 11.3v.01" },
    gated: { cls: "warn", label: "Gated", d: "M5.5 7.5v-2a2.5 2.5 0 0 1 5 0v2M4.5 7.5h7v5.5h-7Z" },
    failed: { cls: "critical", label: "Failed", d: "M8 2.5a5.5 5.5 0 1 1 0 11a5.5 5.5 0 1 1 0-11ZM6 6l4 4M10 6l-4 4" },
    unavailable: { cls: "neutral", label: "Not built yet", d: "M4 8h8" },
    notrun: { cls: "neutral", label: "Not run", d: "M4 8h8" },
  };
  const PROVIDER_NAMES = {
    openai: "OpenAI", anthropic: "Anthropic", google: "Google", bedrock: "Bedrock", azure_openai: "Azure OpenAI",
    vllm: "vLLM", sglang: "SGLang", tgi: "TGI", triton: "Triton", self_hosted: "Self-hosted", unknown: "Unknown",
  };
  const FRONTIER = new Set(["openai", "anthropic", "google", "bedrock", "azure_openai"]);

  function phaseState(s) {
    if (s.stage === "discovered" && !s.latest_run) return "notrun";
    return !s.available && !s.latest_run ? "unavailable" : s.status;
  }
  function stateBadge(key) {
    const st = PHASE_STATE[key] || PHASE_STATE.ready;
    return el("span", { class: "phase-state" }, icon("0 0 16 16", `status-icon ${st.cls}`, st.d), st.label);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      credentials: "same-origin", headers: { Accept: "application/json", "Content-Type": "application/json" },
      ...options,
    });
    if (res.status === 401) throw Object.assign(new Error("Sign in to see this project's phases."), { signIn: true });
    const body = res.status === 204 ? null : await res.json().catch(() => null);
    if (!res.ok) throw new Error(body && typeof body.detail === "string" ? body.detail : `The server answered ${res.status}.`);
    return body;
  }

  // a file stored as the project's evidence of `kind` (orbis.platform.evidence), as it is: the one upload path
  async function putEvidence(kind, file) {
    const res = await fetch(`/api/projects/${served.project.id}/evidence/${kind}?name=${encodeURIComponent(file.name)}`,
      { method: "PUT", credentials: "same-origin", body: file });
    const body = await res.json().catch(() => null);
    if (!res.ok) throw new Error(body && body.detail ? String(body.detail) : `The server answered ${res.status}.`);
    return body;
  }

  const phasesMessage = (title, text, action = null) => el("div", { class: "phases-message" },
    el("h2", { class: "empty-title", text: title }), el("p", { class: "empty-text", text }), action);

  // Phases read as plain sentences: whatever renders (much of it arrives from the server, later than the page),
  // prose loses its "(asides)" and a long footnote shows its first sentence, the rest on hover. Code, ids,
  // commands, inputs and tables keep their text exactly.
  const KEEP_EXACT = "pre, code, textarea, input, select, option, .id, .copy-box, .field, svg, .sources";
  function tidyPhases(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    for (let t = walker.nextNode(); t; t = walker.nextNode()) if (t.nodeValue.includes("(")) nodes.push(t);
    for (const t of nodes) if (!t.parentElement.closest(KEEP_EXACT)) t.nodeValue = plain(t.nodeValue);
    for (const li of root.querySelectorAll(".notes li, .bill-note, .phase-note")) {
      if (li.children.length || li.dataset.full) continue;
      const text = li.textContent.trim(), first = text.match(/^.{40,}?[.;](?=\s+[A-Z])/);
      if (first && text.length > first[0].length + 20) { li.dataset.full = "1"; li.title = text; li.textContent = first[0].replace(/;$/, "."); }
    }
  }
  new MutationObserver((records) => {
    for (const r of records) for (const n of r.addedNodes) if (n.nodeType === 1) tidyPhases(n);
  }).observe($("phases-view"), { childList: true, subtree: true });

  async function renderPhases() {
    clearTimeout(phases.timer);
    const box = $("phases-view");
    const token = ++phases.token;
    try {
      const { projects } = await api("/api/projects");
      if (!served.project) served.project = projects[0] || null;
      if (!served.project) {
        box.replaceChildren(phasesMessage("Start a project",
          "A project is one system: the repositories it's built from, and what Orbis finds in them.", newProjectForm(true)));
        return;
      }
      const id = served.project.id;
      const optional = (path) => api(`/api/projects/${id}/${path}`).catch(() => null); // a phase not run yet has nothing
      const [{ project, rail }, { runs }, detections, sources, roi, fingerprints, shortlist, lock, registration, simulation] = await Promise.all([
        api(`/api/projects/${id}`), api(`/api/projects/${id}/runs`), api(`/api/projects/${id}/detections`), optional("sources"),
        optional("roi"), optional("fingerprints"), optional("shortlist"), optional("lock"), optional("registration"), optional("simulation")]);
      if (token !== phases.token || app.view !== "phases") return;
      // The graph on this page is the one Discovery mapped when it loaded: a newer one needs the page again
      const discovered = rail.find((st) => st.stage === "discovered");
      const discovering = discovered.status === "running" || discovered.status === "queued";
      const newer = discovered.status === "complete" && discovered.latest_run && discovered.latest_run.id !== served.graphRun;
      if (phases.discovering && !discovering && newer) { location.reload(); return; }
      phases.discovering = discovering;
      box.replaceChildren(phasesContent(project, projects, rail, runs, detections,
        { sources, roi, fingerprints, shortlist, lock, registration, simulation }));
      if (rail.some((st) => st.status === "running" || st.status === "queued")) phases.timer = setTimeout(renderPhases, 1500);
    } catch (err) {
      if (token !== phases.token) return;
      box.replaceChildren(phasesMessage(err.signIn ? "Sign in first" : "The phases didn't load", err.message,
        err.signIn ? el("a", { class: "button", href: "/auth/login/github" }, "Sign in") : null));
    }
  }
