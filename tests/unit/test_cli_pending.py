"""`tl-agent pending` — lists drafts still waiting for the team lead.

Runs the real CLI against a real SQLite file in a temp dir. The layout of the
listing is free, so tests look for values in the output, not for exact lines.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from click.testing import Result
from typer.testing import CliRunner

from tl_agent.cli import app
from tl_agent.models import ApprovalAction, Decision, ResponseMode
from tl_agent.storage import connect, initialize, transaction
from tl_agent.storage.repos import decisions

NOTHING_PENDING = "no pending decisions"

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


@pytest.fixture
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the CLI looks for its database. The file does not exist yet."""
    path = tmp_path / "tl_agent.db"
    monkeypatch.setenv("TLA_SQLITE_PATH", str(path))
    return path


def _pending(*args: str) -> Result:
    return CliRunner().invoke(app, ["pending", *args])


def _output(result: Result) -> str:
    return _ANSI.sub("", result.output)


def _listing(*args: str) -> str:
    """Run the command, require success, return what it printed."""
    result = _pending(*args)
    assert result.exit_code == 0, result.output
    return _output(result)


def _decision(hotspot_id: str, **overrides: Any) -> Decision:
    fields: dict[str, Any] = {
        "id": uuid4().hex,
        "created_at": datetime(2026, 5, 22, 9, 0, tzinfo=UTC),
        "run_date": "2026-05-22",
        "hotspot_id": hotspot_id,
        "proposed_mode": ResponseMode.DM,
        "proposed_body": "is the ticket stuck?",
    }
    return Decision(**(fields | overrides))


def _seed(path: Path, *rows: Decision) -> None:
    conn = connect(path)
    try:
        initialize(conn)
        with transaction(conn):
            for row in rows:
                decisions.insert(conn, row)
    finally:
        conn.close()


def _dump(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


# -------------------- which decisions, in which order --------------------


def test_lists_pending_of_all_run_dates_oldest_first(db_path: Path) -> None:
    # Insertion order and run_date order both differ from created_at order.
    _seed(
        db_path,
        _decision(
            "hs-a", run_date="2026-05-20", created_at=datetime(2026, 5, 23, 9, 0, tzinfo=UTC)
        ),
        _decision(
            "hs-c", run_date="2026-05-22", created_at=datetime(2026, 5, 21, 9, 0, tzinfo=UTC)
        ),
        _decision(
            "hs-b", run_date="2026-05-21", created_at=datetime(2026, 5, 22, 9, 0, tzinfo=UTC)
        ),
    )

    out = _listing()

    assert re.findall(r"hs-[abc]", out) == ["hs-c", "hs-b", "hs-a"]
    assert NOTHING_PENDING not in out


@pytest.mark.parametrize("args", [(), ("--date", "2026-05-22")])
def test_decisions_with_any_action_are_not_listed(db_path: Path, args: tuple[str, ...]) -> None:
    acted = [
        _decision(
            f"hs-{action.value}",
            tl_action=action,
            tl_acted_at=datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
        )
        for action in ApprovalAction
    ]
    _seed(db_path, *acted, _decision("hs-waiting"))

    out = _listing(*args)

    assert "hs-waiting" in out
    for d in acted:
        assert d.hotspot_id not in out


def test_long_queue_is_listed_completely(db_path: Path) -> None:
    start = datetime(2026, 5, 22, 9, 0, tzinfo=UTC)
    ids = [f"hs-{i:03d}" for i in range(120)]
    _seed(
        db_path,
        *(_decision(h, created_at=start + timedelta(minutes=i)) for i, h in enumerate(ids)),
    )

    assert re.findall(r"hs-\d{3}", _listing()) == ids


def test_date_filters_on_run_date_not_on_creation_day(db_path: Path) -> None:
    _seed(
        db_path,
        _decision(
            "hs-late", run_date="2026-05-22", created_at=datetime(2026, 5, 24, 9, 0, tzinfo=UTC)
        ),
        _decision(
            "hs-other", run_date="2026-05-21", created_at=datetime(2026, 5, 22, 9, 0, tzinfo=UTC)
        ),
        _decision(
            "hs-early", run_date="2026-05-22", created_at=datetime(2026, 5, 22, 8, 0, tzinfo=UTC)
        ),
    )

    out = _listing("--date", "2026-05-22")

    assert re.findall(r"hs-\w+", out) == ["hs-early", "hs-late"]


def test_compact_iso_date_selects_the_same_run_date(db_path: Path) -> None:
    _seed(db_path, _decision("hs-match"), _decision("hs-other", run_date="2026-05-21"))

    out = _listing("--date", "20260522")

    assert "hs-match" in out
    assert "hs-other" not in out


# -------------------- what each decision shows --------------------


@pytest.mark.parametrize("mode", list(ResponseMode))
def test_shows_all_fields_of_a_decision(db_path: Path, mode: ResponseMode) -> None:
    _seed(
        db_path,
        _decision(
            "hs-42",
            run_date="2026-05-19",
            proposed_mode=mode,
            proposed_body="hey john, ENG-12 looks stuck",
        ),
    )

    out = _listing()

    assert "2026-05-19" in out
    assert re.search(rf"\b{mode.value}\b", out)
    assert "hs-42" in out
    assert "hey john, ENG-12 looks stuck" in out


def test_needs_review_is_yes_or_no_per_decision(db_path: Path) -> None:
    start = datetime(2026, 5, 22, 9, 0, tzinfo=UTC)
    _seed(
        db_path,
        *(
            _decision(f"hs-{i}", needs_review=flag, created_at=start + timedelta(minutes=i))
            for i, flag in enumerate([False, True, True, False])
        ),
    )

    assert re.findall(r"\b(?:yes|no)\b", _listing()) == ["no", "yes", "yes", "no"]


# -------------------- draft text: line breaks --------------------


@pytest.mark.parametrize("line_break", ["\n", "\r\n", "\r"])
def test_line_break_becomes_one_space(db_path: Path, line_break: str) -> None:
    _seed(db_path, _decision("hs-1", proposed_body=f"first line{line_break}second line"))

    assert "first line second line" in _listing()


def test_paragraphs_are_joined_on_one_line(db_path: Path) -> None:
    _seed(db_path, _decision("hs-1", proposed_body="first part\n\nsecond part\nthird part"))

    assert re.search(r"first part +second part third part", _listing())


# -------------------- draft text: 80 characters --------------------

_WORDS = "please check whether the publisher retry policy still blocks the release " * 3


def test_text_of_80_characters_is_shown_unchanged(db_path: Path) -> None:
    body = _WORDS[:79] + "Z"
    _seed(db_path, _decision("hs-1", proposed_body=body))

    out = _listing()

    assert body in out
    assert "…" not in out


@pytest.mark.parametrize("length", [81, 200])
def test_longer_text_is_cut_to_80_characters_with_ellipsis(db_path: Path, length: int) -> None:
    body = _WORDS[:length]
    _seed(db_path, _decision("hs-1", proposed_body=body))

    out = _listing()

    assert body[:79] + "…" in out
    assert body[:80] not in out
    assert out.count("…") == 1


def test_length_is_measured_after_line_breaks_are_replaced(db_path: Path) -> None:
    # 81 stored characters, but "\r\n" is one break, so 80 are left to show.
    _seed(db_path, _decision("hs-1", proposed_body="a" * 40 + "\r\n" + "b" * 39))

    out = _listing()

    assert "a" * 40 + " " + "b" * 39 in out
    assert "…" not in out


def test_long_text_with_line_breaks_is_joined_and_cut(db_path: Path) -> None:
    _seed(db_path, _decision("hs-1", proposed_body="a" * 40 + "\n" + "b" * 60))

    out = _listing()

    assert "a" * 40 + " " + "b" * 38 + "…" in out
    assert "b" * 39 not in out


# -------------------- values stay complete and literal --------------------


@pytest.mark.parametrize("columns", ["40", "80"])
def test_values_are_not_wrapped_or_cropped_to_the_terminal(
    db_path: Path, monkeypatch: pytest.MonkeyPatch, columns: str
) -> None:
    monkeypatch.setenv("COLUMNS", columns)
    hotspot_id = "hotspot-individual-john-ENG-1234-no-commits-for-three-days"
    body = _WORDS[:79] + "Z"
    _seed(
        db_path,
        _decision(hotspot_id, proposed_mode=ResponseMode.ESCALATE, proposed_body=body),
    )

    out = _listing()

    for value in ("2026-05-22", "escalate", hotspot_id, body):
        assert value in out


def test_double_width_text_is_not_cropped(db_path: Path) -> None:
    body = "進" * 80  # 80 characters that take 160 terminal cells
    _seed(db_path, _decision("hs-1", proposed_body=body))

    assert body in _listing()


@pytest.mark.parametrize(
    "text",
    [
        "[red]urgent[/red] see [ENG-12]",
        "closing tag only [/bold] here",
        "status :warning: and :fire: today",
    ],
)
def test_markup_and_emoji_codes_are_printed_literally(db_path: Path, text: str) -> None:
    _seed(db_path, _decision("hs-1", proposed_body=text))

    assert text in _listing()


def test_hotspot_id_is_printed_literally(db_path: Path) -> None:
    _seed(db_path, _decision("hs-[bold]-:fire:-[/x]"))

    assert "hs-[bold]-:fire:-[/x]" in _listing()


# -------------------- nothing pending --------------------


@pytest.mark.parametrize("args", [(), ("--date", "2026-05-22")])
def test_empty_queue_says_so(db_path: Path, args: tuple[str, ...]) -> None:
    _seed(
        db_path,
        _decision(
            "hs-done",
            tl_action=ApprovalAction.APPROVED,
            tl_acted_at=datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
        ),
    )

    assert _listing(*args).strip() == NOTHING_PENDING


def test_date_without_pending_decisions_says_so(db_path: Path) -> None:
    _seed(db_path, _decision("hs-1"))

    assert _listing("--date", "2026-05-21").strip() == NOTHING_PENDING


@pytest.mark.parametrize("args", [(), ("--date", "2026-05-22")])
def test_missing_database_is_nothing_pending_and_is_not_created(
    db_path: Path, args: tuple[str, ...]
) -> None:
    assert _listing(*args).strip() == NOTHING_PENDING
    assert list(db_path.parent.iterdir()) == []


@pytest.mark.parametrize("args", [(), ("--date", "2026-05-22")])
def test_database_without_tables_is_nothing_pending(db_path: Path, args: tuple[str, ...]) -> None:
    connect(db_path).close()  # what `tl-agent status` leaves behind on a fresh machine

    assert _listing(*args).strip() == NOTHING_PENDING

    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == []
    finally:
        conn.close()


# -------------------- invalid date --------------------


@pytest.mark.parametrize("value", ["yesterday", "2026-13-01", "2026-02-30", "22.05.2026"])
@pytest.mark.parametrize("db_exists", [True, False])
def test_invalid_date_exits_2_and_names_the_value(
    db_path: Path, value: str, db_exists: bool
) -> None:
    if db_exists:
        _seed(db_path, _decision("hs-1"))

    result = _pending("--date", value)

    out = _output(result)
    assert result.exit_code == 2, out
    assert value in out
    assert "Traceback" not in out
    assert "hs-1" not in out
    assert db_path.exists() is db_exists


# -------------------- read-only --------------------


def test_database_contents_are_unchanged(db_path: Path) -> None:
    _seed(
        db_path,
        _decision("hs-1", proposed_body="first\nsecond " + "x" * 100, needs_review=True),
        _decision("hs-2", run_date="2026-05-21"),
        _decision(
            "hs-3",
            tl_action=ApprovalAction.DEFERRED,
            tl_acted_at=datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
        ),
    )
    before = _dump(db_path)

    _listing()
    _listing("--date", "2026-05-22")
    _listing("--date", "2020-01-01")

    assert _dump(db_path) == before


def test_older_database_is_listed_without_being_migrated(db_path: Path) -> None:
    # Shape from before `run_date` and `needs_review`; list_pending can read it.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE decisions (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, "
            "hotspot_id TEXT NOT NULL, proposed_mode TEXT NOT NULL, proposed_body TEXT NOT NULL, "
            "tl_action TEXT, tl_acted_at TEXT, final_body TEXT, final_target TEXT, "
            "trace_id TEXT, sent_message_id TEXT, sent_provider TEXT)"
        )
        conn.execute(
            "INSERT INTO decisions (id, created_at, hotspot_id, proposed_mode, proposed_body) "
            "VALUES ('d1', '2026-05-18T09:00:00+00:00', 'hs-legacy', 'dm', 'still open?')"
        )
        conn.commit()
    finally:
        conn.close()
    before = _dump(db_path)

    out = _listing()

    assert "hs-legacy" in out
    assert "2026-05-18" in out
    assert _dump(db_path) == before
