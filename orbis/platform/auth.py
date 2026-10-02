"""
Sign-in. OAuth (GitHub, Google) is a stub for now: /auth/login/<provider>
signs in a development user for that provider without leaving the app. Every
sign-in is audit-logged and marked as a stub.

The session is a signed cookie: the user id and an expiry, HMAC-SHA256 with
ORBIS_SESSION_SECRET. Real OAuth replaces stub_login() and keeps the cookie.

The stub signs in whoever asks, so set ORBIS_AUTH=off anywhere the app can be
reached by anyone but you.

ORBIS_AUTH=local is orbis-serve's mode: one person, one machine, no sign-in.
Every request is the local user. The app accepts it only for loopback Host
headers and same-origin writes (see app.py).
"""
from __future__ import annotations

import hashlib
import hmac
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from orbis.platform import audit
from orbis.platform.db import utcnow
from orbis.platform.models import Org, User

PROVIDERS = {"github": "GitHub", "google": "Google"}
COOKIE = "orbis_session"
SESSION_TTL = timedelta(days=7)
DEV_ORG = "Development"
LOCAL_ORG = "Local"


def _mac(secret: str, payload: str) -> str:
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def sign_session(secret: str, user_id: uuid.UUID, *, now: datetime | None = None) -> str:
    expires = int(((now or utcnow()) + SESSION_TTL).timestamp())
    payload = f"{user_id}.{expires}"
    return f"{payload}.{_mac(secret, payload)}"


def read_session(secret: str, token: str | None, *, now: datetime | None = None) -> uuid.UUID | None:
    """The signed-in user's id, or None if the cookie is missing, forged or expired."""
    try:
        user_id, expires, mac = (token or "").split(".")
        if not hmac.compare_digest(mac, _mac(secret, f"{user_id}.{expires}")):
            return None
        if int(expires) < (now or utcnow()).timestamp():
            return None
        return uuid.UUID(user_id)
    except ValueError:
        return None


def stub_login(session: Session, provider: str) -> User:
    """The development user for `provider` (created on first sign-in), in the shared development org."""
    if provider not in PROVIDERS:
        raise ValueError(f"unknown sign-in provider {provider!r}")
    subject = f"stub-{provider}"
    user = session.scalars(select(User).where(User.auth_provider == provider, User.auth_subject == subject)).first()
    if user is None:
        org = session.scalars(select(Org).where(Org.name == DEV_ORG)).first()
        if org is None:
            org = Org(id=uuid.uuid4(), name=DEV_ORG)
            session.add(org)
        user = User(id=uuid.uuid4(), org_id=org.id, email=f"dev+{provider}@localhost",
                    name=f"Developer ({PROVIDERS[provider]})", auth_provider=provider, auth_subject=subject)
        session.add(user)
        session.flush()
    user.last_login_at = utcnow()
    audit.record(session, actor=audit.user_actor(user.id), action="auth.login", org_id=user.org_id,
                 target_type="user", target_id=user.id, detail={"provider": provider, "stub": True})
    return user


def local_user(session: Session) -> User:
    """The one user of a local server (ORBIS_AUTH=local), created on first use."""
    user = session.scalars(select(User).where(User.auth_provider == "local", User.auth_subject == "local")).first()
    if user is None:
        org = session.scalars(select(Org).where(Org.name == LOCAL_ORG)).first()
        if org is None:
            org = Org(id=uuid.uuid4(), name=LOCAL_ORG)
            session.add(org)
        user = User(id=uuid.uuid4(), org_id=org.id, email="you@localhost", name="You", auth_provider="local",
                    auth_subject="local")
        session.add(user)
        session.flush()
    return user
