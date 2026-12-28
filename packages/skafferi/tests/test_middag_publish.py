# SPDX-License-Identifier: Apache-2.0

"""Unit tests for tools/middag_publish.py skip, heartbeat, and failure-retention logic."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest


def _load_publisher() -> ModuleType:
    repo_root = Path(__file__).resolve().parents[3]
    mod_path = repo_root / "tools" / "middag_publish.py"
    spec = importlib.util.spec_from_file_location("middag_publish", mod_path)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["middag_publish"] = mod
    spec.loader.exec_module(mod)
    return mod


_PUB = _load_publisher()


def _page(generated_at: str, title: str = "Rekepasta") -> str:
    return (
        '<!doctype html><html><body><script type="application/json" id="middag-data">'
        f'{{"generated_at":"{generated_at}","week_label":"Uke 53",'
        f'"days":[{{"date":"2026-12-28","title":"{title}"}}],"cards":{{}}}}'
        "</script></body></html>"
    )


def test_publish_initial_then_skip_unchanged_then_heartbeat(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    published_pages: list[str] = []

    def fake_pub(html: str) -> str:
        published_pages.append(html)
        return "published miniapp v1: https://admin.tail69ca06.ts.net/#apps/middag"

    # 1. First run publishes.
    did_pub, msg = _PUB.publish_once(
        state_dir=state_dir,
        now=1_000_000.0,
        builder=lambda: _page("2026-12-28T08:00:00+01:00"),
        publisher=fake_pub,
    )
    assert did_pub is True
    assert "initial" in msg
    assert len(published_pages) == 1

    # 2. Second run 1 hour later with different generated_at but same dinners -> skipped.
    did_pub, msg = _PUB.publish_once(
        state_dir=state_dir,
        now=1_000_000.0 + 3600.0,
        builder=lambda: _page("2026-12-28T09:00:00+01:00"),
        publisher=fake_pub,
    )
    assert did_pub is False
    assert "unchanged" in msg
    assert len(published_pages) == 1

    # 3. Third run 20 hours later with same content -> heartbeat republish.
    did_pub, msg = _PUB.publish_once(
        state_dir=state_dir,
        now=1_000_000.0 + 20 * 3600.0,
        builder=lambda: _page("2026-12-29T04:00:00+01:00"),
        publisher=fake_pub,
    )
    assert did_pub is True
    assert "heartbeat" in msg
    assert len(published_pages) == 2

    # 4. Content changes 5 minutes later -> publishes immediately.
    did_pub, msg = _PUB.publish_once(
        state_dir=state_dir,
        now=1_000_000.0 + 20 * 3600.0 + 300.0,
        builder=lambda: _page("2026-12-29T04:05:00+01:00", title="Linsesuppe"),
        publisher=fake_pub,
    )
    assert did_pub is True
    assert "changed" in msg
    assert len(published_pages) == 3


def test_publish_failure_preserves_old_state(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    _PUB.save_state(state_dir, digest="old-hash", published_at=500.0)

    def failing_pub(_html: str) -> str:
        raise _PUB.PublishError("admin-pub exited 1: connection refused")

    with pytest.raises(_PUB.PublishError):
        _PUB.publish_once(
            state_dir=state_dir,
            now=1000.0,
            builder=lambda: _page("2026-12-28T08:00:00+01:00"),
            publisher=failing_pub,
        )

    # State must remain untouched so the next timer tick retries.
    state = _PUB.load_state(state_dir)
    assert state == {"hash": "old-hash", "published_at": 500.0}
