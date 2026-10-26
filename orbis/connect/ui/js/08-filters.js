  // ---------------------------------------------------------------- filters

  function applyFilters({ reheat = true } = {}) {
    const h = app.hidden;
    for (const n of app.model.nodes) {
      n.visible = !h.types.has(n.type) && (n.sources.length === 0 || n.sources.some((s) => !h.sources.has(s)))
        && !(infra.on && (h.types.has(`cat:${n.cat}`) || infraHidden(n)));
    }
    if (infra.on) rebuildRollups(app.model);
    for (const l of app.model.links) l.visible = !h.classes.has(l.cls) && l.s.visible && l.t.visible;
    if (infra.on && infra.mode === "inference") { layInference(app.model); reheat = false; }
    if (infra.on && infra.mode === "infrastructure") hideLoose(app.model);
    if (app.selected && !app.selected.visible) select(null);
    app.layout.links = app.model.links;
    app.layout.refresh();
    if (reheat) {
      if (motionOK()) app.layout.heat(0.35); else { app.layout.heat(0.35); app.layout.settle(); }
    }
    renderFilters();
    if (app.view === "list") renderList();
    updateCanvasLabel();
    syncHash();
    requestDraw();
  }

  function toggleFilter(kind, key) {
    const set = app.hidden[kind];
    if (set.has(key)) set.delete(key); else set.add(key);
    applyFilters();
  }

  function filterRow(kind, key, swatch, label, count, note) {
    const shown = !app.hidden[kind].has(key);
    return el("li", {},
      el("button", {
        class: "filter-row", type: "button", "aria-pressed": shown ? "true" : "false",
        title: note || null, onclick: () => toggleFilter(kind, key),
      }, swatch, el("span", { class: "label", text: label }),
      el("span", { class: "count", text: fmt(count) })));
  }

  function glyphSwatch(type) {
    return icon("0 0 16 16", "swatch glyph", GLYPHS[type] || GLYPHS.unknown);
  }

  function categorySwatch(c) { // the category's first glyph, ringed in its hue
    return svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" },
      svgEl("path", { d: "M15.4 6.6A7 7 0 1 0 15.4 11.4", stroke: `var(--cat-${c === "observe" ? "observe" : c})`, "stroke-width": "2", fill: "none" }),
      svgEl("path", { d: RES_GLYPHS[CATEGORIES[c].glyphs[0]], transform: "translate(4.4 4.4) scale(.55)", "stroke-width": "2.2", fill: "none" }));
  }

  function sourceSwatch(name) {
    const s = svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" },
      svgEl("path", { d: "M14.6 6.2A6.2 6.2 0 1 0 14.6 11.8", stroke: sourceVar(name), "stroke-width": "2.4" }));
    return s;
  }

  function classSwatch(cls) {
    const line = svgEl("path", { d: "M2 9h14", "stroke-width": "1.8" });
    if (CLASSES[cls].dash.length) line.setAttribute("stroke-dasharray", CLASSES[cls].dash.join(" "));
    return svgEl("svg", { viewBox: "0 0 18 18", class: "swatch", "aria-hidden": "true", focusable: "false" }, line);
  }

  function renderFilters() {
    const m = app.model;
    const typeCounts = new Map(), sourceCounts = new Map(), classCounts = new Map();
    for (const n of m.nodes) {
      typeCounts.set(n.type, (typeCounts.get(n.type) || 0) + 1);
      for (const s of n.sources) sourceCounts.set(s, (sourceCounts.get(s) || 0) + 1);
    }
    for (const l of m.links) classCounts.set(l.cls, (classCounts.get(l.cls) || 0) + 1);

    if (infra.on) { // what a block is for, not one "infrastructure as code" row
      const catCounts = new Map();
      for (const n of m.nodes) if (!n.rollup) catCounts.set(n.cat, (catCounts.get(n.cat) || 0) + 1);
      $("types-heading").textContent = "Kinds of infrastructure";
      $("type-filters").replaceChildren(...CATEGORY_ORDER.filter((c) => catCounts.has(c)).map((c) =>
        filterRow("types", `cat:${c}`, categorySwatch(c), CATEGORIES[c].label, catCounts.get(c))));
    } else {
      $("type-filters").replaceChildren(...TYPE_ORDER.filter((t) => typeCounts.has(t)).map((t) =>
        filterRow("types", t, glyphSwatch(t), TYPE_LABELS[t], typeCounts.get(t))));
    }
    const sources = [...sourceCounts.entries()].sort((a, b) => b[1] - a[1] || (a[0] < b[0] ? -1 : 1));
    $("source-filters").replaceChildren(...sources.map(([s, c]) =>
      filterRow("sources", s, sourceSwatch(s), s, c, SOURCE_HUES.has(sourceKey(s)) ? null : "Sources beyond AWS, Terraform and GitHub share the neutral color")));
    $("class-filters").replaceChildren(...CLASS_ORDER.filter((c) => classCounts.has(c)).map((c) =>
      filterRow("classes", c, classSwatch(c), CLASSES[c].label, classCounts.get(c), `${CLASSES[c].label}: ${CLASSES[c].note}`)));
  }
