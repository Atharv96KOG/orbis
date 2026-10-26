  // ---------------------------------------------------------------- app state

  const app = {
    model: null,
    layout: null,
    selected: null,
    hovered: null,
    view: "graph",
    query: "",
    hidden: { types: new Set(), sources: new Set(), classes: new Set() },
    sort: { key: "name", dir: 1 },
    listLimit: 100,
    cam: { k: 1, x: 0, y: 0 },
    camTween: null,
    theme: null,
    tickMs: 1,       // a layout step's cost, ms
    slowmo: null,    // { factor, owed }: the layout plays out factor-times slower until it settles
    tween: null,     // a timed glide in progress (opening or leaving a module's page)
  };

  const canvas = $("graph");
  const ctx = canvas.getContext("2d");
  const well = $("well");
  let viewW = 0, viewH = 0, dpr = 1;
  let frameRequested = false;
  let dirty = true;

  // ---------------------------------------------------------------- theme colors

  function readThemeColors() {
    const cs = getComputedStyle(document.documentElement);
    const v = (name) => cs.getPropertyValue(name).trim();
    app.theme = {
      well: v("--well"), raised: v("--raised"), ink: v("--ink"), ink2: v("--ink-2"), ink3: v("--ink-3"),
      edge: v("--edge"), ring: v("--ring"), orb: v("--orb"), accent: v("--accent-text"), shadeDark: v("--shade-dark"), shadeLight: v("--shade-light"),
      src: { aws: v("--src-aws"), terraform: v("--src-terraform"), github: v("--src-github"),
             discovery: v("--src-discovery"), other: v("--src-other") },
      cat: { run: v("--cat-run"), data: v("--cat-data"), access: v("--cat-access"), observe: v("--edge"), inference: v("--orb") },
    };
  }
  // "terraform:infra/bootstrap" is still Terraform: the hue follows the part before the colon
  const sourceKey = (name) => String(name).split(":")[0];
  const sourceColor = (name) => (SOURCE_HUES.has(sourceKey(name)) ? app.theme.src[sourceKey(name)] : app.theme.src.other);
  const sourceVar = (name) => (SOURCE_HUES.has(sourceKey(name)) ? `var(--src-${sourceKey(name)})` : "var(--src-other)");
