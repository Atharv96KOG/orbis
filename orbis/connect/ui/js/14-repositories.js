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
    const remove = el("button", { class: "button small", type: "button", onclick: async () => {
      if (!confirm(`Disconnect ${source.name}? Its stored token is revoked. Runs that already read it keep their results.`)) return;
      try {
        await api(`/api/projects/${served.project.id}/sources/${source.id}`, { method: "DELETE" });
        toast(`${source.name} disconnected.`);
      } catch (err) { toast(err.message); }
      renderPhases();
    } }, "Disconnect");
    return el("li", { class: "source-row" },
      el("div", { class: "source-main" },
        el("strong", { text: source.name, translate: "no" }),
        el("span", { class: "id", translate: "no" }, breakable(source.url)),
        el("span", { class: "phase-note", text: [source.kind === "github" ? "GitHub App" : source.token ? "Access token" : "No token",
          source.default_branch ? `branch ${source.default_branch}` : null].filter(Boolean).join(" · ") })),
      el("span", { class: `pill ${revoked ? "critical" : tone}`, title: revoked ? "The token was revoked." : why,
        text: revoked ? "Token revoked" : label }),
      remove);
  }

  function connectForm(listing) {
    const via = { mode: listing.can_store_tokens || !listing.github_app ? "token" : "github" };
    const fields = el("div", { class: "connect-fields" });
    const field = (attrs) => el("input", { class: "field", type: "text", autocomplete: "off", spellcheck: "false", ...attrs });
    const draw = () => {
      for (const b of tabs.querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.mode === via.mode));
      if (via.mode === "token") {
        fields.replaceChildren(
          listing.can_store_tokens ? null : el("p", { class: "phase-note", text: "This server can't store tokens (ORBIS_CREDENTIAL_KEYS isn't set), so only public repositories can be connected here." }),
          field({ name: "url", type: "url", placeholder: "https://github.com/acme/shop.git", "aria-label": "Repository URL", required: true }),
          field({ name: "token", type: "password", placeholder: "Read-only access token (none for a public repository)", "aria-label": "Access token" }),
          field({ name: "branch", placeholder: "Branch (default: the repository's)", "aria-label": "Branch" }),
          field({ name: "name", placeholder: "Name (default: from the URL)", "aria-label": "Name" }),
          el("p", { class: "phase-note", text: "GitHub: a fine-grained token with Contents read-only on this repository. GitLab: a token with read_repository only. Bitbucket and Azure DevOps: a read-only repository token. The token is stored encrypted and used only to read. A public repository needs none." }));
      } else {
        fields.replaceChildren(
          listing.github_app ? null : el("p", { class: "phase-error", text: "The Orbis GitHub App isn't configured on this server: set ORBIS_GITHUB_APP_ID and ORBIS_GITHUB_APP_PRIVATE_KEY_FILE, or connect with an access token." }),
          field({ name: "installation_id", inputmode: "numeric", pattern: "[0-9]+", placeholder: "Installation ID", "aria-label": "GitHub App installation ID", required: true }),
          field({ name: "repository", placeholder: "owner/name", "aria-label": "Repository (owner/name)", required: true }),
          field({ name: "name", placeholder: "Name (default: the repository's)", "aria-label": "Name" }),
          el("p", { class: "phase-note", text: "Install the Orbis GitHub App on the account that owns the repository, with Contents and Metadata read-only. Orbis refuses an installation that can write, and mints a one-hour, one-repository token for each fetch." }));
      }
    };
    const tabs = el("div", { class: "chips", role: "group", "aria-label": "Connect with" },
      [["token", "Access token"], ["github", "GitHub App"]].map(([mode, label]) => el("button", {
        class: "chip", type: "button", "data-mode": mode, onclick: () => { via.mode = mode; draw(); } }, label)));
    const submit = el("button", { class: "button", type: "submit" }, "Connect");
    const form = el("form", { class: "connect-form", onsubmit: async (e) => {
      e.preventDefault();
      const data = Object.fromEntries([...new FormData(form).entries()].map(([k, v]) => [k, String(v).trim()]).filter(([, v]) => v));
      if (data.installation_id) data.installation_id = Number(data.installation_id);
      submit.disabled = true;
      submit.textContent = "Checking access…";
      try {
        const source = await api(`/api/projects/${served.project.id}/sources/${via.mode === "token" ? "git" : "github"}`,
          { method: "POST", body: JSON.stringify(data) });
        toast(`${source.name} connected. Run Discovery to read it.`);
        renderPhases();
      } catch (err) {
        toast(err.message);
        submit.disabled = false;
        submit.textContent = "Connect";
      }
    } }, tabs, fields, submit);
    draw();
    return form;
  }

  function repositoriesPanel(listing) {
    const sources = (listing && listing.sources) || [];
    return pvCard("Repositories", "Orbis reads them, never writes: it lists branches and fetches one commit of each. Nothing in them is run.",
      el("div", { class: "sources" },
        sources.length ? el("ul", { class: "source-list" }, sources.map(sourceRow))
          : el("p", { class: "phase-text", text: "Connect the repositories that make up this system: application code, infrastructure (Terraform), deployment manifests. Discovery reads them all into one System Graph." }),
        listing ? el("details", { class: "connect", open: !sources.length },
          el("summary", {}, chevron(), el("span", { text: sources.length ? "Connect another repository" : "Connect a repository" })),
          connectForm(listing)) : null), 6);
  }
