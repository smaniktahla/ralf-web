"""Cockpit brief intake, editing and ATQ admission. Author: Claude.

A brief enters as pasted Markdown/text or as a pinned spec reference
(`path@<40-hex commit>`), is normalized, and is stored with provenance (source,
author, timestamp, spec version when pinned). Every save appends an immutable
version row; the brief row only tracks the current version counter and last
editor. Creating or saving a brief never admits it. Admission to ATQ happens
only on an explicit, authenticated request and is deduplicated by `dedup_key`.
"""

from contextlib import contextmanager
import hashlib
from http import HTTPStatus
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import unicodedata

from dev_backend import read_object


# Repeated admission of the same normalized brief by the same principal within
# this window returns the first ATQ task ID instead of creating another task.
DEDUP_WINDOW_SECONDS = 24 * 60 * 60
MAX_BRIEF_BYTES = 48 * 1024
SPEC_REF = re.compile(r"([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)@([0-9a-f]{40})")
BRIEF = re.compile(r"/api/briefs/([A-Za-z0-9_-]{1,64})")
BRIEF_VERSIONS = re.compile(r"/api/briefs/([A-Za-z0-9_-]{1,64})/versions")
BRIEF_ADMISSIONS = re.compile(r"/api/briefs/([A-Za-z0-9_-]{1,64})/admissions")
SCHEMA = """
CREATE TABLE IF NOT EXISTS briefs (
    id TEXT PRIMARY KEY, principal TEXT NOT NULL, source TEXT NOT NULL,
    spec_ref TEXT, spec_version TEXT, author TEXT NOT NULL, created REAL NOT NULL,
    version INTEGER NOT NULL, last_editor TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS brief_versions (
    brief_id TEXT NOT NULL REFERENCES briefs(id), version INTEGER NOT NULL,
    content TEXT NOT NULL, editor TEXT NOT NULL, saved REAL NOT NULL,
    PRIMARY KEY (brief_id, version));
CREATE TRIGGER IF NOT EXISTS brief_versions_no_update BEFORE UPDATE ON brief_versions
BEGIN SELECT RAISE(ABORT, 'brief versions are immutable'); END;
CREATE TRIGGER IF NOT EXISTS brief_versions_no_delete BEFORE DELETE ON brief_versions
BEGIN SELECT RAISE(ABORT, 'brief versions are immutable'); END;
CREATE TABLE IF NOT EXISTS brief_admissions (
    request_id TEXT PRIMARY KEY, dedup_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending', 'admitted')), task_id TEXT,
    principal TEXT NOT NULL, brief_id TEXT NOT NULL, version INTEGER NOT NULL,
    requested REAL NOT NULL, claimed REAL, admitted REAL);
CREATE INDEX IF NOT EXISTS brief_admissions_by_key ON brief_admissions (dedup_key, status);
"""
# A pending admission whose ATQ call started less than this long ago is treated
# as still in flight; after it, a retry may resend the same idempotency key.
CLAIM_TIMEOUT_SECONDS = 120


class VersionConflict(Exception):
    """The client's version is not the brief's current version."""


class SpecUnresolved(Exception):
    """The pinned spec reference could not be read."""


class AdmissionUnavailable(Exception):
    """No ATQ admission adapter is configured on this backend."""


class AdmissionFailed(Exception):
    """The ATQ adapter raised or returned no task ID; a retry resends the same idempotency key."""


class AdmissionInProgress(Exception):
    """Another request is admitting the same normalized brief right now."""


def normalize(text):
    """Canonical brief text: NFC, no BOM, LF line endings, no leading/trailing
    blank lines, exactly one final newline. In-line whitespace is kept, so
    Markdown hard line breaks (two trailing spaces) survive and briefs that
    render differently never normalize to the same text."""
    if not isinstance(text, str):
        raise ValueError("Brief content must be text")
    text = unicodedata.normalize("NFC", text.removeprefix("﻿"))
    body = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not body.strip():
        raise ValueError("Brief is empty")
    if len(body.encode()) > MAX_BRIEF_BYTES:
        raise ValueError(f"Brief exceeds {MAX_BRIEF_BYTES} bytes")
    return body + "\n"


def dedup_key(principal, content):
    """Deterministic admission dedup key.

    key = sha256("ralf-brief-admission-v1\\n" || len(P) || P || len(C) || C), hex,
    where P is the UTF-8 principal ID, C is the UTF-8 `normalize(content)`, and
    each len is an 8-byte big-endian byte count (so field boundaries are
    unambiguous). The key depends only on who admits and the normalized text:
    not on brief ID, version number, source, provenance or time. Scoping by
    principal keeps one user from learning another's task IDs.
    """
    digest = hashlib.sha256(b"ralf-brief-admission-v1\n")
    for part in (principal, normalize(content)):
        data = part.encode()
        digest.update(len(data).to_bytes(8, "big"))
        digest.update(data)
    return digest.hexdigest()


def title(content):
    first = next((line for line in content.split("\n") if line.strip()), "")
    return first.lstrip("#").strip()[:120] or "Untitled brief"


def parse_spec_ref(ref):
    """Split `relative/path@<40-hex commit>`; branch names and short SHAs are not pinned."""
    match = SPEC_REF.fullmatch(ref) if isinstance(ref, str) and len(ref) <= 256 else None
    if not match or any(part in (".", "..") for part in match[1].split("/")):
        raise ValueError("Spec reference must be relative/path@<40-hex commit SHA>")
    return match[1], match[2]


def git_spec_resolver(repo):
    """Read a pinned spec blob from a local clone. Local git only; no network."""
    def resolve(path, commit):
        try:
            result = subprocess.run(
                ["git", "-C", str(repo), "cat-file", "blob", f"{commit}:{path}"],
                capture_output=True, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise LookupError("Spec repository unavailable") from error
        if result.returncode != 0:
            raise LookupError("No such file at that commit")
        try:
            return result.stdout.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("Spec is not UTF-8 text") from error

    return resolve


class Briefs:
    """SQLite brief store with append-only versions and deduplicated ATQ admission.

    `admit_task(principal, task) -> task_id` is the same ATQ adapter contract as
    `dev_backend.admission_app`, plus one requirement: `task["idempotency_key"]`
    identifies one admission request for a principal and an immutable payload.
    The adapter must atomically create at most one task per key and return the
    original task ID on replay, including concurrent retries or retries after
    a lost response or a crash. `resolve_spec(path, commit) -> text` reads a
    pinned spec. Either may be None; the matching request then fails clearly.
    """

    def __init__(self, path, *, admit_task=None, resolve_spec=None,
                 window=DEDUP_WINDOW_SECONDS, claim_timeout=CLAIM_TIMEOUT_SECONDS,
                 clock=time.time):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        self._admit_task, self._resolve_spec = admit_task, resolve_spec
        self._window, self._claim_timeout, self._clock = window, claim_timeout, clock
        with self._lock:
            self._db.executescript(SCHEMA)

    def _rows(self, sql, args=()):
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, args).fetchall()]

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def create(self, principal, source, *, content=None, spec_ref=None):
        spec_version = None
        if source == "spec":
            path, spec_version = parse_spec_ref(spec_ref)
            if self._resolve_spec is None:
                raise SpecUnresolved("No spec resolver is configured")
            try:
                content = self._resolve_spec(path, spec_version)
            except LookupError as error:
                raise SpecUnresolved(str(error)) from error
            spec_ref = f"{path}@{spec_version}"
        elif source != "paste" or spec_ref is not None:
            raise ValueError("Source must be 'paste' with content or 'spec' with spec_ref")
        content = normalize(content)
        brief_id, now = secrets.token_urlsafe(12), self._clock()
        with self._transaction() as db:
            db.execute("INSERT INTO briefs (id, principal, source, spec_ref, spec_version, author,"
                       " created, version, last_editor, updated) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                       (brief_id, principal, source, spec_ref, spec_version, principal, now,
                        principal, now))
            db.execute("INSERT INTO brief_versions (brief_id, version, content, editor, saved)"
                       " VALUES (?, 1, ?, ?, ?)", (brief_id, content, principal, now))
        return self.get(principal, brief_id)

    def get(self, principal, brief_id):
        rows = self._rows(
            "SELECT b.id, b.source, b.spec_ref, b.spec_version, b.author, b.created, b.version,"
            " b.last_editor, b.updated, v.content FROM briefs b JOIN brief_versions v"
            " ON v.brief_id = b.id AND v.version = b.version WHERE b.id = ? AND b.principal = ?",
            (brief_id, principal))
        if not rows:
            return None
        brief = rows[0]
        brief["title"] = title(brief["content"])
        brief["history"] = self._rows("SELECT version, editor, saved FROM brief_versions"
                                      " WHERE brief_id = ? ORDER BY version DESC", (brief_id,))
        brief["admissions"] = self._rows(
            "SELECT task_id, version, admitted FROM brief_admissions WHERE brief_id = ?"
            " AND status = 'admitted' ORDER BY admitted DESC", (brief_id,))
        return brief

    def list(self, principal):
        rows = self._rows(
            "SELECT b.id, b.source, b.version, b.updated, v.content FROM briefs b"
            " JOIN brief_versions v ON v.brief_id = b.id AND v.version = b.version"
            " WHERE b.principal = ? ORDER BY b.updated DESC", (principal,))
        return [{"id": row["id"], "source": row["source"], "version": row["version"],
                 "updated": row["updated"], "title": title(row["content"])} for row in rows]

    def save(self, principal, brief_id, base_version, content):
        """Append a new version if `base_version` is current; unchanged text is a no-op."""
        if type(base_version) is not int:
            raise ValueError("base_version must be an integer")
        content = normalize(content)
        current = self.get(principal, brief_id)
        if current is None:
            return None
        if current["version"] != base_version:
            raise VersionConflict()
        if current["content"] == content:
            return current
        now = self._clock()
        with self._transaction() as db:
            if db.execute("UPDATE briefs SET version = version + 1, last_editor = ?, updated = ?"
                          " WHERE id = ? AND principal = ? AND version = ?",
                          (principal, now, brief_id, principal, base_version)).rowcount != 1:
                raise VersionConflict()
            db.execute("INSERT INTO brief_versions (brief_id, version, content, editor, saved)"
                       " VALUES (?, ?, ?, ?, ?)", (brief_id, base_version + 1, content, principal, now))
        return self.get(principal, brief_id)

    def admit(self, principal, brief_id, version):
        """Admit the brief's current `version` to ATQ.

        Returns (task_id, duplicate, brief_id, version), or None for an unknown
        brief. Only the explicit admission route calls this.
        """
        if type(version) is not int:
            raise ValueError("version must be an integer")
        brief = self.get(principal, brief_id)
        if brief is None:
            return None
        if brief["version"] != version:
            raise VersionConflict()
        key = dedup_key(principal, brief["content"])
        now = self._clock()
        # Reserve before calling ATQ. BEGIN IMMEDIATE takes SQLite's write lock,
        # so this is atomic across threads and across processes sharing the file.
        with self._transaction() as db:
            done = db.execute("SELECT task_id, brief_id, version FROM brief_admissions WHERE dedup_key = ?"
                              " AND status = 'admitted' AND admitted > ?"
                              " ORDER BY admitted LIMIT 1", (key, now - self._window)).fetchone()
            if done:
                return done["task_id"], True, done["brief_id"], done["version"]
            if self._admit_task is None:
                raise AdmissionUnavailable("No ATQ admission adapter is configured")
            # Rebuild the original payload from the immutable version and intake fields.
            pending = db.execute(
                "SELECT a.request_id, a.claimed, a.brief_id, a.version, v.content,"
                " v.editor AS last_editor, b.source, b.author, b.created, b.spec_ref, b.spec_version"
                " FROM brief_admissions a JOIN briefs b ON b.id = a.brief_id"
                " JOIN brief_versions v ON v.brief_id = a.brief_id AND v.version = a.version"
                " WHERE a.dedup_key = ? AND a.status = 'pending'", (key,)).fetchone()
            if pending and pending["claimed"] is not None \
                    and pending["claimed"] > now - self._claim_timeout:
                raise AdmissionInProgress()
            if pending:  # An earlier attempt failed or was cut off: resend its key.
                brief = pending
                brief_id, version = pending["brief_id"], pending["version"]
                request_id = pending["request_id"]
                db.execute("UPDATE brief_admissions SET claimed = ? WHERE request_id = ?",
                           (now, request_id))
            else:
                request_id = secrets.token_urlsafe(16)
                db.execute("INSERT INTO brief_admissions (request_id, dedup_key, status,"
                           " principal, brief_id, version, requested, claimed)"
                           " VALUES (?, ?, 'pending', ?, ?, ?, ?, ?)",
                           (request_id, key, principal, brief_id, version, now, now))
        task = {"title": title(brief["content"]), "brief": brief["content"], "dedup_key": key,
                "idempotency_key": request_id,
                "provenance": {
                    "brief_id": brief_id, "brief_version": version,
                    "source": brief["source"], "author": brief["author"],
                    "created": brief["created"], "spec_ref": brief["spec_ref"],
                    "spec_version": brief["spec_version"],
                    "last_editor": brief["last_editor"], "admitted_by": principal}}
        try:
            task_id = self._admit_task(principal, task)
            if not isinstance(task_id, str) or not task_id.strip():
                raise AdmissionFailed("ATQ returned no task ID")
        except Exception as error:
            # ATQ may or may not have created the task. Keep the reservation and
            # release its claim so a retry resends the same idempotency key.
            with self._transaction() as db:
                db.execute("UPDATE brief_admissions SET claimed = NULL"
                           " WHERE request_id = ? AND status = 'pending' AND claimed = ?",
                           (request_id, now))
            if isinstance(error, AdmissionFailed):
                raise
            raise AdmissionFailed(f"ATQ adapter raised {type(error).__name__}") from error
        with self._transaction() as db:
            db.execute("UPDATE brief_admissions SET status = 'admitted', task_id = ?,"
                       " admitted = ?, claimed = NULL WHERE request_id = ? AND status = 'pending'",
                       (task_id, self._clock(), request_id))
        return task_id, False, brief_id, version


def _body(environ, keys):
    body = read_object(environ)
    if body.keys() != keys:
        raise ValueError(f"Expected exactly the fields {sorted(keys)}")
    return body


def brief_route(briefs, principal, method, path, environ):
    """Serve /api/briefs for an already authenticated principal.

    Returns (HTTPStatus, body), or None when the request is not a brief route.
    """
    match = None
    try:
        if path == "/api/briefs" and method == "GET":
            return HTTPStatus.OK, {"briefs": briefs.list(principal)}
        if path == "/api/briefs" and method == "POST":
            body = read_object(environ)
            source = body.get("source")
            if body.keys() not in ({"source", "content"}, {"source", "spec_ref"}):
                raise ValueError("Send source 'paste' with content, or 'spec' with spec_ref")
            return HTTPStatus.CREATED, briefs.create(
                principal, source, content=body.get("content"), spec_ref=body.get("spec_ref"))
        if method == "POST" and (match := BRIEF_VERSIONS.fullmatch(path)):
            body = _body(environ, {"base_version", "content"})
            brief = briefs.save(principal, match[1], body["base_version"], body["content"])
            return (HTTPStatus.NOT_FOUND, {}) if brief is None else (HTTPStatus.OK, brief)
        if method == "POST" and (match := BRIEF_ADMISSIONS.fullmatch(path)):
            result = briefs.admit(principal, match[1], _body(environ, {"version"})["version"])
            if result is None:
                return HTTPStatus.NOT_FOUND, {}
            task_id, duplicate, brief_id, version = result
            return (HTTPStatus.OK if duplicate else HTTPStatus.CREATED,
                    {"task_id": task_id, "duplicate": duplicate,
                     "brief_id": brief_id, "brief_version": version})
        if method == "GET" and (match := BRIEF.fullmatch(path)):
            brief = briefs.get(principal, match[1])
            return (HTTPStatus.NOT_FOUND, {}) if brief is None else (HTTPStatus.OK, brief)
    except VersionConflict:
        current = briefs.get(principal, match[1]) if match else None
        return HTTPStatus.CONFLICT, {"error": "version_conflict",
                                     "current_version": current and current["version"]}
    except AdmissionInProgress:
        return HTTPStatus.CONFLICT, {"error": "admission_in_progress",
                                     "detail": "This brief is being admitted; retry shortly"}
    except SpecUnresolved as error:
        return HTTPStatus.UNPROCESSABLE_ENTITY, {"error": "spec_unresolved", "detail": str(error)}
    except AdmissionUnavailable as error:
        return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "atq_unavailable", "detail": str(error)}
    except AdmissionFailed as error:
        return HTTPStatus.BAD_GATEWAY, {"error": "atq_admission_failed", "detail": str(error)}
    except ValueError as error:
        return HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "detail": str(error)}
    return None
