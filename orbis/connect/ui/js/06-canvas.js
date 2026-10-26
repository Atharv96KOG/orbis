  // ---------------------------------------------------------------- camera

  const toScreenX = (x) => x * app.cam.k + app.cam.x;
  const toScreenY = (y) => y * app.cam.k + app.cam.y;
  const toWorld = (px, py) => [(px - app.cam.x) / app.cam.k, (py - app.cam.y) / app.cam.k];
  const screenRadius = (n) => Math.max(4, n.r * app.cam.k);

  let canvasRect = { left: 0, top: 0 };

  function resize() {
    const rect = canvas.getBoundingClientRect();
    canvasRect = rect;
    const firstSize = viewW === 0;
    const cx = viewW / 2, cy = viewH / 2;
    viewW = rect.width;
    viewH = rect.height;
    dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(viewW * dpr));
    canvas.height = Math.max(1, Math.round(viewH * dpr));
    if (!firstSize) { // keep the same world point in the middle
      app.cam.x += viewW / 2 - cx;
      app.cam.y += viewH / 2 - cy;
    }
    requestDraw();
  }

  function visibleBounds() {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity, any = false;
    for (const n of app.model.nodes) {
      if (!n.visible) continue;
      any = true;
      x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r);
      x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
    }
    return any ? { x0, y0, x1, y1 } : { x0: -50, y0: -50, x1: 50, y1: 50 };
  }

  function fitTarget() {
    const b = visibleBounds(), pad = Math.min(72, Math.min(viewW, viewH) * 0.1);
    const k = clamp(Math.min((viewW - 2 * pad) / (b.x1 - b.x0 || 1), (viewH - 2 * pad) / (b.y1 - b.y0 || 1)), 0.08, 2.2);
    return { k, x: viewW / 2 - ((b.x0 + b.x1) / 2) * k, y: viewH / 2 - ((b.y0 + b.y1) / 2) * k };
  }

  function moveCamera(target, animate = true) {
    if (!animate || !motionOK()) {
      app.camTween = null;
      Object.assign(app.cam, target);
      requestDraw();
      return;
    }
    app.camTween = { from: { ...app.cam }, to: target, start: performance.now(), duration: 520 };
    requestDraw();
  }

  const fit = (animate = true) => moveCamera(fitTarget(), animate);

  // The inference path, framed with room around it: the view the served page opens on.
  const inferenceNodes = () => (app.model ? app.model.nodes.filter((n) => n.visible && (infra.lanes || n.inference)) : []);
  function frameInference(animate = true) {
    const nodes = inferenceNodes();
    if (!nodes.length) { fit(animate); return; }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r);
      x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r);
    }
    if (infra.lanes && infra.lanes.sections.length) y1 = Math.max(y1, infra.lanes.restTop - 60); // modules opened from the path
    if (infra.lanes) y0 = Math.min(y0, infra.lanes.top - 20); // clear of the switch above the lanes
    const pad = Math.min(viewW, viewH) * (infra.lanes ? 0.1 : 0.28);
    const k = clamp(Math.min((viewW - 2 * pad) / (x1 - x0 || 1), (viewH - 2 * pad) / (y1 - y0 || 1)), 0.08, 1.3);
    moveCamera({ k, x: viewW / 2 - ((x0 + x1) / 2) * k, y: viewH / 2 - ((y0 + y1) / 2) * k }, animate);
  }

  function zoomAt(px, py, factor, animate = false) {
    const k = clamp(app.cam.k * factor, 0.06, 6);
    const [wx, wy] = toWorld(px, py);
    moveCamera({ k, x: px - wx * k, y: py - wy * k }, animate);
  }

  // The part of the graph not covered by the inspector when it floats over it
  // (a drawer on tablets, a bottom sheet on phones).
  function openArea() {
    const area = { x0: 0, y0: 0, x1: viewW, y1: viewH };
    if (inspector.hidden || getComputedStyle(inspector).position !== "fixed") return area;
    const c = canvas.getBoundingClientRect(), i = inspector.getBoundingClientRect();
    if (i.top - c.top > viewH * 0.25) area.y1 = Math.max(80, i.top - c.top - 12); // bottom sheet
    else if (i.left - c.left > viewW * 0.25) area.x1 = Math.max(80, i.left - c.left - 12); // side drawer
    return area;
  }

  function centerOn(n) {
    const k = clamp(Math.max(app.cam.k, 1.15), 0.06, 2.4), a = openArea();
    moveCamera({ k, x: (a.x0 + a.x1) / 2 - n.x * k, y: (a.y0 + a.y1) / 2 - n.y * k });
  }

  // ---------------------------------------------------------------- frame loop

  function requestDraw() {
    dirty = true;
    if (!frameRequested) {
      frameRequested = true;
      requestAnimationFrame(frame);
    }
  }

  // what one layout step costs here (a running average), so a slowed unfolding can do a fixed share of a normal frame
  function timedTick(layout) {
    const t0 = performance.now();
    layout.tick();
    app.tickMs = 0.8 * app.tickMs + 0.2 * Math.max(0.05, performance.now() - t0);
  }

  function frame(now) {
    frameRequested = false;
    let again = false;
    const layout = app.layout;
    if (layout && layout.running) {
      const budget = performance.now() + 9;
      if (app.slowmo) { // a fifth of the ticks a normal frame would fit, so the unfolding plays out factor-times slower
        app.slowmo.owed += Math.max(1, 9 / app.tickMs) / app.slowmo.factor;
        for (; app.slowmo.owed >= 1 && layout.running; app.slowmo.owed--) timedTick(layout);
        if (!layout.running && !app.slowmo.opening) { app.slowmo = null; layout.maxStep = 0; }
      } else do { timedTick(layout); } while (layout.running && performance.now() < budget);
      dirty = true;
      again = layout.running;
    }
    if (app.slowmo) { // ease toward the fit, every frame, while every module unfolds
      const t = fitTarget(), e = 0.05;
      app.cam.k += (t.k - app.cam.k) * e; app.cam.x += (t.x - app.cam.x) * e; app.cam.y += (t.y - app.cam.y) * e;
      dirty = true; again = true;
    }
    if (app.camTween) {
      const t = clamp((now - app.camTween.start) / app.camTween.duration, 0, 1), e = easeInOut(t);
      const { from, to } = app.camTween;
      app.cam.k = from.k + (to.k - from.k) * e;
      app.cam.x = from.x + (to.x - from.x) * e;
      app.cam.y = from.y + (to.y - from.y) * e;
      if (t >= 1) app.camTween = null; else again = true;
      dirty = true;
    }
    if (app.tween) { again = stepTween(now) || again; dirty = true; }
    if (dirty) { draw(); dirty = false; }
    if (again) requestDraw();
    else if (app.pendingFit) { // true: fit everything; a node: centre on it once the layout rests
      const target = app.pendingFit;
      app.pendingFit = false;
      if (target === true) fit(true); else if (target === "inference") frameInference(true); else centerOn(target);
    }
  }

  // ---------------------------------------------------------------- drawing

  function focusSet() {
    const n = app.hovered || app.selected;
    if (!n) return null;
    const set = new Set([n]);
    for (const l of n.out) set.add(l.t);
    for (const l of n.in) set.add(l.s);
    if (app.selected && app.hovered && app.hovered !== app.selected) set.add(app.selected);
    // an entity wired to one on the inference path lights that path through to the model endpoint
    const queue = [...set].filter((m) => m.inference);
    while (queue.length) {
      const m = queue.pop();
      for (const l of [...m.out, ...m.in]) {
        const o = l.s === m ? l.t : l.s;
        if (l.inference && l.visible && !set.has(o)) { set.add(o); queue.push(o); }
      }
    }
    return set;
  }

  function draw() {
    if (!app.model) return;
    const T = app.theme, k = app.cam.k;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, viewW, viewH);
    const focus = focusSet();
    const focusNode = app.hovered || app.selected;
    const margin = 60;
    const onScreen = (n) => {
      const x = toScreenX(n.x), y = toScreenY(n.y);
      return x > -margin && x < viewW + margin && y > -margin && y < viewH + margin;
    };

    if (infra.on) drawInfraEdges(focus, focusNode, onScreen);
    else {
    // edges: one stroke per class, dimmed ones first, then the ones around the focus
    ctx.lineCap = "round";
    const passes = focus ? [false, true] : [false];
    for (const highlighted of passes) {
      for (const cls of CLASS_ORDER) {
        ctx.beginPath();
        let any = false;
        for (const l of app.model.links) {
          if (!l.visible || l.cls !== cls || l.s === l.t || l.inference || isFading(l)) continue;
          const touches = focusNode && (l.s === focusNode || l.t === focusNode);
          if (infra.on && l.s.isRoot && !touches) continue;
          if (Boolean(touches) !== highlighted) continue;
          if (!onScreen(l.s) && !onScreen(l.t)) continue;
          const p = edgeGeometry(l);
          if (!p) continue;
          ctx.moveTo(p[0], p[1]);
          ctx.lineTo(p[2], p[3]);
          if (k > 0.45) arrowHead(p);
          any = true;
        }
        if (!any) continue;
        ctx.setLineDash(CLASSES[cls].dash);
        ctx.strokeStyle = highlighted ? T.ink2 : T.edge;
        ctx.globalAlpha = highlighted ? 0.95 : focus ? 0.14 : infra.on ? 0.34 : 0.62;
        ctx.lineWidth = highlighted ? 1.6 : 1.1;
        ctx.stroke();
      }
    }
    ctx.setLineDash([]);
    ctx.globalAlpha = 1;

    // inference: the model calls and the code that makes them, in the orb's color; lit when the focus reaches them
    for (const lit of [false, true]) {
      ctx.beginPath();
      let anyInference = false;
      for (const l of app.model.links) {
        if (!l.visible || !l.inference || l.s === l.t || isFading(l) || (!onScreen(l.s) && !onScreen(l.t))) continue;
        if ((!focus || (focus.has(l.s) && focus.has(l.t))) !== lit) continue;
        const p = edgeGeometry(l);
        if (!p) continue;
        ctx.moveTo(p[0], p[1]);
        ctx.lineTo(p[2], p[3]);
        if (k > 0.3) arrowHead(p);
        anyInference = true;
      }
      if (anyInference) {
        ctx.strokeStyle = T.orb;
        ctx.lineWidth = lit && focus ? 2.6 : 2.2;
        ctx.globalAlpha = lit ? 0.95 : 0.3;
        ctx.stroke();
        ctx.globalAlpha = 1;
      }
    }

    // edges whose ends are still fading: drawn one by one, as faint as their faintest end
    if (app.tween) {
      for (const l of app.model.links) {
        if (!l.visible || l.s === l.t || !isFading(l) || (infra.on && l.s.isRoot)) continue;
        const p = edgeGeometry(l);
        if (!p) continue;
        ctx.beginPath(); ctx.moveTo(p[0], p[1]); ctx.lineTo(p[2], p[3]); if (k > 0.45) arrowHead(p);
        ctx.setLineDash(l.inference ? [] : CLASSES[l.cls].dash);
        ctx.strokeStyle = l.inference ? T.orb : T.edge;
        ctx.lineWidth = l.inference ? 2.2 : 1.1;
        ctx.globalAlpha = Math.min(l.s.fade ?? 1, l.t.fade ?? 1) * (l.inference ? 0.95 : infra.on ? 0.34 : 0.62);
        ctx.stroke();
      }
      ctx.setLineDash([]); ctx.globalAlpha = 1;
    }

    }

    if (infra.on && infra.lanes) drawLaneHeadings();
    if (infra.on) drawEdgeLabels(onScreen);

    // nodes
    let visibleCount = 0;
    for (const n of app.model.nodes) if (n.visible) visibleCount++;
    const shadows = visibleCount <= 700 && k * 9 >= 6;
    for (const n of app.model.nodes) {
      if (!n.visible || !onScreen(n)) continue;
      drawNode(n, focus && !focus.has(n), shadows);
    }

    // labels last, so they sit above everything
    if (infra.on) drawInfraLabels(focus, visibleCount); else drawLabels(focus, visibleCount);

    // selection: the logo's ring-and-orb, around the selected entity
    if (app.selected && app.selected.visible) {
      const n = app.selected, x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 9.5;
      ctx.lineWidth = 2;
      ctx.strokeStyle = T.ring;
      ctx.beginPath();
      ctx.arc(x, y, r, 0.36, Math.PI * 2 - 0.36);
      ctx.stroke();
      ctx.fillStyle = T.orb;
      ctx.beginPath();
      ctx.arc(x + r, y, 3.4, 0, Math.PI * 2);
      ctx.fill();
    }
    if (app.hovered && app.hovered !== app.selected) {
      const n = app.hovered, x = toScreenX(n.x), y = toScreenY(n.y);
      ctx.lineWidth = 1.2;
      ctx.strokeStyle = T.ink3;
      ctx.beginPath();
      ctx.arc(x, y, screenRadius(n) + 9.5, 0, Math.PI * 2);
      ctx.stroke();
    }
  }

  const HEADING_FONT = '600 11px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
  function drawLaneHeadings() {
    const T = app.theme, L = infra.lanes;
    ctx.font = HEADING_FONT;
    ctx.textBaseline = "middle";
    const section = (title, worldY) => {
      ctx.textAlign = "left";
      ctx.fillStyle = T.ink3;
      const x0 = toScreenX(-((GRID_COLS - 1) / 2) * GRID_DX - 30), y = toScreenY(worldY);
      ctx.fillText(title.toUpperCase(), x0, y);
      ctx.strokeStyle = T.edge; ctx.globalAlpha = 0.35; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x0, y + 12); ctx.lineTo(toScreenX(((GRID_COLS - 1) / 2) * GRID_DX + 30), y + 12); ctx.stroke();
      ctx.globalAlpha = 1;
    };
    for (const sec of L.sections) section(`${sec.title} · ${fmt(sec.count)}`, sec.y);
    ctx.textAlign = "start";
  }

  // which models an inference edge carries, on the edge itself
  function drawEdgeLabels(onScreen) {
    if (app.cam.k < 0.5) return;
    const T = app.theme;
    ctx.font = LABEL_FONT;
    ctx.textBaseline = "middle";
    ctx.textAlign = "center";
    ctx.lineJoin = "round";
    for (const l of app.model.links) {
      if (!l.visible || !l.label || (!onScreen(l.s) && !onScreen(l.t))) continue;
      const focusNode = app.hovered || app.selected;
      if (!infra.lanes && !(focusNode && (l.s === focusNode || l.t === focusNode))) continue;
      const curve = edgeCurve(l);
      if (!curve) continue;
      const x = curve.mid[0], y = curve.mid[1] - 9;
      ctx.lineWidth = 4; ctx.strokeStyle = T.well; ctx.strokeText(l.label, x, y);
      ctx.fillStyle = T.accent; ctx.fillText(l.label, x, y);
    }
    ctx.textAlign = "start";
  }

  // ---- the infrastructure graph's relationships and names, drawn for reading
  // Edges are curves: a gentle arc in the force layout, an S between the inference lanes. A rolled-up edge thickens
  // with the references it stands for; every edge fades toward its middle, so long crossings recede and what's near
  // a node reads first. A focus brings its own edges forward and all but hides the rest. Arrows only where they help.
  function edgeCurve(l) {
    const sx = toScreenX(l.s.x), sy = toScreenY(l.s.y), tx = toScreenX(l.t.x), ty = toScreenY(l.t.y);
    const dx = tx - sx, dy = ty - sy, d = Math.hypot(dx, dy);
    const rs = screenRadius(l.s) + 5, rt = screenRadius(l.t) + 7;
    if (d < rs + rt + 4) return null;
    if (infra.lanes && Math.abs(dx) > 60) { // between lanes: leave flat, bend, arrive flat
      const ux = Math.sign(dx), a = [sx + ux * rs, sy], b = [tx - ux * rt, ty], mx = (a[0] + b[0]) / 2;
      return { kind: "c", a, c1: [mx, a[1]], c2: [mx, b[1]], b, dir: [ux, 0], mid: [mx, (a[1] + b[1]) / 2] };
    }
    const bend = Math.min(48, d * 0.1), cx = (sx + tx) / 2 - (dy / d) * bend, cy = (sy + ty) / 2 + (dx / d) * bend;
    const ls = Math.hypot(cx - sx, cy - sy) || 1, le = Math.hypot(tx - cx, ty - cy) || 1;
    const a = [sx + ((cx - sx) / ls) * rs, sy + ((cy - sy) / ls) * rs], b = [tx - ((tx - cx) / le) * rt, ty - ((ty - cy) / le) * rt];
    return { kind: "q", a, c: [cx, cy], b, dir: [(tx - cx) / le, (ty - cy) / le],
             mid: [0.25 * a[0] + 0.5 * cx + 0.25 * b[0], 0.25 * a[1] + 0.5 * cy + 0.25 * b[1]] };
  }
  function traceCurve(p) {
    ctx.moveTo(p.a[0], p.a[1]);
    if (p.kind === "c") ctx.bezierCurveTo(p.c1[0], p.c1[1], p.c2[0], p.c2[1], p.b[0], p.b[1]);
    else ctx.quadraticCurveTo(p.c[0], p.c[1], p.b[0], p.b[1]);
  }
  function curveArrow(p, size = 5.5) {
    const [ex, ey] = p.b, [ux, uy] = p.dir, ax = ex - ux * size, ay = ey - uy * size;
    ctx.moveTo(ax - uy * size * 0.6, ay + ux * size * 0.6);
    ctx.lineTo(ex, ey);
    ctx.lineTo(ax + uy * size * 0.6, ay - ux * size * 0.6);
  }
  const withAlpha = (color, a) => {
    const m = /^#([0-9a-f]{6})$/i.exec(String(color).trim());
    if (!m) return color;
    const v = parseInt(m[1], 16);
    return `rgba(${v >> 16}, ${(v >> 8) & 255}, ${v & 255}, ${Math.max(0, Math.min(1, a)).toFixed(3)})`;
  };

  function drawInfraEdges(focus, focusNode, onScreen) {
    const T = app.theme, k = app.cam.k, lit = [];
    ctx.lineCap = "round";
    ctx.lineJoin = "round";
    for (const l of app.model.links) {
      if (!l.visible || l.s === l.t) continue;
      const touches = Boolean(focusNode && (l.s === focusNode || l.t === focusNode));
      if (l.s.isRoot && !touches) continue; // a root holds every module: its spokes aren't drawn
      if (!onScreen(l.s) && !onScreen(l.t)) continue;
      const fade = Math.min(l.s.fade ?? 1, l.t.fade ?? 1);
      if (fade <= 0.01) continue;
      const p = edgeCurve(l);
      if (!p) continue;
      const bright = l.inference ? !focus || (focus.has(l.s) && focus.has(l.t)) : touches;
      if (bright && (focus || l.inference)) { lit.push([l, p, fade]); continue; }
      const weight = l.count ? Math.log2(l.count + 1) : 1;
      const base = focus ? 0.07 : Math.min(0.55, 0.2 + weight * 0.08);
      const a = base * fade * (l.inference ? 1 : 1);
      // bright at both ends, faint across the middle
      const g = ctx.createLinearGradient(p.a[0], p.a[1], p.b[0], p.b[1]);
      const color = l.inference ? T.orb : T.edge;
      g.addColorStop(0, withAlpha(color, a)); g.addColorStop(0.5, withAlpha(color, a * 0.35)); g.addColorStop(1, withAlpha(color, a));
      ctx.beginPath(); traceCurve(p);
      ctx.strokeStyle = g;
      ctx.lineWidth = l.inference ? 2 : Math.min(3, 0.8 + weight * 0.45);
      ctx.stroke();
    }
    // what the focus touches, and the inference path, on top and whole
    for (const [l, p, fade] of lit) {
      ctx.beginPath(); traceCurve(p);
      if (l.inference || k > 0.7) curveArrow(p);
      ctx.strokeStyle = l.inference ? T.orb : T.ink2;
      ctx.globalAlpha = (l.inference ? 0.95 : 0.85) * fade;
      ctx.lineWidth = l.inference ? (focus ? 2.6 : 2.2) : 1.6 + Math.min(1.4, (l.count ? Math.log2(l.count + 1) : 1) * 0.3);
      ctx.stroke();
    }
    ctx.globalAlpha = 1;
  }

  // Names you can read: a resource by its own name with the underscores gone (its type when the name is a
  // placeholder like "this"), a module by name with its block count quietly beside it. Each label tries four places
  // around its node and takes the first that covers no other name or node; the most important claim space first.
  const PLACEHOLDER = /^(this|main|default|app|current|primary|self|all|it|cluster|role|policy|bucket|key)$/i;
  function labelParts(n) {
    if (n.vlabel === undefined) {
      const tidy = (t) => String(t || "").replace(/[_-]+/g, " ").replace(/\s+/g, " ").trim();
      let main = n.name, sub = "";
      if (n.type === "inference") main = n.name;
      else if (n.isModule) { main = tidy(n.props.name || n.name); sub = `${n.where ? `${n.where} · ` : ""}${fmt(n.blocks)}`; }
      else if (n.isRoot) main = n.label || n.name;
      else if (n.tf && n.props.kind === "module") { main = tidy(n.props.name || n.name); sub = n.nestedBlocks ? fmt(n.nestedBlocks) : ""; }
      else if (n.tf && n.props.type) {
        const name = String(n.props.name || ""), type = tidy(String(n.props.type).replace(/^(aws|google|kubernetes|helm|kubectl|random|null|time)_/, ""));
        main = !name || PLACEHOLDER.test(name) ? type : tidy(name);
      }
      n.vlabel = main.length > 26 ? `${main.slice(0, 25)}…` : main;
      n.vsub = sub;
      n.vw = null;
    }
    return n;
  }

  function drawInfraLabels(focus, visibleCount) {
    const T = app.theme, k = app.cam.k;
    if (k < LABEL_MIN_ZOOM) return;
    const onScreen = (n) => { const x = toScreenX(n.x), y = toScreenY(n.y); return x > -60 && x < viewW + 60 && y > -40 && y < viewH + 40; };
    const visible = app.model.nodes.filter((n) => n.visible && onScreen(n) && !(n.fade != null && n.fade < 0.7));
    const pinned = new Set([app.selected, app.hovered].filter(Boolean));
    for (const n of visible) if ((n.inference || (infra.lanes && !n.backdrop)) && !(focus && !focus.has(n))) pinned.add(n);
    if (focus && focus.size <= 40) for (const n of focus) pinned.add(n);
    const showAll = (visibleCount <= 120 && k >= 0.5) || (visibleCount <= 260 && k >= 0.8) || k >= 1.2;
    const rank = (n) => (n === app.selected || n === app.hovered ? 1e9 : 0) + (pinned.has(n) ? 1e6 : 0) + (n.isModule ? 1e3 : 0) + n.r * 10 + n.degree;
    const candidates = visible.filter((n) => pinned.has(n) || (showAll && !(focus && !focus.has(n)))).sort((a, b) => rank(b) - rank(a));
    const discs = visible.map((n) => { const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 4; return [x - r, y - r, x + r, y + r, n]; });
    const placed = [];
    const hits = (b, owner) => placed.some((q) => b[0] < q[2] && b[2] > q[0] && b[1] < q[3] && b[3] > q[1])
      || discs.some((q) => q[4] !== owner && b[0] < q[2] && b[2] > q[0] && b[1] < q[3] && b[3] > q[1]);
    const MAIN = '600 12px "Instrument Sans", ui-sans-serif, system-ui, sans-serif', SUB = '500 11px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    for (const n of candidates) {
      labelParts(n);
      if (n.vw == null) { ctx.font = MAIN; n.vw = ctx.measureText(n.vlabel).width; ctx.font = SUB; n.vsw = n.vsub ? ctx.measureText(n.vsub).width : 0; }
      const w = n.vw + (n.vsub ? 6 + n.vsw : 0), h = 18, px = 6;
      const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n);
      const gap = n === app.selected ? 20 : 9; // clear of the selection's orb, on the right
      const spots = [[x + r + gap, y - h / 2], [x - r - 9 - w - 2 * px, y - h / 2], [x - w / 2 - px, y + r + 8], [x - w / 2 - px, y - r - 8 - h]];
      let box = null;
      for (const [bx, by] of spots) { const b = [bx, by, bx + w + 2 * px, by + h]; if (!hits(b, n)) { box = b; break; } }
      if (!box) { if (!pinned.has(n)) continue; box = [spots[0][0], spots[0][1], spots[0][0] + w + 2 * px, spots[0][1] + h]; }
      placed.push(box);
      const strong = pinned.has(n);
      ctx.globalAlpha = strong ? 0.94 : 0.82;
      ctx.fillStyle = strong ? T.raised : T.well;
      ctx.beginPath();
      if (ctx.roundRect) ctx.roundRect(box[0], box[1], box[2] - box[0], h, 6); else ctx.rect(box[0], box[1], box[2] - box[0], h);
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.font = MAIN;
      ctx.fillStyle = n.type === "inference" ? T.orb : strong ? T.ink : T.ink2;
      ctx.fillText(n.vlabel, box[0] + px, box[1] + h / 2 + 0.5);
      if (n.vsub) { ctx.font = SUB; ctx.fillStyle = T.ink3; ctx.fillText(n.vsub, box[0] + px + n.vw + 6, box[1] + h / 2 + 0.5); }
    }
  }

  const isFading = (l) => (l.s.fade != null && l.s.fade < 1) || (l.t.fade != null && l.t.fade < 1);

  function edgeGeometry(l) {
    const sx = toScreenX(l.s.x), sy = toScreenY(l.s.y), tx = toScreenX(l.t.x), ty = toScreenY(l.t.y);
    const dx = tx - sx, dy = ty - sy, d = Math.hypot(dx, dy);
    const rs = screenRadius(l.s) + 5, rt = screenRadius(l.t) + 7;
    if (d < rs + rt + 4) return null;
    const ux = dx / d, uy = dy / d;
    return [sx + ux * rs, sy + uy * rs, tx - ux * rt, ty - uy * rt, ux, uy];
  }

  function arrowHead(p) {
    const [, , ex, ey, ux, uy] = p, size = 5;
    const ax = ex - ux * size, ay = ey - uy * size;
    ctx.moveTo(ax - uy * size * 0.6, ay + ux * size * 0.6);
    ctx.lineTo(ex, ey);
    ctx.lineTo(ax + uy * size * 0.6, ay - ux * size * 0.6);
  }

  function drawNode(n, dim, shadows) {
    const T = app.theme, x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n);
    const fade = n.fade == null ? 1 : n.fade;
    if (fade <= 0.01) return;
    const alpha = (dim ? 0.2 : 1) * fade;
    if (n.inference) { // a halo of the orb's color: inference leads the picture
      ctx.globalAlpha = (dim ? 0.06 : 0.2) * fade;
      ctx.fillStyle = T.orb;
      ctx.beginPath(); ctx.arc(x, y, r + 11, 0, Math.PI * 2); ctx.fill();
    }
    ctx.globalAlpha = alpha;

    // a soft raised disc: a dark shadow down-right, a light one up-left
    ctx.fillStyle = T.raised;
    if (shadows && !dim) {
      const o = Math.max(1.5, r * 0.16), blur = Math.max(3, r * 0.45);
      ctx.shadowColor = T.shadeDark; ctx.shadowBlur = blur; ctx.shadowOffsetX = o; ctx.shadowOffsetY = o;
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.shadowColor = T.shadeLight; ctx.shadowOffsetX = -o; ctx.shadowOffsetY = -o;
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.shadowColor = "transparent"; ctx.shadowBlur = 0; ctx.shadowOffsetX = 0; ctx.shadowOffsetY = 0;
    } else {
      ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); ctx.fill();
      ctx.lineWidth = 1; ctx.strokeStyle = T.edge; ctx.globalAlpha *= 0.5; ctx.stroke(); ctx.globalAlpha = alpha;
    }

    // entity type glyph
    if (r >= 5) {
      const scale = (r * 1.1) / 16;
      ctx.save();
      ctx.translate(x - 8 * scale, y - 8 * scale);
      ctx.scale(scale, scale);
      ctx.lineWidth = 1.3 / scale; // ~1.3px on screen at any zoom
      ctx.lineCap = "round";
      ctx.lineJoin = "round";
      ctx.strokeStyle = n.type === "inference" ? T.orb : infra.on ? T.ink : T.ink2;
      ctx.stroke((infra.on && n.glyph && RES_PATHS[n.glyph]) || GLYPH_PATHS[n.type] || GLYPH_PATHS.unknown);
      ctx.restore();
    }

    // infrastructure view: one ring in the category's hue, open on the right like the logo's ensō
    if (infra.on && (n.tf || n.type === "inference")) {
      ctx.lineWidth = r >= 6 ? 2.6 : 1.8;
      ctx.lineCap = "round";
      ctx.strokeStyle = T.cat[n.cat] || T.cat.observe;
      ctx.beginPath();
      ctx.arc(x, y, r + 4, 0.4, Math.PI * 2 - 0.4);
      ctx.stroke();
      if (n.isModule && infra.expanded.has(n.top)) { // an open module: a second, inner ring
        ctx.lineWidth = 1; ctx.beginPath(); ctx.arc(x, y, r - 2.5, 0, Math.PI * 2); ctx.stroke();
      }
      ctx.globalAlpha = 1;
      return;
    }

    // provenance: one orbit arc per source, opening on the right like the logo's ensō
    const count = n.sources.length;
    if (count) {
      const ra = r + 4, gap = count === 1 ? 0.6 : 0.42, span = (Math.PI * 2 - gap * count) / count;
      ctx.lineWidth = r >= 6 ? 2.4 : 1.6;
      ctx.lineCap = "round";
      n.sources.forEach((src, i) => {
        const start = gap / 2 + i * (span + gap);
        ctx.strokeStyle = sourceColor(src);
        ctx.beginPath();
        ctx.arc(x, y, ra, start, start + span);
        ctx.stroke();
      });
    }
    ctx.globalAlpha = 1;
  }

  const LABEL_FONT = '500 12px "Instrument Sans", ui-sans-serif, system-ui, sans-serif';

  function labelFor(n) {
    if (n.label === undefined) {
      n.label = n.name;
      n.labelW = null;
    }
    const cut = infra.on ? 24 : 34; // modules sit closer than code does
    if (n.label.length > cut && !n.labelCut) { n.label = `${n.label.slice(0, cut - 2)}…`; n.labelCut = true; n.labelW = null;
    }
    if (n.labelW == null) { ctx.font = LABEL_FONT; n.labelW = ctx.measureText(n.label).width; }
    return n.label;
  }

  const LABEL_MIN_ZOOM = 0.5; // zoomed out past this, no names at all: the shape of the graph is the point

  function drawLabels(focus, visibleCount) {
    const T = app.theme, k = app.cam.k;
    if (k < LABEL_MIN_ZOOM) return;
    const placed = [];
    const candidates = [];
    const priority = new Set();
    if (app.selected) priority.add(app.selected);
    if (app.hovered) priority.add(app.hovered);
    if (focus && focus.size <= 40) for (const n of focus) priority.add(n);
    for (const n of app.model.nodes) if (n.inference && n.visible && !(focus && !focus.has(n))) priority.add(n);
    for (const n of priority) if (n.visible) candidates.push(n);
    // small graphs are labelled at the fitted zoom; big ones once you zoom in
    const showAll = (visibleCount <= 200 && k >= 0.4) || (visibleCount <= 450 && k >= 0.95);
    if (showAll) {
      for (const n of app.model.nodes) if (n.visible && !priority.has(n) && !(focus && !focus.has(n))) candidates.push(n);
    }
    // nodes are obstacles too: a label never covers another entity's disc
    const discs = [];
    if (showAll) {
      for (const n of app.model.nodes) {
        if (!n.visible) continue;
        const x = toScreenX(n.x), y = toScreenY(n.y), r = screenRadius(n) + 5;
        if (x > -40 && x < viewW + 40 && y > -40 && y < viewH + 40) discs.push([x - r, y - r, x + r, y + r]);
      }
    }
    const hits = (box, list) => list.some((b) => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1]);
    ctx.font = LABEL_FONT;
    ctx.textBaseline = "middle";
    ctx.lineJoin = "round";
    for (const n of candidates) {
      if (n.fade != null && n.fade < 0.7) continue; // a label arrives with its node, not before
      const x = toScreenX(n.x), y = toScreenY(n.y);
      if (x < -200 || x > viewW + 20 || y < -20 || y > viewH + 20) continue;
      const text = labelFor(n);
      const lx = x + screenRadius(n) + (n === app.selected ? 18 : 10), w = n.labelW; // clear of the selection orb
      const box = [lx - 3, y - 9, lx + w + 3, y + 9];
      if (!priority.has(n) && (hits(box, placed) || hits(box, discs))) continue;
      placed.push(box);
      ctx.lineWidth = 4;
      ctx.strokeStyle = T.well;
      ctx.strokeText(text, lx, y);
      ctx.fillStyle = priority.has(n) ? T.ink : T.ink2;
      ctx.fillText(text, lx, y);
    }
  }

  // ---------------------------------------------------------------- hit testing & pointer

  function hitTest(px, py) {
    let best = null, bestD = Infinity;
    for (const n of app.model.nodes) {
      if (!n.visible) continue;
      const dx = toScreenX(n.x) - px, dy = toScreenY(n.y) - py, d = dx * dx + dy * dy;
      const reach = Math.max(12, screenRadius(n) + 6); // >= 24px target
      if (d <= reach * reach && d < bestD) { best = n; bestD = d; }
    }
    return best;
  }

  const pointers = new Map();
  let drag = null;
  let pinch = null;

  function localPoint(e) {
    return [e.clientX - canvasRect.left, e.clientY - canvasRect.top];
  }

  canvas.addEventListener("pointerdown", (e) => {
    if (!app.model) return;
    const [x, y] = localPoint(e);
    canvas.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x, y });
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinch = { d: Math.hypot(a.x - b.x, a.y - b.y), k: app.cam.k };
      drag = null;
      return;
    }
    const node = hitTest(x, y);
    drag = { id: e.pointerId, node, x0: x, y0: y, x, y, moved: false };
    app.camTween = null;
    hideTooltip();
  });

  canvas.addEventListener("pointermove", (e) => {
    if (!app.model) return;
    const [x, y] = localPoint(e);
    if (pointers.has(e.pointerId)) pointers.set(e.pointerId, { x, y });
    if (pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const d = Math.hypot(a.x - b.x, a.y - b.y);
      const mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2;
      zoomAt(mx, my, (pinch.k * (d / pinch.d)) / app.cam.k);
      return;
    }
    if (drag && drag.id === e.pointerId) {
      const dx = x - drag.x, dy = y - drag.y;
      if (!drag.moved && Math.hypot(x - drag.x0, y - drag.y0) > 4) drag.moved = true;
      drag.x = x; drag.y = y;
      if (!drag.moved) return;
      if (drag.node) {
        const [wx, wy] = toWorld(x, y);
        drag.node.fx = wx; drag.node.fy = wy;
        app.layout.heat(0.12);
      } else if (!drag.node) {
        canvas.classList.add("is-panning");
        app.cam.x += dx; app.cam.y += dy;
      }
      requestDraw();
      return;
    }
    const hit = hitTest(x, y);
    if (hit !== app.hovered) {
      app.hovered = hit;
      canvas.classList.toggle("is-over-node", Boolean(hit));
      requestDraw();
    }
    if (hit) showTooltip(hit, x, y); else hideTooltip();
  });

  function endPointer(e) {
    pointers.delete(e.pointerId);
    if (pointers.size < 2) pinch = null;
    if (!drag || drag.id !== e.pointerId) return;
    const d = drag;
    drag = null;
    canvas.classList.remove("is-panning");
    if (!d.moved && e.type === "pointerup") {
      if (d.node) select(d.node, { center: false });
      else if (app.selected) select(null);
    }
  }
  canvas.addEventListener("pointerup", endPointer);
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", () => {
    if (app.hovered) { app.hovered = null; requestDraw(); }
    canvas.classList.remove("is-over-node");
    hideTooltip();
  });
  canvas.addEventListener("wheel", (e) => {
    if (!app.model) return;
    e.preventDefault();
    const [x, y] = localPoint(e);
    zoomAt(x, y, Math.exp(-e.deltaY * (e.ctrlKey ? 0.012 : 0.0016)));
  }, { passive: false });
  canvas.addEventListener("dblclick", (e) => {
    const [x, y] = localPoint(e);
    if (!hitTest(x, y)) fit(true);
  });

  // ---------------------------------------------------------------- tooltip

  const tooltip = $("tooltip");
  let tooltipFor = null;
  let tooltipSize = [0, 0];
  function showTooltip(n, x, y) {
    if (tooltipFor !== n) { // render and measure once per entity; after that it only moves
      tooltip.replaceChildren(
        el("strong", { text: n.name, translate: "no" }),
        el("span", { text: `${TYPE_LABELS[n.type]}, from ${listJoin(n.sources) || "an unknown source"}` }),
      );
      tooltip.hidden = false;
      tooltipSize = [tooltip.offsetWidth, tooltip.offsetHeight];
      tooltipFor = n;
    }
    const [w, h] = tooltipSize;
    tooltip.style.left = `${clamp(x + 16, 8, viewW - w - 8)}px`;
    tooltip.style.top = `${clamp(y + 16, 8, viewH - h - 8)}px`;
  }
  function hideTooltip() { tooltip.hidden = true; tooltipFor = null; }

  const listFormat = typeof Intl.ListFormat === "function" ? new Intl.ListFormat(undefined, { type: "conjunction" }) : null;
  const listJoin = (items) => (listFormat ? listFormat.format(items) : items.join(", "));
