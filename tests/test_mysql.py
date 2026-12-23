"""Verify legacy migration and concurrent database transitions using a private server."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.exc import IntegrityError

from core.access import Credentials, Directory, derive, digest
from core.database import initialize, mysql_engine
from tests.mysql_fixture import isolated_mysql
from tools.migrate_sqlite import migrate


class Migration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.enterClassContext(isolated_mysql())
        cls.engine = mysql_engine()
        cls.addClassCleanup(cls.engine.dispose)
        initialize(cls.engine)
        directory = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.source = Path(directory) / "users.sqlite3"
        with closing(sqlite3.connect(cls.source)) as db, db:
            db.executescript("""
                CREATE TABLE users(username TEXT, salt BLOB, verifier BLOB, role TEXT,
                    groups_json TEXT,active INTEGER, revision INTEGER);
                CREATE TABLE sessions(id TEXT,username TEXT,expires INTEGER);
                CREATE TABLE workflows(id TEXT,owner TEXT,conv_id TEXT,message TEXT,status TEXT,
                    created REAL, updated REAL);
                CREATE TABLE workflow_steps(workflow_id TEXT,id TEXT,description TEXT,
                    dependencies TEXT,status TEXT,result TEXT);
                CREATE TABLE audit(ts REAL,actor TEXT,subject TEXT,changes TEXT);
                CREATE TABLE trace_events(trace_id TEXT,owner TEXT,ts REAL,payload TEXT);
                CREATE TABLE skill_versions(name TEXT,version TEXT,content_hash TEXT,owner TEXT,
                    path TEXT,loaded_at REAL);
                CREATE TABLE workflow_events(workflow_id TEXT,ts REAL,actor TEXT,action TEXT,detail TEXT);
                INSERT INTO workflows VALUES('job','Admin','chat','检查发票','ready',1,2);
                INSERT INTO workflow_steps VALUES('job','z','核对金额','[]','completed','"完成✅"');
                INSERT INTO workflow_steps VALUES('job','a','汇总','["z"]','pending','');
                INSERT INTO audit VALUES(1,'Admin','admin','{}');
                INSERT INTO trace_events VALUES('trace','Admin',1,'{"stage":"chat"}');
                INSERT INTO skill_versions VALUES('财务','1','hash','运营','file',1);
                INSERT INTO workflow_events VALUES('job',1,'Admin','created','ready');
            """)
            salt = os.urandom(16)
            verifier = derive("migration-test", salt)
            for name, role in [("Admin", "admin"), ("admin", "employee")]:
                db.execute(
                    "INSERT INTO users VALUES(?,?,?,?,?,1,2)", (name, salt, verifier, role, '["财务"]')
                )
            db.execute("INSERT INTO sessions VALUES(?,?,?)", (digest("example"), "Admin", 4102444800))

    def test_migration_roundtrip(self):
        with patch.dict(os.environ, OMNIDESK_AUTH_DB=str(self.source)):
            with self.assertRaisesRegex(RuntimeError, "旧账号库"):
                Directory(self.engine)
        with closing(sqlite3.connect(self.source)) as old, old:
            old.execute("INSERT INTO workflow_events VALUES('bad-id',2,'Admin','bad','')")
        with self.assertRaises(IntegrityError):
            migrate(self.source, self.engine)
        with self.engine.connect() as db:
            self.assertEqual(db.exec_driver_sql("SELECT count(*) FROM users").scalar_one(), 0)
        with closing(sqlite3.connect(self.source)) as old, old:
            old.execute("DELETE FROM workflow_events WHERE workflow_id='bad-id'")
        snapshot = self.source.read_bytes()
        counts = migrate(self.source, self.engine)
        self.assertEqual(len(counts), 8)
        self.assertEqual(self.source.read_bytes(), snapshot)
        with self.assertRaisesRegex(ValueError, "非空"):
            migrate(self.source, self.engine)
        directory = Directory(self.engine)
        actor = directory.resolve(digest("example"))
        self.assertEqual(actor.groups, ("财务",))
        self.assertEqual(actor.revision, 2)
        login = directory.login(Credentials(username="admin", password="migration-test"))
        self.assertEqual(directory.resolve(digest(login["access_token"])).role, "buyer")
        with self.engine.connect() as db:
            self.assertEqual(db.exec_driver_sql("SELECT COUNT(*) FROM workflow_steps").scalar(), 2)
        with self.engine.connect() as db:
            self.assertEqual(
                json.loads(db.exec_driver_sql("SELECT payload FROM trace_events").scalar_one())["stage"],
                "chat",
            )
