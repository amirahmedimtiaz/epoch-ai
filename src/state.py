from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Any, Callable, Optional

from .models import EpochItem, utc_now

_SCHEMA_VERSION = 1


def _iso_utc(dt: datetime | None) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).isoformat()


def _hourly_bucket_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00:00+00:00")


def _max_iso_timestamp(*values: Optional[str]) -> Optional[str]:
    best_iso: Optional[str] = None
    best_dt: Optional[datetime] = None
    for val in values:
        if not val:
            continue
        parsed = parse_iso_datetime(val)
        if parsed is None:
            if best_iso is None:
                best_iso = val
            continue
        if best_dt is None or parsed > best_dt:
            best_dt = parsed
            best_iso = val
    return best_iso


def _monotonic_last_ok(current_iso: Optional[str], now: datetime, *, exact: bool) -> str:
    """Update last_ok_at monotonically: exact on initial/recovery, hourly bucket only when strictly later."""
    candidate_iso = _iso_utc(now) if exact else _hourly_bucket_utc(now)
    assert candidate_iso is not None
    candidate_dt = parse_iso_datetime(candidate_iso)
    existing_dt = parse_iso_datetime(current_iso)
    if existing_dt is None or (candidate_dt is not None and candidate_dt > existing_dt):
        return candidate_iso
    assert current_iso is not None
    return current_iso


def parse_iso_datetime(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class AlertState:
    schema_version: int = _SCHEMA_VERSION
    seen_ids: dict[str, dict[str, Any]] = field(default_factory=dict)
    baselined_sources: list[str] = field(default_factory=list)
    consecutive_failures: int = 0
    last_health_alert_at: Optional[str] = None
    last_ok_at: Optional[str] = None
    source_health: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seen_ids": dict(sorted(self.seen_ids.items())),
            "baselined_sources": sorted(set(self.baselined_sources)),
            "consecutive_failures": int(self.consecutive_failures),
            "last_health_alert_at": self.last_health_alert_at,
            "last_ok_at": self.last_ok_at,
            "source_health": dict(sorted(self.source_health.items())),
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "AlertState":
        version = payload.get("schema_version", _SCHEMA_VERSION)
        if version != _SCHEMA_VERSION:
            raise ValueError(f"Unsupported state schema_version: {version!r}")
        return cls(
            schema_version=_SCHEMA_VERSION,
            seen_ids=dict(payload.get("seen_ids") or {}),
            baselined_sources=sorted(set(payload.get("baselined_sources") or [])),
            consecutive_failures=int(payload.get("consecutive_failures") or 0),
            last_health_alert_at=payload.get("last_health_alert_at"),
            last_ok_at=payload.get("last_ok_at"),
            source_health=dict(payload.get("source_health") or {}),
        )

    def is_baselined(self, source: str) -> bool:
        return source in self.baselined_sources

    def mark_baselined(self, source: str) -> None:
        if source not in self.baselined_sources:
            self.baselined_sources = sorted(set([*self.baselined_sources, source]))

    def is_seen(self, item_id: str) -> bool:
        return item_id in self.seen_ids

    def get_seen(self, item_id: str) -> Optional[dict[str, Any]]:
        return self.seen_ids.get(item_id)

    def mark_seen(self, item: EpochItem, *, status: str, now: datetime) -> None:
        existing = self.seen_ids.get(item.id)
        now_iso = _iso_utc(now)
        self.seen_ids[item.id] = {
            "source": item.source,
            "category": item.category,
            "title": item.title,
            "url": item.url,
            "published_at": _iso_utc(item.published_at),
            "updated_at": _iso_utc(item.updated_at),
            "first_seen_at": (existing or {}).get("first_seen_at") or now_iso,
            "status": status,
        }

    def get_source_health(self, source: str) -> dict[str, Any]:
        return self.source_health.setdefault(
            source,
            {
                "consecutive_failures": 0,
                "last_error": "",
                "last_ok_at": None,
                "last_health_alert_at": None,
                "alert_active": False,
            },
        )

    def _sync_aggregate_health(self) -> None:
        if not self.source_health:
            return
        self.consecutive_failures = max(
            int(entry.get("consecutive_failures", 0)) for entry in self.source_health.values()
        )
        alert_times = [
            str(entry["last_health_alert_at"])
            for entry in self.source_health.values()
            if entry.get("last_health_alert_at")
        ]
        if alert_times:
            self.last_health_alert_at = _max_iso_timestamp(self.last_health_alert_at, *alert_times)

    def record_source_failure(self, source: str, error: str, now: datetime) -> int:
        health = self.get_source_health(source)
        health["consecutive_failures"] = int(health.get("consecutive_failures", 0)) + 1
        health["last_error"] = (error or "")[:500]
        self._sync_aggregate_health()
        return int(health["consecutive_failures"])

    def record_source_success(self, source: str, now: datetime) -> tuple[bool, int]:
        """Record a successful fetch; returns (was_alert_active, prior_failure_count)."""
        health = self.get_source_health(source)
        was_alert_active = bool(health.get("alert_active"))
        prior_failures = int(health.get("consecutive_failures", 0))
        health["consecutive_failures"] = 0
        health["last_error"] = ""

        # Monotonic updates: exact timestamp on initial check or recovery; hourly bucket when idle
        # only once the new UTC hour strictly exceeds the stored timestamp (prevents backwards regressions
        # and noisy extra commits within the same hour).
        health["last_ok_at"] = _monotonic_last_ok(
            health.get("last_ok_at"),
            now,
            exact=(prior_failures > 0 or not health.get("last_ok_at")),
        )
        self.last_ok_at = _monotonic_last_ok(
            self.last_ok_at,
            now,
            exact=(prior_failures > 0 or not self.last_ok_at),
        )
        self._sync_aggregate_health()
        return was_alert_active, prior_failures

    def mark_health_alert_sent(self, source: str, now: datetime) -> None:
        health = self.get_source_health(source)
        now_iso = _iso_utc(now)
        health["last_health_alert_at"] = _max_iso_timestamp(health.get("last_health_alert_at"), now_iso)
        health["alert_active"] = True
        self.last_health_alert_at = _max_iso_timestamp(self.last_health_alert_at, now_iso)
        self._sync_aggregate_health()

    def mark_recovery_alert_sent(self, source: str) -> None:
        health = self.get_source_health(source)
        health["alert_active"] = False
        self._sync_aggregate_health()

    @staticmethod
    def _merge_source_health_entry(cur_h: dict[str, Any], inc_h: dict[str, Any]) -> dict[str, Any]:
        cur_ok = parse_iso_datetime(cur_h.get("last_ok_at"))
        inc_ok = parse_iso_datetime(inc_h.get("last_ok_at"))
        cur_alert = parse_iso_datetime(cur_h.get("last_health_alert_at"))
        inc_alert = parse_iso_datetime(inc_h.get("last_health_alert_at"))

        best_ok = _max_iso_timestamp(cur_h.get("last_ok_at"), inc_h.get("last_ok_at"))
        best_alert = _max_iso_timestamp(
            cur_h.get("last_health_alert_at"),
            inc_h.get("last_health_alert_at"),
        )

        cur_fail = int(cur_h.get("consecutive_failures", 0))
        inc_fail = int(inc_h.get("consecutive_failures", 0))
        cur_active = bool(cur_h.get("alert_active"))
        inc_active = bool(inc_h.get("alert_active"))

        cur_has_newer_alert = cur_alert is not None and (inc_alert is None or cur_alert > inc_alert)
        inc_recovered_after_cur_alert = (
            inc_fail == 0 and inc_ok is not None and cur_alert is not None and inc_ok > cur_alert
        )
        cur_has_newer_ok = cur_ok is not None and (inc_ok is None or cur_ok > inc_ok)

        if cur_has_newer_alert and not inc_recovered_after_cur_alert:
            merged_fail = max(cur_fail, inc_fail)
            merged_active = cur_active or inc_active
            merged_error = str(cur_h.get("last_error") or inc_h.get("last_error") or "")
        elif inc_fail == 0 and cur_fail == 0:
            merged_fail = 0
            merged_error = ""
            if cur_has_newer_ok:
                merged_active = cur_active
            else:
                merged_active = inc_active
        elif inc_fail > 0 and cur_fail > 0:
            merged_fail = max(cur_fail, inc_fail)
            merged_active = cur_active or inc_active
            merged_error = str(inc_h.get("last_error") or cur_h.get("last_error") or "")
        elif inc_fail == 0:
            # Incoming succeeded while remote had failures without a newer unrecovered alert.
            merged_fail = 0
            merged_error = ""
            merged_active = inc_active
        else:
            # Incoming failed while remote was healthy; keep incoming failure unless remote succeeded strictly later.
            if cur_has_newer_ok:
                merged_fail = cur_fail
                merged_error = str(cur_h.get("last_error") or "")
                merged_active = cur_active
            else:
                merged_fail = inc_fail
                merged_error = str(inc_h.get("last_error") or "")
                merged_active = cur_active or inc_active

        return {
            "consecutive_failures": merged_fail,
            "last_error": merged_error,
            "last_ok_at": best_ok,
            "last_health_alert_at": best_alert,
            "alert_active": merged_active,
        }

    def merge_from(self, incoming: "AlertState") -> "AlertState":
        """Non-destructively merge incoming state onto self (used during Git conflict retry)."""
        merged_seen = dict(self.seen_ids)
        for item_id, inc_entry in incoming.seen_ids.items():
            cur_entry = merged_seen.get(item_id)
            if cur_entry is None:
                merged_seen[item_id] = dict(inc_entry)
                continue
            cur_upd = parse_iso_datetime(cur_entry.get("updated_at"))
            inc_upd = parse_iso_datetime(inc_entry.get("updated_at"))
            prefer_incoming = False
            if inc_upd and (cur_upd is None or inc_upd > cur_upd):
                prefer_incoming = True
            elif inc_entry.get("status") in ("sent", "sent_update") and cur_entry.get("status") not in (
                "sent",
                "sent_update",
            ):
                prefer_incoming = True
            if prefer_incoming:
                merged_seen[item_id] = dict(inc_entry)

        merged_health = {k: dict(v) for k, v in self.source_health.items()}
        for src, inc_h in incoming.source_health.items():
            if src not in merged_health:
                merged_health[src] = dict(inc_h)
            else:
                merged_health[src] = self._merge_source_health_entry(merged_health[src], inc_h)

        merged = AlertState(
            schema_version=_SCHEMA_VERSION,
            seen_ids=merged_seen,
            baselined_sources=sorted(set([*self.baselined_sources, *incoming.baselined_sources])),
            consecutive_failures=max(self.consecutive_failures, incoming.consecutive_failures),
            last_health_alert_at=_max_iso_timestamp(
                self.last_health_alert_at, incoming.last_health_alert_at
            ),
            last_ok_at=_max_iso_timestamp(self.last_ok_at, incoming.last_ok_at),
            source_health=merged_health,
        )
        merged._sync_aggregate_health()
        return merged


class AlertStateStore:
    """Persist AlertState to a local JSON file with atomic os.replace writes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def load(self) -> AlertState:
        if not self.path.exists():
            return AlertState()
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        return AlertState.from_dict(payload)

    def save(self, state: AlertState) -> bool:
        content = state.to_json()
        if self.path.exists() and self.path.read_text(encoding="utf-8") == content:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp_path.write_text(content, encoding="utf-8")
            os.replace(tmp_path, self.path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        return True


class GitState:
    """Isolated orphan Git branch state store (fast-forward only, never force-pushed)."""

    def __init__(
        self,
        directory: str | Path,
        remote: str,
        *,
        branch: str = "alert-state",
        filename: str = "state.json",
        sleep_fn: Callable[[float], None] = time.sleep,
        max_push_retries: int = 5,
    ) -> None:
        self.path = Path(directory)
        self.path.mkdir(parents=True, exist_ok=True)
        self.remote = remote
        self.branch = branch
        self.filename = filename
        self._sleep = sleep_fn
        self.max_push_retries = max(1, max_push_retries)
        self._store = AlertStateStore(self.path / self.filename)

        self.git("init", f"--initial-branch={self.branch}")
        self.git("remote", "add", "origin", self.remote)
        self.git("config", "user.name", "github-actions[bot]")
        self.git("config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com")

        exists = self.git("ls-remote", "--heads", "origin", f"refs/heads/{self.branch}")
        if exists.strip():
            self.git("fetch", "--depth=1", "origin", self.branch)
            self.git("checkout", "-B", self.branch, "FETCH_HEAD")

    def git(self, *args: str) -> str:
        env = os.environ.copy()
        token = env.get("GITHUB_TOKEN", "").strip()
        if token:
            auth = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
            env.update(
                GIT_CONFIG_COUNT="1",
                GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}",
            )
        result = subprocess.run(
            ["git", *args],
            cwd=self.path,
            check=True,
            text=True,
            capture_output=True,
            timeout=90,
            env=env,
        )
        return result.stdout

    def load(self) -> AlertState:
        return self._store.load()

    def _is_push_conflict(self, detail: str) -> bool:
        lower = detail.lower()
        return any(
            token in lower
            for token in ("non-fast-forward", "fetch first", "stale info", "[rejected]")
        )

    def _rebase_merge_remote(self, desired_state: AlertState) -> bool:
        """Fetch latest remote state, merge desired_state onto it, and create a fast-forward commit."""
        self.git("fetch", "--depth=1", "origin", self.branch)
        self.git("checkout", "-B", self.branch, "FETCH_HEAD")
        remote_state = self._store.load()
        merged = remote_state.merge_from(desired_state)
        changed = self._store.save(merged)
        if not changed:
            return False
        self.git("add", self.filename)
        self.git(
            "commit",
            "-m",
            f"Merge Epoch AI alert state ({utc_now().strftime('%Y-%m-%d %H:%MZ')})",
        )
        return True

    def save(self, state: AlertState) -> bool:
        changed = self._store.save(state)
        if not changed:
            return False

        self.git("add", self.filename)
        self.git(
            "commit",
            "-m",
            f"Checkpoint Epoch AI alert state ({utc_now().strftime('%Y-%m-%d %H:%MZ')})",
        )

        for attempt in range(self.max_push_retries):
            try:
                self.git("push", "origin", f"HEAD:refs/heads/{self.branch}")
                return True
            except subprocess.SubprocessError as exc:
                detail = (getattr(exc, "stderr", None) or str(exc)).strip()
                print(
                    f"State push attempt {attempt + 1}/{self.max_push_retries} failed: {detail}",
                    flush=True,
                )
                if attempt == self.max_push_retries - 1:
                    raise
                delay = min(60.0, 2.0 * (2**attempt))
                self._sleep(delay)
                if self._is_push_conflict(detail):
                    needs_push = self._rebase_merge_remote(state)
                    if not needs_push:
                        return False
        return False
