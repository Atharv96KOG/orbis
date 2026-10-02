"""
The Orbis platform (milestone M0 of IMPLEMENTATION_PLAN.md): the persistent
layer every later stage builds on.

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
  objectstore   artifact storage; a local directory now, S3/MinIO later
  auth, app     the FastAPI app, stub OAuth login and the web shell

How to run it: orbis/platform/README.md.
"""
