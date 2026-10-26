  // ---------------------------------------------------------------- phases, as dashboards
  // Each phase leads with what it found: a few numbers and pictures, drawn from the same APIs as the full results.
  // The full results (runs, settings, uploads, every table) wait under Workings, unchanged. Charts are plain HTML
  // and SVG: the page loads nothing from anywhere.

  const PV_HOURS = 730; // hours in an average month
  const usdk = (n) => (n == null || !Number.isFinite(n) ? "n/a" : Math.abs(n) >= 1e6 ? `$${(n / 1e6).toFixed(2)}M`
    : Math.abs(n) >= 1e4 ? `$${(n / 1e3).toFixed(1)}k` : usd(n));
  const usdc = (n) => (n == null || !Number.isFinite(n) ? "n/a" : Math.abs(n) < 100 ? `$${n.toFixed(2)}` : usd(n));
  const share = (a, b) => (b ? `${Math.round((a / b) * 100)}%` : "n/a");
  const amt = (q) => (q && Number.isFinite(q.amount) ? q.amount : 0);
  const routeParts = (name) => {
    const [svc, rest = ""] = String(name).split(": ");
    return { svc, model: rest.replace(/^[a-z_]+\//, "") };
  };

  // ---- the parts every dashboard is made of

  const pvEmpty = (text) => el("div", { class: "pv-empty" }, el("p", { text }));

  function pvKpis(items) {
    const shown = items.filter(Boolean);
    return el("div", { class: "pv-kpis", style: `--n:${shown.length}` }, shown.map((k) => el("div", {
      class: `pv-kpi${k.hot ? " hot" : ""}`, "data-tip": k.tip || null },
      el("span", { class: "pv-kpi-label", text: k.label }),
      el("span", { class: "pv-kpi-value", text: k.value }),
      k.sub ? el("span", { class: "pv-kpi-sub", text: k.sub }) : null)));
  }

  const pvCard = (title, sub, body, span = 3, cls = "") => el("section", { class: `pv-card span-${span} ${cls}` },
    el("header", { class: "pv-card-head" }, el("h3", { text: title }), sub ? el("span", { class: "pv-card-sub", text: sub }) : null),
    body);

  // horizontal bars, scaled to the longest; an optional marker (a threshold) on every track
  function pvBars(rows, { max, marker, markerLabel } = {}) {
    const top = max || Math.max(...rows.map((r) => r.value || 0), 1e-9);
    const at = (v) => `${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(1)}%`;
    return el("div", { class: "pv-bars" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" },
        el("span", { class: `pv-bar ${r.tone || "ink"}`, style: `width:${r.value > 0 ? `max(3px, ${at(r.value)})` : "0"}` }),
        marker != null ? el("span", { class: "pv-bar-marker", style: `left:${at(marker)}`, title: markerLabel || null }) : null),
      el("span", { class: `pv-bar-value${r.tone === "hot" ? " hot" : ""}`, text: r.text }))));
  }

  // two bars a row: before (ink) and after (the accent), with the difference
  function pvPairs(rows) {
    const top = Math.max(...rows.map((r) => Math.max(r.before, r.after)), 1e-9);
    const w = (v) => `max(3px, ${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(1)}%)`;
    return el("div", { class: "pv-bars pv-pairs" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-pair" },
        el("span", { class: "pv-bar-track" }, el("span", { class: "pv-bar ink", style: `width:${w(r.before)}` })),
        el("span", { class: "pv-bar-track" }, el("span", { class: `pv-bar ${r.after < r.before ? "hot" : "muted"}`, style: `width:${w(r.after)}` }))),
      el("span", { class: `pv-bar-value${r.after < r.before ? " hot" : ""}`, text: r.text }))));
  }

  // a range per row: a bar to the typical value, a whisker across the range
  function pvLadder(rows) {
    const top = Math.max(...rows.map((r) => r.hi || r.mid || 0), 1e-9);
    const at = (v) => `${Math.max(0, Math.min(100, (v / top) * 100)).toFixed(2)}%`;
    return el("div", { class: "pv-bars pv-ladder" }, rows.map((r) => el("div", { class: `pv-bar-row${r.tone === "hot" ? " is-hot" : ""}`, "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" },
        el("span", { class: `pv-bar ${r.tone || "muted"}`, style: `width:max(3px, ${at(r.mid)})` }),
        r.hi > r.lo ? el("span", { class: "pv-whisker", style: `left:${at(r.lo)};width:calc(${at(r.hi)} - ${at(r.lo)})` }) : null),
      el("span", { class: `pv-bar-value${r.tone === "hot" ? " hot" : ""}`, text: r.text }))));
  }

  // stacked parts per row, each a share of the row's total
  function pvStack(rows) {
    const top = Math.max(...rows.map((r) => r.parts.reduce((a, p) => a + p.value, 0)), 1e-9);
    return el("div", { class: "pv-bars pv-stack" }, rows.map((r) => el("div", { class: "pv-bar-row", "data-tip": r.tip || null },
      el("span", { class: "pv-bar-label" }, el("span", { text: r.label, translate: "no" }), r.sub ? el("small", { text: r.sub }) : null),
      el("span", { class: "pv-bar-track" }, el("span", { class: "pv-stack-fill" }, r.parts.map((p) => el("span", {
        class: `pv-bar ${p.tone}`, style: `width:${((p.value / top) * 100).toFixed(2)}%` })))),
      el("span", { class: "pv-bar-value", text: r.text }))));
  }

  function pvDonut(segments, center, sub) {
    const total = segments.reduce((a, s) => a + s.value, 0) || 1, R = 46, C = 2 * Math.PI * R;
    let offset = 0;
    const arcs = segments.map((s) => {
      const len = (s.value / total) * C;
      const arc = svgEl("circle", { cx: 60, cy: 60, r: R, class: `pv-arc ${s.tone}`,
        "stroke-dasharray": `${Math.max(0, len - 1.5).toFixed(2)} ${C.toFixed(2)}`, "stroke-dashoffset": (-offset).toFixed(2),
        transform: "rotate(-90 60 60)" });
      offset += len;
      return arc;
    });
    return el("div", { class: "pv-donut" },
      el("div", { class: "pv-donut-ring" },
        svgEl("svg", { viewBox: "0 0 120 120", role: "img", "aria-label": segments.map((s) => `${s.label} ${share(s.value, total)}`).join(", ") },
          svgEl("circle", { cx: 60, cy: 60, r: R, class: "pv-arc-track" }), ...arcs),
        el("div", { class: "pv-donut-center" }, el("strong", { text: center }), el("span", { text: sub }))),
      el("ul", { class: "pv-legend" }, segments.map((s) => el("li", {},
        el("i", { class: s.tone }), el("span", { text: s.label }), el("b", { text: s.text || share(s.value, total) })))));
  }

  function pvGauge(value, label, sub) {
    const len = Math.PI * 50, v = Math.max(0, Math.min(1, value));
    return el("div", { class: "pv-gauge" },
      svgEl("svg", { viewBox: "0 0 120 68", role: "img", "aria-label": `${label}, ${sub}` },
        svgEl("path", { d: "M10 62 A50 50 0 0 1 110 62", class: "pv-gauge-track" }),
        svgEl("path", { d: "M10 62 A50 50 0 0 1 110 62", class: "pv-gauge-fill", "stroke-dasharray": `${(len * v).toFixed(1)} ${len.toFixed(1)}` })),
      el("strong", { class: "pv-gauge-value", text: label }), el("span", { class: "pv-gauge-sub", text: sub }));
  }

  // a 24-hour heat strip per row (shares of the day), shaded by each row's own busiest hour
  function pvHeat(rows) {
    return el("div", { class: "pv-heat" },
      rows.map((r) => {
        const top = Math.max(...r.values, 1e-9);
        return el("div", { class: "pv-heat-row" }, el("span", { class: "pv-heat-label", translate: "no" }, el("span", { text: r.label }), r.sub ? el("small", { text: r.sub }) : null),
          el("span", { class: "pv-heat-cells" }, r.values.map((v, h) => el("i", { style: `--v:${(v / top).toFixed(3)}`,
            "data-tip": `${r.label} · ${String(h).padStart(2, "0")}:00 UTC · ${(v * 100).toFixed(1)}% of the day's requests` }))));
      }),
      el("div", { class: "pv-heat-row pv-heat-axis" }, el("span"), el("span", { class: "pv-heat-cells" },
        [...Array(24)].map((_, h) => el("b", { text: h % 6 === 0 ? `${String(h).padStart(2, "0")}:00` : "" })))));
  }

  // money over the next 12 months: staying on the API against switching, the gap between them shaded
  function pvCumulative(stay, after, lo, hi) {
    const W = 680, H = 250, L = 58, R = 108, T = 16, B = 30, n = 12;
    const months = [...Array(n)].map((_, i) => { const d = new Date(); d.setDate(1); d.setMonth(d.getMonth() + i + 1); return d.toLocaleString(undefined, { month: "short" }); });
    const s = months.map((_, i) => stay * (i + 1)), a = months.map((_, i) => after * (i + 1));
    const max = s[n - 1] * 1.08 || 1;
    const x = (i) => L + (i / (n - 1)) * (W - L - R), y = (v) => T + (1 - v / max) * (H - T - B);
    const path = (arr) => arr.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
    const gap = `${path(s)} ${a.map((_, k) => `L${x(n - 1 - k).toFixed(1)} ${y(a[n - 1 - k]).toFixed(1)}`).join(" ")} Z`;
    const grid = [0.25, 0.5, 0.75, 1].map((f) => max * f / 1.08);
    const parts = [
      ...grid.map((v) => svgEl("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "pv-grid-line" })),
      ...grid.map((v) => svgEl("text", { x: L - 8, y: y(v) + 4, class: "pv-axis", "text-anchor": "end" }, usdk(v))),
      ...months.map((m, i) => (i % 2 === 1 ? svgEl("text", { x: x(i), y: H - 8, class: "pv-axis", "text-anchor": "middle" }, m) : null)).filter(Boolean),
      svgEl("path", { d: gap, class: "pv-gap" }),
      svgEl("path", { d: path(s), class: "pv-line stay" }),
      svgEl("path", { d: path(a), class: "pv-line after" }),
      svgEl("circle", { cx: x(n - 1), cy: y(s[n - 1]), r: 4, class: "pv-dot stay" }),
      svgEl("circle", { cx: x(n - 1), cy: y(a[n - 1]), r: 4.5, class: "pv-dot after" }),
      svgEl("text", { x: x(n - 1) + 10, y: y(s[n - 1]) + 4, class: "pv-end stay" }, usdk(s[n - 1])),
      svgEl("text", { x: x(n - 1) + 10, y: y(a[n - 1]) + 4, class: "pv-end after" }, usdk(a[n - 1])),
      svgEl("text", { x: x(7), y: (y(s[7]) + y(a[7])) / 2 + 6, class: "pv-gap-label", "text-anchor": "middle" }, `${usdk(s[n - 1] - a[n - 1])} left on the table`),
    ];
    return el("div", { class: "pv-chart" },
      svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `Over 12 months: ${usdk(s[n - 1])} staying on the API, ${usdk(a[n - 1])} after switching` }, ...parts),
      el("div", { class: "pv-chart-key" },
        el("span", { class: "k stay", text: "Stay on the API" }), el("span", { class: "k after", text: "Switch" }),
        lo != null && hi != null ? el("span", { class: "k range", text: `Saving range ${usdk(lo * 12)} – ${usdk(hi * 12)} a year` }) : null));
  }

  // money that counts up as the page is read: the figure lands from zero, the ticker never stops
  function pvCountUp(node, value, fmtv) {
    if (!motionOK()) { node.textContent = fmtv(value); return; }
    const t0 = performance.now(), dur = 1100;
    const step = (now) => {
      if (!node.isConnected) return;
      const t = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - t, 3);
      node.textContent = fmtv(value * e);
      if (t < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }
  function pvTicker(node, perMonth) {
    const t0 = performance.now(), perMs = perMonth / (PV_HOURS * 3600 * 1000);
    let shown = false; // built before it's on the page: stop only once it has been shown and is gone again
    const tick = () => {
      if (node.isConnected) shown = true; else if (shown) { clearInterval(id); return; }
      node.textContent = `$${((performance.now() - t0) * perMs).toFixed(2)}`;
    };
    const id = setInterval(tick, 90);
    tick();
  }

  // one tooltip for every [data-tip] in the phases view
  const pvTip = el("div", { class: "pv-tip", role: "tooltip", hidden: true });
  document.body.append(pvTip);
  $("phases-view").addEventListener("mouseover", (e) => {
    const t = e.target.closest("[data-tip]");
    if (!t) return;
    pvTip.textContent = t.dataset.tip;
    pvTip.hidden = false;
  });
  $("phases-view").addEventListener("mousemove", (e) => {
    if (pvTip.hidden) return;
    pvTip.style.left = `${Math.min(e.clientX + 14, innerWidth - pvTip.offsetWidth - 12)}px`;
    pvTip.style.top = `${e.clientY + 18}px`;
  });
  $("phases-view").addEventListener("mouseout", (e) => {
    if (e.target.closest("[data-tip]") && !(e.relatedTarget && e.relatedTarget.closest && e.relatedTarget.closest("[data-tip]") === e.target.closest("[data-tip]"))) pvTip.hidden = true;
  });

  function pvGo(n) {
    phases.selected = n;
    syncHash();
    $("phases-view").scrollTop = 0;
    renderPhases();
  }

  // ---- the shell: a journey across the top, the phase's dashboard, its workings folded beneath

  function journeyMetric(ph, bundle, detections) {
    const { roi, fingerprints: fp, shortlist, lock, registration, simulation } = bundle;
    if (ph.n === 1) {
      const live = (detections.services || []).flatMap((s) => s.detections.filter((d) => d.status !== "rejected"));
      const models = new Set(live.map((d) => d.effective.model).filter(Boolean));
      return live.length ? { text: `${plural(models.size, "model")} · ${fmt(live.length)} references` } : { text: "Nothing found yet" };
    }
    if (ph.n === 2 && fp && fp.routes && fp.routes.length) {
      return { text: `${big(fp.routes.reduce((a, r) => a + amt(r.requests_per_month), 0) / 30)} requests a day` };
    }
    if (ph.n === 3 && roi && roi.roi) {
      const leak = roi.roi.totals.saving_usd_per_month_p50 || 0;
      return leak > 0 ? { text: `${usdk(leak)} a month leaking`, hot: true } : { text: "No leak worth fixing" };
    }
    if (ph.n === 4) {
      if (lock && lock.lock) return { text: `Locked: ${lock.lock.record.decision.model}` };
      if (shortlist && shortlist.shortlist) return { text: `${plural(shortlist.shortlist.groups.reduce((a, g) => a + g.candidates.length - 1, 0), "option")} ranked` };
    }
    if (ph.n === 5 && registration && registration.plan) {
      const p = registration.plan;
      const q = (p.benchmark || {}).quote_usd;
      return { text: p.measured ? "Measured" : `Ready to measure · ${q ? usdc(q) : "no extra cost"}` };
    }
    if (ph.n === 6 && simulation && simulation.result) {
      const r = simulation.result;
      return { text: !r.available ? "No GPUs to size" : r.deployment ? `${r.deployment.safe_replicas * (r.deployment.tp || 1)} × ${r.gpu}` : "Sized" };
    }
    return { text: "Not run yet" };
  }

  function journeyBar(byStage, current, bundle, detections) {
    return el("nav", { class: "pv-journey", "aria-label": "Phases" }, SHOWN_PHASES.map((ph) => {
      const states = ph.stages.map((st) => phaseState(byStage[st]));
      const done = states.every((k) => k === "complete" || k === "local");
      const m = journeyMetric(ph, bundle, detections);
      return el("button", {
        class: `pv-step${ph === current ? " on" : ""}${done ? " done" : ""} st-${states[0]}`, type: "button",
        "aria-current": ph === current ? "step" : null, onclick: () => pvGo(ph.n) },
        el("span", { class: "pv-step-num", "aria-hidden": "true" }, done ? icon("0 0 16 16", "", "M3.5 8.5 6.5 11.5 12.5 4.5") : String(ph.n)),
        el("span", { class: "pv-step-body" },
          el("span", { class: "pv-step-title", text: ph.title }),
          el("span", { class: `pv-step-metric${m.hot ? " hot" : ""}`, text: m.text })));
    }));
  }

  function pvHead(ph, byStage, labels) {
    const stages = ph.stages.map((st) => byStage[st]);
    const runs = stages.map((s) => {
      const gated = s.status === "gated";
      const button = s.stage === "locked" ? null : el("button", {
        class: "button small", type: "button", disabled: !(s.available && s.can_start) || gated,
        onclick: async () => { button.disabled = true; await startStage(s); } }, s.latest_run ? "Run again" : "Run");
      return el("div", { class: "pv-run" }, el("span", { class: "pv-run-label", text: s.label }), stateBadge(phaseState(s)), button);
    });
    const problems = stages.map((s) => (s.latest_run ? runProblems(s.latest_run, labels, byStage) : null));
    return el("header", { class: "pv-head" },
      el("div", { class: "pv-head-text" },
        el("p", { class: "pv-eyebrow", text: `Phase ${ph.n} of ${SHOWN_PHASES.length}` }),
        el("h2", { class: "pv-title", id: "pv-phase-title", text: ph.title }),
        el("p", { class: "pv-lede", text: ph.text })),
      runs.length ? el("div", { class: "pv-head-runs" }, runs) : null,
      ...problems.filter(Boolean).map((p) => el("div", { class: "pv-problems" }, p)));
  }

  function pvWorkings(ph, byStage, runs, labels, detections) {
    const card = ph.n === 1 ? discoveryCard(ph, byStage.discovered, detections) : phaseCard(ph, byStage, runs, labels);
    return el("details", { class: "pv-workings" },
      el("summary", {}, chevron(), el("span", { text: "Workings" }), el("small", { text: "every run, setting, table and upload behind this page" })),
      card);
  }

  function pvDashboard(ph, byStage, bundle, detections) {
    try {
      return ph.n === 1 ? el("div", { class: "pv-stack" }, el("div", { class: "pv-grid" }, repositoriesPanel(bundle.sources)),
        pvDiscovery(detections))
        : ph.n === 2 ? pvTraffic(bundle)
        : ph.n === 3 ? pvBreakeven(bundle)
        : ph.n === 4 ? pvShortlist(bundle, byStage)
        : ph.n === 5 ? pvMeasure(bundle)
        : ph.n === 6 ? pvSize(bundle) : null;
    } catch (err) { // a dashboard that can't read its data never hides the workings
      return pvEmpty(`This summary couldn't be drawn: ${err.message}. Everything is under Workings.`);
    }
  }
