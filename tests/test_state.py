from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

import pytest

from src.models import EpochItem
from src.state import AlertState, AlertStateStore, GitState


def _item(url: str, *, source: str = "epoch_atom", updated: datetime | None = None) -> EpochItem:
    return EpochItem(
        id=url,
        source=source,
        category="Data Insight",
        title="Sample Item",
        url=url,
        published_at=datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        updated_at=updated or datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
        date_only=True,
    )


def test_local_state_store_roundtrip_and_idempotent_save(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    store = AlertStateStore(state_file)

    initial = store.load()
    assert initial.seen_ids == {}
    assert initial.baselined_sources == []
    assert initial.consecutive_failures == 0

    now = datetime(2026, 12, 8, 10, 15, tzinfo=timezone.utc)
    initial.mark_baselined("epoch_atom")
    initial.mark_seen(_item("https://epoch.ai/data-insights/test-1"), status="baseline", now=now)
    initial.record_source_success("epoch_atom", now)

    assert store.save(initial) is True
    assert store.save(initial) is False  # byte-identical save is a no-op

    loaded = store.load()
    assert loaded.baselined_sources == ["epoch_atom"]
    assert "https://epoch.ai/data-insights/test-1" in loaded.seen_ids
    assert loaded.last_ok_at == now.isoformat()


def test_idle_hourly_bucketing_is_monotonic_and_prevents_noisy_state_diffs() -> None:
    t0 = datetime(2026, 12, 8, 14, 5, tzinfo=timezone.utc)
    state = AlertState()
    state.record_source_success("epoch_atom", t0)
    # Second source in same cycle MUST NOT regress top-level last_ok_at back to 14:00
    state.record_source_success("epoch_substack", t0)
    assert state.last_ok_at == t0.isoformat()
    assert state.source_health["epoch_atom"]["last_ok_at"] == t0.isoformat()
    snap1 = state.to_json()

    # Subsequent quiet success in same hour (14:35) MUST NOT regress 14:05 -> 14:00 (byte-identical JSON!)
    state.record_source_success("epoch_atom", t0 + timedelta(minutes=30))
    state.record_source_success("epoch_substack", t0 + timedelta(minutes=30))
    assert state.to_json() == snap1
    assert state.last_ok_at == t0.isoformat()

    # Next UTC hour (15:05) -> advances monotonically to 15:00 hourly bucket
    state.record_source_success("epoch_atom", t0 + timedelta(hours=1))
    state.record_source_success("epoch_substack", t0 + timedelta(hours=1))
    assert state.last_ok_at == "2026-12-08T15:00:00+00:00"
    snap2 = state.to_json()
    assert snap2 != snap1

    # Quiet success later in hour 15 (15:35) -> byte-identical!
    state.record_source_success("epoch_atom", t0 + timedelta(hours=1, minutes=30))
    state.record_source_success("epoch_substack", t0 + timedelta(hours=1, minutes=30))
    assert state.to_json() == snap2


def test_merge_from_preserves_newer_remote_source_health() -> None:
    t_early = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    t_late = datetime(2026, 12, 8, 12, 30, tzinfo=timezone.utc)

    remote = AlertState()
    remote.record_source_failure("epoch_atom", "HTTP 503", t_late)
    remote.record_source_failure("epoch_atom", "HTTP 503", t_late)
    remote.record_source_failure("epoch_atom", "HTTP 503", t_late)
    remote.mark_health_alert_sent("epoch_atom", t_late)
    remote.record_source_success("epoch_substack", t_late)

    # Stale incoming state from an earlier cycle has older last_ok_at and no alert knowledge
    incoming = AlertState()
    incoming.record_source_success("epoch_atom", t_early)
    incoming.record_source_success("epoch_substack", t_early)

    merged = remote.merge_from(incoming)
    atom_h = merged.source_health["epoch_atom"]
    assert atom_h["alert_active"] is True
    assert atom_h["last_health_alert_at"] == t_late.isoformat()
    assert atom_h["consecutive_failures"] == 3
    assert merged.source_health["epoch_substack"]["last_ok_at"] == t_late.isoformat()
    assert merged.last_health_alert_at == t_late.isoformat()
    assert merged.last_ok_at == t_late.isoformat()


def test_git_state_orphan_branch_roundtrip_and_conflict_merge_without_force_push(tmp_path: Path) -> None:
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    gs1 = GitState(tmp_path / "w1", str(bare_remote), sleep_fn=lambda _: None)
    s1 = gs1.load()
    s1.mark_baselined("epoch_atom")
    s1.mark_seen(_item("https://epoch.ai/data-insights/a"), status="sent", now=now)
    assert gs1.save(s1) is True
    assert gs1.save(s1) is False  # identical snapshot -> no commit/push

    # Second clone fetches persisted orphan branch
    gs2 = GitState(tmp_path / "w2", str(bare_remote), sleep_fn=lambda _: None)
    s2 = gs2.load()
    assert s2.is_baselined("epoch_atom")
    assert s2.is_seen("https://epoch.ai/data-insights/a")

    # Concurrent update on gs1 pushes first
    s1.mark_seen(_item("https://epoch.ai/data-insights/b"), status="sent", now=now + timedelta(minutes=5))
    assert gs1.save(s1) is True

    # gs2 pushes concurrently -> hits non-fast-forward, fetches + merges + fast-forward pushes!
    sleeps: list[float] = []
    gs2._sleep = sleeps.append
    s2.mark_seen(_item("https://epoch.ai/data-insights/c"), status="sent", now=now + timedelta(minutes=6))
    assert gs2.save(s2) is True
    assert sleeps == [2.0]

    # Verify third clone sees ALL three items (zero dropped state, no force-push overwrite!)
    gs3 = GitState(tmp_path / "w3", str(bare_remote), sleep_fn=lambda _: None)
    s3 = gs3.load()
    assert set(s3.seen_ids.keys()) == {
        "https://epoch.ai/data-insights/a",
        "https://epoch.ai/data-insights/b",
        "https://epoch.ai/data-insights/c",
    }

    # Verify the branch really is an orphan branch on the remote
    refs = subprocess.run(
        ["git", "--git-dir", str(bare_remote), "show-ref"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "refs/heads/alert-state" in refs


def test_git_state_exponential_retries_and_never_force_pushes(tmp_path: Path) -> None:
    bare_remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare_remote)], check=True, capture_output=True)

    sleeps: list[float] = []
    gs = GitState(tmp_path / "w1", str(bare_remote), sleep_fn=sleeps.append, max_push_retries=5)
    state = gs.load()
    state.mark_baselined("epoch_atom")

    recorded_push_args: list[tuple[str, ...]] = []
    real_git = gs.git

    def failing_push(*args: str) -> str:
        if args and args[0] == "push":
            recorded_push_args.append(args)
            raise subprocess.CalledProcessError(1, ["git", *args], stderr="fatal: network error")
        return real_git(*args)

    gs.git = failing_push  # type: ignore[method-assign]
    with pytest.raises(subprocess.CalledProcessError):
        gs.save(state)

    assert len(recorded_push_args) == 5
    assert sleeps == [2.0, 4.0, 8.0, 16.0]
    for push_args in recorded_push_args:
        assert "--force" not in push_args
        assert "-f" not in push_args
        assert not any(arg.startswith("+") for arg in push_args)
