import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from odoo_dev_panel.database import commands as cmd, context
from odoo_dev_panel.database.ops import DbError

CONN = cmd.Conn("db.local", "5433", "odoo17", "s3cret")
PEER = cmd.Conn(None, "5432", "odoo", None)


def fake_psql(bin_dir: Path, output: str, code: int = 0) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "psql"
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' '{output}'\nexit {code}\n")
    script.chmod(0o755)


class FakePsql(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bin = Path(self.tmp.name) / "bin"
        self.path = mock.patch.dict(os.environ, {"PATH": f"{self.bin}:{os.environ['PATH']}"})

    def tearDown(self):
        self.tmp.cleanup()

    def run_with(self, output: str, func, code: int = 0):
        fake_psql(self.bin, output, code)
        with self.path:
            return func()

    def test_server_major(self):
        self.assertEqual(self.run_with("160004", lambda: context.server_major(CONN)), 16)

    def test_server_major_unparsable_or_failed(self):
        self.assertIsNone(self.run_with("oops", lambda: context.server_major(CONN)))
        self.assertIsNone(self.run_with("160004", lambda: context.server_major(CONN), code=2))

    def test_server_major_without_conn(self):
        self.assertIsNone(context.server_major(None))

    def test_activity(self):
        self.assertEqual(self.run_with("3", lambda: context._activity(CONN)("prod")), 3)
        self.assertIsNone(self.run_with("x", lambda: context._activity(CONN)("prod")))
        self.assertIsNone(context._activity(None)("prod"))


def snapshot(tmp: Path, options: str, owner: str | None = "odoo") -> dict:
    conf = tmp / "odoo.conf"
    conf.write_text(f"[options]\n{options}\n")
    root = str(tmp / "odoo")
    return {
        "installations": [{"root": root, "source": root, "version": "17.0", "owner": owner, "home": str(tmp / "home")}],
        "instances": [{"path": str(conf), "name": "odoo", "installation": root, "link": "path",
                       "options": {"data_dir": str(tmp / "data")}}],
        "databases": [{"installation": root, "databases": [{"name": "prod"}], "error": None}],
        "processes": [],
    }


class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_unknown_root(self):
        snap = snapshot(self.dir, "db_user = odoo17")
        with self.assertRaises(context.NotFound):
            context.build(snap, str(self.dir / "other"), None)

    def test_uses_the_config_connection_and_filestore(self):
        snap = snapshot(self.dir, "db_host = db.local\ndb_port = 5433\ndb_user = odoo17\ndb_password = s3cret")
        root = snap["installations"][0]["root"]
        with mock.patch.object(context, "server_major", return_value=15):
            inst, ctx = context.build(snap, root + "/", True)
        self.assertEqual(inst["root"], root)
        self.assertEqual(ctx.conn, CONN)
        self.assertEqual(ctx.databases, [{"name": "prod"}])
        self.assertEqual(ctx.bases, [str(self.dir / "data" / "filestore")])
        self.assertEqual(ctx.server_major, 15)
        self.assertIsNone(ctx.listing_error)

    def test_agent_listing_replaces_discovery(self):
        snap = snapshot(self.dir, "db_user = odoo")
        root = snap["installations"][0]["root"]
        via_agent = {"databases": [{"name": "dev"}], "error": None, "activity": {"dev": 2}, "server_major": 17}
        _, ctx = context.build(snap, root, True, via_agent=via_agent)
        self.assertEqual(ctx.databases, [{"name": "dev"}])
        self.assertEqual(ctx.server_major, 17)
        self.assertEqual(ctx.activity("dev"), 2)
        self.assertEqual(ctx.activity("other"), 0)


def agent_session(lines: list[str], code: int = 0):
    async def fake(agent, kind, argv, root, on_event):
        for line in lines:
            on_event({"status": "output", "text": line})
        return code, None
    return fake


class AsOwner(unittest.TestCase):
    def databases(self) -> list[dict]:
        return [{"name": "prod", "filestore": "/srv/a/prod", "filestore_exists": False,
                 "filestores": [{"path": "/srv/a/prod", "exists": None}, {"path": "/srv/b/prod", "exists": None}]}]

    def test_filestores_found_by_the_agent(self):
        dbs = self.databases()
        with mock.patch("odoo_dev_panel.provision.execute._agent_session", agent_session(["/srv/b/prod"])):
            asyncio.run(context._filestores_as_owner(object(), "/odoo", dbs))
        self.assertEqual([f["exists"] for f in dbs[0]["filestores"]], [False, True])
        self.assertEqual(dbs[0]["filestore"], "/srv/b/prod")
        self.assertTrue(dbs[0]["filestore_exists"])

    def test_filestores_left_unknown_when_the_agent_fails(self):
        dbs = self.databases()
        with mock.patch("odoo_dev_panel.provision.execute._agent_session", agent_session([], code=1)):
            asyncio.run(context._filestores_as_owner(object(), "/odoo", dbs))
        self.assertEqual(dbs, self.databases())

    def test_psql_error_reports_the_last_line(self):
        session = agent_session(["first", "FATAL: role does not exist"], code=2)
        with mock.patch("odoo_dev_panel.provision.execute._agent_session", session):
            with self.assertRaisesRegex(DbError, "FATAL: role does not exist"):
                asyncio.run(context._psql_as_owner(object(), PEER, "/odoo", "SELECT 1"))

    def test_psql_lines(self):
        with mock.patch("odoo_dev_panel.provision.execute._agent_session", agent_session(["a\t1", "b\t2"])):
            lines = asyncio.run(context._psql_as_owner(object(), PEER, "/odoo", "SELECT 1"))
        self.assertEqual(lines, ["a\t1", "b\t2"])


class QueryAsOwner(unittest.TestCase):
    def test_reads_databases_sessions_and_version(self):
        from odoo_dev_panel.discover.databases import QUERY

        with tempfile.TemporaryDirectory() as tmp:
            snap = snapshot(Path(tmp), "db_user = odoo")
            root = snap["installations"][0]["root"]
            answers = {QUERY: ["prod\t2048", ""], cmd.ACTIVITY_ALL_SQL: ["prod\t3"],
                       "SHOW server_version_num": ["170002"]}
            agent = mock.AsyncMock()
            with mock.patch.object(context.client, "connect", mock.AsyncMock(return_value=agent)), \
                    mock.patch.object(context, "_psql_as_owner",
                                      mock.AsyncMock(side_effect=lambda _a, _c, _r, sql: answers[sql])), \
                    mock.patch.object(context, "_filestores_as_owner", mock.AsyncMock()):
                result = asyncio.run(context._query_as_owner(snap, root, "odoo"))
        self.assertEqual([d["name"] for d in result["databases"]], ["prod"])
        self.assertEqual(result["databases"][0]["size"], 2048)
        self.assertEqual(result["activity"], {"prod": 3})
        self.assertEqual(result["server_major"], 17)
        self.assertIsNone(result["error"])
        agent.close.assert_awaited_once()


class Prepare(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def prepare(self, snap: dict, state: str, **patches):
        root = snap["installations"][0]["root"]
        with mock.patch.object(context.scan, "scan", return_value=snap), \
                mock.patch.object(context.client, "agent_status", mock.AsyncMock(return_value={"state": state})), \
                mock.patch.object(context, "server_major", return_value=None):
            for name, value in patches.items():
                stack = mock.patch.object(context, name, value)
                stack.start()
                self.addCleanup(stack.stop)
            return asyncio.run(context.prepare(root))

    def test_peer_authentication_with_a_locked_agent(self):
        # no db_host and no password: only the OS user "odoo" can connect
        _, ctx = self.prepare(snapshot(self.dir, "db_user = odoo"), "stopped")
        self.assertEqual(ctx.databases, [])
        self.assertIn("odoo uses peer authentication", ctx.listing_error)
        self.assertFalse(ctx.agent_running)

    def test_peer_authentication_through_a_running_agent(self):
        via = {"databases": [{"name": "dev"}], "error": None, "activity": {}, "server_major": 16}
        _, ctx = self.prepare(snapshot(self.dir, "db_user = odoo"), "running",
                              _query_as_owner=mock.AsyncMock(return_value=via))
        self.assertEqual(ctx.databases, [{"name": "dev"}])
        self.assertEqual(ctx.server_major, 16)

    def test_agent_listing_failure_is_reported(self):
        _, ctx = self.prepare(snapshot(self.dir, "db_user = odoo"), "running",
                              _query_as_owner=mock.AsyncMock(side_effect=RuntimeError("socket closed")))
        self.assertEqual(ctx.databases, [])
        self.assertEqual(ctx.listing_error, "listing through the agent of odoo failed: socket closed")

    def test_password_connection_lists_without_the_agent(self):
        snap = snapshot(self.dir, "db_host = db.local\ndb_port = 5433\ndb_user = odoo17\ndb_password = s3cret")
        query = mock.AsyncMock()
        _, ctx = self.prepare(snap, "running", _query_as_owner=query)
        query.assert_not_called()
        self.assertEqual(ctx.databases, [{"name": "prod"}])


if __name__ == "__main__":
    unittest.main()
