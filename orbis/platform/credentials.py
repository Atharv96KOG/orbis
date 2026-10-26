"""
Customer credentials (provider admin keys, cloud roles): encrypted at rest,
every use audit-logged.

A secret is sealed with AES-256-GCM under a key from ORBIS_CREDENTIAL_KEYS;
only the nonce and ciphertext are stored. The credential's org and id are the
associated data, so a ciphertext copied onto another row, or another org,
won't open. Each row records which key sealed it (key_id, a fingerprint and
never the key), so keys can rotate: put the new key first, re-seal, then drop
the old one.

The plaintext leaves this module only through use(). That function writes an
audit_log row with the purpose and the outcome (ok; denied, for a revoked
credential or one from another org; or error) and commits it before returning,
so the record survives whatever the caller does next. The plaintext is also
registered with orbis.connect.secrets so logs and job errors redact it.
Nothing else returns a secret: the API shows metadata only.

To make a key:
  python -c "import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import os
import uuid
from collections.abc import Iterable, Sequence

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy.orm import Session

from orbis.connect import secrets as secret_registry
from orbis.platform import audit
from orbis.platform.db import utcnow
from orbis.platform.models import Credential

NONCE_BYTES = 12


class CredentialError(Exception):
    pass


class KeyRing:
    """The credential keys: the first seals, any opens what it sealed."""

    def __init__(self, keys: Sequence[str]):
        self._keys: dict[str, bytes] = {}
        self._sealing: str | None = None
        for i, encoded in enumerate(keys):
            try:
                key = base64.urlsafe_b64decode(encoded)
            except (binascii.Error, ValueError):
                key = b""
            if len(key) != 32:
                raise CredentialError(f"ORBIS_CREDENTIAL_KEYS entry {i + 1} isn't a base64-encoded 32-byte key")
            key_id = hashlib.sha256(key).hexdigest()[:16]
            self._keys[key_id] = key
            self._sealing = self._sealing or key_id

    @property
    def can_seal(self) -> bool:
        return self._sealing is not None

    def seal(self, plaintext: str, associated_data: bytes) -> tuple[str, bytes]:
        if self._sealing is None:
            raise CredentialError("no credential key is configured: set ORBIS_CREDENTIAL_KEYS (see "
                                  "orbis/platform/credentials.py for how to make one)")
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(self._keys[self._sealing]).encrypt(nonce, plaintext.encode(), associated_data)
        return self._sealing, nonce + sealed

    def open(self, key_id: str, blob: bytes, associated_data: bytes) -> str:
        key = self._keys.get(key_id)
        if key is None:
            raise CredentialError(f"the key that sealed this credential ({key_id}) isn't configured")
        try:
            return AESGCM(key).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:], associated_data).decode()
        except InvalidTag:
            raise CredentialError("the credential's ciphertext doesn't open: tampered with, or moved") from None


def _associated_data(org_id: uuid.UUID, credential_id: uuid.UUID) -> bytes:
    return f"orbis.credential:{org_id}:{credential_id}".encode()


def store(session: Session, keys: KeyRing, *, org_id: uuid.UUID, kind: str, name: str, secret: str,
          actor: str, scopes: Iterable[str] = (), project_id: uuid.UUID | None = None,
          created_by: uuid.UUID | None = None) -> Credential:
    if not secret:
        raise CredentialError("the secret is empty")
    credential_id = uuid.uuid4()
    key_id, blob = keys.seal(secret, _associated_data(org_id, credential_id))
    credential = Credential(id=credential_id, org_id=org_id, project_id=project_id, kind=kind, name=name,
                            scopes=sorted(set(scopes)), key_id=key_id, ciphertext=blob, created_by=created_by)
    session.add(credential)
    audit.record(session, actor=actor, action="credential.create", org_id=org_id, target_type="credential",
                 target_id=credential_id, detail={"kind": kind, "name": name, "scopes": credential.scopes})
    return credential


def use(session: Session, keys: KeyRing, credential_id: uuid.UUID, *, org_id: uuid.UUID, actor: str,
        purpose: str) -> str:
    """The secret, for `purpose`. Audit-logged and committed first, whatever the outcome."""
    credential = session.get(Credential, credential_id)
    secret, outcome, problem = None, "ok", None
    if credential is None or credential.org_id != org_id:
        outcome, problem = "denied", "no such credential in this org"
    elif credential.revoked_at is not None:
        outcome, problem = "denied", "the credential was revoked"
    else:
        try:
            secret = keys.open(credential.key_id, credential.ciphertext,
                               _associated_data(credential.org_id, credential.id))
        except CredentialError as e:
            outcome, problem = "error", str(e)
    audit.record(session, actor=actor, action="credential.use", org_id=org_id, target_type="credential",
                 target_id=credential_id, detail={"purpose": purpose, "outcome": outcome})
    if secret is not None:
        credential.last_used_at = utcnow()
    session.commit()
    if secret is None:
        raise CredentialError(problem)
    secret_registry.register(secret)
    return secret


def revoke(session: Session, credential_id: uuid.UUID, *, org_id: uuid.UUID, actor: str) -> Credential:
    credential = session.get(Credential, credential_id)
    if credential is None or credential.org_id != org_id:
        raise CredentialError("no such credential in this org")
    if credential.revoked_at is None:
        credential.revoked_at = utcnow()
        audit.record(session, actor=actor, action="credential.revoke", org_id=org_id, target_type="credential",
                     target_id=credential_id, detail={"name": credential.name})
    return credential
