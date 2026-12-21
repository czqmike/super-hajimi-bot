from __future__ import annotations

import dataclasses
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Sequence

try:
    from .vote_logic import PollOption, deserialize_options, serialize_options
except ImportError:
    from vote_logic import PollOption, deserialize_options, serialize_options


@dataclasses.dataclass(frozen=True)
class PollRecord:
    id: int
    group_id: str
    umo: str
    platform_id: str
    bot_self_id: str
    creator_id: str
    creator_name: str
    title: str
    options: tuple[PollOption, ...]
    allow_multi: bool
    max_choices: int | None
    starts_at: float
    ends_at: float
    remind_before_minutes: int
    remind_at: float | None
    reminded_at: float | None
    status: str  # open | closed | cancelled
    schedule_id: int | None
    created_at: float
    closed_at: float | None


@dataclasses.dataclass(frozen=True)
class BallotRecord:
    poll_id: int
    user_id: str
    display_name: str
    choices: tuple[int, ...]
    voted_at: float
    updated_at: float


@dataclasses.dataclass(frozen=True)
class CastVoteOutcome:
    accepted: bool
    changed: bool = False
    unchanged: bool = False
    previous_choices: tuple[int, ...] = ()
    current_choices: tuple[int, ...] = ()
    reason: str = ""


@dataclasses.dataclass(frozen=True)
class ScheduleRecord:
    id: int
    group_id: str
    umo: str
    platform_id: str
    bot_self_id: str
    creator_id: str
    creator_name: str
    title: str
    options: tuple[PollOption, ...]
    allow_multi: bool
    max_choices: int | None
    duration_minutes: int
    end_clock: str | None
    remind_before_minutes: int
    schedule_kind: str  # once | cron
    cron_expr: str | None
    schedule_label: str
    next_run_at: float
    enabled: bool
    last_run_at: float | None
    created_at: float


class GroupVoteStore:
    """Local SQLite store for group polls, ballots (QQ deduplicated), and schedules.

    Stored strictly inside AstrBot's runtime plugin_data directory, never in Git.
    """

    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._chmod_safe(self.db_path.parent, 0o700)
        self._init_db()
        self._chmod_safe(self.db_path, 0o600)

    @staticmethod
    def _chmod_safe(path: Path, mode: int) -> None:
        try:
            if os.name == "posix" and path.exists():
                os.chmod(path, mode)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS polls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    umo TEXT NOT NULL,
                    platform_id TEXT NOT NULL DEFAULT '',
                    bot_self_id TEXT NOT NULL DEFAULT '',
                    creator_id TEXT NOT NULL,
                    creator_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    allow_multi INTEGER NOT NULL DEFAULT 0,
                    max_choices INTEGER,
                    starts_at REAL NOT NULL,
                    ends_at REAL NOT NULL,
                    remind_before_minutes INTEGER NOT NULL DEFAULT 60,
                    remind_at REAL,
                    reminded_at REAL,
                    status TEXT NOT NULL DEFAULT 'open',
                    schedule_id INTEGER,
                    created_at REAL NOT NULL,
                    closed_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_polls_group_status
                    ON polls(group_id, status, id DESC);
                CREATE INDEX IF NOT EXISTS idx_polls_open_ends
                    ON polls(status, ends_at);
                CREATE INDEX IF NOT EXISTS idx_polls_open_remind
                    ON polls(status, remind_at, reminded_at);

                CREATE TABLE IF NOT EXISTS ballots (
                    poll_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    choices_json TEXT NOT NULL,
                    voted_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (poll_id, user_id),
                    FOREIGN KEY (poll_id) REFERENCES polls(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_ballots_poll
                    ON ballots(poll_id, voted_at ASC);

                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id TEXT NOT NULL,
                    umo TEXT NOT NULL,
                    platform_id TEXT NOT NULL DEFAULT '',
                    bot_self_id TEXT NOT NULL DEFAULT '',
                    creator_id TEXT NOT NULL,
                    creator_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    options_json TEXT NOT NULL,
                    allow_multi INTEGER NOT NULL DEFAULT 0,
                    max_choices INTEGER,
                    duration_minutes INTEGER NOT NULL,
                    end_clock TEXT,
                    remind_before_minutes INTEGER NOT NULL DEFAULT 60,
                    schedule_kind TEXT NOT NULL,
                    cron_expr TEXT,
                    schedule_label TEXT NOT NULL,
                    next_run_at REAL NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_run_at REAL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_schedules_due
                    ON schedules(enabled, next_run_at);
                CREATE INDEX IF NOT EXISTS idx_schedules_group
                    ON schedules(group_id, id DESC);
                """
            )

    @staticmethod
    def _row_to_poll(row: sqlite3.Row) -> PollRecord:
        opts = deserialize_options(json.loads(row["options_json"]))
        return PollRecord(
            id=int(row["id"]),
            group_id=str(row["group_id"]),
            umo=str(row["umo"]),
            platform_id=str(row["platform_id"] or ""),
            bot_self_id=str(row["bot_self_id"] or ""),
            creator_id=str(row["creator_id"]),
            creator_name=str(row["creator_name"]),
            title=str(row["title"]),
            options=opts,
            allow_multi=bool(row["allow_multi"]),
            max_choices=int(row["max_choices"]) if row["max_choices"] is not None else None,
            starts_at=float(row["starts_at"]),
            ends_at=float(row["ends_at"]),
            remind_before_minutes=int(row["remind_before_minutes"]),
            remind_at=float(row["remind_at"]) if row["remind_at"] is not None else None,
            reminded_at=float(row["reminded_at"]) if row["reminded_at"] is not None else None,
            status=str(row["status"]),
            schedule_id=int(row["schedule_id"]) if row["schedule_id"] is not None else None,
            created_at=float(row["created_at"]),
            closed_at=float(row["closed_at"]) if row["closed_at"] is not None else None,
        )

    @staticmethod
    def _row_to_ballot(row: sqlite3.Row) -> BallotRecord:
        choices = tuple(int(x) for x in json.loads(row["choices_json"]))
        return BallotRecord(
            poll_id=int(row["poll_id"]),
            user_id=str(row["user_id"]),
            display_name=str(row["display_name"]),
            choices=choices,
            voted_at=float(row["voted_at"]),
            updated_at=float(row["updated_at"]),
        )

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
        opts = deserialize_options(json.loads(row["options_json"]))
        return ScheduleRecord(
            id=int(row["id"]),
            group_id=str(row["group_id"]),
            umo=str(row["umo"]),
            platform_id=str(row["platform_id"] or ""),
            bot_self_id=str(row["bot_self_id"] or ""),
            creator_id=str(row["creator_id"]),
            creator_name=str(row["creator_name"]),
            title=str(row["title"]),
            options=opts,
            allow_multi=bool(row["allow_multi"]),
            max_choices=int(row["max_choices"]) if row["max_choices"] is not None else None,
            duration_minutes=int(row["duration_minutes"]),
            end_clock=str(row["end_clock"]) if row["end_clock"] else None,
            remind_before_minutes=int(row["remind_before_minutes"]),
            schedule_kind=str(row["schedule_kind"]),
            cron_expr=str(row["cron_expr"]) if row["cron_expr"] else None,
            schedule_label=str(row["schedule_label"]),
            next_run_at=float(row["next_run_at"]),
            enabled=bool(row["enabled"]),
            last_run_at=float(row["last_run_at"]) if row["last_run_at"] is not None else None,
            created_at=float(row["created_at"]),
        )

    def create_poll(
        self,
        *,
        group_id: str,
        umo: str,
        platform_id: str,
        bot_self_id: str,
        creator_id: str,
        creator_name: str,
        title: str,
        options: Sequence[PollOption | str],
        allow_multi: bool,
        max_choices: int | None,
        starts_at: float,
        ends_at: float,
        remind_before_minutes: int,
        remind_at: float | None,
        schedule_id: int | None = None,
        created_at: float | None = None,
    ) -> PollRecord:
        now_ts = created_at if created_at is not None else starts_at
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT id FROM polls WHERE group_id = ? AND status = 'open' LIMIT 1",
                (str(group_id),),
            ).fetchone()
            if existing is not None:
                raise RuntimeError(f"OPEN_POLL_EXISTS:{int(existing['id'])}")
            cur = conn.execute(
                """
                INSERT INTO polls (
                    group_id, umo, platform_id, bot_self_id,
                    creator_id, creator_name, title, options_json,
                    allow_multi, max_choices, starts_at, ends_at,
                    remind_before_minutes, remind_at, reminded_at,
                    status, schedule_id, created_at, closed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'open', ?, ?, NULL)
                """,
                (
                    str(group_id),
                    str(umo),
                    str(platform_id or ""),
                    str(bot_self_id or ""),
                    str(creator_id),
                    str(creator_name),
                    str(title),
                    json.dumps(serialize_options(deserialize_options(options)), ensure_ascii=False),
                    1 if allow_multi else 0,
                    max_choices,
                    float(starts_at),
                    float(ends_at),
                    int(remind_before_minutes),
                    float(remind_at) if remind_at is not None else None,
                    schedule_id,
                    float(now_ts),
                ),
            )
            poll_id = int(cur.lastrowid)
            row = conn.execute("SELECT * FROM polls WHERE id = ?", (poll_id,)).fetchone()
            assert row is not None
            return self._row_to_poll(row)

    def get_poll(self, poll_id: int) -> PollRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM polls WHERE id = ?", (int(poll_id),)).fetchone()
            return self._row_to_poll(row) if row is not None else None

    def get_open_poll(self, group_id: str) -> PollRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM polls WHERE group_id = ? AND status = 'open' ORDER BY id DESC LIMIT 1",
                (str(group_id),),
            ).fetchone()
            return self._row_to_poll(row) if row is not None else None

    def get_latest_poll(self, group_id: str, *, include_cancelled: bool = False) -> PollRecord | None:
        with self._connect() as conn:
            if include_cancelled:
                row = conn.execute(
                    "SELECT * FROM polls WHERE group_id = ? ORDER BY id DESC LIMIT 1",
                    (str(group_id),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM polls WHERE group_id = ? AND status IN ('open', 'closed') ORDER BY id DESC LIMIT 1",
                    (str(group_id),),
                ).fetchone()
            return self._row_to_poll(row) if row is not None else None

    def list_recent_polls(self, group_id: str, limit: int = 8) -> list[PollRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM polls WHERE group_id = ? ORDER BY id DESC LIMIT ?",
                (str(group_id), max(1, int(limit))),
            ).fetchall()
            return [self._row_to_poll(r) for r in rows]

    def cast_vote(
        self,
        *,
        poll_id: int,
        user_id: str,
        display_name: str,
        choices: Sequence[int],
        now_ts: float,
    ) -> CastVoteOutcome:
        norm_choices = tuple(int(c) for c in choices)
        with self._connect() as conn:
            poll_row = conn.execute(
                "SELECT status, starts_at, ends_at, options_json, allow_multi, max_choices FROM polls WHERE id = ?",
                (int(poll_id),),
            ).fetchone()
            if poll_row is None:
                return CastVoteOutcome(accepted=False, reason="not_found")
            if poll_row["status"] != "open":
                return CastVoteOutcome(accepted=False, reason="not_open")
            starts_at = float(poll_row["starts_at"])
            ends_at = float(poll_row["ends_at"])
            if now_ts < starts_at:
                return CastVoteOutcome(accepted=False, reason="not_started")
            if now_ts >= ends_at:
                return CastVoteOutcome(accepted=False, reason="expired")

            opts = deserialize_options(json.loads(poll_row["options_json"]))
            valid_keys = {o.key for o in opts}
            if not norm_choices or any(c not in valid_keys for c in norm_choices):
                return CastVoteOutcome(accepted=False, reason="invalid_choice")
            if not bool(poll_row["allow_multi"]) and len(norm_choices) != 1:
                return CastVoteOutcome(accepted=False, reason="single_only")
            max_choices = poll_row["max_choices"]
            if bool(poll_row["allow_multi"]) and max_choices is not None and len(norm_choices) > int(max_choices):
                return CastVoteOutcome(accepted=False, reason="too_many_choices")

            existing = conn.execute(
                "SELECT choices_json FROM ballots WHERE poll_id = ? AND user_id = ?",
                (int(poll_id), str(user_id)),
            ).fetchone()
            choices_json = json.dumps(list(norm_choices))
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO ballots (poll_id, user_id, display_name, choices_json, voted_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(poll_id),
                        str(user_id),
                        str(display_name),
                        choices_json,
                        float(now_ts),
                        float(now_ts),
                    ),
                )
                return CastVoteOutcome(
                    accepted=True,
                    changed=False,
                    unchanged=False,
                    previous_choices=(),
                    current_choices=norm_choices,
                )

            prev = tuple(int(x) for x in json.loads(existing["choices_json"]))
            unchanged = set(prev) == set(norm_choices)
            conn.execute(
                """
                UPDATE ballots
                SET display_name = ?, choices_json = ?, updated_at = ?
                WHERE poll_id = ? AND user_id = ?
                """,
                (
                    str(display_name),
                    choices_json,
                    float(now_ts),
                    int(poll_id),
                    str(user_id),
                ),
            )
            return CastVoteOutcome(
                accepted=True,
                changed=not unchanged,
                unchanged=unchanged,
                previous_choices=prev,
                current_choices=norm_choices,
            )

    def list_ballots(self, poll_id: int) -> list[BallotRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ballots WHERE poll_id = ? ORDER BY voted_at ASC",
                (int(poll_id),),
            ).fetchall()
            return [self._row_to_ballot(r) for r in rows]

    def get_voter_ids(self, poll_id: int) -> set[str]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id FROM ballots WHERE poll_id = ?",
                (int(poll_id),),
            ).fetchall()
            return {str(r["user_id"]) for r in rows}

    def list_due_closures(self, now_ts: float) -> list[PollRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM polls WHERE status = 'open' AND ends_at <= ? ORDER BY ends_at ASC",
                (float(now_ts),),
            ).fetchall()
            return [self._row_to_poll(r) for r in rows]

    def close_poll(self, poll_id: int, now_ts: float) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE polls SET status = 'closed', closed_at = ? WHERE id = ? AND status = 'open'",
                (float(now_ts), int(poll_id)),
            )
            return cur.rowcount == 1

    def cancel_poll(self, poll_id: int, now_ts: float) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE polls SET status = 'cancelled', closed_at = ? WHERE id = ? AND status = 'open'",
                (float(now_ts), int(poll_id)),
            )
            return cur.rowcount == 1

    def list_due_reminders(self, now_ts: float) -> list[PollRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM polls
                WHERE status = 'open'
                  AND remind_at IS NOT NULL
                  AND reminded_at IS NULL
                  AND remind_at <= ?
                  AND ends_at > ?
                ORDER BY remind_at ASC
                """,
                (float(now_ts), float(now_ts)),
            ).fetchall()
            return [self._row_to_poll(r) for r in rows]

    def mark_reminded(self, poll_id: int, now_ts: float) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE polls SET reminded_at = ?
                WHERE id = ? AND status = 'open' AND reminded_at IS NULL
                """,
                (float(now_ts), int(poll_id)),
            )
            return cur.rowcount == 1

    def create_schedule(
        self,
        *,
        group_id: str,
        umo: str,
        platform_id: str,
        bot_self_id: str,
        creator_id: str,
        creator_name: str,
        title: str,
        options: Sequence[PollOption | str],
        allow_multi: bool,
        max_choices: int | None,
        duration_minutes: int,
        end_clock: str | None,
        remind_before_minutes: int,
        schedule_kind: str,
        cron_expr: str | None,
        schedule_label: str,
        next_run_at: float,
        created_at: float,
    ) -> ScheduleRecord:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO schedules (
                    group_id, umo, platform_id, bot_self_id,
                    creator_id, creator_name, title, options_json,
                    allow_multi, max_choices, duration_minutes, end_clock,
                    remind_before_minutes, schedule_kind, cron_expr,
                    schedule_label, next_run_at, enabled, last_run_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?)
                """,
                (
                    str(group_id),
                    str(umo),
                    str(platform_id or ""),
                    str(bot_self_id or ""),
                    str(creator_id),
                    str(creator_name),
                    str(title),
                    json.dumps(serialize_options(deserialize_options(options)), ensure_ascii=False),
                    1 if allow_multi else 0,
                    max_choices,
                    int(duration_minutes),
                    end_clock,
                    int(remind_before_minutes),
                    str(schedule_kind),
                    cron_expr,
                    str(schedule_label),
                    float(next_run_at),
                    float(created_at),
                ),
            )
            sched_id = int(cur.lastrowid)
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (sched_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_schedule(row)

    def get_schedule(self, schedule_id: int) -> ScheduleRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (int(schedule_id),)
            ).fetchone()
            return self._row_to_schedule(row) if row is not None else None

    def list_schedules(self, group_id: str) -> list[ScheduleRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE group_id = ? ORDER BY id ASC",
                (str(group_id),),
            ).fetchall()
            return [self._row_to_schedule(r) for r in rows]

    def delete_schedule(self, schedule_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM schedules WHERE id = ?", (int(schedule_id),)
            )
            return cur.rowcount == 1

    def set_schedule_enabled(
        self, schedule_id: int, enabled: bool, next_run_at: float | None = None
    ) -> bool:
        with self._connect() as conn:
            if next_run_at is not None:
                cur = conn.execute(
                    "UPDATE schedules SET enabled = ?, next_run_at = ? WHERE id = ?",
                    (1 if enabled else 0, float(next_run_at), int(schedule_id)),
                )
            else:
                cur = conn.execute(
                    "UPDATE schedules SET enabled = ? WHERE id = ?",
                    (1 if enabled else 0, int(schedule_id)),
                )
            return cur.rowcount == 1

    def list_due_schedules(self, now_ts: float) -> list[ScheduleRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules WHERE enabled = 1 AND next_run_at <= ? ORDER BY next_run_at ASC",
                (float(now_ts),),
            ).fetchall()
            return [self._row_to_schedule(r) for r in rows]

    def advance_schedule(
        self,
        schedule_id: int,
        *,
        expected_next_run_at: float,
        last_run_at: float | None,
        new_next_run_at: float,
        enabled: bool,
    ) -> bool:
        with self._connect() as conn:
            if last_run_at is not None:
                cur = conn.execute(
                    """
                    UPDATE schedules
                    SET last_run_at = ?, next_run_at = ?, enabled = ?
                    WHERE id = ? AND enabled = 1 AND next_run_at = ?
                    """,
                    (
                        float(last_run_at),
                        float(new_next_run_at),
                        1 if enabled else 0,
                        int(schedule_id),
                        float(expected_next_run_at),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE schedules
                    SET next_run_at = ?, enabled = ?
                    WHERE id = ? AND enabled = 1 AND next_run_at = ?
                    """,
                    (
                        float(new_next_run_at),
                        1 if enabled else 0,
                        int(schedule_id),
                        float(expected_next_run_at),
                    ),
                )
            return cur.rowcount == 1
