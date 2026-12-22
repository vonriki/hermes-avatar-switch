#!/usr/bin/env python3
"""Switch Hermes Agent profile avatars based on live agent activity.

Reads each profile's ``state.db`` (and optionally Crossnode Swarm's
``swarm.db``) in read-only mode, computes the highest-priority state, and
atomically swaps ``<profile_home>/assets/avatar.webp`` so Conduit Desktop
(v1.2.2+) and Conduit iOS (v2.8.0 / build 309+) automatically re-read the
updated picture via ``GET /profiles/avatars`` revision checks.

States (priority: thinking > working > standby > long_idle > daily):
  thinking  - active turn lease with no output written yet
  working   - active turn lease producing output/tools, or active swarm worker
  standby   - no active turn, last activity within ``standby_ttl_sec`` (1h)
  long_idle - no active turn, last activity older than ``standby_ttl_sec``
  daily     - no activity data / no ``state.db``

Zero external dependencies (Python 3.9+ stdlib only).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
import time
import glob
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

__version__ = "1.0.0"

PRIORITY: Dict[str, int] = {
    "daily": 0,
    "long_idle": 1,
    "standby": 2,
    "working": 3,
    "thinking": 4,
}

DEFAULT_FALLBACK: Dict[str, List[str]] = {
    "thinking": ["working", "standby", "daily"],
    "working": ["standby", "daily"],
    "standby": ["daily"],
    "long_idle": ["standby", "daily"],
}

DEFAULT_CONFIG: Dict[str, Any] = {
    "hermes_home": None,
    "frames_dir": None,
    "profiles": None,
    "auto_discover_profiles": True,
    "create_assets_dir": False,
    "interval_sec": 2.0,
    "standby_ttl_sec": 3600,
    "swarm_enabled": True,
    "swarm_db_globs": None,
    "swarm_working_stale_sec": 900,
    "swarm_queued_stale_sec": 300,
    "fallback": DEFAULT_FALLBACK,
    "state_file": None,
    "lock_file": None,
    "extensions": [".webp", ".png", ".jpg"],
}


def _sec(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num / 1000.0 if num > 1e12 else num


def _pick_state(a: str, b: str) -> str:
    return a if PRIORITY.get(a, 0) >= PRIORITY.get(b, 0) else b


def _pid_alive(pid: Any) -> bool:
    if not pid:
        return False
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        os.kill(p, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _expand(path: str) -> str:
    return os.path.abspath(os.path.expandvars(os.path.expanduser(path)))


def load_config(config_path: Optional[str] = None) -> Dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg["fallback"] = {k: list(v) for k, v in DEFAULT_FALLBACK.items()}

    candidates: List[str] = []
    if config_path:
        candidates.append(config_path)
    elif os.environ.get("HERMES_AVATAR_CONFIG"):
        candidates.append(os.environ["HERMES_AVATAR_CONFIG"])
    else:
        hermes_home_guess = os.environ.get("HERMES_HOME") or "~/.hermes"
        candidates.append(os.path.join(hermes_home_guess, "avatar_switch.json"))
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json"))

    loaded_from: Optional[str] = None
    for cand in candidates:
        p = _expand(cand)
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as fh:
                user_cfg = json.load(fh)
            if not isinstance(user_cfg, dict):
                raise ValueError(f"Config file must be a JSON object: {p}")
            cfg.update(user_cfg)
            loaded_from = p
            break

    # Resolve core paths: config > env > default
    explicit_home = cfg.get("hermes_home")
    hermes_home = explicit_home or os.environ.get("HERMES_HOME") or "~/.hermes"
    hermes_home = _expand(str(hermes_home))
    # Inside a Hermes profile session, HERMES_HOME may point at <root>/profiles/<name>.
    # Lift back to <root> so multi-profile auto-discovery still finds default and siblings.
    if not explicit_home and os.path.basename(os.path.dirname(hermes_home)) == "profiles":
        hermes_home = os.path.dirname(os.path.dirname(hermes_home))
    cfg["hermes_home"] = hermes_home

    frames_dir = (
        cfg.get("frames_dir")
        or os.environ.get("HERMES_AVATAR_FRAMES")
        or os.path.join(cfg["hermes_home"], "avatar_frames")
    )
    cfg["frames_dir"] = _expand(str(frames_dir))

    cfg["state_file"] = _expand(
        str(cfg.get("state_file") or os.path.join(cfg["frames_dir"], ".current.json"))
    )
    cfg["lock_file"] = _expand(
        str(cfg.get("lock_file") or os.path.join(cfg["frames_dir"], ".switch.lock"))
    )

    if not cfg.get("swarm_db_globs"):
        cfg["swarm_db_globs"] = [
            os.path.join(cfg["hermes_home"], "plugin-data", "crossnode-swarm", "swarm.db"),
            os.path.join(cfg["hermes_home"], "profiles", "*", "plugin-data", "crossnode-swarm", "swarm.db"),
        ]
    else:
        cfg["swarm_db_globs"] = [_expand(str(g)) for g in cfg["swarm_db_globs"]]

    cfg["_config_path"] = loaded_from
    return cfg


def discover_profiles(cfg: Dict[str, Any]) -> Dict[str, str]:
    """Return mapping of ``profile_id -> profile_home``."""
    explicit = cfg.get("profiles")
    if isinstance(explicit, dict) and explicit:
        return {str(pid).strip(): _expand(str(home)) for pid, home in explicit.items() if str(pid).strip()}

    if not cfg.get("auto_discover_profiles", True):
        return {}

    hermes_home = cfg["hermes_home"]
    profiles: Dict[str, str] = {}

    if os.path.isdir(hermes_home):
        if os.path.isfile(os.path.join(hermes_home, "state.db")) or os.path.isdir(os.path.join(hermes_home, "assets")):
            profiles["default"] = hermes_home

    profiles_root = os.path.join(hermes_home, "profiles")
    if os.path.isdir(profiles_root):
        for entry in sorted(os.listdir(profiles_root)):
            if entry.startswith("."):
                continue
            home = os.path.join(profiles_root, entry)
            if not os.path.isdir(home):
                continue
            if os.path.isfile(os.path.join(home, "state.db")) or os.path.isdir(os.path.join(home, "assets")):
                profiles[entry] = home

    return profiles


def _swarm_db_paths(globs_list: Iterable[str]) -> List[str]:
    paths: List[str] = []
    seen = set()
    for pattern in globs_list:
        for p in sorted(glob.glob(pattern)):
            if p not in seen and os.path.isfile(p):
                seen.add(p)
                paths.append(p)
    return paths


def get_swarm_states(
    profiles: Dict[str, str],
    db_paths: Optional[Iterable[str]] = None,
    *,
    now: Optional[float] = None,
    standby_ttl_sec: float = 3600,
    working_stale_sec: float = 900,
    queued_stale_sec: float = 300,
) -> Dict[str, str]:
    """Read crossnode-swarm DBs (mode=ro) and return highest-priority state per profile."""
    if db_paths is None:
        return {}
    if now is None:
        now = time.time()

    states: Dict[str, str] = {}
    for db in db_paths:
        if not db or not os.path.isfile(db):
            continue
        con: Optional[sqlite3.Connection] = None
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            cols = {row[1] for row in con.execute("PRAGMA table_info(swarm_members)")}
            if "profile" not in cols:
                continue  # old schema without profile column: skip safely
            rows = con.execute(
                "SELECT profile, member_state, runtime_state, active_pid, last_activity_ms "
                "FROM swarm_members WHERE profile IS NOT NULL AND profile != ''"
            ).fetchall()
            for profile, member_state, runtime_state, active_pid, last_activity_ms in rows:
                pid = str(profile or "").strip()
                if pid not in profiles:
                    continue
                la = _sec(last_activity_ms)
                cand = "daily"
                if _pid_alive(active_pid):
                    cand = "working"
                elif member_state == "working" and (la is None or now - la < working_stale_sec):
                    cand = "working"
                elif member_state in ("spawning", "queued") and la is not None and now - la < queued_stale_sec:
                    cand = "working"
                elif runtime_state in ("active", "reconnecting") and la is not None and now - la < queued_stale_sec:
                    cand = "working"
                elif la is not None:
                    cand = "standby" if now - la < standby_ttl_sec else "long_idle"
                states[pid] = _pick_state(states.get(pid, "daily"), cand)
        except (sqlite3.Error, OSError):
            continue
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    return states


def _looks_thinking(con: sqlite3.Connection, conv_id: str) -> bool:
    """When a turn lease is held, has the turn produced any output yet?"""
    try:
        row = con.execute(
            "SELECT role, content, tool_calls FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
    except sqlite3.Error:
        return False
    if row is None:
        return True
    role, content, tool_calls = row
    if role == "user":
        return True
    if role == "assistant" and not tool_calls and not (content or "").strip():
        return True
    return False


def get_profile_state(
    home: str,
    *,
    now: Optional[float] = None,
    standby_ttl_sec: float = 3600,
) -> str:
    db = os.path.join(home, "state.db")
    if not os.path.isfile(db):
        return "daily"
    if now is None:
        now = time.time()
    con: Optional[sqlite3.Connection] = None
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        active = [
            conv
            for conv, exp in con.execute(
                "SELECT conversation_id, expires_at FROM session_turn_leases"
            )
            if (exp_s := _sec(exp)) is not None and exp_s > now
        ]
        if active:
            for conv in active:
                if _looks_thinking(con, conv):
                    return "thinking"
            return "working"
        try:
            row = con.execute("SELECT max(last_activity_at) FROM sessions").fetchone()
            la = _sec(row[0]) if row else None
            if la is not None:
                return "standby" if now - la < standby_ttl_sec else "long_idle"
        except sqlite3.Error:
            pass
    except sqlite3.Error:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except sqlite3.Error:
                pass
    return "daily"


def resolve_frame(
    frames_dir: str,
    profile_id: str,
    state: str,
    fallback: Dict[str, List[str]],
    extensions: Iterable[str] = (".webp", ".png", ".jpg"),
) -> Tuple[Optional[str], str]:
    candidates = [state] + list(fallback.get(state, ()))
    seen = set()
    for st in candidates:
        if st in seen:
            continue
        seen.add(st)
        for ext in extensions:
            ext_norm = ext if ext.startswith(".") else f".{ext}"
            p = os.path.join(frames_dir, profile_id, f"{st}{ext_norm}")
            if os.path.isfile(p):
                return (p, st)
    return (None, state)


def compute_states(cfg: Dict[str, Any], *, now: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
    """Compute effective state and frame path for every configured/discovered profile."""
    if now is None:
        now = time.time()
    profiles = discover_profiles(cfg)
    standby_ttl = float(cfg.get("standby_ttl_sec", 3600))
    swarm_states: Dict[str, str] = {}
    if cfg.get("swarm_enabled", True):
        db_paths = _swarm_db_paths(cfg.get("swarm_db_globs", ()))
        swarm_states = get_swarm_states(
            profiles,
            db_paths,
            now=now,
            standby_ttl_sec=standby_ttl,
            working_stale_sec=float(cfg.get("swarm_working_stale_sec", 900)),
            queued_stale_sec=float(cfg.get("swarm_queued_stale_sec", 300)),
        )

    fallback = cfg.get("fallback", DEFAULT_FALLBACK)
    exts = cfg.get("extensions", (".webp", ".png", ".jpg"))
    frames_dir = cfg["frames_dir"]

    result: Dict[str, Dict[str, Any]] = {}
    for pid, home in profiles.items():
        local_st = get_profile_state(home, now=now, standby_ttl_sec=standby_ttl)
        swarm_st = swarm_states.get(pid, "daily")
        merged = _pick_state(local_st, swarm_st)
        src, eff = resolve_frame(frames_dir, pid, merged, fallback, exts)
        result[pid] = {
            "home": home,
            "local_state": local_st,
            "swarm_state": swarm_st,
            "state": merged,
            "effective_state": eff,
            "frame": src,
        }
    return result


def _load_json_dict(path: str) -> Dict[str, str]:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def _write_json_atomic(path: str, data: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


def switch_once(cfg: Dict[str, Any], *, dry_run: bool = False) -> List[str]:
    state_file = cfg["state_file"]
    cur = _load_json_dict(state_file)
    states = compute_states(cfg)
    changed: List[str] = []
    dirty = False
    create_assets = bool(cfg.get("create_assets_dir", False))

    for pid, info in states.items():
        eff = info["effective_state"]
        src = info["frame"]
        if cur.get(pid) == eff:
            continue
        if not src:
            continue
        assets = os.path.join(info["home"], "assets")
        if not os.path.isdir(assets):
            if create_assets and not dry_run:
                os.makedirs(assets, exist_ok=True)
            else:
                continue

        ext = Path(src).suffix.lower()
        if ext not in (".webp", ".png", ".jpg"):
            continue
        dst = os.path.join(assets, f"avatar{ext}")

        if dry_run:
            changed.append(f"{pid}->{eff} ({src} -> {dst})")
            continue

        # Keep one canonical avatar.<ext> file per profile (Conduit reads png, jpg, webp in that order)
        for other_ext in (".png", ".jpg", ".webp"):
            old = os.path.join(assets, f"avatar{other_ext}")
            if os.path.exists(old) and old != dst:
                os.remove(old)

        tmp = f"{dst}.switching"
        shutil.copyfile(src, tmp)  # fresh mtime drives Conduit's /profiles/avatars revision check
        os.replace(tmp, dst)
        changed.append(f"{pid}->{eff}")
        cur[pid] = eff
        dirty = True

    if dirty and not dry_run:
        _write_json_atomic(state_file, cur)

    if changed:
        prefix = "dry-run:" if dry_run else "switched:"
        print(time.strftime("%F %T"), prefix, ", ".join(changed), flush=True)

    return changed


def _guarded(lock_path: str, fn) -> None:
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as lockf:
        if fcntl is not None:
            try:
                fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return  # another switch instance is currently running
        try:
            fn()
        finally:
            if fcntl is not None:
                fcntl.flock(lockf, fcntl.LOCK_UN)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="avatar_switch",
        description="Switch Hermes Agent profile avatars based on live activity (state.db + crossnode-swarm).",
    )
    parser.add_argument("-c", "--config", help="Path to JSON config file")
    parser.add_argument("--hermes-home", help="Override HERMES_HOME (default: ~/.hermes)")
    parser.add_argument("--frames-dir", help="Override frames directory (default: <hermes_home>/avatar_frames)")
    parser.add_argument(
        "--watch",
        nargs="?",
        const=2.0,
        type=float,
        metavar="SECONDS",
        help="Run continuously, polling every SECONDS (default: 2.0)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print planned switches without writing files")
    parser.add_argument("--status", action="store_true", help="Print current computed state per profile as JSON")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(args.config)
    if args.hermes_home:
        cfg["hermes_home"] = _expand(args.hermes_home)
    if args.frames_dir:
        cfg["frames_dir"] = _expand(args.frames_dir)
        cfg["state_file"] = os.path.join(cfg["frames_dir"], ".current.json")
        cfg["lock_file"] = os.path.join(cfg["frames_dir"], ".switch.lock")

    if args.status:
        print(json.dumps(compute_states(cfg), indent=2, sort_keys=True))
        return 0

    lock_file = cfg["lock_file"]
    if args.watch is not None:
        interval = max(0.5, float(args.watch))
        print(time.strftime("%F %T"), f"watcher started (every {interval}s)", flush=True)
        try:
            while True:
                _guarded(lock_file, lambda: switch_once(cfg, dry_run=args.dry_run))
                time.sleep(interval)
        except KeyboardInterrupt:
            print(time.strftime("%F %T"), "watcher stopped", flush=True)
            return 0
    else:
        _guarded(lock_file, lambda: switch_once(cfg, dry_run=args.dry_run))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
