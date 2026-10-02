"""Tests for orbis.platform.credentials and the audit log -- encrypted at rest, every use audited."""
import uuid

import pytest
from platform_fixtures import (  # noqa: F401 -- fixtures
    KEY,
    OTHER_KEY,
    new_project,
    sessions,
)
from sqlalchemy import select, text

from orbis.connect import secrets as secret_registry
from orbis.platform import audit, credentials
from orbis.platform.models import AuditLog, Credential

SECRET = "sk-admin-test-" + "x" * 24


@pytest.fixture
def keys():
    return credentials.KeyRing([KEY])


@pytest.fixture
def stored(sessions, keys):  # noqa: F811
    with sessions() as s:
        org_id = new_project(s).org_id
        credential = credentials.store(s, keys, org_id=org_id, kind="openai_admin_key", name="OpenAI admin",
                                       secret=SECRET, scopes=["usage.read", "costs.read"], actor="user:test")
        s.commit()
        return credential.id, org_id


def audit_rows(sessions, action=None):  # noqa: F811
    with sessions() as s:
        query = select(AuditLog).order_by(AuditLog.id)
        return s.scalars(query.where(AuditLog.action == action) if action else query).all()


def test_the_secret_is_encrypted_at_rest(sessions, stored, tmp_path):  # noqa: F811
    with sessions() as s:
        raw = s.execute(text("SELECT ciphertext, key_id FROM credential")).one()
    assert SECRET.encode() not in raw.ciphertext and len(raw.ciphertext) > len(SECRET)
    for path in tmp_path.glob("orbis.db*"):  # the database file, and its WAL
        assert SECRET.encode() not in path.read_bytes()


def test_using_a_credential_returns_it_and_audits_the_use(sessions, stored, keys):  # noqa: F811
    credential_id, org_id = stored
    with sessions() as s:
        assert credentials.use(s, keys, credential_id, org_id=org_id, actor="worker:w1",
                               purpose="M2 usage import") == SECRET
    [created] = audit_rows(sessions, "credential.create")
    assert created.detail == {"kind": "openai_admin_key", "name": "OpenAI admin", "scopes": ["costs.read", "usage.read"]}
    [used] = audit_rows(sessions, "credential.use")
    assert (used.actor, used.org_id, used.target_type, used.target_id) == ("worker:w1", org_id, "credential",
                                                                           str(credential_id))
    assert used.detail == {"purpose": "M2 usage import", "outcome": "ok"}
    assert all(SECRET not in str(row.detail) for row in audit_rows(sessions))
    assert SECRET in secret_registry.known()  # so logs and job errors redact it
    with sessions() as s:
        assert s.get(Credential, credential_id).last_used_at is not None


def test_the_audit_record_survives_the_callers_rollback(sessions, stored, keys):  # noqa: F811
    credential_id, org_id = stored
    with sessions() as s:
        credentials.use(s, keys, credential_id, org_id=org_id, actor="worker:w1", purpose="scan")
        s.rollback()
    assert len(audit_rows(sessions, "credential.use")) == 1


def test_a_revoked_credential_is_denied_and_the_attempt_audited(sessions, stored, keys):  # noqa: F811
    credential_id, org_id = stored
    with sessions() as s:
        credentials.revoke(s, credential_id, org_id=org_id, actor="user:test")
        s.commit()
        with pytest.raises(credentials.CredentialError, match="revoked"):
            credentials.use(s, keys, credential_id, org_id=org_id, actor="worker:w1", purpose="scan")
    assert [r.detail["outcome"] for r in audit_rows(sessions, "credential.use")] == ["denied"]
    assert len(audit_rows(sessions, "credential.revoke")) == 1


def test_another_orgs_credential_is_denied(sessions, stored, keys):  # noqa: F811
    credential_id, _ = stored
    with sessions() as s:
        intruder_org = new_project(s, name="theirs", org_name="Intruder").org_id
        s.commit()
        with pytest.raises(credentials.CredentialError, match="no such credential in this org"):
            credentials.use(s, keys, credential_id, org_id=intruder_org, actor="user:intruder", purpose="scan")
    [attempt] = audit_rows(sessions, "credential.use")
    assert (attempt.org_id, attempt.detail["outcome"]) == (intruder_org, "denied")


def test_a_ciphertext_moved_to_another_row_does_not_open(sessions, stored, keys):  # noqa: F811
    credential_id, org_id = stored
    with sessions() as s:
        other = credentials.store(s, keys, org_id=org_id, kind="aws_role", name="AWS", secret="arn:aws:iam::1:role/r",
                                  actor="user:test")
        other.ciphertext = s.get(Credential, credential_id).ciphertext
        s.commit()
        with pytest.raises(credentials.CredentialError, match="doesn't open"):
            credentials.use(s, keys, other.id, org_id=org_id, actor="worker:w1", purpose="scan")
    assert audit_rows(sessions, "credential.use")[-1].detail["outcome"] == "error"


def test_keys_rotate(sessions, stored):  # noqa: F811
    credential_id, org_id = stored
    rotated = credentials.KeyRing([OTHER_KEY, KEY])  # the new key seals; the old one still opens
    with sessions() as s:
        assert credentials.use(s, rotated, credential_id, org_id=org_id, actor="w", purpose="p") == SECRET
        fresh = credentials.store(s, rotated, org_id=org_id, kind="k", name="new", secret="another-secret",
                                  actor="user:test")
        assert fresh.key_id != s.get(Credential, credential_id).key_id
        s.commit()
        with pytest.raises(credentials.CredentialError, match="isn't configured"):
            credentials.use(s, credentials.KeyRing([KEY]), fresh.id, org_id=org_id, actor="w", purpose="p")


def test_storing_needs_a_configured_key(sessions):  # noqa: F811
    with sessions() as s, pytest.raises(credentials.CredentialError, match="ORBIS_CREDENTIAL_KEYS"):
        credentials.store(s, credentials.KeyRing([]), org_id=new_project(s).org_id, kind="k", name="n",
                          secret="s" * 10, actor="user:test")
    with pytest.raises(credentials.CredentialError, match="isn't a base64-encoded 32-byte key"):
        credentials.KeyRing(["too-short"])


def test_the_audit_log_is_append_only(sessions, stored):  # noqa: F811
    with sessions() as s:
        entry = s.scalars(select(AuditLog)).first()
        entry.action = "credential.forgotten"
        with pytest.raises(PermissionError, match="append-only"):
            s.flush()
        s.rollback()
        s.delete(s.scalars(select(AuditLog)).first())
        with pytest.raises(PermissionError, match="append-only"):
            s.flush()


def test_audit_record_targets_are_strings(sessions):  # noqa: F811
    with sessions() as s:
        target = uuid.uuid4()
        entry = audit.record(s, actor="system", action="test", target_type="thing", target_id=target)
        s.commit()
        assert entry.target_id == str(target)
