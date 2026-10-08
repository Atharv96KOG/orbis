"""
Platform configuration, read from the environment.

  ORBIS_DATABASE_URL     SQLAlchemy URL. Default sqlite:///orbis-data/orbis.db for
                         local dev; Postgres in deployment, same models
                         (postgresql+psycopg://user@host/orbis).
  ORBIS_OBJECT_STORE     where artifacts go: a local directory (default
                         orbis-data/objects). S3/MinIO arrive later.
  ORBIS_CREDENTIAL_KEYS  comma-separated base64 32-byte keys that encrypt stored
                         credentials. The first seals; every one opens (rotation).
                         Needed only to store or use credentials.
  ORBIS_SESSION_SECRET   signs login cookies. Default: random per process, so a
                         restart signs everyone out; set it when running more than
                         one API process.
  ORBIS_WORKER           thread (default): run jobs in a thread of the API process;
                         off: leave them to `python -m orbis.worker`.
  ORBIS_AUTH             stub (default): one-click development sign-in, no real
                         OAuth yet; off: sign-in disabled; local: no sign-in at all,
                         every request is the one local user (orbis-serve, bound to
                         127.0.0.1 only).
  ORBIS_GRAPH_DIR        an orbis-connect output directory: / shows its identity graph.
  ORBIS_PROJECT          the project the local server is for (orbis-serve sets it).
  ORBIS_CODE_VERSION     the deployed build (image tag or git SHA) recorded on every
                         stage run; default: package version + git commit.

Repository access and scanning (M1):
  ORBIS_GITHUB_APP_ID               the Orbis GitHub App's ID
  ORBIS_GITHUB_APP_PRIVATE_KEY_FILE its private key (PEM), as a file: an env var would be
                                    inherited by every child process, git and Semgrep included
  ORBIS_GITHUB_API_URL              default https://api.github.com (GitHub Enterprise: its /api/v3)
  ORBIS_SEMGREP                     the Semgrep binary; default `semgrep` on PATH
  ORBIS_SCAN_DIR                    where scan workspaces are made; default the system temp dir

Stage 6 (M6), Simulated:
  ORBIS_VIDUR_DIR     a checkout of github.com/microsoft/vidur (MIT); unset: the stage says it isn't set up
  ORBIS_VIDUR_PYTHON  the Python binary in Vidur's own venv (its README: Python 3.10, its own requirements.txt --
                     not Orbis's interpreter, Vidur's dependencies don't mix with Orbis's)

Stage 6 (M6), Simulated -- the LLMServingSim 2.0 engine (github.com/casys-kaist/LLMServingSim, MIT), for the
MoE models Vidur can't simulate at all:
  ORBIS_LLMSERVINGSIM_DIR         a checkout of LLMServingSim, with ASTRA-Sim/Chakra already compiled (its own
                                 scripts/compile.sh) and bind-mounted at /app/LLMServingSim into the container
                                 named below; unset: the stage says it isn't set up
  ORBIS_LLMSERVINGSIM_CONTAINER   the running Docker container (its scripts/docker-sim.sh, with the Python deps
                                 it lists installed) to `docker exec` each simulation into; default "servingsim"

Stage 8 (M8), Monitored:
  ORBIS_ALERT_WEBHOOK_URL   an http(s) URL that every new alert is POSTed to, as JSON with a `text` field (a Slack incoming
                            webhook takes it as it is). Unset: alerts stay in the app.

Stage 5's optional real-hardware measurement (orbis.platform.measurement):
  ORBIS_GPU_RENTAL_PROVIDER     which provider rents the GPU and runs the measurement; "stub" (default) spends
                               no money and touches no real hardware -- it answers from the same roofline formula
                               Stage 5's estimate already uses, clearly tagged `stub: true`, never T1. A real
                               provider (RunPod, Lambda, ...) is a separate, explicit integration, not built yet;
                               setting this to anything else today raises rather than silently falling back.
  ORBIS_GPU_RENTAL_BUDGET_USD   the hard cap a real provider must refuse to exceed; the stub ignores it (nothing
                               is spent) but still records it, so the UI and a later real provider share one field.
"""
from __future__ import annotations

import os
import secrets
from collections.abc import Mapping
from dataclasses import dataclass

WORKER_MODES = ("thread", "off")
AUTH_MODES = ("stub", "off", "local")
GPU_RENTAL_PROVIDERS = ("stub",)  # grows the day a real provider (RunPod, Lambda, ...) is actually integrated


class SettingsError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///orbis-data/orbis.db"
    object_store: str = "orbis-data/objects"
    credential_keys: tuple[str, ...] = ()
    session_secret: str = ""
    worker: str = "thread"
    auth: str = "stub"
    github_app_id: str | None = None
    github_app_private_key_file: str | None = None
    github_api_url: str = "https://api.github.com"
    semgrep: str = "semgrep"
    scan_dir: str | None = None
    graph_dir: str | None = None
    project: str | None = None
    vidur_dir: str | None = None
    vidur_python: str | None = None
    llmservingsim_dir: str | None = None
    llmservingsim_container: str = "servingsim"
    gpu_rental_provider: str = "stub"
    gpu_rental_budget_usd: float = 3.0
    alert_webhook_url: str | None = None

    def __post_init__(self):
        if self.worker not in WORKER_MODES:
            raise SettingsError(f"ORBIS_WORKER must be one of {', '.join(WORKER_MODES)}, got {self.worker!r}")
        if self.auth not in AUTH_MODES:
            raise SettingsError(f"ORBIS_AUTH must be one of {', '.join(AUTH_MODES)}, got {self.auth!r}")
        if self.gpu_rental_provider not in GPU_RENTAL_PROVIDERS:
            raise SettingsError(f"ORBIS_GPU_RENTAL_PROVIDER must be one of {', '.join(GPU_RENTAL_PROVIDERS)}, "
                                f"got {self.gpu_rental_provider!r} (a real provider isn't built yet)")
        if self.alert_webhook_url and not self.alert_webhook_url.lower().startswith(("http://", "https://")):
            raise SettingsError("ORBIS_ALERT_WEBHOOK_URL must be an http(s) URL")
        if not self.session_secret:
            object.__setattr__(self, "session_secret", secrets.token_urlsafe(32))

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> Settings:
        defaults = cls.__dataclass_fields__
        return cls(
            database_url=env.get("ORBIS_DATABASE_URL") or defaults["database_url"].default,
            object_store=env.get("ORBIS_OBJECT_STORE") or defaults["object_store"].default,
            credential_keys=tuple(k.strip() for k in env.get("ORBIS_CREDENTIAL_KEYS", "").split(",") if k.strip()),
            session_secret=env.get("ORBIS_SESSION_SECRET", ""),
            worker=env.get("ORBIS_WORKER") or "thread",
            auth=env.get("ORBIS_AUTH") or "stub",
            github_app_id=env.get("ORBIS_GITHUB_APP_ID") or None,
            github_app_private_key_file=env.get("ORBIS_GITHUB_APP_PRIVATE_KEY_FILE") or None,
            github_api_url=env.get("ORBIS_GITHUB_API_URL") or defaults["github_api_url"].default,
            semgrep=env.get("ORBIS_SEMGREP") or "semgrep",
            scan_dir=env.get("ORBIS_SCAN_DIR") or None,
            graph_dir=env.get("ORBIS_GRAPH_DIR") or None,
            project=env.get("ORBIS_PROJECT") or None,
            vidur_dir=env.get("ORBIS_VIDUR_DIR") or None,
            vidur_python=env.get("ORBIS_VIDUR_PYTHON") or None,
            llmservingsim_dir=env.get("ORBIS_LLMSERVINGSIM_DIR") or None,
            llmservingsim_container=env.get("ORBIS_LLMSERVINGSIM_CONTAINER") or "servingsim",
            gpu_rental_provider=env.get("ORBIS_GPU_RENTAL_PROVIDER") or "stub",
            gpu_rental_budget_usd=float(env.get("ORBIS_GPU_RENTAL_BUDGET_USD") or 3.0),
            alert_webhook_url=env.get("ORBIS_ALERT_WEBHOOK_URL") or None,
        )
