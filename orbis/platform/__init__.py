"""
The Orbis platform: the persistent layer every stage builds on, and the
stages themselves.

  settings      configuration from ORBIS_* environment variables
  db, models    SQLAlchemy 2 models for org, user, project, stage_run, job,
                job_event, credential, audit_log; Alembic migrations in migrations/
  provenance    the Value type: no number without amount, unit, source,
                retrieved_at, method and confidence tier
  stages        the project stage state machine, Discovered -> ... -> Monitored,
                with stale-marking and recorded inputs per stage run
  jobs          the DB-backed job queue; a worker runs in-process (thread) or as
                `python -m orbis.worker`
  credentials   customer credentials, encrypted at rest, every use audit-logged
  sources       the project's repositories, connected read-only (GitHub App or token)
  discovery     the Discovered stage: fetch, detect, map the System Graph (system_graph)
  objectstore   artifact storage; a local directory now, S3/MinIO later
  auth, app     the FastAPI app, stub OAuth login and the one web page

How to run it: orbis/platform/README.md.
"""
