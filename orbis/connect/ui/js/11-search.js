  // ---------------------------------------------------------------- search

  const searchInput = $("search-input");
  const results = $("search-results");
  let matches = [];
  let active = -1;

  function search(q) {
    q = q.trim().toLowerCase();
    if (!q) return [];
    const out = [];
    for (const n of app.model.nodes) {
      const name = n.name.toLowerCase();
      const rank = name.startsWith(q) ? 0 : name.includes(q) ? 1 : n.search.includes(q) ? 2 : -1;
      if (rank >= 0) out.push([rank, n]);
    }
    out.sort((a, b) => a[0] - b[0] || b[1].degree - a[1].degree || (a[1].name < b[1].name ? -1 : 1));
    return out.map(([, n]) => n);
  }

  function renderResults() {
    const q = searchInput.value;
    app.query = q.trim().toLowerCase();
    if (app.view === "list") { renderList(); syncHash(); }
    if (!q.trim() || app.view === "list") { closeResults(); return; }
    matches = search(q).slice(0, 8);
    active = matches.length ? 0 : -1;
    results.replaceChildren(...(matches.length
      ? matches.map((n, i) => el("li", {
          id: `match-${i}`, role: "option", "aria-selected": i === active ? "true" : "false",
          onpointerdown: (e) => { e.preventDefault(); choose(i); },
        }, glyphSwatch(n.type), el("span", { class: "match-name", text: n.name, translate: "no" }),
        el("span", { class: "match-meta", text: `${TYPE_LABELS[n.type]}, ${listJoin(n.sources)}` })))
      : [el("li", { class: "search-empty", role: "presentation", text: `Nothing matches “${q.trim()}”.` })]));
    results.hidden = false;
    searchInput.setAttribute("aria-expanded", "true");
    searchInput.setAttribute("aria-activedescendant", active >= 0 ? `match-${active}` : "");
  }

  function closeResults() {
    results.hidden = true;
    searchInput.setAttribute("aria-expanded", "false");
    searchInput.removeAttribute("aria-activedescendant");
  }

  function moveActive(delta) {
    if (!matches.length) return;
    active = (active + delta + matches.length) % matches.length;
    [...results.children].forEach((li, i) => li.setAttribute("aria-selected", i === active ? "true" : "false"));
    searchInput.setAttribute("aria-activedescendant", `match-${active}`);
    results.children[active].scrollIntoView({ block: "nearest" });
  }

  function choose(i) {
    const n = matches[i];
    if (!n) return;
    if (!n.visible) { // reveal it rather than refuse
      app.hidden.types.delete(n.type);
      for (const s of n.sources) app.hidden.sources.delete(s);
      applyFilters();
    }
    closeResults();
    if (app.view === "phases") setView("graph");
    select(n, { focusInspector: false });
  }

  searchInput.addEventListener("input", renderResults);
  searchInput.addEventListener("focus", () => { if (searchInput.value.trim() && app.view === "graph") renderResults(); });
  searchInput.addEventListener("blur", () => setTimeout(closeResults, 120));
  searchInput.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); if (results.hidden) renderResults(); else moveActive(1); }
    else if (e.key === "ArrowUp") { e.preventDefault(); moveActive(-1); }
    else if (e.key === "Enter") { e.preventDefault(); if (active >= 0) choose(active); }
    else if (e.key === "Escape") {
      e.stopPropagation();
      if (!results.hidden) closeResults();
      else if (searchInput.value) { searchInput.value = ""; renderResults(); }
      else searchInput.blur();
    }
  });
