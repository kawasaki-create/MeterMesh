import json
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


if __name__ == "__main__":
    unittest.main()
