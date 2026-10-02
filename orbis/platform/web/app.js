/*
 * The Orbis app shell. Two views, routed by the URL hash:
 *   #/                 the project list, and a form for a new project
 *   #/projects/<id>    the project page: the stage rail and the selected stage's runs
 * Everything comes from the JSON API (/api); data is only ever set as text.
 */
"use strict";

const STATUS_TEXT = {
  complete: "Complete", running: "Running", queued: "Queued", ready: "Ready",
  blocked: "Waiting", stale: "Stale", failed: "Failed",
};
const ICONS = {
  complete: "M4.5 9.5 7.5 12.5 13.5 5.5",
  running: "M9 4.5v4.5l3 2",
  queued: "M9 4.5v4.5l3 2",
  ready: "M7 5.5 11.5 9 7 12.5",
  blocked: "M6.5 8.5v-2a2.5 2.5 0 0 1 5 0v2M5.5 8.5h7v5h-7z",
  stale: "M9 5v4.5M9 12.5v.01",
  failed: "M6 6l6 6M12 6l-6 6",
};
const POLL_MS = 1500;

const main = document.getElementById("main");
const toast = document.getElementById("toast");
let pollTimer = null;
let toastTimer = null;
let selectedStage = null;
let currentProject = null;

class SignInNeeded extends Error {}

// --- helpers ----------------------------------------------------------------------

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return el;
}

function icon(status) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 18 18");
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", ICONS[status] || ICONS.ready);
  svg.append(path);
  if (status === "running" || status === "queued") {
    const ring = document.createElementNS("http://www.w3.org/2000/svg", "circle");
    for (const [k, v] of [["cx", 9], ["cy", 9], ["r", 6.5]]) ring.setAttribute(k, v);
    svg.append(ring);
  }
  return svg;
}

function shortId(id) { return id ? id.slice(0, 8) : ""; }

const timeFormat = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
function when(iso) { return iso ? timeFormat.format(new Date(iso)) : ""; }

function errorMessage(body, fallback) {
  const detail = body && body.detail;
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail) && detail.length) return detail.map((d) => d.msg.replace(/^Value error, /, "")).join("; ");
  return fallback;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    credentials: "same-origin",
    headers: { Accept: "application/json", "Content-Type": "application/json" },
    ...options,
  });
  if (res.status === 401) throw new SignInNeeded();
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new Error(errorMessage(body, `The server answered ${res.status}.`));
  return body;
}

function say(message) {
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 4000);
}

function show(...nodes) {
  main.replaceChildren(...nodes);
}

function stopPolling() {
  clearTimeout(pollTimer);
  pollTimer = null;
}

// --- sign-in ----------------------------------------------------------------------

function renderSignIn() {
  document.getElementById("account").hidden = true;
  show(h("section", { class: "sign-in", "aria-labelledby": "sign-in-title" },
    h("h1", { id: "sign-in-title" }, "Sign in to Orbis"),
    h("p", { class: "muted" }, "This is the development sign-in: no password, and no real OAuth yet."),
    h("a", { class: "button primary", href: "/auth/login/github" }, "Continue with GitHub"),
    h("a", { class: "button", href: "/auth/login/google" }, "Continue with Google"),
  ));
}

async function loadAccount() {
  const me = await api("/api/me");
  document.getElementById("account-name").textContent = `${me.user.name}, ${me.org.name}`;
  document.getElementById("account").hidden = false;
}

document.getElementById("sign-out").addEventListener("click", async () => {
  await fetch("/auth/logout", { method: "POST", credentials: "same-origin" });
  stopPolling();
  renderSignIn();
});

// --- the project list -------------------------------------------------------------

async function renderProjects() {
  const { projects } = await api("/api/projects");
  const error = h("p", { class: "error-text", role: "alert", hidden: true });
  const name = h("input", { id: "project-name", name: "name", required: true, maxlength: 200, autocomplete: "off",
                            placeholder: "checkout-service" });
  const repo = h("input", { id: "project-repo", name: "repo_url", type: "url", maxlength: 500, autocomplete: "off",
                            placeholder: "https://github.com/acme/checkout-service" });
  const create = h("button", { class: "button primary", type: "submit" }, "Create project");

  const form = h("form", { class: "new-project", "aria-label": "New project", onsubmit: async (event) => {
    event.preventDefault();
    create.disabled = true;
    error.hidden = true;
    try {
      const project = await api("/api/projects", {
        method: "POST", body: JSON.stringify({ name: name.value, repo_url: repo.value || null }),
      });
      say(`Created ${project.name}.`);
      location.hash = `#/projects/${project.id}`;
    } catch (e) {
      if (e instanceof SignInNeeded) return renderSignIn();
      error.textContent = e.message;
      error.hidden = false;
      create.disabled = false;
    }
  } },
    h("label", { class: "field", for: "project-name" }, "Project name", name),
    h("label", { class: "field", for: "project-repo" }, "Repository URL (optional)", repo),
    create,
    error,
  );

  const list = projects.length
    ? h("ul", { class: "projects" }, projects.map((p) => h("li", {},
        h("a", { class: "project-row", href: `#/projects/${p.id}` },
          h("span", { class: "project-name" }, p.name),
          h("span", { class: "project-stage" },
            h("strong", {}, p.stage_label || "Not started"),
            `Updated ${when(p.updated_at)}`),
          h("span", { class: "project-repo" }, p.repo_url || "No repository linked"),
        ))))
    : h("div", { class: "projects" }, h("p", { class: "empty" }, "No projects yet. Create one above; its first stage is discovery."));

  show(
    h("div", { class: "page-head" }, h("h1", {}, "Projects")),
    form,
    h("h2", { class: "visually-hidden" }, "All projects"),
    list,
  );
}

// --- the project page -------------------------------------------------------------

function stageSummary(stage) {
  const run = stage.latest_run;
  switch (stage.status) {
    case "complete": return `Current run finished ${when(run && run.finished_at)}. Re-running it marks every later stage stale.`;
    case "running": return "Running now. This page updates when it finishes.";
    case "queued": return "Queued. A worker will pick it up shortly.";
    case "stale": return "Its last run is stale: an earlier stage re-ran after it. Run it again to bring it up to date.";
    case "failed": return "The last run failed. The error is below; run it again once it's fixed.";
    case "ready": return "Ready to run.";
    default: return `${stage.reason}.`;
  }
}

function runItem(run, labels) {
  const inputs = run.inputs;
  const upstream = Object.entries(inputs.upstream_run_ids);
  return h("li", { class: "run" },
    h("div", { class: "run-head" },
      h("span", { class: "run-status" }, run.stale ? "Stale" : STATUS_TEXT[run.status === "succeeded" ? "complete" : run.status] || run.status),
      h("span", { class: "run-meta" }, "Run ", h("span", { class: "id" }, shortId(run.id))),
      h("span", { class: "run-meta" }, `Started ${when(run.created_at)}`),
    ),
    run.error && h("p", { class: "error-text" }, run.error),
    run.stale && h("p", { class: "stale-text" }, run.stale_reason),
    h("dl", { class: "inputs" },
      h("dt", {}, "Commit"), h("dd", {}, inputs.commit_sha ? h("span", { class: "id" }, inputs.commit_sha.slice(0, 12)) : "None recorded"),
      h("dt", {}, "Upstream runs"), h("dd", {}, upstream.length
        ? upstream.map(([stage, id], i) => [i ? ", " : "", `${labels[stage] || stage} `, h("span", { class: "id" }, shortId(id))])
        : "None (first stage)"),
      h("dt", {}, "Snapshots"), h("dd", {}, inputs.snapshot_ids.length ? inputs.snapshot_ids.join(", ") : "None"),
      h("dt", {}, "Code version"), h("dd", {}, h("span", { class: "id" }, inputs.code_version)),
    ),
  );
}

async function renderProject(projectId) {
  const [{ project, rail }, { runs }] = await Promise.all([
    api(`/api/projects/${projectId}`), api(`/api/projects/${projectId}/runs`),
  ]);
  const labels = Object.fromEntries(rail.map((s) => [s.stage, s.label]));
  if (!rail.some((s) => s.stage === selectedStage)) {
    // open on the first stage that needs attention, else the furthest reached
    const next = rail.find((s) => s.status !== "complete");
    selectedStage = (next || rail[rail.length - 1]).stage;
  }
  const stage = rail.find((s) => s.stage === selectedStage);

  const steps = h("ol", { class: "rail", "aria-label": "Stages" }, rail.map((s) => h("li", { class: `is-${s.status}` },
    h("button", {
      class: "step", type: "button", "aria-current": s.stage === selectedStage ? "true" : "false",
      onclick: () => { selectedStage = s.stage; renderProject(projectId).catch(handleError); },
    },
      h("span", { class: "node" }, icon(s.status)),
      h("span", { class: "step-label" }, s.label),
      h("span", { class: "step-status" }, STATUS_TEXT[s.status]),
    ),
  )));

  const runButton = h("button", { class: "button primary", type: "button", disabled: !stage.can_start,
    onclick: async () => {
      runButton.disabled = true;
      try {
        await api(`/api/projects/${projectId}/stages/${stage.stage}/runs`, { method: "POST", body: "{}" });
        say(`${stage.label} queued.`);
      } catch (e) {
        if (e instanceof SignInNeeded) return renderSignIn();
        say(e.message);
      }
      renderProject(projectId).catch(handleError);
    } }, stage.status === "complete" || stage.status === "stale" || stage.status === "failed" ? "Run again" : "Run this stage");

  const stageRuns = runs.filter((r) => r.stage === stage.stage);
  show(
    h("a", { class: "back", href: "#/" }, "All projects"),
    h("div", { class: "project-head" },
      h("h1", {}, project.name),
      h("p", { class: "muted" }, project.repo_url || "No repository linked"),
    ),
    steps,
    h("section", { class: "stage-panel", "aria-labelledby": "stage-title" },
      h("div", { class: "stage-panel-head" },
        h("h2", { id: "stage-title" }, stage.label),
        stage.can_start ? runButton : h("span", { class: "muted" }, stage.reason),
      ),
      h("p", { class: "stage-summary" }, stageSummary(stage)),
      stageRuns.length
        ? h("ol", { class: "runs", "aria-label": `${stage.label} runs, newest first` }, stageRuns.map((r) => runItem(r, labels)))
        : h("p", { class: "muted" }, "No runs yet."),
    ),
  );

  stopPolling();
  if (rail.some((s) => s.status === "running" || s.status === "queued")) {
    pollTimer = setTimeout(() => {
      if (location.hash === `#/projects/${projectId}`) renderProject(projectId).catch(handleError);
    }, POLL_MS);
  }
}

// --- routing ----------------------------------------------------------------------

function handleError(e) {
  if (e instanceof SignInNeeded) return renderSignIn();
  show(h("div", { class: "page-head" }, h("h1", {}, "Something went wrong")),
       h("p", { class: "error-text", role: "alert" }, e.message),
       h("p", {}, h("a", { class: "back", href: "#/" }, "Back to all projects")));
}

async function route() {
  stopPolling();
  const match = location.hash.match(/^#\/projects\/([0-9a-f-]{36})$/);
  try {
    await loadAccount();
    if (match) {
      if (match[1] !== currentProject) selectedStage = null;
      currentProject = match[1];
      await renderProject(match[1]);
    } else {
      currentProject = null;
      await renderProjects();
    }
  } catch (e) {
    handleError(e);
  }
}

window.addEventListener("hashchange", route);
route();
