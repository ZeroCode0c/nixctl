# nixctl — specification (phase 1)

This file is the **contract** between the parts of nixctl. The engine, the
privileged helper, the Noctalia plugin and the dotfile adapter are written in
parallel by different people/agents. Anything another part depends on is fixed
here. If you need to change the contract, write the change here first and say
so in your report; never change it silently.

## 1. What nixctl is

A system manager for NixOS machines configured from one Git flake. One engine
(`nixctl`, Python stdlib only, Python ≥ 3.11) computes the state and the plan,
runs actions and records their results. Every interface is a thin client of
the engine's JSON:

| Interface | Phase | How it talks to the engine |
|---|---|---|
| Noctalia plugin (bar widget, panel, control-center tile, background service) | 1 | `runAsync({argv})` for `--json` commands, `runStream("nixctl watch …")` for live runs |
| TUI (replaces the `NIX` fzf menu) | 2 | same CLI |
| Web UI on the tailnet (`nixctl serve`) | 3 | same JSON over HTTP |
| Other machines (`--on <host>` over SSH/Tailscale) | 3 | `ssh host nixctl … --json` |

Design rules:

- **Engine first.** No interface computes state or decides anything itself.
- **Unprivileged by default.** Building, Git and Home Manager run as the user.
  Only switching the system profile, garbage collection and store optimisation
  need root, and they go through the helper (section 8).
- **Runs survive the UI.** Long actions run in a transient `systemd --user`
  unit, never as a child of Noctalia (a plugin reload kills its children).
- **One run at a time** per machine, enforced by a lock.
- **Never by surprise:** publishing, discarding edits, resolving divergence,
  deleting generations and updating flake inputs need an explicit request.
- **Machine output is English and stable** (`code` fields). Human text is
  localized (`message`/`label` fields), en + es, following shipshape i18n.

## 2. Repository layout and ownership

Each path has exactly one owner during phase 1. Do not edit files you do not
own; if you need something from another part, use the contract or ask.

| Path | Owner |
|---|---|
| `docs/SPEC.md`, `nixctl_lib/{__init__,common,cli,i18n}.py`, `flake.nix`, `pyproject.toml`, `bin/`, `tests/fixtures/`, `tests/conftest.py` | **core** (lead) |
| `nixctl_lib/{git,system,status,stats}.py`, `nixctl_lib/i18n/*/state.json`, `tests/test_state_*.py` | **A — state** |
| `nixctl_lib/{plan,runs,actions,helper}.py`, `nixctl_lib/i18n/*/actions.json`, `nix/nixos.nix`, `tests/test_actions_*.py` | **B — actions** |
| `plugin/nixctl/**`, `nix/home.nix`, `tools/fake-nixctl`, `tests/test_plugin_*.py` | **C — Noctalia** |
| `nixctl_lib/dots.py`, `nixctl_lib/i18n/*/dots.json`, `tests/test_dots_*.py`, and in the config repo `scripts/nix-dots.py`, `modules/home/dots.nix`, `flake.nix` (`configurationRevision` only) | **D — dotfiles** |

Nobody commits. The lead reviews and commits.

## 3. Shared library (`nixctl_lib/common.py`, owned by core)

Use these instead of re-implementing them:

- `paths()` → `Paths(config_dir, state_dir, runs_dir, cache_dir)`; creates
  `$XDG_STATE_HOME/nixctl` (mode 0700) on demand.
- `load_config()` → `Config(repo: Path, host: str|None, remote_timeout: int,
  dots_command: list[str]|None, home_attr: str)`. Sources, first wins:
  `NIXCTL_REPO` / `NIX_MENU_REPO` env → `config.toml` → defaults. Host:
  `NIXCTL_HOST` → `config.toml` `host` → legacy `~/.config/nix-menu/host`.
- `save_config(**values)` writes `config.toml` atomically.
- `run(argv, *, cwd=None, timeout=None, check=False, env=None)` →
  `Result(code, stdout, stderr, timed_out)`. Never uses a shell.
- `emit(obj)` prints one JSON document (UTF-8, no ASCII escaping) and a newline.
- `now()` → ISO-8601 UTC string with `Z`.
- `Lock(name)` context manager: `fcntl.flock` on `state_dir/<name>.lock`;
  `Lock(name).try_acquire()` → bool, non-blocking.
- `t(key, **vars)` → localized message (see `i18n.py`). Catalog keys are
  namespaced by owner: `state.*`, `actions.*`, `dots.*`, `core.*`.
- `NixctlError(code, message)`: raise it for expected failures; the CLI turns
  it into `{"schema":1,"error":{"code","message"}}` on stdout with exit code 2.

Every `--json` document has `"schema": 1` at the top level.

## 4. CLI

`nixctl [--lang CODE] <command> …`. Without `--json` the commands print a
short human summary (localized). Exit codes: 0 ok, 1 the thing reported a
problem (e.g. plan has blockers), 2 error.

| Command | Owner | Result |
|---|---|---|
| `status [--json] [--fetch\|--no-fetch]` | A | §5 status document. Default `--no-fetch` (uses the last fetched remote ref; `remote.checked_at` says when). `--fetch` does `git fetch` with `remote_timeout`. Must return in < 2 s with `--no-fetch`. |
| `stats [--json] [--refresh]` | A | §6 stats document. Never blocks on slow measurements; `--refresh` measures the store and appends history (meant for a timer / after gc). |
| `hosts [--json]` | A | `{"schema":1,"hosts":["desktop",…],"current":"desktop","hostname":"desktop"}` |
| `host set <NAME>` | A | saves `host` in config.toml (validated against `hosts`) |
| `generations [--json] [--profile system\|home]` | A | `{"schema":1,"profile":"system","items":[Generation…]}` (§6) |
| `plan <goal> [--json] [--host H]` | B | §7 plan document |
| `run <goal> [--json] [--host H] [--yes] [--decide ID=OPTION]…` | B | starts a run (§9), prints `{"schema":1,"id":…,"unit":…}` |
| `report ID [--copy] [--json]` | B | the run as plain text: header, steps and every log line (works while it runs too). `--copy` puts it on the clipboard with wl-copy and prints `{"copied":true,"lines","bytes"}` with `--json`. The plugin uses `--copy`: a plugin call has 25 ms of CPU and its command output is capped at 1 MiB (keeping the start), so a log never goes through it |
| `watch [ID\|--current] [--from N]` | B | prints the run's events (§9) as NDJSON, follows until `end`; with `--current` and no run, prints one `{"type":"idle"}` line and exits 0 |
| `runs [--json] [--limit N]` | B | `{"schema":1,"items":[RunSummary…]}` newest first |
| `cancel <ID>` | B | stops the run's unit; the run ends with `code:"cancelled"` |
| `dots [--json]` | D | §10 dots document (same as `status.dots`) |
| `lang [CODE\|--reset]` | core | shipshape language command |

Goals: `update` (receive + apply system; the self-correcting path),
`receive`, `apply` (system), `apply-home`, `publish`, `rollback`,
`gc` (`--older-than 14d` default from config), `optimise`, `flake-update`.

## 5. Status document (`nixctl status --json`)

```json
{
  "schema": 1,
  "version": "0.1.0",
  "generated_at": "2026-12-15T20:00:00Z",
  "machine": {"hostname": "desktop", "host": "desktop", "host_source": "config|legacy|hostname|none"},
  "repo": {
    "path": "/home/u/nixos-config",
    "branch": "main",
    "head": {"sha": "c6697d2…", "short": "c6697d2", "subject": "…", "date": "…"},
    "dirty": false,
    "changes": [{"path": "flake.nix", "status": "M"}],
    "remote": {
      "name": "origin", "ref": "refs/heads/main",
      "state": "ok|unknown|none",
      "checked_at": "…|null", "error": null,
      "ahead": 0, "behind": 2,
      "incoming": [{"sha": "…", "short": "…", "subject": "…", "author": "…", "date": "…"}]
    }
  },
  "system": {
    "generation": 412, "store_path": "/nix/store/…-nixos-system-desktop-…",
    "nixos_version": "26.11.…", "kernel": "7.3.5-zen1",
    "revision": "c6697d2…|null", "revision_dirty": false,
    "matches_head": true, "booted_differs": false
  },
  "home": {"generation": 210, "store_path": "…|null"},
  "dots": { "…": "§10 dots document without schema" },
  "run": null,
  "last_run": null,
  "health": {"failed_units": [], "failed_user_units": [], "level": "ok|warn|error"},
  "summary": {"level": "ok|info|warn|error", "code": "…", "message": "localized", "badge": 2}
}
```

- `system.revision` comes from `nixos-version --configuration-revision`
  (the config repo sets `system.configurationRevision`, owner D). A
  `-dirty` suffix sets `revision_dirty`. `matches_head` is `revision == head.sha`
  (false when unknown).
- `run`/`last_run` are RunSummary objects (§9) read from the runs directory;
  `run` is non-null only while the run's unit is active.
- `summary.code`, highest priority first: `running`, `failed` (last run
  failed and nothing succeeded since), `dots_conflict`, `diverged`, `behind`,
  `dirty`, `dots_review`, `not_applied` (head ≠ system revision), `ahead`,
  `offline` (remote unknown), `up_to_date`. Levels: running→info,
  failed/dots_conflict/diverged→error, behind/dirty/dots_review/not_applied→warn,
  ahead/offline→info, up_to_date→ok. `badge` = `behind` when > 0, else null.
- Any section that cannot be computed keeps its keys with `null` values and
  adds `"error": "…"` instead of failing the whole document.

## 6. Stats document (`nixctl stats --json`)

```json
{
  "schema": 1,
  "disks": [{"mount": "/", "source": "/dev/nvme0n1p2", "size": 0, "used": 0, "free": 0}],
  "store": {"bytes": 0, "paths": 0, "measured_at": "…|null", "stale": true},
  "generations": {
    "system": [{"number": 412, "date": "…", "current": true, "booted": true,
                "store_path": "…", "nixos_version": "…", "revision": "…|null",
                "closure_bytes": 0}],
    "home": []
  },
  "gc_roots": 0,
  "history": {
    "store": [{"t": "…", "bytes": 0}],
    "runs": [{"id": "…", "goal": "apply", "ok": true, "started_at": "…", "duration_s": 0}]
  }
}
```

- `disks`: `statvfs` of `/`, `/nix` (if a different filesystem) and `/home`
  (if different); instant.
- `store`: last cached measurement (`cache_dir/store.json`); `stale` when
  older than 24 h. `--refresh` measures (any correct method; it may take
  minutes) and appends to `state_dir/store-history.ndjson` (keep 365 entries).
- `closure_bytes` is cached by store path (closures are immutable);
  missing values are `null` and filled by `--refresh`.
- `history.runs` comes from the runs directory (§9), newest 50.

## 7. Plan document (`nixctl plan <goal> --json`)

```json
{
  "schema": 1, "goal": "update", "host": "desktop", "ok": false,
  "blockers": [{"code": "dirty_tree", "message": "…", "paths": ["…"],
                "resolutions": ["commit", "review_dots", "open_terminal"]}],
  "decisions": [{"id": "dots_local", "message": "…", "paths": ["…"],
                 "options": ["keep", "import"], "default": "keep"}],
  "steps": [
    {"id": "fetch", "kind": "fetch", "label": "…"},
    {"id": "receive", "kind": "fast_forward", "label": "…", "from": "a1", "to": "b2"},
    {"id": "reload", "kind": "reload", "label": "…"},
    {"id": "dots", "kind": "dots_sync", "label": "…"},
    {"id": "build", "kind": "build", "label": "…", "target": "system"},
    {"id": "switch", "kind": "switch", "label": "…", "privileged": true},
    {"id": "verify", "kind": "verify", "label": "…"}
  ],
  "warnings": [{"code": "offline", "message": "…"}]
}
```

`ok` is `blockers == []`. A run refuses to start when the plan has blockers
or when a decision has no `--decide` value and no default. Self-correction
rules for `update` (from the config repo's `docs/NIX.es.md`):

1. Diagnose before importing or building (status with `--fetch`).
2. If only incoming commits are missing, the tree is clean and a
   fast-forward is possible: receive, then **reload** (re-run the plan with
   the received code) before touching dotfiles. Never import local dotfiles
   while behind the remote.
3. Dotfiles: unchanged-locally → accept incoming; changed only locally →
   keep (decision `dots_local`: keep | import); changed on both sides, missing
   baseline, or file/directory clash → blocker `dots_conflict` with the paths.
4. Diverged branches → blocker `diverged`. Offline → warning `offline`; local
   apply still allowed, but never claim "up to date".
5. Build before switching; verify after (new failed units compared with
   before); on failure the previous generation stays active and the end event
   says `rollback_available`.
6. `update` never runs `nix flake update`.

## 8. Privileged helper (owner B)

`nixctl-helper` runs as root through **polkit** (`pkexec`, prompt by
hyprpolkitagent, `auth_admin_keep`). The NixOS module `nix/nixos.nix`
(`nixosModules.default`, option `programs.nixctl.enable`) installs it and the
polkit policy/rule. It accepts only:

| Helper call | Does |
|---|---|
| `switch <store-path>` / `boot <store-path>` | validates the path, `nix-env -p /nix/var/nix/profiles/system --set <path>`, then `<path>/bin/switch-to-configuration switch\|boot` |
| `rollback` | switches to the previous system generation |
| `gc <days>` | `nix-collect-garbage --delete-older-than <days>d` (integer 1–3650) |
| `optimise` | `nix-store --optimise` |

Validation: canonical path directly under `/nix/store/`, valid store path
(`nix-store --check-validity`), contains `bin/switch-to-configuration` and
`nixos-version`. Anything else exits 64 without doing anything. Output goes
to stdout/stderr so the run log captures it. Building always happens as the
user before calling the helper.

## 9. Runs and events (owner B)

A run is one goal execution. `nixctl run` writes
`runs_dir/<id>.json` (RunSummary) and starts
`systemd-run --user --unit nixctl-run-<id> --collect --property=Type=exec nixctl _exec <id>`,
which holds `Lock("run")` for its whole duration. `<id>` is
`YYYYmmdd-HHMMSS-<goal>`.

RunSummary:
`{"id","goal","host","state":"queued|running|ok|failed|cancelled|blocked","started_at","ended_at|null","duration_s|null","step":"…|null","code":"…|null","message":"…|null","rollback_available":false}`

Events: `runs_dir/<id>.ndjson`, one JSON object per line, append-only:

```json
{"t":"…","type":"start","id":"…","goal":"update","host":"desktop","plan":{…}}
{"t":"…","type":"step","step":"build","state":"running|ok|failed|skipped","message":"…"}
{"t":"…","type":"log","step":"build","stream":"stdout|stderr","line":"…"}
{"t":"…","type":"progress","step":"build","done":12,"total":40}
{"t":"…","type":"end","ok":true,"code":"ok|failed|cancelled|blocked","message":"…","rollback_available":false}
```

`watch` prints the file from line `--from` (default 0) and follows it until an
`end` event (or the unit is gone: then it appends a synthetic
`end` with `code:"failed"` and message `actions.unit_vanished`). Keep 100 runs.

## 10. Dotfiles (owner D)

`nixctl` never edits dotfiles itself; it calls the configured
`dots_command` (default `["nix-dots"]`, absent → `state:"unsupported"`).
The config repo's `nix-dots` gains two non-interactive subcommands:

- `nix-dots status --json` → read-only:
  `{"schema":1,"items":[{"name":"dots/hypr/x.conf","kind":"local|incoming|conflict","change":"added|modified|deleted|type","here":"/abs","there":"/abs","reason":"both_changed|no_baseline|type_clash|null"}],"notes":["…"]}`
  (`reason` is a stable code; `dots.py` adds a localized `message` to every item)
- `nix-dots sync --json [--import NAME]…` → applies `incoming` items whose
  local copy still matches the baseline, copies the named `local` items into
  the repo, refuses (exit 1, nothing written, `{"schema":1,"error":{"code":"dots_conflict","paths":[…]}}`)
  if any listed item is now a conflict. Incoming files are taken from the
  working-tree clone, so `dots_sync` runs after the fast-forward and **before** the build. Prints `{"schema":1,"applied":[…],"imported":[…],"skipped":[…]}`.

`nixctl_lib/dots.py` exposes `dots_status(config) -> dict` returning:
`{"state":"clean|review|conflict|unknown|unsupported","counts":{"local":0,"incoming":0,"conflict":0},"items":[…],"error":null}`
and `dots_sync(config, imports: list[str]) -> dict`.

## 11. Noctalia plugin (owner C)

Plugin id `zerocode0c/nixctl`, `plugin_api` = the lowest level that provides
the features used (check `docs/plugin-api.json` of the pinned Noctalia).
Entries:

- **service**: polls `nixctl status --json --no-fetch` every 60 s and
  `--fetch` every 15 min (replaces `nix-repo-notify.timer`); notifies once
  per new remote head; shares state with the other entries.
- **bar widget**: icon coloured by `summary.level`, badge, spinner while a run
  is active; tooltip = `summary.message`; click toggles the panel; context
  menu: Update, Apply, Open terminal (`NIX`).
- **panel** with sections: *Status* (machine, repo, system, dots, actions with
  plan preview and confirmation), *Run* (live steps + log from
  `nixctl watch --current`), *Storage* (disk rings, store size graph,
  generations with sizes, gc/optimise), *History* (runs).
- **control-center shortcut**: shows summary, click opens the panel.
- Setting `command` (default `"nixctl"`) so development can use
  `tools/fake-nixctl`, which serves `tests/fixtures/*.json`.

`nix/home.nix` (`homeModules.default`, option `programs.nixctl.enable`) puts
the package in `home.packages`, adds the plugin as a `path` source and enables
it **while keeping the official and community sources** (an explicit source
list replaces the defaults), and adds `nixctl` to
`programs.noctalia.extraPackages`. It also installs a user timer running
`nixctl stats --refresh` daily.

## 12. Fixtures (owner core)

`tests/fixtures/` holds one example of every document: `status-*.json`
(up_to_date, behind, dots_conflict, running, failed, offline),
`stats.json`, `plan-update-*.json`, `run-*.ndjson`. They are the contract in
executable form: every part's tests must accept them, and the plugin is
developed against them.

## 13. Interpretations settled during phase 1

- `not_applied` fires only when the system revision is known and differs from
  `head`; an unknown revision never warns (`matches_head` is still false).
- With `--no-fetch` and no recorded check, `remote.checked_at` falls back to
  the age of `FETCH_HEAD`; with neither, `remote.state` is `unknown` (→ `offline`).
- `host_source`: `env` overrides report as `config`; when nothing is configured
  and the hostname is a known host, `host = hostname`, `host_source = "hostname"`.
- `home.generation` may be `null`: with Home Manager as a NixOS module the live
  generation is only the gcroot `~/.local/state/home-manager/gcroots/current-home`.
  Interfaces must handle a null number.
- `gc_roots` as a normal user counts `nix-store --gc --print-roots` lines,
  runtime roots included.
- `failed` fires when the newest finished run (any goal) failed.
- Shared catalog keys for interfaces: `state.goal.<goal>`, `state.goal_running.<goal>`,
  `state.step.<step>`, `state.step_running.<step>`.
