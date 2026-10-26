  // ---------------------------------------------------------------- layout

  // A force layout with Barnes-Hut repulsion. Deterministic: the same graph
  // always settles into the same picture (no Math.random anywhere).
  class Layout {
    constructor(nodes, links) {
      this.nodes = nodes;
      this.links = links;
      this.alpha = 1;
      this.alphaMin = 0.002;
      this.alphaDecay = 1 - Math.pow(0.002, 1 / 300);
      this.velocityDecay = 0.42;
      this.charge = -240;
      this.center = 0.07;     // pull toward the middle; unconnected entities get more of it
      this.loneCenter = 0.22;
      this.theta2 = 0.81;
      this.place();
      this.refresh();
    }

    place() {
      // Same types start together, busiest first, on a golden-angle spiral.
      const order = [...this.nodes].sort((a, b) =>
        TYPE_ORDER.indexOf(a.type) - TYPE_ORDER.indexOf(b.type) || b.degree - a.degree || (a.id < b.id ? -1 : 1));
      order.forEach((n, i) => {
        const radius = 16 * Math.sqrt(i + 0.5), angle = i * 2.399963;
        n.x = radius * Math.cos(angle);
        n.y = radius * Math.sin(angle);
        n.vx = n.vy = 0;
      });
    }

    refresh() {
      this.active = this.nodes.filter((n) => n.visible);
      this.activeLinks = this.links.filter((l) => l.visible && l.s !== l.t);
      for (const l of this.activeLinks) {
        const ds = Math.max(1, l.s.degree), dt = Math.max(1, l.t.degree);
        l.strength = 1 / Math.min(ds, dt);
        l.bias = ds / (ds + dt);
        l.distance = infra.on ? (l.type === "CONTAINS" ? 70 : 130) : l.type === "CONTAINS" ? 46 : 66;
      }
    }

    get running() { return this.alpha >= this.alphaMin; }
    heat(a) { this.alpha = Math.max(this.alpha, a); }

    tick() {
      this.alpha += -this.alpha * this.alphaDecay;
      const alpha = this.alpha, nodes = this.active;
      for (const l of this.activeLinks) {
        const s = l.s, t = l.t;
        let x = t.x + t.vx - s.x - s.vx || (l.s.index % 5 - 2) * 1e-3;
        let y = t.y + t.vy - s.y - s.vy || (l.t.index % 5 - 2) * 1e-3;
        let d = Math.sqrt(x * x + y * y);
        d = ((d - l.distance) / d) * alpha * l.strength;
        x *= d; y *= d;
        t.vx -= x * l.bias; t.vy -= y * l.bias;
        s.vx += x * (1 - l.bias); s.vy += y * (1 - l.bias);
      }
      if (nodes.length > 1) {
        const tree = buildTree(nodes);
        const strength = this.charge * alpha;
        for (const n of nodes) applyCharge(tree, n, strength, this.theta2);
      }
      const c = this.center * alpha, lone = Math.max(this.center, this.loneCenter) * alpha;
      for (const n of nodes) {
        const pull = n.degree ? c : lone;
        n.vx -= n.x * pull;
        n.vy -= n.y * pull;
        if (this.maxStep) { // a glide, not a jump: cap how far a node moves in one step
          const v = Math.hypot(n.vx, n.vy);
          if (v > this.maxStep) { n.vx *= this.maxStep / v; n.vy *= this.maxStep / v; }
        }
        if (n.fx !== null) { n.x = n.fx; n.vx = 0; } else { n.vx *= 1 - this.velocityDecay; n.x += n.vx; }
        if (n.fy !== null) { n.y = n.fy; n.vy = 0; } else { n.vy *= 1 - this.velocityDecay; n.y += n.vy; }
      }
    }

    settle(maxTicks = 600) {
      for (let i = 0; i < maxTicks && this.running; i++) this.tick();
    }
  }

  const newCell = (x, y, size) => ({ x, y, size, node: null, extra: 0, kids: null, count: 0, cx: 0, cy: 0 });

  function buildTree(nodes) {
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) {
      if (n.x < x0) x0 = n.x; if (n.y < y0) y0 = n.y;
      if (n.x > x1) x1 = n.x; if (n.y > y1) y1 = n.y;
    }
    const root = newCell(x0 - 1, y0 - 1, Math.max(x1 - x0, y1 - y0) + 2);
    for (const n of nodes) insert(root, n, 0);
    accumulate(root);
    return root;
  }

  function insert(cell, n, depth) {
    if (!cell.kids) {
      if (!cell.node) { cell.node = n; return; }
      if (depth > 30) { cell.extra++; return; } // coincident points
      const old = cell.node;
      cell.node = null;
      cell.kids = [null, null, null, null];
      insertKid(cell, old, depth);
    }
    insertKid(cell, n, depth);
  }

  function insertKid(cell, n, depth) {
    const half = cell.size / 2;
    const east = n.x >= cell.x + half, south = n.y >= cell.y + half;
    const i = (south ? 2 : 0) + (east ? 1 : 0);
    if (!cell.kids[i]) cell.kids[i] = newCell(cell.x + (east ? half : 0), cell.y + (south ? half : 0), half);
    insert(cell.kids[i], n, depth + 1);
  }

  function accumulate(cell) {
    if (!cell.kids) {
      cell.count = cell.node ? 1 + cell.extra : 0;
      if (cell.node) { cell.cx = cell.node.x; cell.cy = cell.node.y; }
      return;
    }
    let count = 0, cx = 0, cy = 0;
    for (const k of cell.kids) {
      if (!k) continue;
      accumulate(k);
      count += k.count; cx += k.cx * k.count; cy += k.cy * k.count;
    }
    cell.count = count;
    cell.cx = cx / count;
    cell.cy = cy / count;
  }

  function applyCharge(root, n, strength, theta2) {
    const stack = [root];
    while (stack.length) {
      const cell = stack.pop();
      if (!cell.count) continue;
      let dx = cell.cx - n.x, dy = cell.cy - n.y;
      let l = dx * dx + dy * dy;
      if (cell.kids && (cell.size * cell.size) / l >= theta2) {
        for (const k of cell.kids) if (k) stack.push(k);
        continue;
      }
      let count = cell.count;
      if (!cell.kids && cell.node === n) count -= 1;
      if (count <= 0) continue;
      if (l < 1e-6) { dx = ((n.index % 7) - 3) * 1e-2 || 1e-2; dy = ((n.index % 5) - 2) * 1e-2 || 1e-2; l = dx * dx + dy * dy; }
      if (l < 1) l = 1;
      n.vx += (dx * strength * count) / l;
      n.vy += (dy * strength * count) / l;
    }
  }
