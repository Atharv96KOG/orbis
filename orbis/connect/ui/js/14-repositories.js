  // ---------------------------------------------------------------- projects and repositories (served by the Orbis app)

  // A project's code comes from its repositories, connected read-only: Discovery fetches each one, maps the System
  // Graph from them and finds the model calls in them. The panel heads Phase 1; the project bar heads every phase.

  const openProject = (id) => { location.href = `/?project=${encodeURIComponent(id)}#view=phases`; };

  function newProjectForm(lead = false) {
    const name = el("input", { class: "field", type: "text", placeholder: "Project name", maxlength: "200",
      "aria-label": "New project name", required: true });
    return el("form", { class: "override", onsubmit: async (e) => {
      e.preventDefault();
      try {
        const project = await api("/api/projects", { method: "POST", body: JSON.stringify({ name: name.value.trim() }) });
        openProject(project.id);
      } catch (err) { toast(err.message); }
    } }, name, el("button", { class: lead ? "button" : "button small", type: "submit" }, "Create project"));
  }

  function projectBar(project, projects) {
    const others = projects.filter((p) => p.id !== project.id);
    const picker = others.length ? el("select", { class: "field", "aria-label": "Switch project",
      onchange: (e) => e.target.value && openProject(e.target.value) },
      el("option", { value: "", text: "Switch project…" }),
      others.map((p) => el("option", { value: p.id, text: p.name }))) : null;
    const adding = el("details", { class: "project-new" },
      el("summary", { class: "text-btn", text: "New project" }), newProjectForm());
    return el("div", { class: "project-bar" }, picker, adding);
  }

  const READ_ONLY = {
    enforced: ["good", "Read-only", "The Orbis GitHub App can only read: Orbis refuses an installation that can write."],
    verified: ["good", "Read-only", "The host reports this token can only read."],
    unverified: ["warn", "Read-only unverified", "The host doesn't say what this token may do. Orbis only reads with it, but give it read access alone."],
    public: ["good", "Public, no token", "A public repository: Orbis holds no credential for it at all."],
  };

  function sourceRow(source) {
    const [tone, label, why] = READ_ONLY[source.read_only] || READ_ONLY.unverified;
    const revoked = source.token && source.token.revoked;
    const remove = el("button", { class: "text-btn quiet", type: "button", "aria-label": `Disconnect ${source.name}`, onclick: async () => {
      if (!confirm(`Disconnect ${source.name}? Its stored token is revoked. Runs that already read it keep their results.`)) return;
      try {
        await api(`/api/projects/${served.project.id}/sources/${source.id}`, { method: "DELETE" });
        toast(`${source.name} disconnected.`);
      } catch (err) { toast(err.message); }
      renderPhases();
    } }, "Disconnect");
    const how = source.kind === "github" ? "GitHub App" : source.token ? "Access token" : "Public";
    return el("li", { class: "source-row" },
      el("div", { class: "source-main" },
        el("div", { class: "source-title" },
          el("strong", { text: source.name, translate: "no" }),
          el("span", { class: `pill ${revoked ? "critical" : tone}`, title: revoked ? "The token was revoked." : why,
            text: revoked ? "Token revoked" : label })),
        el("span", { class: "id", translate: "no" }, breakable(source.url)),
        el("span", { class: "source-meta", text: [how, source.default_branch ? `branch ${source.default_branch}` : null].filter(Boolean).join(" · ") })),
      remove);
  }

  // What to create on each host so the token can only read; matched on the URL's host as it's typed.
  const TOKEN_HOSTS = [
    [/(^|\.)github\.com$/, "On GitHub, create a fine-grained personal access token. Repository access: only this repository. Permissions: Contents, Read-only. Nothing else. A classic token is refused, because one that can read private repositories can also write."],
    [/gitlab/, "On GitLab, create a project access token with the Reporter role and only the read_repository scope. Orbis checks the scopes and refuses a token that can write."],
    [/bitbucket/, "On Bitbucket, create a repository access token with Repositories: Read only."],
    [/(^|\.)dev\.azure\.com$|visualstudio\.com$/, "On Azure DevOps, create a personal access token with Code: Read only, for this organization."],
  ];
  const TOKEN_ANY = "Create a token that can only read this repository. It's stored encrypted and used only to fetch.";
  function tokenAdvice(url) {
    let host = "";
    try { host = new URL(url).hostname.toLowerCase(); } catch { /* not a URL yet */ }
    const hit = TOKEN_HOSTS.find(([re]) => re.test(host));
    return hit ? hit[1] : TOKEN_ANY;
  }

  let fieldSeq = 0;
  // a labelled input with a hint under it; the hint is what a screen reader reads with the input
  function formField(label, input, { hint = null, optional = false } = {}) {
    const id = `connect-field-${++fieldSeq}`;
    input.id = id;
    const hintEl = hint ? el("p", { class: "form-hint", id: `${id}-hint` }, hint) : null;
    if (hintEl) input.setAttribute("aria-describedby", hintEl.id);
    return el("div", { class: "form-field" },
      el("label", { for: id }, label, optional ? el("span", { class: "form-optional", text: "optional" }) : null),
      input, hintEl);
  }

  const METHODS = [
    { mode: "public", title: "Public repository", text: "Nothing to grant: anyone can read it." },
    { mode: "token", title: "Access token", text: "Any git host. Stored encrypted, used only to read." },
    { mode: "github", title: "GitHub App", text: "GitHub only. An installation that can write is refused." },
  ];

  function connectForm(listing) {
    const unavailable = {
      token: listing.can_store_tokens ? null : "This server can't store tokens yet: set ORBIS_CREDENTIAL_KEYS and restart it.",
      github: listing.github_app ? null : "The GitHub App isn't set up on this server: set ORBIS_GITHUB_APP_ID and ORBIS_GITHUB_APP_PRIVATE_KEY_FILE.",
      public: null,
    };
    let mode = listing.can_store_tokens ? "token" : "public";
    const input = (attrs) => el("input", { class: "field", type: "text", autocomplete: "off", spellcheck: "false", ...attrs });
    const url = input({ name: "url", type: "url", inputmode: "url", placeholder: "https://github.com/acme/shop.git" });
    const token = input({ name: "token", type: "password", placeholder: "Paste the token" });
    const branch = input({ name: "branch", placeholder: "the repository's default branch" });
    const name = input({ name: "name", placeholder: "from the URL" });
    const installation = input({ name: "installation_id", inputmode: "numeric", placeholder: "e.g. 51234567" });
    const repository = input({ name: "repository", placeholder: "owner/name" });
    const tokenField = formField("Access token", token, { hint: tokenAdvice("") });
    const tokenHint = tokenField.querySelector(".form-hint");
    url.addEventListener("input", () => { tokenHint.textContent = tokenAdvice(url.value.trim()); url.removeAttribute("aria-invalid"); });

    const picker = el("fieldset", { class: "method-picker" }, el("legend", { text: "How Orbis gets read access" }),
      METHODS.map((m) => el("label", { class: "method", title: unavailable[m.mode] || null },
        el("input", { type: "radio", name: "connect-method", value: m.mode, checked: m.mode === mode,
          disabled: Boolean(unavailable[m.mode]), onchange: () => { mode = m.mode; draw(); } }),
        el("span", { class: "method-title", text: m.title }),
        el("span", { class: "method-text", text: unavailable[m.mode] ? "Not set up on this server" : m.text }))));
    const fields = el("div", { class: "form-fields" });
    const more = el("details", { class: "form-more" },
      el("summary", {}, chevron(), el("span", { text: "Branch and name" })),
      el("div", { class: "form-row" },
        formField("Branch", branch, { optional: true, hint: "Discovery reads the head of this branch." }),
        formField("Name in Orbis", name, { optional: true, hint: "Every path Discovery reports starts with it." })));
    const githubMore = el("details", { class: "form-more" },
      el("summary", {}, chevron(), el("span", { text: "Name" })),
      formField("Name in Orbis", el("input", { class: "field", type: "text", name: "github_name", placeholder: "the repository's name" }),
        { optional: true, hint: "Every path Discovery reports starts with it." }));
    const draw = () => {
      if (mode === "github") {
        fields.replaceChildren(
          formField("Installation ID", installation, { hint: "Install the Orbis GitHub App on the account that owns the repository, giving it this repository. The number at the end of the page's address after installing is the installation ID." }),
          formField("Repository", repository, { hint: "As owner/name, e.g. acme/shop." }),
          githubMore);
      } else {
        const parts = [formField("Repository URL", url, { hint: "The HTTPS address you would clone it with." })];
        if (mode === "token") parts.push(tokenField);
        parts.push(more);
        fields.replaceChildren(...parts);
      }
      status.textContent = ""; status.className = "form-status";
    };

    const submit = el("button", { class: "button", type: "submit" }, "Connect repository");
    const status = el("p", { class: "form-status", role: "status" });
    const fail = (message, field = null) => {
      status.className = "form-status error"; status.textContent = message;
      if (field) { field.setAttribute("aria-invalid", "true"); field.focus(); }
    };
    const form = el("form", { class: "connect-form", novalidate: true, onsubmit: async (e) => {
      e.preventDefault();
      let path, body;
      if (mode === "github") {
        const id = installation.value.trim(), repo = repository.value.trim();
        if (!/^\d+$/.test(id)) return fail("The installation ID is the number from the installation's page address.", installation);
        if (!/^[\w.-]+\/[\w.-]+$/.test(repo)) return fail("Give the repository as owner/name.", repository);
        path = "github";
        body = { installation_id: Number(id), repository: repo, name: form.elements.github_name.value.trim() || undefined };
      } else {
        const address = url.value.trim();
        if (!/^https:\/\/[^/\s]+\/\S+/.test(address)) return fail("Use the repository's HTTPS address, starting https://.", url);
        if (/^https:\/\/[^/@\s]+@/.test(address)) return fail("Leave credentials out of the URL: the token has its own field.", url);
        if (mode === "token" && !token.value.trim()) return fail("Paste the token, or choose Public repository.", token);
        path = "git";
        body = { url: address, token: mode === "token" ? token.value.trim() : undefined,
                 branch: branch.value.trim() || undefined, name: name.value.trim() || undefined };
      }
      submit.disabled = true;
      status.className = "form-status"; status.textContent = "Checking Orbis can read it…";
      try {
        const source = await api(`/api/projects/${served.project.id}/sources/${path}`, { method: "POST", body: JSON.stringify(body) });
        toast(`${source.name} connected. Run Discovery to read it.`);
        renderPhases();
      } catch (err) {
        fail(err.message);
        submit.disabled = false;
      }
    } }, picker, fields, el("div", { class: "form-actions" }, submit, status));
    draw();
    return form;
  }

  // What to do once repositories are connected: run Discovery on them, or wait for the run that's reading them.
  function discoveryNext(sources, stage) {
    if (!sources.length || !stage) return null;
    const run = stage.latest_run;
    if (stage.status === "running" || stage.status === "queued") {
      return el("div", { class: "sources-next active", role: "status" },
        el("span", { class: "sources-next-text", text: `Discovery is fetching and reading ${plural(sources.length, "repository", "repositories")}. The graph opens when it's done.` }));
    }
    const read = new Set(((run && run.inputs && run.inputs.snapshot_ids) || [])
      .filter((id) => id.startsWith("repo:")).map((id) => id.slice(5).split("@")[0]));
    const unread = sources.filter((src) => !read.has(src.id));
    const removed = [...read].some((id) => !sources.some((src) => src.id === id));
    let text;
    if (!run || stage.status === "notrun") text = `Next, run Discovery to read ${sources.length === 1 ? "this repository" : `these ${sources.length} repositories`}.`;
    else if (stage.status === "failed") text = "The last Discovery failed: its error is under Workings. Fix it, then run Discovery again.";
    else if (unread.length || removed) text = `The repositories changed since the last Discovery${unread.length ? `: ${unread.map((src) => src.name).join(", ")} not read yet` : ""}. Run it again to update the graph.`;
    else return null;
    const button = el("button", { class: "button", type: "button", disabled: !stage.can_start, onclick: async () => {
      button.disabled = true; await startStage(stage); } }, run ? "Run Discovery again" : "Run Discovery");
    return el("div", { class: "sources-next" }, el("span", { class: "sources-next-text", text }), button);
  }

  function repositoriesPanel(listing, stage = null) {
    const sources = (listing && listing.sources) || [];
    const form = listing ? connectForm(listing) : null;
    return pvCard("Repositories", "Read-only access",
      el("div", { class: "sources" },
        sources.length ? el("ul", { class: "source-list" }, sources.map(sourceRow)) : null,
        discoveryNext(sources, stage),
        sources.length ? null
          : el("p", { class: "sources-lede", text: "Connect the repositories this system is built from: application code, Terraform, and deployment manifests. Discovery reads them together into one System Graph. Orbis only lists branches and fetches one commit of each, and never runs anything in them." }),
        form && sources.length ? el("details", { class: "connect" },
          el("summary", {}, el("span", { class: "connect-plus", "aria-hidden": "true", text: "+" }), el("span", { text: "Connect another repository" })),
          form) : form), 6);
  }
