"""The results cache: one policy, two stores.

Checking a name costs network calls to four registries; asking the same
question twice inside a few minutes should cost nothing. This module owns the
*policy* -- what may be cached, for how long, and what a cache hit looks like --
and nothing else. The storage is an injected adapter, because the CLI and the
service want different things:

* the service is one process, so an in-memory store is correct (``MemoryStore``);
* the CLI is one process per invocation, so the store must outlive it
  (``FileStore`` under ``~/.cache/availability/results/``).

The rules, and why each one exists:

* ``free``/``taken``/``unverified`` are cacheable. **``error`` never is**: an
  error means we do not know, and caching "we do not know" turns a transient
  outage into a five-minute lie about a name.
* A document is cached whole, or not at all: if *any* verdict in it is an
  error, the run is not reproducible and does not enter the cache.
* A hit is re-emitted with its **original** ``checked_at`` plus ``cached:
  true``. We never rewrite the timestamp to look fresh -- the age of an answer
  is part of the answer.
* A hit is a deep copy: the cache is not mutated by whatever the caller does
  with the document afterwards.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from pathlib import Path

#: How long a document stays servable. Short on purpose: this is a courtesy
#: cache in front of the registries, not a snapshot database.
TTL_SECONDS = 600

#: The only verdicts a document may contain to be cacheable.
CACHEABLE = frozenset({"free", "taken", "unverified"})

#: Prune expired entries every N writes rather than on every one.
PRUNE_EVERY = 32


def cache_key(label, tlds):
    """The identity of a question: the label plus the set of TLDs asked about.

    Order and repetition do not make a different question, so the key is sorted
    and de-duplicated -- ``--tlds com,dev`` and ``--tlds dev,com`` share one
    entry rather than asking the registries twice.
    """
    return f"{label}|{','.join(sorted({str(t).lower().lstrip('.') for t in tlds}))}"


def default_results_dir():
    return Path.home() / ".cache" / "availability" / "results"


def cacheable(document):
    """True when every verdict in the document is one we are willing to reuse."""
    sources = (document or {}).get("sources")
    if not isinstance(sources, dict):
        return False
    domain = sources.get("domain")
    if not isinstance(domain, dict) or not domain:
        return False
    for verdict in domain.values():
        if not isinstance(verdict, dict) or verdict.get("status") not in CACHEABLE:
            return False
    for source in ("github", "npm", "pypi"):
        verdict = sources.get(source)
        if not isinstance(verdict, dict) or verdict.get("status") not in CACHEABLE:
            return False
    return True


class MemoryStore:
    """A dict behind a lock: one process, many request threads."""

    def __init__(self):
        self._entries = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            entry = self._entries.get(key)
            return copy.deepcopy(entry) if entry is not None else None

    def put(self, key, entry):
        with self._lock:
            self._entries[key] = copy.deepcopy(entry)

    def delete(self, key):
        with self._lock:
            self._entries.pop(key, None)

    def prune(self, now):
        with self._lock:
            for key in [k for k, entry in self._entries.items() if not _alive(entry, now)]:
                del self._entries[key]

    def __len__(self):
        with self._lock:
            return len(self._entries)


class FileStore:
    """One JSON file per question under a directory; atomic, and never fatal."""

    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else default_results_dir()

    def _path(self, key):
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.directory / (digest + ".json")

    def get(self, key):
        try:
            with open(self._path(key), encoding="utf-8") as fh:
                entry = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict) or entry.get("key") != key:
            return None
        return entry

    def put(self, key, entry):
        payload = dict(entry)
        payload["key"] = key
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self._path(key)
            tmp = path.with_name(path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, path)
        except OSError:
            # A read-only or full home is never a reason to fail a check.
            return

    def delete(self, key):
        try:
            self._path(key).unlink()
        except OSError:
            pass

    def prune(self, now):
        try:
            paths = list(self.directory.glob("*.json"))
        except OSError:
            return
        for path in paths:
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not _alive(entry, now):
                try:
                    path.unlink()
                except OSError:
                    pass

    def __len__(self):
        try:
            return len(list(self.directory.glob("*.json")))
        except OSError:
            return 0


def _alive(entry, now):
    if not isinstance(entry, dict):
        return False
    try:
        return float(entry["expires_at"]) > float(now)
    except (KeyError, TypeError, ValueError):
        return False


class ResultCache:
    """The policy: TTL, what may be stored, and the ``cached: true`` marker."""

    def __init__(self, store=None, ttl=None, clock=time.time):
        self.store = store if store is not None else MemoryStore()
        self.ttl = TTL_SECONDS if ttl is None else float(ttl)
        self.clock = clock
        self._writes = 0
        self._lock = threading.Lock()

    def get(self, label, tlds):
        """The cached document for this question, marked, or ``None``."""
        key = cache_key(label, tlds)
        entry = self.store.get(key)
        now = self.clock()
        if not _alive(entry, now):
            if entry is not None:
                self.store.delete(key)
            return None
        document = entry.get("document")
        if not isinstance(document, dict) or not cacheable(document):
            # A policy change (or a hand-edited file) must never serve a
            # document this version would refuse to store.
            self.store.delete(key)
            return None
        document = copy.deepcopy(document)
        document["cached"] = True
        document["cache"] = {
            "ttl_seconds": int(self.ttl),
            "age_seconds": round(now - float(entry["stored_at"]), 1),
        }
        return document

    def put(self, label, tlds, document):
        """Store the document when the policy allows it."""
        if not cacheable(document):
            return False
        now = self.clock()
        self.store.put(cache_key(label, tlds), {
            "stored_at": now,
            "expires_at": now + self.ttl,
            "document": copy.deepcopy(document),
        })
        with self._lock:
            self._writes += 1
            due = self._writes % PRUNE_EVERY == 0
        if due:
            self.store.prune(now)
        return True


def memory_cache(ttl=None):
    """The service's adapter: process-local, lost on restart."""
    return ResultCache(MemoryStore(), ttl=ttl)


def file_cache(directory=None, ttl=None):
    """The CLI's adapter: survives between invocations."""
    return ResultCache(FileStore(directory), ttl=ttl)
