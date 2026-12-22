# hermes-avatar-switch

Automatically swap **Hermes Agent** profile avatars based on live agent activity — read-only, zero dependencies, and compatible with **Conduit Desktop (v1.2.2+)** and **Conduit iOS (v2.8.0 / build 309+)** live picture revision checks (`GET /profiles/avatars`).

根據 **Hermes Agent** 嘅即時運行狀態自動切換 profile 頭像（支援 `state.db` 同 Crossnode Swarm `swarm.db` 唯讀偵測、零外部依賴）。

## How It Works

Each Hermes profile stores its active avatar at `<profile_home>/assets/avatar.<ext>` (Conduit checks `png`, `jpg`, `webp` in that order). `avatar_switch.py` reads each profile's `state.db` (and optionally `crossnode-swarm/swarm.db`) in **read-only (`mode=ro`)** mode, picks the highest-priority state, and atomically replaces the canonical `avatar.<ext>` file with a fresh `mtime` so Conduit re-reads it automatically.

| State | Priority | Condition |
|---|---:|---|
| `thinking` | 4 | Active turn lease, nothing written yet (latest message is `user` or empty `assistant`) |
| `working` | 3 | Active turn lease producing text/tools, or active Crossnode Swarm worker (`active_pid` alive, `working` within TTL, or recent `spawning`/`queued`) |
| `standby` | 2 | No active turn, last activity within `standby_ttl_sec` (default `3600`s) |
| `long_idle` | 1 | No active turn, last activity older than `standby_ttl_sec` |
| `daily` | 0 | No activity data / no `state.db` |

## Requirements

- Python 3.9+ (stdlib only, no `pip install` needed)
- Hermes Agent with one or more profiles under `~/.hermes`
- Conduit plugin (`conduit_push`) with `/profiles/avatars` revision support
- Conduit Desktop `v1.2.2+` and/or Conduit iOS `v2.8.0 (build 309+)`
- Optional: `ffmpeg` (only if using `examples/convert_frames.sh` to convert clips into animated WebP)

## Quick Start

1. Prepare your own avatar frames (this repository intentionally excludes custom artwork):

   ```text
   ~/.hermes/avatar_frames/
   ├── default/
   │   ├── daily.webp
   │   ├── standby.webp
   │   ├── thinking.webp
   │   ├── working.webp
   │   └── long_idle.webp
   └── my-bot/
       ├── daily.webp
       ├── standby.webp
       ├── working.webp
       └── long_idle.webp
   ```

   Tip: use `examples/convert_frames.sh input.webm output.webp` to convert clips to 256×256 animated WebP (15 fps).

2. Inspect detected profiles and states (read-only):

   ```bash
   python3 avatar_switch.py --status
   python3 avatar_switch.py --dry-run
   ```

3. Run once or start the watcher:

   ```bash
   python3 avatar_switch.py            # single pass
   python3 avatar_switch.py --watch 2  # poll every 2 seconds (flock-guarded)
   ```

4. Optional auto-start: copy `examples/crontab.example` into `crontab -e`, or use `examples/hermes-avatar-switch.service.example` as a systemd user unit.

   You can also run `./install.sh` to create `~/.hermes/avatar_frames` and `~/.hermes/avatar_switch.json` from `config.example.json` without overwriting existing files.

## Configuration

The script checks config paths in this order:
1. `--config /path/to/config.json`
2. `$HERMES_AVATAR_CONFIG`
3. `~/.hermes/avatar_switch.json` (or `$HERMES_HOME/avatar_switch.json`)
4. `./config.json` next to `avatar_switch.py`

All keys are optional. See [`config.example.json`](config.example.json):

- `hermes_home`: Defaults to `$HERMES_HOME` or `~/.hermes`
- `frames_dir`: Defaults to `$HERMES_AVATAR_FRAMES` or `<hermes_home>/avatar_frames`
- `profiles`: Optional explicit map `{ "profile_id": "/path/to/profile" }`. When omitted, `default` and `<hermes_home>/profiles/*` containing `state.db` or `assets/` are auto-discovered.
- `create_assets_dir`: Default `false` (only updates profiles whose `assets/` directory already exists).
- `standby_ttl_sec`: Default `3600` (1 hour).
- `swarm_enabled`: Default `true` (safely skips missing DBs or older schemas without a `profile` column).
- `fallback`: Fallback order when a profile is missing a specific state frame.

## 繁體中文簡介

- **唔包私人素材**：repo 只包含程式碼、設定範本、轉換腳本、測試同說明，請將自己嘅動畫幀放入 `~/.hermes/avatar_frames/<profile>/`。
- **唯讀安全**：對 `state.db` 同 `swarm.db` 一律用 `mode=ro` 開啟，絕不修改 Hermes 資料庫；切換頭像採用 `tmp` + `os.replace` 原子替換，避免讀到半個檔案。
- **跨平台彈性**：支援 `--config`、`--hermes-home`、`--frames-dir`、環境變數同自動偵測 profile，無寫死本機路徑。
- **自動重讀**：每次切換會更新 `avatar.<ext>` 嘅 `mtime`，配合 Conduit Desktop `v1.2.2+`／iOS `build 309+` 即時更新顯示。

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

[MIT](LICENSE)
