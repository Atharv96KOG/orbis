  // ---------------------------------------------------------------- inspector

  const inspector = $("inspector");
  let returnFocus = null;

  function select(n, { center = true, announce = true, focusInspector = false } = {}) {
    if (n && !n.visible) return;
    if (n && !app.selected) returnFocus = document.activeElement;
    app.selected = n;
    $("hint").classList.add("is-hidden");
    renderInspector();
    syncHash();
    if (app.view === "list") markListSelection();
    if (n && center && app.view === "graph") requestAnimationFrame(() => centerOn(n));
    if (n && announce) {
      $("announcer").textContent = `${n.name}, ${TYPE_LABELS[n.type]}, ${plural(n.degree, "relationship")}`;
    }
    if (n && focusInspector) $("inspector-title").focus({ preventScroll: true });
    requestDraw();
  }

  function closeInspector() {
    select(null);
    if (returnFocus && document.contains(returnFocus)) returnFocus.focus();
    returnFocus = null;
  }

  function copyButton(value, what) {
    const button = el("button", { class: "icon-btn round small copy", type: "button", "aria-label": `Copy ${what}`, title: `Copy ${what}` },
      icon("0 0 16 16", null, "M5.5 5.5h7v7h-7ZM3.5 10.5v-7h7"));
    button.addEventListener("click", () => copyText(value).then(() => toast("Copied")));
    return button;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      const area = el("textarea", { class: "visually-hidden" });
      area.value = text;
      document.body.append(area);
      area.select();
      document.execCommand("copy");
      area.remove();
    }
  }

  function entityLink(n) {
    const a = el("a", { class: "entity-link", href: hashFor(n), translate: "no" }, n.name);
    const refresh = () => { a.href = hashFor(n); }; // filters may have changed since it was drawn
    a.addEventListener("pointerdown", refresh);
    a.addEventListener("focus", refresh);
    a.addEventListener("click", (e) => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return; // a new tab or window
      e.preventDefault();
      history.pushState(null, "", hashFor(n));
      select(n, { focusInspector: true, center: app.view === "graph" });
    });
    return a;
  }

  function lineSwatch(cls) {
    const p = svgEl("path", { d: "M1 2h20" });
    if (CLASSES[cls].dash.length) p.setAttribute("stroke-dasharray", CLASSES[cls].dash.join(" "));
    return svgEl("svg", { class: "line", viewBox: "0 0 22 4", "aria-hidden": "true", focusable: "false" }, p);
  }

  function relationshipRows(links, direction) {
    return links.map((l) => {
      const other = direction === "out" ? l.t : l.s;
      const text = direction === "out"
        ? [el("span", { class: "verb", text: `${verb(l.type)} ` }), entityLink(other)]
        : [entityLink(other), el("span", { class: "verb", text: ` ${verb(l.type)} this` })];
      const detail = `${CLASSES[l.cls].label}${l.source ? `, reported by ${l.source}` : ""}`;
      return el("li", { class: "rel" }, lineSwatch(l.cls),
        el("div", {}, el("div", {}, ...text), el("div", { class: "detail", text: detail })));
    });
  }

  function formatValue(v) {
    if (v === true) return "yes";
    if (v === false) return "no";
    if (Array.isArray(v)) return v.map(formatValue).join(", ");
    if (v && typeof v === "object") return Object.entries(v).map(([k, x]) => `${k}=${formatValue(x)}`).join(", ");
    return String(v);
  }
  const looksLikeId = (k, v) => typeof v === "string" && (/^(arn|provider_id|address|url|uri|id|external_id)$/.test(k) || /^arn:|^https?:\/\/|^[a-z]+-[0-9a-f]{6,}$/.test(v));

  function renderInspector() {
    const n = app.selected;
    inspector.hidden = !n;
    document.body.classList.toggle("has-inspector", Boolean(n));
    if (!n) return;
    $("inspector-type").replaceChildren(...(infra.on && n.glyph
      ? [icon("0 0 16 16", "swatch glyph", RES_GLYPHS[n.glyph]), n.isModule ? "Terraform module" : n.isRoot ? "Terraform root"
        : n.type === "inference" ? TYPE_LABELS.inference : String(n.props.type || TYPE_LABELS[n.type])]
      : [glyphSwatch(n.type), TYPE_LABELS[n.type]]));
    $("inspector-title").textContent = n.name;

    const sections = [];

    // Inference first: what this node calls, or what calls it
    if (n.inference && app.model.callSites && !(infra.on && configuredSection(n))) {
      const own = app.model.callSites.filter((c) => (n.type === "inference" ? c.endpoint === n.id : c.entity === n.id));
      const calls = own.map((c) => el("div", { class: "inference-call" },
        el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
        el("span", { translate: "no" }, n.type === "inference"
          ? `${c.model || "model unresolved"}, from ${c.service}`
          : `Calls ${endpointName(c)}, ${c.model || "model unresolved"}`, c.use ? useChip(c) : null),
        el("span", { class: "where id", translate: "no" }, breakable(`${c.file}:${c.line}`), `, ${SITE_STATUS[c.status] || c.status}`)));
      if (!calls.length) { // a service on the path: it runs code that calls a model
        for (const l of n.out) {
          for (const c of app.model.callSites.filter((x) => x.entity === l.t.id)) {
            calls.push(el("div", { class: "inference-call" },
              el("span", { class: `orb-dot${c.frontier ? "" : " self-hosted"}`, "aria-hidden": "true" }),
              el("span", { translate: "no" }, `Runs ${l.t.name}, which calls ${endpointName(c)}, ${c.model || "model unresolved"}`),
              el("span", { class: "where id", translate: "no" }, breakable(`${c.file}:${c.line}`))));
          }
        }
      }
      sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "Inference" }),
        calls.length ? calls : el("p", { class: "seen", text: "A self-hosted model server on the inference path." }),
        el("p", { class: "seen", text: "Found by Discovery's static analysis of the code. Review it under Phases." })));
    }

    if (infra.on) {
      const configured = configuredSection(n);
      if (configured) sections.push(configured);
      if (n.isModule) sections.push(moduleSection(n));
      else if (n.module) {
        sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "In module" }), entityLink(n.module)));
      }
    }

    // Known as: the identities each source has for this one entity
    const identities = n.sources.map((src) => {
      const id = n.identities[src];
      return el("li", { class: "identity" }, sourceSwatch(src), el("span", { class: "source-name", text: src, translate: "no" }),
        id ? copyButton(id, `${src} ID`) : null,
        el("span", { class: "id", text: id || "no ID recorded", translate: id ? "no" : null }));
    });
    const known = [el("h3", { text: n.sources.length > 1 ? `Known to ${plural(n.sources.length, "source")}` : "Known as" }),
      el("ul", {}, identities)];
    if (n.sources.length > 1) {
      known.push(el("p", { class: "merge-note", text: n.confidence < 1
        ? `Merged on a combined evidence score of ${n.confidence}.`
        : "Merged on an exact ARN or provider ID match." }));
    }
    known.push(el("p", { class: "canonical" }, el("span", { text: "Orbis ID" }), el("span", { class: "id", text: n.id, translate: "no" })));
    sections.push(el("section", { class: "inspector-section" }, known));

    // Relationships
    const relGroup = (title, links, direction) => {
      const limit = 50;
      const ul = el("ul", {}, relationshipRows(links.slice(0, limit), direction));
      const parts = [el("h4", { text: `${title} (${fmt(links.length)})` }), ul];
      if (links.length > limit) {
        const more = el("button", { class: "text-btn", type: "button", text: `Show all ${fmt(links.length)}` });
        more.addEventListener("click", () => { ul.replaceChildren(...relationshipRows(links, direction)); more.remove(); });
        parts.push(more);
      }
      return el("div", { class: "rel-group" }, parts);
    };
    const groups = [];
    if (n.out.length) groups.push(relGroup("Outgoing", n.out, "out"));
    if (n.in.length) groups.push(relGroup("Incoming", n.in, "in"));
    sections.push(el("section", { class: "inspector-section" }, el("h3", { text: "Relationships" }),
      groups.length ? groups : el("p", { class: "seen", text: "No relationships. Nothing in this run points to or from it." })));

    // Possible duplicates
    if (n.candidates.length) {
      sections.push(el("section", { class: "inspector-section" },
        el("h3", { text: "Possible duplicates" }),
        el("p", { class: "seen", text: "Kept separate: the evidence wasn't strong enough to merge them." }),
        el("ul", {}, n.candidates.map((c) => el("li", { class: "candidate" }, entityLink(c.other),
          el("div", { class: "reasons", text: `Score ${c.score}${c.reasons.length ? `: ${c.reasons.join(", ")}` : ""}` }))))));
    }

    // Properties
    const entries = Object.entries(n.props).filter(([k, v]) => k !== "name" && v !== null && v !== "" &&
      !(Array.isArray(v) && !v.length) && !(typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length));
    if (entries.length) {
      const limit = 10;
      const dl = el("dl", { class: "props" });
      const fill = (all) => dl.replaceChildren(...(all ? entries : entries.slice(0, limit)).flatMap(([k, v]) => [
        el("dt", { text: k.replaceAll("_", " ") }),
        el("dd", { class: looksLikeId(k, v) ? "id" : null, text: formatValue(v) })]));
      fill(false);
      const parts = [el("h3", { text: "Properties" }), dl];
      if (entries.length > limit) {
        const more = el("button", { class: "text-btn", type: "button", text: `Show all ${fmt(entries.length)} properties` });
        more.addEventListener("click", () => { fill(true); more.remove(); });
        parts.push(more);
      }
      sections.push(el("section", { class: "inspector-section" }, parts));
    }

    const first = formatDate(n.firstSeen), last = formatDate(n.lastSeen);
    if (first || last) {
      sections.push(el("section", { class: "inspector-section" }, el("p", { class: "seen",
        text: first && last && first !== last ? `First seen ${first}, last seen ${last}.` : `Seen ${last || first}.` })));
    }
    const body = $("inspector-body");
    body.replaceChildren(...sections);
    body.scrollTop = 0;
  }

  $("inspector-close").addEventListener("click", closeInspector);
