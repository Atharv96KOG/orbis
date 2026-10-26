  // ---------------------------------------------------------------- list view (the table twin)

  const COLUMNS = [
    { key: "name", label: "Name", value: (n) => n.name.toLowerCase() },
    { key: "type", label: "Type", value: (n) => TYPE_LABELS[n.type] },
    { key: "sources", label: "Sources", value: (n) => n.sources.join(",") },
    { key: "degree", label: "Relationships", value: (n) => n.degree, numeric: true },
  ];

  function renderListHead() {
    $("list-head").replaceChildren(...COLUMNS.map((c) => {
      const sorted = app.sort.key === c.key;
      const mark = sorted ? icon("0 0 10 10", "sort-mark", app.sort.dir > 0 ? "M2 6.5 5 3.5l3 3" : "M2 3.5 5 6.5l3-3") : null;
      return el("th", { scope: "col", class: c.numeric ? "num" : null,
        "aria-sort": sorted ? (app.sort.dir > 0 ? "ascending" : "descending") : null },
        el("button", { type: "button", onclick: () => {
          app.sort = { key: c.key, dir: sorted ? -app.sort.dir : c.numeric ? -1 : 1 };
          renderListHead();
          renderList();
        } }, c.label, mark));
    }));
  }

  function listRows() {
    const q = app.query;
    const col = COLUMNS.find((c) => c.key === app.sort.key);
    return app.model.nodes
      .filter((n) => n.visible && (!q || n.search.includes(q)))
      .sort((a, b) => {
        const va = col.value(a), vb = col.value(b);
        return (va < vb ? -1 : va > vb ? 1 : 0) * app.sort.dir || (a.name < b.name ? -1 : 1);
      });
  }

  function renderList() {
    const rows = listRows();
    const shown = rows.slice(0, app.listLimit);
    $("list-body").replaceChildren(...shown.map((n) => {
      const tr = el("tr", { "data-id": n.id, "aria-selected": n === app.selected ? "true" : "false",
        onclick: (e) => { if (!e.target.closest("a, button")) select(n, { center: false }); } },
      el("td", {}, el("div", { class: "name-cell" }, glyphSwatch(n.type), entityLink(n))),
      el("td", { text: TYPE_LABELS[n.type] }),
      el("td", {}, el("div", { class: "sources" }, n.sources.map((s) =>
        el("span", {}, el("span", { class: "dot", style: `background:${sourceVar(s)}` }), s)))),
      el("td", { class: "num", text: fmt(n.degree) }));
      return tr;
    }));
    const more = $("list-more");
    more.hidden = rows.length <= shown.length;
    more.textContent = `Show ${fmt(Math.min(100, rows.length - shown.length))} more of ${fmt(rows.length - shown.length)}`;
    if (!rows.length) {
      $("list-body").replaceChildren(el("tr", {}, el("td", { colspan: COLUMNS.length, class: "seen",
        text: app.query ? `Nothing matches “${searchInput.value.trim()}” with the current filters.` : "Every entity is hidden by the current filters." })));
    }
  }

  function markListSelection() {
    for (const tr of $("list-body").children) tr.setAttribute("aria-selected", tr.dataset.id === (app.selected && app.selected.id) ? "true" : "false");
  }

  $("list-more").addEventListener("click", () => { app.listLimit += 100; renderList(); });
