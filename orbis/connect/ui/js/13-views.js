  // ---------------------------------------------------------------- views, hash, canvas label

  function setView(view, { focus = false } = {}) {
    if (view === "phases" && !served.phases) return;
    if (view !== "phases" && !app.model) { // no graph: leaving the phases goes back to the empty state
      if (app.view === "phases") { app.view = "graph"; showView(); syncHash(); }
      return;
    }
    app.view = view;
    showView();
    if (view !== "phases") clearTimeout(phases.timer);
    if (view === "list") { closeResults(); renderListHead(); renderList(); }
    else if (view === "phases") { closeResults(); renderPhases(); }
    else {
      app.query = "";
      requestAnimationFrame(() => {
        resize();
        if (!app.framed) { app.framed = true; if (inferenceNodes().length) frameInference(false); else fit(false); }
      });
    }
    if (focus) (view === "list" ? $("list-view").querySelector("button") : view === "phases" ? $("phases-view") : canvas)?.focus?.();
    syncHash();
  }

  // The view switcher's highlight: one pill that slides onto the pressed button. A click animates it; anything
  // else that moves the buttons (first paint, the Phases button appearing, fonts loading, a narrower window, the
  // empty state hiding Graph and List) puts it in place without a slide.
  const segmented = $("view-graph").closest(".segmented");
  const thumb = segmented.querySelector(".segmented-thumb");

  function placeThumb(animate) {
    const pressed = segmented.querySelector('button[aria-pressed="true"]');
    if (!pressed || pressed.hidden || pressed.offsetParent === null || !pressed.offsetWidth) {
      thumb.classList.remove("is-placed");
      return;
    }
    const slide = animate && thumb.classList.contains("is-placed");  // never slide in from a stale spot
    if (!slide) segmented.classList.add("no-slide");
    // sub-pixel geometry (offsetLeft/offsetWidth round to whole pixels), relative to the pill's padding box
    const box = pressed.getBoundingClientRect(), track = segmented.getBoundingClientRect();
    thumb.style.width = `${box.width}px`;
    thumb.style.transform = `translateX(${box.left - track.left - segmented.clientLeft}px)`;
    thumb.classList.add("is-placed");
    if (!slide) {
      void thumb.offsetWidth;  // commit the jump before transitions come back
      segmented.classList.remove("no-slide");
    }
  }

  if ("ResizeObserver" in window) {
    const settle = new ResizeObserver(() => placeThumb(false));
    settle.observe(segmented);
    for (const b of segmented.querySelectorAll("button")) settle.observe(b);
  }
  addEventListener("resize", () => placeThumb(false));

  function showView() {
    const view = app.view;
    for (const [id, v] of [["view-graph", "graph"], ["view-list", "list"], ["view-phases", "phases"]]) {
      $(id).setAttribute("aria-pressed", view === v ? "true" : "false");
    }
    placeThumb(true);
    document.body.classList.toggle("is-phases", view === "phases");
    well.hidden = view !== "graph" || !app.model;
    $("list-view").hidden = view !== "list";
    $("phases-view").hidden = view !== "phases";
  }
  $("view-graph").addEventListener("click", () => setView("graph"));
  $("view-list").addEventListener("click", () => setView("list"));
  $("view-phases").addEventListener("click", () => setView("phases"));

  const HIDE_KINDS = ["types", "sources", "classes"];

  // The URL carries the selection, the view, the filters and the list search, so any state can be linked.
  function hashFor(entity) {
    const params = new URLSearchParams();
    if (entity) params.set("entity", entity.id);
    if (app.view !== "graph") params.set("view", app.view);
    if (app.view === "phases" && phases.selected) params.set("phase", String(phases.selected));
    const hide = HIDE_KINDS.flatMap((k) => [...app.hidden[k]].sort().map((v) => `${k}:${v}`));
    if (hide.length) params.set("hide", hide.join(","));
    if (app.view === "list" && searchInput.value.trim()) params.set("q", searchInput.value.trim());
    const hash = params.toString();
    return hash ? `#${hash}` : "";
  }

  function syncHash() {
    history.replaceState(null, "", hashFor(app.selected) || location.pathname + location.search);
  }

  function readHash() {
    const params = new URLSearchParams(location.hash.slice(1));
    const hidden = { types: new Set(), sources: new Set(), classes: new Set() };
    for (const token of (params.get("hide") || "").split(",")) {
      const i = token.indexOf(":");
      if (i > 0 && hidden[token.slice(0, i)] && token.slice(i + 1)) hidden[token.slice(0, i)].add(token.slice(i + 1));
    }
    return { entity: params.get("entity"), view: params.get("view"), q: params.get("q") || "", hidden,
             phase: Number(params.get("phase")) || null };
  }
  const hiddenKey = (hidden) => HIDE_KINDS.map((k) => [...hidden[k]].sort().join(",")).join("|");

  function updateCanvasLabel() {
    const visible = app.model.nodes.filter((n) => n.visible).length;
    canvas.setAttribute("aria-label",
      `Dependency graph showing ${plural(visible, "entity", "entities")}. Use search or the list view to reach any entity by keyboard.`);
  }

  // ---------------------------------------------------------------- theme

  const themeToggle = $("theme-toggle");

  function updateThemeControls() {
    const dark = document.documentElement.dataset.theme === "dark";
    themeToggle.setAttribute("aria-checked", dark ? "true" : "false");
    document.querySelector('meta[name="theme-color"]').setAttribute("content", dark ? "#1D2129" : "#E6E4E0");
  }

  function setTheme(next, origin) {
    const apply = () => {
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem("orbis-theme", next); } catch { /* storage blocked: the choice lasts this visit */ }
      readThemeColors();
      updateThemeControls();
      if (app.model) draw();
    };
    if (!document.startViewTransition || !motionOK()) { apply(); return; }
    const rect = (origin || themeToggle).getBoundingClientRect();
    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
    const r = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    const root = document.documentElement.style;
    root.setProperty("--eclipse-x", `${x}px`);
    root.setProperty("--eclipse-y", `${y}px`);
    root.setProperty("--eclipse-r", `${r}px`);
    // A quick second switch skips the first transition; that's expected, not an error.
    const transition = document.startViewTransition(apply);
    transition.ready.catch(() => {});
    transition.finished.catch(() => {});
  }

  themeToggle.addEventListener("click", () => {
    setTheme(document.documentElement.dataset.theme === "dark" ? "light" : "dark", themeToggle);
  });

  // ---------------------------------------------------------------- toast

  let toastTimer = 0;
  function toast(message) {
    const t = $("toast");
    t.textContent = message;
    t.classList.add("is-shown");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.remove("is-shown"), 3200);
  }

  // ---------------------------------------------------------------- keyboard

  document.addEventListener("keydown", (e) => {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const typing = isTyping(e.target);
    if (e.key === "Escape") {
      if (infra.mode === "module") { leaveModule(); return; }
      if (document.body.classList.contains("rail-open")) { setRail(false); return; }
      if (app.selected) { closeInspector(); return; }
      return;
    }
    if (typing || !app.model) return;
    const actions = {
      "/": () => searchInput.focus(),
      g: () => setView("graph"),
      l: () => setView("list"),
      p: () => setView("phases"),
      f: () => app.view === "graph" && fit(true),
      "+": () => zoomAt(viewW / 2, viewH / 2, 1.3, true),
      "=": () => zoomAt(viewW / 2, viewH / 2, 1.3, true),
      "-": () => zoomAt(viewW / 2, viewH / 2, 1 / 1.3, true),
      t: () => themeToggle.click(),
      "?": () => $("shortcuts").showModal(),
      ArrowUp: () => pan(0, 1, e.shiftKey),
      ArrowDown: () => pan(0, -1, e.shiftKey),
      ArrowLeft: () => pan(1, 0, e.shiftKey),
      ArrowRight: () => pan(-1, 0, e.shiftKey),
    };
    const action = actions[e.key.length === 1 ? e.key.toLowerCase() : e.key];
    if (action) { e.preventDefault(); action(); }
  });

  function pan(dx, dy, far) {
    if (app.view !== "graph") return;
    const step = far ? 240 : 80;
    moveCamera({ k: app.cam.k, x: app.cam.x + dx * step, y: app.cam.y + dy * step }, true);
  }

  $("shortcuts-open").addEventListener("click", () => $("shortcuts").showModal());
  $("zoom-in").addEventListener("click", () => zoomAt(viewW / 2, viewH / 2, 1.3, true));
  $("zoom-out").addEventListener("click", () => zoomAt(viewW / 2, viewH / 2, 1 / 1.3, true));
  $("zoom-fit").addEventListener("click", () => fit(true));

  // ---------------------------------------------------------------- filters drawer (small screens)

  const railToggle = $("rail-toggle");
  function setRail(open) {
    document.body.classList.toggle("rail-open", open);
    railToggle.setAttribute("aria-expanded", open ? "true" : "false");
    railToggle.setAttribute("aria-label", open ? "Hide filters" : "Show filters");
    if (open) $("rail").querySelector("button")?.focus();
  }
  railToggle.addEventListener("click", () => setRail(!document.body.classList.contains("rail-open")));
  document.addEventListener("pointerdown", (e) => {
    if (document.body.classList.contains("rail-open") && !e.target.closest("#rail, #rail-toggle")) setRail(false);
  });

  // ---------------------------------------------------------------- opening files

  const dropOverlay = $("drop-overlay");
  let dragDepth = 0;
  const hasFiles = (e) => e.dataTransfer && [...e.dataTransfer.types].includes("Files");

  window.addEventListener("dragenter", (e) => { if (hasFiles(e)) { dragDepth++; dropOverlay.hidden = false; } });
  window.addEventListener("dragleave", () => { dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) dropOverlay.hidden = true; });
  window.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  window.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    dropOverlay.hidden = true;
    const file = e.dataTransfer.files[0];
    if (file) openFile(file);
  });
  $("file-input").addEventListener("change", (e) => { if (e.target.files[0]) openFile(e.target.files[0]); });

  function openFile(file) {
    file.text().then((text) => {
      load(normalizePayload(JSON.parse(text), file.name));
    }).catch((err) => {
      const message = err instanceof SyntaxError
        ? `${file.name} isn't valid JSON. Open graph/system_graph.json from an orbis-connect output directory.`
        : err.message;
      const box = $("empty-error");
      box.textContent = message;
      box.hidden = false;
      if (app.model) toast(message);
    });
  }
