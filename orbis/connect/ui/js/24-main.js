  // ---------------------------------------------------------------- loading

  function showEmpty(title, text) {
    if (title) { $("empty-title").textContent = title; $("empty-text").textContent = text; }
    document.body.classList.add("is-empty");
    $("empty").hidden = false;
    well.hidden = true;
    $("list-view").hidden = true;
    inspector.hidden = true;
  }

  function load(payload) {
    if (!payload.entities.length) {
      if (served.phases) showEmpty("No System Graph yet",
        "Connect this project's repositories and run Discovery: Orbis fetches them read-only and maps the system from what they declare.");
      else showEmpty("This graph is empty",
        "The run collected no entities. reports/summary.txt in the output directory says what each connector reported.");
      return;
    }
    app.model = buildModel(payload);
    // Infrastructure mapped from Terraform gets its own layout (module by module), switchable with the inference path
    infra.on = app.model.nodes.some((n) => n.sources.some((s) => sourceKey(s) === "terraform"));
    infra.switchable = true;
    infra.mode = "inference";
    if (infra.on) prepareInfra(app.model);
    app.layout = new Layout(app.model.nodes, app.model.links);
    if (infra.on) app.layout.charge = -420;
    app.selected = app.hovered = null;
    app.hidden = { types: new Set(), sources: new Set(), classes: new Set() };
    document.body.classList.remove("is-empty");
    $("empty").hidden = true;
    $("empty-error").hidden = true;
    renderInference();
    renderRun();
    renderReview();
    renderInfraControls();
    const hash = readHash();
    app.hidden = hash.hidden;
    applyFilters({ reheat: false });
    if (hash.q) { searchInput.value = hash.q; app.query = hash.q.toLowerCase(); }
    phases.selected = hash.phase;
    app.framed = false;
    setView(hash.view === "list" ? "list" : hash.view === "phases" && served.phases ? "phases" : "graph");
    requestAnimationFrame(() => {
      resize();
      // Most of the settling happens out of sight; the last of it plays as the page arrives.
      app.layout.settle(motionOK() ? 160 : 600);
      const target = hash.entity && app.model.byId.get(hash.entity);
      const lead = !target && inferenceNodes().length > 0 && !(infra.on && infra.mode === "infrastructure"); // served: open on the inference path
      if (!well.hidden) { app.framed = true; if (lead) frameInference(false); else fit(false); }
      // where the inspector floats over the graph, keep the linked entity in view instead of fitting
      const overlaid = Boolean(target) && getComputedStyle(inspector).position === "fixed";
      if (target) select(target, { center: overlaid });
      if (motionOK() && !well.hidden) app.pendingFit = overlaid ? target : lead ? "inference" : true;
      requestDraw();
    });
  }

  // Follow the URL: an edited link, or Back and Forward through earlier selections.
  function followLocation() {
    const h = readHash();
    const want = h.view === "list" ? "list" : h.view === "phases" && served.phases ? "phases" : "graph";
    if (want === "phases" && h.phase !== phases.selected) {
      phases.selected = h.phase;
      if (app.view === "phases") renderPhases();
    }
    if (!app.model) { if (want !== app.view) setView(want); return; }
    if (hiddenKey(h.hidden) !== hiddenKey(app.hidden)) { app.hidden = h.hidden; applyFilters(); }
    if (want !== app.view) setView(want);
    if (app.view === "list" && h.q !== searchInput.value.trim()) {
      searchInput.value = h.q;
      app.query = h.q.toLowerCase();
      renderList();
    }
    const n = h.entity ? app.model.byId.get(h.entity) : null;
    if (n !== app.selected) select(n || null, { focusInspector: Boolean(n) });
  }
  window.addEventListener("hashchange", followLocation);
  window.addEventListener("popstate", followLocation);

  // with no saved choice, follow the OS when it switches between light and dark
  matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", (e) => {
    let saved = null;
    try { saved = localStorage.getItem("orbis-theme"); } catch { /* storage blocked */ }
    if (saved !== "light" && saved !== "dark") {
      document.documentElement.dataset.theme = e.matches ? "dark" : "light";
      readThemeColors();
      updateThemeControls();
      requestDraw();
    }
  });

  function init() {
    readThemeColors();
    updateThemeControls();
    new ResizeObserver(() => { if (app.model && !well.hidden) resize(); }).observe(well);
    document.fonts?.ready.then(() => {
      if (!app.model) return;
      for (const n of app.model.nodes) n.labelW = null;
      requestDraw();
    });
    reducedMotion.addEventListener?.("change", requestDraw);
    setTimeout(() => document.body.classList.remove("is-loading"), 2200);

    let payload = null;
    try {
      payload = readEmbedded();
    } catch {
      $("empty-error").textContent = "The graph embedded in this page couldn't be read. Open graph/system_graph.json instead.";
      $("empty-error").hidden = false;
    }
    // Served by the Orbis app, the page has the Phases view too.
    if (payload && payload.app && payload.app.phases) {
      served.phases = true;
      served.project = payload.app.project || null;
      served.graphRun = payload.run ? payload.run.id : null;
      $("view-phases").hidden = false;
      $("view-phases").closest(".segmented").classList.add("has-phases");
      placeThumb(false);
      for (const e of document.querySelectorAll(".served-only")) e.hidden = false;
      for (const e of document.querySelectorAll(".offline-only")) e.hidden = true;
    }
    if (payload) load(normalizePayload(payload)); else showEmpty();
    if (!app.model && served.phases && readHash().view === "phases") setView("phases");

  }

  init();
