import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import avatar_switch as mod  # noqa: E402


def _make_state_db(path: Path, *, leases=(), messages=(), last_activity=None):
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE session_turn_leases (conversation_id TEXT, expires_at REAL)")
    con.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT, tool_calls TEXT)"
    )
    con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, last_activity_at REAL)")
    con.executemany("INSERT INTO session_turn_leases VALUES (?, ?)", leases)
    con.executemany("INSERT INTO messages (session_id, role, content, tool_calls) VALUES (?, ?, ?, ?)", messages)
    if last_activity is not None:
        con.execute("INSERT INTO sessions VALUES ('s1', ?)", (last_activity,))
    con.commit()
    con.close()


def _make_swarm_db(path: Path, rows=(), with_profile_col=True):
    con = sqlite3.connect(str(path))
    if with_profile_col:
        con.execute(
            "CREATE TABLE swarm_members (profile TEXT, member_state TEXT, runtime_state TEXT, active_pid INTEGER, last_activity_ms INTEGER)"
        )
        con.executemany("INSERT INTO swarm_members VALUES (?, ?, ?, ?, ?)", rows)
    else:
        con.execute("CREATE TABLE swarm_members (member_state TEXT, runtime_state TEXT)")
    con.commit()
    con.close()


class TestAvatarSwitch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.hermes = self.root / ".hermes"
        self.frames = self.hermes / "avatar_frames"
        (self.hermes / "assets").mkdir(parents=True)
        (self.hermes / "profiles" / "botA" / "assets").mkdir(parents=True)
        (self.frames / "default").mkdir(parents=True)
        (self.frames / "botA").mkdir(parents=True)
        for st in ("daily", "standby", "working", "thinking", "long_idle"):
            (self.frames / "default" / f"{st}.webp").write_bytes(f"default-{st}".encode())
        for st in ("daily", "standby", "working", "long_idle"):
            (self.frames / "botA" / f"{st}.webp").write_bytes(f"botA-{st}".encode())

    def tearDown(self):
        self.tmp.cleanup()

    def _cfg(self, **overrides):
        cfg = mod.load_config(str(self.root / "nonexistent.json"))
        cfg["hermes_home"] = str(self.hermes)
        cfg["frames_dir"] = str(self.frames)
        cfg["state_file"] = str(self.frames / ".current.json")
        cfg["lock_file"] = str(self.frames / ".switch.lock")
        cfg["swarm_db_globs"] = [
            str(self.hermes / "plugin-data" / "crossnode-swarm" / "swarm.db"),
            str(self.hermes / "profiles" / "*" / "plugin-data" / "crossnode-swarm" / "swarm.db"),
        ]
        cfg.update(overrides)
        return cfg

    def test_hermes_home_env_profile_dir_lifts_to_root(self):
        old_env = os.environ.get("HERMES_HOME")
        os.environ["HERMES_HOME"] = str(self.hermes / "profiles" / "botA")
        try:
            cfg = mod.load_config(str(self.root / "nonexistent.json"))
            self.assertEqual(cfg["hermes_home"], str(self.hermes))
            self.assertEqual(set(mod.discover_profiles(cfg).keys()), {"default", "botA"})
        finally:
            if old_env is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = old_env

    def test_discover_profiles(self):
        cfg = self._cfg()
        found = mod.discover_profiles(cfg)
        self.assertEqual(set(found.keys()), {"default", "botA"})

    def test_profile_states(self):
        now = time.time()
        _make_state_db(
            self.hermes / "state.db",
            leases=[("c1", now + 60)],
            messages=[("c1", "user", "hi", None)],
        )
        self.assertEqual(mod.get_profile_state(str(self.hermes), now=now), "thinking")

        _make_state_db(
            self.hermes / "profiles" / "botA" / "state.db",
            leases=[("c2", now + 60)],
            messages=[("c2", "assistant", "working...", None)],
        )
        self.assertEqual(mod.get_profile_state(str(self.hermes / "profiles" / "botA"), now=now), "working")

    def test_standby_and_long_idle(self):
        now = time.time()
        _make_state_db(self.hermes / "state.db", last_activity=now - 120)
        self.assertEqual(mod.get_profile_state(str(self.hermes), now=now), "standby")
        _make_state_db(self.hermes / "profiles" / "botA" / "state.db", last_activity=now - 7200)
        self.assertEqual(mod.get_profile_state(str(self.hermes / "profiles" / "botA"), now=now), "long_idle")

    def test_swarm_merge_and_old_schema_skip(self):
        now = time.time()
        _make_state_db(self.hermes / "state.db", last_activity=now - 7200)
        _make_state_db(self.hermes / "profiles" / "botA" / "state.db", last_activity=now - 7200)

        old_db = self.hermes / "plugin-data" / "crossnode-swarm" / "swarm.db"
        old_db.parent.mkdir(parents=True)
        _make_swarm_db(old_db, with_profile_col=False)

        new_db = self.hermes / "profiles" / "botA" / "plugin-data" / "crossnode-swarm" / "swarm.db"
        new_db.parent.mkdir(parents=True)
        _make_swarm_db(
            new_db,
            rows=[
                ("botA", "working", "active", None, int(now * 1000)),
                ("default", "waiting", "warm", None, int((now - 60) * 1000)),
            ],
        )

        cfg = self._cfg()
        states = mod.compute_states(cfg, now=now)
        self.assertEqual(states["botA"]["effective_state"], "working")
        self.assertEqual(states["default"]["effective_state"], "standby")

    def test_switch_atomic_and_replaces_other_ext(self):
        now = time.time()
        _make_state_db(
            self.hermes / "state.db",
            leases=[("c1", now + 60)],
            messages=[("c1", "user", "hi", None)],
        )
        old_png = self.hermes / "assets" / "avatar.png"
        old_png.write_bytes(b"old-png")

        cfg = self._cfg()
        changed = mod.switch_once(cfg)
        self.assertIn("default->thinking", changed)
        self.assertFalse(old_png.exists())
        dst = self.hermes / "assets" / "avatar.webp"
        self.assertEqual(dst.read_bytes(), b"default-thinking")

        # Running again with no state change does nothing
        self.assertEqual(mod.switch_once(cfg), [])

        cur = json.loads((self.frames / ".current.json").read_text())
        self.assertEqual(cur["default"], "thinking")


if __name__ == "__main__":
    unittest.main()
