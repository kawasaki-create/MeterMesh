import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import opencode_usage
import unibase


def message_data(*, provider="openai", model="gpt-test", completed=1784203200000, input_tokens=0, output=0, reasoning=0, cache_read=0, cache_write=0, cost=None):
    data = {
        "role": "assistant",
        "providerID": provider,
        "modelID": model,
        "time": {"completed": completed, "created": completed - 1000},
        "tokens": {
            "input": input_tokens,
            "output": output,
            "reasoning": reasoning,
            "cache": {"read": cache_read, "write": cache_write},
        },
        "cost": cost,
        "content": "private response text",
        "path": "/private/project",
    }
    return data


def session_message_data(*, provider="opencode-go", model="deepseek-test", completed=1784203200000, input_tokens=0, output=0, reasoning=0, cache_read=0, cache_write=0, cost=None):
    # OpenCode v2 shape: no `role`, provider/model under `model`, content parts.
    return {
        "time": {"created": completed - 1000, "streamed": completed - 500, "completed": completed},
        "agent": "build",
        "model": {"id": model, "providerID": provider, "variant": "high"},
        "tokens": {
            "input": input_tokens,
            "output": output,
            "reasoning": reasoning,
            "cache": {"read": cache_read, "write": cache_write},
        },
        "cost": cost,
        "content": [{"type": "text", "text": "private response text"}],
        "snapshot": {"start": "private-snapshot"},
    }


def create_database(path, *, legacy=True):
    conn = sqlite3.connect(path)
    conn.execute("pragma journal_mode = wal")
    statements = [
        """
        create table session(
            id text primary key,
            title text,
            path text,
            tokens_input integer,
            tokens_output integer,
            tokens_reasoning integer,
            tokens_cache_read integer,
            tokens_cache_write integer,
            cost real
        );
        create table account(id text, email text);
        create table credential(id text, token text);
        create table part(id text, data text);
        """
    ]
    if legacy:
        statements.insert(
            0,
            """
            create table message(
                id text primary key,
                session_id text not null,
                time_created integer not null,
                time_updated integer not null,
                data text not null
            );
            """,
        )
    conn.executescript("".join(statements))
    return conn


def create_v2_database(path, *, legacy=True):
    conn = create_database(path, legacy=legacy)
    conn.executescript(
        """
        create table session_message(
            id text primary key,
            session_id text not null,
            type text not null,
            seq integer,
            time_created integer not null,
            time_updated integer not null,
            data text not null
        );
        """
    )
    return conn


class _OpenCodeImportTest(unittest.TestCase):
    source_factory = staticmethod(create_database)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.data_dir = self.root / "opencode"
        self.data_dir.mkdir()
        self.db_path = self.data_dir / "opencode.db"
        self.source_conn = self.source_factory(self.db_path)
        self.addCleanup(self.close_source)
        self.unibase = unibase.Unibase(self.root / "metermesh" / "unibase.sqlite3")
        self.source = unibase.DiscoveredSource(
            "opencode-live", "opencode", "live", self.data_dir, "live", "Live OpenCode",
            True, 1000, None, None, "not_indexed",
        )
        self.unibase.register_source(self.source)

    def close_source(self):
        try:
            self.source_conn.close()
        except sqlite3.Error:
            pass

    def import_source(self):
        return opencode_usage.import_opencode_source(self.unibase, self.unibase.sources("opencode")[0])

    def add_message(self, message_id, data, *, session_id="private-session", updated=1784203200000):
        self.source_conn.execute(
            "insert or replace into message(id, session_id, time_created, time_updated, data) values (?, ?, ?, ?, ?)",
            (message_id, session_id, updated - 1000, updated, json.dumps(data)),
        )
        self.source_conn.commit()

    def add_session_message(self, message_id, data, *, session_id="private-session", updated=1784203200000, kind="assistant"):
        self.source_conn.execute(
            "insert or replace into session_message(id, session_id, type, time_created, time_updated, data) values (?, ?, ?, ?, ?, ?)",
            (message_id, session_id, kind, updated - 1000, updated, json.dumps(data)),
        )
        self.source_conn.commit()


class OpenCodeUsageTests(_OpenCodeImportTest):
    def test_extracts_usage_and_recorded_cost_without_private_content(self):
        self.add_message("message-1", message_data(input_tokens=10, output=4, reasoning=2, cache_read=3, cache_write=5, cost=0.42))
        self.source_conn.execute("insert into account values ('account-1', 'private@example.test')")
        self.source_conn.execute("insert into credential values ('credential-1', 'secret-token')")
        self.source_conn.execute("insert into part values ('part-1', 'private tool output')")
        self.source_conn.execute("insert into session values ('private-session', 'Private title', '/private/path', 10, 4, 2, 3, 5, 0.42)")
        self.source_conn.commit()

        result = self.import_source()
        event = self.unibase.active_event_rows("opencode")[0]

        self.assertEqual(result["events"], 1)
        self.assertFalse(result["session_aggregate_mismatch"])
        self.assertEqual(event["native_provider_id"], "openai")
        self.assertEqual(event["model"], "gpt-test")
        self.assertEqual(event["input_tokens"], 10)
        self.assertEqual(event["output_tokens"], 4)
        self.assertEqual(event["reasoning_tokens"], 2)
        self.assertEqual(event["cache_read_tokens"], 3)
        self.assertEqual(event["cache_write_tokens"], 5)
        self.assertEqual(event["cost_usd"], 0.42)
        self.assertEqual(event["cost_kind"], "recorded")
        with self.unibase.connect(readonly=True) as conn:
            dump = " ".join(str(value) for row in conn.execute("select * from event_variants") for value in row)
        for secret in ("private response text", "/private/project", "private@example.test", "secret-token", "private tool output", "Private title", "private-session", "message-1"):
            self.assertNotIn(secret, dump)

    def test_committed_wal_row_is_visible_read_only(self):
        self.source_conn.execute("pragma wal_autocheckpoint = 0")
        self.add_message("wal-message", message_data(input_tokens=7))

        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode")[0]["input_tokens"], 7)
        with unibase.open_source_sqlite_readonly(self.db_path) as conn:
            self.assertEqual(conn.execute("pragma query_only").fetchone()[0], 1)

    def test_late_update_and_deletion_reconciliation(self):
        self.add_message("message-1", message_data(input_tokens=5), updated=1784203200000)
        self.add_message("message-2", message_data(input_tokens=6), updated=1784203210000)
        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 2)

        self.add_message("message-1", message_data(input_tokens=9), updated=1784203220000)
        self.source_conn.execute("delete from message where id = 'message-2'")
        self.source_conn.commit()
        self.import_source()

        events = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_message_that_loses_usage_eligibility_is_removed(self):
        self.add_message("message-1", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)

        ineligible = message_data(input_tokens=0)
        ineligible["role"] = "user"
        self.add_message("message-1", ineligible, updated=1784203220000)
        self.import_source()

        self.assertEqual(self.unibase.active_event_rows("opencode"), [])

    def test_replaced_database_resets_incremental_cursor(self):
        self.add_message("old-message", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.source_conn.close()
        for path in (self.db_path, Path(str(self.db_path) + "-wal"), Path(str(self.db_path) + "-shm")):
            path.unlink(missing_ok=True)
        self.source_conn = create_database(self.db_path)
        self.add_message("replacement-message", message_data(input_tokens=9), updated=1784203100000)

        self.import_source()

        events = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_in_place_replacement_imports_missing_older_messages(self):
        self.add_message("old-message", message_data(input_tokens=5), updated=1784203200000)
        self.import_source()
        self.source_conn.execute("delete from message")
        self.source_conn.commit()
        self.add_message("older-replacement", message_data(input_tokens=7), updated=1784203100000)
        self.add_message("newer-replacement", message_data(input_tokens=9), updated=1784203300000)

        self.import_source()

        self.assertEqual(
            sorted(row["input_tokens"] for row in self.unibase.active_event_rows("opencode")),
            [7, 9],
        )

    def test_incremental_cursor_does_not_store_raw_message_id(self):
        self.add_message("raw-private-message-id", message_data(input_tokens=5))

        self.import_source()

        with self.unibase.connect(readonly=True) as conn:
            cursor = conn.execute("select change_cursor from source_files").fetchone()[0]
        self.assertNotIn("raw-private-message-id", cursor)

    def test_unknown_schema_marks_source_stale_and_retains_committed_data(self):
        self.add_message("message-1", message_data(input_tokens=5))
        self.import_source()
        self.source_conn.close()
        self.source_conn = sqlite3.connect(self.db_path)
        self.source_conn.execute("alter table message rename to message_old")
        self.source_conn.commit()

        with self.assertRaises(RuntimeError):
            self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)
        source_row = self.unibase.sources("opencode")[0]
        self.assertTrue(source_row["stale"])
        self.assertNotIn(str(self.root), source_row["error"])

    def test_empty_database_with_no_tables_imports_as_zero_events(self):
        # A freshly created OpenCode install (e.g. a Syncthing-mirrored
        # opencode.db that hasn't been used yet) has no tables at all — that's
        # "nothing to import yet", not an incompatible schema.
        self.source_conn.close()
        Path(self.db_path).unlink()
        sqlite3.connect(self.db_path).close()

        result = self.import_source()

        self.assertEqual(result["events"], 0)
        self.assertEqual(self.unibase.active_event_rows("opencode"), [])

    def test_resolve_db_precedence(self):
        self.assertEqual(
            opencode_usage.resolve_opencode_db("/tmp/cli.db", {"OPENCODE_USAGE_DB": "/tmp/env.db"}),
            Path("/tmp/cli.db"),
        )
        self.assertEqual(
            opencode_usage.resolve_opencode_db(None, {"OPENCODE_USAGE_DB": "/tmp/env.db"}),
            Path("/tmp/env.db"),
        )


class OpenCodeV2MigrationTests(_OpenCodeImportTest):
    source_factory = staticmethod(create_v2_database)

    def test_same_message_in_both_tables_is_deduplicated_and_prefers_v2(self):
        self.add_message("shared-message", message_data(input_tokens=10, cost=0.1))
        self.add_session_message("shared-message", session_message_data(input_tokens=99, output=3, cost=0.2))

        result = self.import_source()
        events = self.unibase.active_event_rows("opencode")

        self.assertEqual(result["events"], 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 99)
        self.assertEqual(events[0]["output_tokens"], 3)
        self.assertEqual(events[0]["cost_usd"], 0.2)

    def test_v2_only_messages_are_counted_alongside_legacy_rows(self):
        self.add_message("legacy-message", message_data(input_tokens=10))
        self.add_session_message("v2-message", session_message_data(provider="opencode-go", input_tokens=20), updated=1784203300000)

        result = self.import_source()
        events = self.unibase.active_event_rows("opencode")

        self.assertEqual(result["events"], 2)
        self.assertEqual(
            sorted((row["native_provider_id"], row["input_tokens"]) for row in events),
            [("openai", 10), ("opencode-go", 20)],
        )


class OpenCodeV2OnlyTests(_OpenCodeImportTest):
    source_factory = staticmethod(lambda path: create_v2_database(path, legacy=False))

    def test_imports_opencode_go_usage_without_legacy_message_table(self):
        self.add_session_message(
            "go-message",
            session_message_data(provider="opencode-go", model="deepseek-v4.1-flash", input_tokens=120, output=30, reasoning=7, cache_read=900, cache_write=2, cost=0.015),
        )

        result = self.import_source()
        event = self.unibase.active_event_rows("opencode")[0]

        self.assertEqual(result["events"], 1)
        self.assertEqual(event["native_provider_id"], "opencode-go")
        self.assertEqual(event["model"], "deepseek-v4.1-flash")
        self.assertEqual(event["input_tokens"], 120)
        self.assertEqual(event["output_tokens"], 30)
        self.assertEqual(event["reasoning_tokens"], 7)
        self.assertEqual(event["cache_read_tokens"], 900)
        self.assertEqual(event["cache_write_tokens"], 2)
        self.assertEqual(event["cost_usd"], 0.015)
        self.assertEqual(event["cost_kind"], "recorded")

    def test_ignores_non_assistant_and_zero_token_rows(self):
        self.add_session_message("user-message", session_message_data(input_tokens=50), kind="user")
        self.add_session_message("synthetic-message", session_message_data(input_tokens=50), kind="synthetic")
        self.add_session_message("idle-message", session_message_data(input_tokens=0, output=0))
        self.add_session_message("usage-message", session_message_data(input_tokens=5), kind="assistant", updated=1784203300000)

        result = self.import_source()

        self.assertEqual(result["events"], 1)
        self.assertEqual(self.unibase.active_event_rows("opencode")[0]["input_tokens"], 5)

    def test_deleted_and_updated_messages_are_reconciled(self):
        self.add_session_message("keep-message", session_message_data(input_tokens=5), updated=1784203200000)
        self.add_session_message("drop-message", session_message_data(input_tokens=6), updated=1784203210000)
        self.import_source()
        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 2)

        self.add_session_message("keep-message", session_message_data(input_tokens=9), updated=1784203220000)
        self.source_conn.execute("delete from session_message where id = 'drop-message'")
        self.source_conn.commit()
        self.import_source()

        events = self.unibase.active_event_rows("opencode")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["input_tokens"], 9)

    def test_private_content_is_not_stored(self):
        self.add_session_message("go-message", session_message_data(input_tokens=10, cost=0.01))

        self.import_source()

        with self.unibase.connect(readonly=True) as conn:
            dump = " ".join(str(value) for row in conn.execute("select * from event_variants") for value in row)
        for secret in ("private response text", "private-snapshot", "private-session", "go-message"):
            self.assertNotIn(secret, dump)

    def test_unknown_v2_schema_marks_source_stale(self):
        self.add_session_message("go-message", session_message_data(input_tokens=5))
        self.import_source()
        self.source_conn.close()
        self.source_conn = sqlite3.connect(self.db_path)
        self.source_conn.execute("alter table session_message rename to session_message_old")
        self.source_conn.commit()

        with self.assertRaises(RuntimeError):
            self.import_source()

        self.assertEqual(len(self.unibase.active_event_rows("opencode")), 1)
        self.assertTrue(self.unibase.sources("opencode")[0]["stale"])


T0 = 1784203200000
MINUTE = 60 * 1000


class OpenCodeWalIncrementalTests(_OpenCodeImportTest):
    """OpenCode commits into opencode.db-wal; the main file's mtime only moves at
    a checkpoint. Every scan must project what it stored, whatever the mtime says,
    and a scan that stored nothing new must leave the generation alone."""

    source_factory = staticmethod(lambda path: create_v2_database(path, legacy=False))

    def setUp(self):
        super().setUp()
        # Writer stays open and never auto-checkpoints, like a running OpenCode.
        self.source_conn.execute("pragma wal_autocheckpoint = 0")

    def main_file_mtime(self):
        return self.db_path.stat().st_mtime_ns

    def generation(self):
        return int(self.unibase.settings()["generation"])

    def inputs(self):
        return sorted(row["input_tokens"] for row in self.unibase.active_event_rows("opencode"))

    def occurrences(self):
        with self.unibase.connect(readonly=True) as conn:
            return sorted(tuple(row) for row in conn.execute("select * from event_occurrences"))

    def assert_projection_consistent(self):
        with self.unibase.connect(readonly=True) as conn:
            unprojected = conn.execute(
                """
                select count(*) from canonical_events ce
                where ce.provider = 'opencode' and ce.selected_variant_id is null and exists (
                    select 1 from event_variants ev
                    join event_occurrences eo on eo.event_variant_id = ev.event_variant_id
                    where ev.provider = ce.provider and ev.event_key = ce.event_key
                )
                """
            ).fetchone()[0]
            orphaned = conn.execute(
                """
                select count(*) from active_events ae
                where not exists (select 1 from event_occurrences eo where eo.event_variant_id = ae.event_variant_id)
                """
            ).fetchone()[0]
        self.assertEqual((unprojected, orphaned), (0, 0))

    def strand(self, message_id):
        """Reproduce the damage older versions left: occurrence stored, no active row."""
        key = unibase.stable_id("opencode", "message", message_id)
        with self.unibase.connect() as conn:
            conn.execute("delete from active_events where provider = 'opencode' and event_key = ?", (key,))
            conn.execute(
                "update canonical_events set selected_variant_id = null where provider = 'opencode' and event_key = ?",
                (key,),
            )
            conn.commit()

    def test_row_added_through_wal_is_projected_on_a_later_scan(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.import_source()
        mtime = self.main_file_mtime()

        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10 * MINUTE)
        self.assertEqual(self.main_file_mtime(), mtime, "precondition: the write must stay in the WAL")
        result = self.import_source()

        self.assertEqual(result["events"], 2)
        self.assertEqual(self.inputs(), [5, 6])
        self.assert_projection_consistent()

    def test_wal_rows_survive_the_cursor_moving_past_the_overlap(self):
        self.add_session_message("m1", session_message_data(input_tokens=1), updated=T0)
        self.import_source()
        mtime = self.main_file_mtime()
        for index, minutes in ((2, 10), (3, 20)):
            self.add_session_message(f"m{index}", session_message_data(input_tokens=index), updated=T0 + minutes * MINUTE)
            self.assertEqual(self.main_file_mtime(), mtime, "precondition: the write must stay in the WAL")
            self.import_source()
            self.assertEqual(self.inputs(), list(range(1, index + 1)))

        self.source_conn.execute("pragma wal_checkpoint(truncate)").fetchall()
        self.add_session_message("m4", session_message_data(input_tokens=4), updated=T0 + 40 * MINUTE)
        self.import_source()

        self.assertEqual(self.inputs(), [1, 2, 3, 4])
        self.assert_projection_consistent()

    def test_row_updated_through_wal_replaces_the_projected_payload(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10_000)
        self.import_source()
        mtime = self.main_file_mtime()

        for step, tokens in enumerate((9, 12), start=2):
            self.add_session_message("m1", session_message_data(input_tokens=tokens), updated=T0 + step * 10_000)
            self.assertEqual(self.main_file_mtime(), mtime, "precondition: the write must stay in the WAL")
            self.import_source()
            self.assertEqual(self.inputs(), [6, tokens])

        self.assert_projection_consistent()

    def test_row_deleted_through_wal_is_removed(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10_000)
        self.import_source()
        mtime = self.main_file_mtime()

        self.source_conn.execute("delete from session_message where id = 'm1'")
        self.source_conn.commit()
        self.assertEqual(self.main_file_mtime(), mtime, "precondition: the write must stay in the WAL")
        self.import_source()

        self.assertEqual(self.inputs(), [6])

    def test_idle_rescan_keeps_generation_and_occurrences(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10_000)
        self.import_source()
        generation = self.generation()
        active = self.unibase.active_event_rows("opencode")
        occurrences = self.occurrences()

        for _ in range(3):
            self.import_source()
        self.assertEqual(self.generation(), generation)

        # A checkpoint or a touch moves the main file's mtime without changing a row.
        self.source_conn.execute("pragma wal_checkpoint(truncate)").fetchall()
        stat = self.db_path.stat()
        os.utime(self.db_path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
        self.import_source()

        self.assertEqual(self.generation(), generation)
        self.assertEqual(self.unibase.active_event_rows("opencode"), active)
        self.assertEqual(self.occurrences(), occurrences, "unchanged occurrences keep their scan_generation")
        self.assertFalse(self.unibase.sources("opencode")[0]["stale"])

    def test_changed_scan_bumps_generation_once_and_restamps_only_the_changed_key(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.import_source()
        generation = self.generation()

        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10_000)
        self.import_source()

        self.assertEqual(self.generation(), generation + 1)
        stamps = {row["input_tokens"]: row["generation"] for row in self.unibase.active_event_rows("opencode")}
        self.assertEqual(stamps, {5: generation, 6: generation + 1})
        self.assertLessEqual(max(row[3] for row in self.occurrences()), self.generation())

    def test_stranded_event_outside_the_overlap_is_healed_by_the_next_scan(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 10 * MINUTE)
        self.add_session_message("m3", session_message_data(input_tokens=7), updated=T0 + 60 * MINUTE)
        self.import_source()
        self.strand("m2")
        self.assertEqual(self.inputs(), [5, 7])
        generation = self.generation()

        self.import_source()

        self.assertEqual(self.inputs(), [5, 6, 7])
        self.assertEqual(self.generation(), generation + 1)
        self.assert_projection_consistent()
        self.import_source()
        self.assertEqual(self.generation(), generation + 1)

    def test_active_row_on_a_variant_without_occurrences_is_healed(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.import_source()
        self.add_session_message("m1", session_message_data(input_tokens=9), updated=T0 + 10_000)
        self.add_session_message("m2", session_message_data(input_tokens=7), updated=T0 + 60 * MINUTE)
        self.import_source()
        self.assertEqual(self.inputs(), [7, 9])
        key = unibase.stable_id("opencode", "message", "m1")
        with self.unibase.connect() as conn:
            superseded = conn.execute(
                "select event_variant_id from event_variants where provider = 'opencode' and event_key = ? and input_tokens = 5",
                (key,),
            ).fetchone()[0]
            conn.execute(
                "update active_events set event_variant_id = ?, input_tokens = 5 where provider = 'opencode' and event_key = ?",
                (superseded, key),
            )
            conn.execute(
                "update canonical_events set selected_variant_id = ? where provider = 'opencode' and event_key = ?",
                (superseded, key),
            )
            conn.commit()
        self.assertEqual(self.inputs(), [5, 7])

        self.import_source()

        self.assertEqual(self.inputs(), [7, 9])
        self.assert_projection_consistent()

    def test_forced_full_scan_reprojects_every_key_of_the_source(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.add_session_message("m2", session_message_data(input_tokens=6), updated=T0 + 60 * MINUTE)
        self.import_source()
        with self.unibase.connect() as conn:
            # Drift the self-check cannot see: right variant, wrong projected numbers.
            conn.execute("update active_events set input_tokens = 500 where provider = 'opencode'")
            conn.commit()
        self.import_source()
        self.assertEqual(self.inputs(), [500, 500])

        opencode_usage.import_opencode_source(self.unibase, self.unibase.sources("opencode")[0], force_full_scan=True)

        self.assertEqual(self.inputs(), [5, 6])

    def test_resync_after_idle_scans_selects_the_updated_payload(self):
        expected = {}
        for index, tokens in enumerate(range(100, 112)):
            message_id = f"m{index}"
            key = unibase.stable_id("opencode", "message", message_id)
            updated = T0 + index * 60 * MINUTE
            self.add_session_message(message_id, session_message_data(input_tokens=5), updated=updated)
            self.import_source()
            self.import_source()
            self.add_session_message(message_id, session_message_data(input_tokens=tokens), updated=updated + 10_000)

            opencode_usage.import_opencode_source(
                self.unibase, self.unibase.sources("opencode")[0], force_full_scan=True, non_destructive=True
            )

            expected[key] = tokens
            self.assertEqual(
                {row["event_key"]: row["input_tokens"] for row in self.unibase.active_event_rows("opencode")},
                expected,
            )
            self.assertTrue(self.unibase.sources("opencode")[0]["stale"])
            with self.unibase.connect(readonly=True) as conn:
                retained = conn.execute(
                    """
                    select count(*) from event_occurrences eo
                    join event_variants ev on ev.event_variant_id = eo.event_variant_id
                    where ev.provider = 'opencode' and ev.event_key = ?
                    """,
                    (key,),
                ).fetchone()[0]
            self.assertEqual(retained, 2, "a non-destructive scan keeps the superseded variant")

        opencode_usage.import_opencode_source(self.unibase, self.unibase.sources("opencode")[0], force_full_scan=True)

        self.assertEqual(
            {row["event_key"]: row["input_tokens"] for row in self.unibase.active_event_rows("opencode")},
            expected,
        )
        self.assertEqual(len(self.occurrences()), len(expected))
        self.assertFalse(self.unibase.sources("opencode")[0]["stale"])
        self.assert_projection_consistent()

    def test_disabled_source_is_never_activated_or_rescanned_into_a_bump(self):
        backup_dir = self.root / "backup"
        backup_dir.mkdir()
        backup_conn = create_v2_database(backup_dir / "opencode.db", legacy=False)
        self.addCleanup(backup_conn.close)
        backup_conn.execute(
            "insert into session_message(id, session_id, type, time_created, time_updated, data) values ('b1', 's', 'assistant', ?, ?, ?)",
            (T0, T0, json.dumps(session_message_data(input_tokens=42))),
        )
        backup_conn.commit()
        self.unibase.register_source(unibase.DiscoveredSource(
            "opencode-backup", "opencode", "normalized_backup", backup_dir, "backup", "Backup",
            False, 500, "snap", "2026-07-16T00:00:00Z", "ready",
        ))
        backup = next(row for row in self.unibase.sources("opencode") if row["source_id"] == "opencode-backup")
        self.assertFalse(backup["enabled"])

        opencode_usage.import_opencode_source(self.unibase, backup)
        generation = self.generation()
        opencode_usage.import_opencode_source(self.unibase, backup)

        self.assertEqual(self.inputs(), [])
        self.assertEqual(self.generation(), generation)

    def source_row(self, source_id):
        return next(row for row in self.unibase.sources("opencode") if row["source_id"] == source_id)

    def import_live(self):
        return opencode_usage.import_opencode_source(self.unibase, self.source_row("opencode-live"))

    def add_enabled_backup_holding(self, message_id, tokens):
        """A second, lower-priority enabled source that holds the same message id."""
        backup_dir = self.root / "backup"
        backup_dir.mkdir()
        backup_conn = create_v2_database(backup_dir / "opencode.db", legacy=False)
        self.addCleanup(backup_conn.close)
        backup_conn.execute(
            "insert into session_message(id, session_id, type, time_created, time_updated, data) values (?, 'private-session', 'assistant', ?, ?, ?)",
            (message_id, T0 - 1000, T0, json.dumps(session_message_data(input_tokens=tokens))),
        )
        backup_conn.commit()
        self.unibase.register_source(unibase.DiscoveredSource(
            "opencode-backup", "opencode", "normalized_backup", backup_dir, "backup", "Backup",
            True, 500, "snap", "2026-07-16T00:00:00Z", "ready",
        ))
        self.assertTrue(self.source_row("opencode-backup")["enabled"])
        opencode_usage.import_opencode_source(self.unibase, self.source_row("opencode-backup"))

    def test_wal_update_outranks_the_older_payload_another_enabled_source_holds(self):
        # With a second holder the stale active row is neither missing nor
        # orphaned, so only the write layer's own change report can fix it.
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.import_live()
        self.add_enabled_backup_holding("m1", 5)
        self.assertEqual(self.inputs(), [5])
        mtime = self.main_file_mtime()

        self.add_session_message("m1", session_message_data(input_tokens=9), updated=T0 + 10_000)
        self.assertEqual(self.main_file_mtime(), mtime, "precondition: the write must stay in the WAL")
        self.import_live()

        self.assertEqual(self.inputs(), [9])

    def test_parser_change_reprojects_a_stale_row_another_enabled_source_keeps_alive(self):
        self.add_session_message("m1", session_message_data(input_tokens=5), updated=T0)
        self.import_live()
        self.add_enabled_backup_holding("m1", 5)
        self.add_session_message("m1", session_message_data(input_tokens=9), updated=T0 + 10_000)
        self.add_session_message("m2", session_message_data(input_tokens=7), updated=T0 + 60 * MINUTE)
        self.import_live()
        self.assertEqual(self.inputs(), [7, 9])
        # Damage from before the fix: live moved on to the new payload, but the
        # active row still shows the old one, which the backup keeps alive.
        key = unibase.stable_id("opencode", "message", "m1")
        with self.unibase.connect() as conn:
            superseded = conn.execute(
                "select event_variant_id from event_variants where provider = 'opencode' and event_key = ? and input_tokens = 5",
                (key,),
            ).fetchone()[0]
            conn.execute(
                "update active_events set event_variant_id = ?, input_tokens = 5 where provider = 'opencode' and event_key = ?",
                (superseded, key),
            )
            conn.execute(
                "update canonical_events set selected_variant_id = ? where provider = 'opencode' and event_key = ?",
                (superseded, key),
            )
            conn.execute(
                "update source_files set parser_version = ? where source_id = 'opencode-live'",
                (opencode_usage.PARSER_VERSION - 1,),
            )
            conn.commit()
        self.assertEqual(self.inputs(), [5, 7])

        self.import_live()

        self.assertEqual(self.inputs(), [7, 9])
        self.assert_projection_consistent()


if __name__ == "__main__":
    unittest.main()
