"""Sandbox runtime identity (workspace materialization + Docker sandbox).

The backend image runs as a non-root ``appuser``; hardcoding uid/gid 65534
breaks such deployments (chown fails, files unreadable by the owner process).
Rules:

- Windows: no POSIX uid/gid -> ``None`` (Docker sandbox is not supported there).
- Non-root: use the current ``(os.getuid(), os.getgid())`` (files are already
  owned by the process; no chown needed).
- root: drop to the conventional unprivileged uid/gid ``65534:65534``.
"""

from __future__ import annotations

import os

SANDBOX_FALLBACK_UID = 65534
SANDBOX_FALLBACK_GID = 65534


def sandbox_identity() -> tuple[int, int] | None:
    """Return the uid/gid the sandbox files and container must run as."""
    if os.name == "nt":
        return None
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None:
        return None
    uid = int(getuid())
    gid = int(getgid())
    if uid == 0:
        return SANDBOX_FALLBACK_UID, SANDBOX_FALLBACK_GID
    return uid, gid
