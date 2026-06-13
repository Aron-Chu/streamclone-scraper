"""Session vault v1: encrypted Playwright storageState blobs keyed by session id."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

logger = logging.getLogger("scraper.sessions")

SESSION_VAULT_DIR = os.environ.get("SESSION_VAULT_DIR", "/data/sessions")
SESSION_VAULT_KEY = os.environ.get("SESSION_VAULT_KEY", "").strip()

SCHEMA_VERSION = 1


@dataclass
class SessionRecord:
    """On-disk session metadata (storageState ciphertext stored separately)."""

    id: str
    label: str
    site: str
    proxy_id: Optional[str] = None
    worker_id: Optional[str] = None
    status: str = "active"
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    last_used: Optional[str] = None
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    cf_warmed_at: Optional[str] = None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _require_crypto():
    try:
        from cryptography.fernet import Fernet, InvalidToken
    except ImportError as err:
        raise RuntimeError(
            "cryptography package required for session vault; pip install cryptography"
        ) from err
    return Fernet, InvalidToken


def _derive_fernet_key(raw_key: str) -> bytes:
    if not raw_key:
        raise ValueError("SESSION_VAULT_KEY is not set")
    stripped = raw_key.strip()
    try:
        decoded = base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
        if len(decoded) == 32:
            return base64.urlsafe_b64encode(decoded)
    except Exception:
        pass
    digest = hashlib.sha256(stripped.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def get_fernet(key: Optional[str] = None):
    Fernet, _ = _require_crypto()
    return Fernet(_derive_fernet_key(key or SESSION_VAULT_KEY))


def encrypt_storage_state(storage_state: Dict[str, Any], key: Optional[str] = None) -> str:
    payload = json.dumps(storage_state, separators=(",", ":")).encode("utf-8")
    token = get_fernet(key).encrypt(payload)
    return token.decode("ascii")


def decrypt_storage_state(token: str, key: Optional[str] = None) -> Dict[str, Any]:
    Fernet, InvalidToken = _require_crypto()
    fernet = get_fernet(key)
    try:
        payload = fernet.decrypt(token.encode("ascii"))
    except InvalidToken as err:
        raise ValueError("Invalid session ciphertext or SESSION_VAULT_KEY") from err
    data = json.loads(payload.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("storageState must decode to a JSON object")
    return data


def session_dir(session_id: str, base_dir: Optional[str] = None) -> str:
    root = base_dir or SESSION_VAULT_DIR
    return os.path.join(root, session_id)


def session_meta_path(session_id: str, base_dir: Optional[str] = None) -> str:
    return os.path.join(session_dir(session_id, base_dir), "meta.json")


def session_state_path(session_id: str, base_dir: Optional[str] = None) -> str:
    return os.path.join(session_dir(session_id, base_dir), "storage_state.enc")


def save_session(
    label: str,
    site: str,
    storage_state: Dict[str, Any],
    proxy_id: Optional[str] = None,
    worker_id: Optional[str] = None,
    session_id: Optional[str] = None,
    base_dir: Optional[str] = None,
    key: Optional[str] = None,
) -> SessionRecord:
    sid = session_id or str(uuid.uuid4())
    root = base_dir or SESSION_VAULT_DIR
    os.makedirs(session_dir(sid, root), exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    record = SessionRecord(
        id=sid,
        label=label,
        site=site,
        proxy_id=proxy_id,
        worker_id=worker_id,
        created_at=now,
        updated_at=now,
    )
    ciphertext = encrypt_storage_state(storage_state, key=key)
    with open(session_meta_path(sid, root), "w", encoding="utf-8") as fh:
        json.dump(record.to_dict(), fh, indent=2)
    with open(session_state_path(sid, root), "w", encoding="utf-8") as fh:
        fh.write(ciphertext)
    logger.info("Saved session %s (%s)", sid, label)
    return record


def load_session_record(session_id: str, base_dir: Optional[str] = None) -> SessionRecord:
    meta_path = session_meta_path(session_id, base_dir)
    if not os.path.isfile(meta_path):
        raise FileNotFoundError(f"Session not found: {session_id}")
    with open(meta_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    return SessionRecord(**data)


def load_session_storage_state(
    session_id: str,
    base_dir: Optional[str] = None,
    key: Optional[str] = None,
) -> Dict[str, Any]:
    state_path = session_state_path(session_id, base_dir)
    if not os.path.isfile(state_path):
        raise FileNotFoundError(f"Session storageState missing: {session_id}")
    with open(state_path, "r", encoding="utf-8") as fh:
        token = fh.read().strip()
    return decrypt_storage_state(token, key=key)


def touch_session(session_id: str, base_dir: Optional[str] = None) -> None:
    record = load_session_record(session_id, base_dir)
    now = datetime.now(timezone.utc).isoformat()
    record.last_used = now
    record.updated_at = now
    with open(session_meta_path(session_id, base_dir), "w", encoding="utf-8") as fh:
        json.dump(record.to_dict(), fh, indent=2)


def load_session(
    session_id: str,
    base_dir: Optional[str] = None,
    key: Optional[str] = None,
) -> tuple[SessionRecord, Dict[str, Any]]:
    """Load session metadata and decrypted Playwright storageState."""
    record, storage_state = load_session_for_scrape(session_id, base_dir, key=key)
    touch_session(session_id, base_dir)
    return record, storage_state


def session_count(base_dir: Optional[str] = None) -> int:
    return len(list_sessions(base_dir))


def load_session_for_scrape(
    session_id: str,
    base_dir: Optional[str] = None,
    key: Optional[str] = None,
) -> tuple[SessionRecord, Dict[str, Any]]:
    record = load_session_record(session_id, base_dir)
    if record.status != "active":
        raise ValueError(f"Session {session_id} is not active (status={record.status})")
    storage_state = load_session_storage_state(session_id, base_dir, key=key)
    return record, storage_state


def decrypt_storage_state_for_playwright(
    token: str,
    key: Optional[str] = None,
) -> Dict[str, Any]:
    """Decrypt a vault ciphertext blob into Playwright storageState JSON."""
    return decrypt_storage_state(token, key=key)


def list_sessions(base_dir: Optional[str] = None) -> List[SessionRecord]:
    root = base_dir or SESSION_VAULT_DIR
    if not os.path.isdir(root):
        return []
    records: List[SessionRecord] = []
    for name in sorted(os.listdir(root)):
        meta_path = session_meta_path(name, root)
        if os.path.isfile(meta_path):
            try:
                records.append(load_session_record(name, root))
            except Exception as err:
                logger.warning("Skipping corrupt session %s: %s", name, err)
    return records


def generate_vault_key() -> str:
    Fernet, _ = _require_crypto()
    return Fernet.generate_key().decode("ascii")
