"""Registro: un JSONL por perfil."""

from __future__ import annotations

import json

from core.journal import JOURNAL_FILE, MAX_FIELD, Journal, new_job_id


def test_one_line_per_event(acme) -> None:
    journal = Journal(acme.state_dir, acme.name)
    job = journal.for_job("trabajo-1")
    job("job_start", {"prompt": "revisa el PR 1", "model": "m"})
    job("tool_use", {"tool": "Bash", "action": "gh pr view 1", "level": "libre"})
    job("approval_requested", {"tool": "Bash", "action": "git push"})
    job("approval_answered", {"approved": False, "responder": "solo-lectura"})
    job("job_end", {"status": "success", "cost_usd": 0.12})
    lines = (acme.state_dir / JOURNAL_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5
    events = [json.loads(line) for line in lines]
    assert {event["profile"] for event in events} == {"acme"}
    assert {event["job"] for event in events} == {"trabajo-1"}
    assert [event["event"] for event in events] == [
        "job_start",
        "tool_use",
        "approval_requested",
        "approval_answered",
        "job_end",
    ]
    assert events[-1]["cost_usd"] == 0.12 and events[0]["ts"]
    assert journal.read(limit=2) == events[-2:]


def test_each_profile_has_its_own_file(acme, globex) -> None:
    Journal(acme.state_dir, acme.name).record("j1", "job_start", {})
    assert (acme.state_dir / JOURNAL_FILE).is_file()
    assert Journal(globex.state_dir, globex.name).read() == []


def test_long_fields_are_trimmed(acme) -> None:
    journal = Journal(acme.state_dir, acme.name)
    journal.record(
        "j", "tool_use", {"action": "x" * (MAX_FIELD + 500), "nested": {"a": ["y" * 5000]}}
    )
    event = journal.read()[0]
    assert len(event["action"]) < MAX_FIELD + 60 and "+500 caracteres" in event["action"]
    assert len(event["nested"]["a"][0]) < MAX_FIELD + 60


def test_file_is_private_and_ids_are_unique(acme) -> None:
    journal = Journal(acme.state_dir, acme.name)
    journal.record(new_job_id(), "job_start")
    assert (journal.path.stat().st_mode & 0o777) == 0o600
    assert len({new_job_id() for _ in range(50)}) == 50
