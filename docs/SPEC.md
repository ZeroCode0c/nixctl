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
| `nixctl_lib/storage/**`, `nixctl_lib/i18n/*/storage.json`, `tests/test_storage_*.py`, `tests/storage_oracle.py`, `tests/fixtures/storage*.json`, `tools/make-storage-fixtures.py` | **E — storage** (§14) |
| `nixctl_lib/{graph,tomledit}.py`, `nixctl_lib/i18n/*/graph.json`, `tests/test_graph_*.py`, `tests/fixtures/graph.json` | **F — configuration graph** (§15) |
| `nix/compiler/**`, `nixctl_lib/i18n/*/compiler.json`, `tests/test_compiler.py`, `tools/test-compiler.sh` | **F — configuration compiler** (§16) |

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
| `storage [--json] [--refresh] [--progress]` | E | §14.2 storage document (cached; `--refresh` recomputes) |
| `storage why\|simulate\|diff …` | E | §14.4 / §14.5 |
| `graph [HOST [PRIMITIVE]] [--sets] [--json]` | F | §15.3 views of the configuration graph |
| `check [--json]` | F | §15.3 errors and warnings of every machine's spec; exit 1 if any error |
| `explain HOST PRIMITIVE.SLOT [--user U] [--json]` | F | §15.3 a slot's value and the layers behind it |
| `spec set\|unset\|add\|remove\|attach\|detach\|off\|on TARGET … [--yes] [--json]` | F | §15.4 guarded edit of a spec file |
| `spec batch [--yes] [--json]` (edits as JSON on stdin) | F | §15.4 several guarded edits, one evaluation |

Goals: `update` (receive + apply system; the self-correcting path),
`receive`, `apply` (system), `apply-home`, `publish`, `rollback`,
`gc` (`--older-than 14d` default from config), `optimise`, `flake-update`,
`commit` (commit everything pending, named after the machine; no fetch, no push).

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
| `generations current` / `generations keep <N> [days <D>]` / `generations days <D>` | for every profile under `/nix/var/nix/profiles` (as `nix-collect-garbage` walks it), `nix-env -p <profile> --delete-generations <n…>` for the generations the retention does not keep (§8.1); N 1–999, D 1–3650 |
| `collect` | `nix-store --gc` |
| `bootloader` | `switch-to-configuration boot` of the current system profile (validated as above): rewrites the boot menu from the generations that are left, without a new generation |
| `optimise` | `nix-store --optimise` |

Validation: canonical path directly under `/nix/store/`, valid store path
(`nix-store --check-validity`), contains `bin/switch-to-configuration` and
`nixos-version`. Anything else exits 64 without doing anything. Output goes
to stdout/stderr so the run log captures it. Building always happens as the
user before calling the helper.

### 8.1 Custom cleanup (`clean`)

`nixctl plan|run clean` takes its steps from flags, each opt-in, always in this
order: `generations` (`--keep N`, `--older-than DAYS`, both, or
`--keep-current`), `bootloader` (`--boot-entries`), `collect` (`--collect`),
`optimise` (`--optimise`). No step → blocker `nothing_to_clean`. It needs no
config repo. `gc --keep N` plans `generations` + `collect`.

Retention: a generation **stays** if it is the current one of its profile, the
booted system (`/run/booted-system`, system profile only), among the newest
`keep`, or younger than `days` (link mtime, as Nix uses); with both limits,
either keeps it. `--keep-current` keeps only the current (and booted) one and
excludes the other two. `nixctl_lib/helper.py` (`parse_retention`, `doomed`)
holds the rule; the planner's preview and the helper as root use the same code,
and the helper never takes a list of generations from its caller.

The `generations` step carries `retention`, `deleting` (total) and `profiles`:
`[{"profile":"system","scope":"system|user","current":7,"kept":[…],"delete":[…],"booted":[…]}]`.
User profiles (`$XDG_STATE_HOME/nix/profiles`) are cleaned as the user, after
the helper call. Warnings: `clean_no_rollback` (only the current one stays),
`clean_nothing_to_delete`, `clean_no_collect` (generations go but nothing is
collected), `clean_boot_stale` (system generations go without `bootloader`),
`clean_optimise_auto` (`auto-optimise-store = true`) or `clean_optimise_slow`.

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
- Setting `storage_advanced_view` (`string_list`, default `[]`): command of
  the external storage viewer (§14.7).

`nix/home.nix` (`homeModules.default`, option `programs.nixctl.enable`) puts
the package in `home.packages`, adds the plugin as a `path` source and enables
it **while keeping the official and community sources** (an explicit source
list replaces the defaults), and adds `nixctl` to
`programs.noctalia.extraPackages`. It also installs a user timer running
`nixctl stats --refresh` daily. Option `programs.nixctl.storage.advancedView`
(list of strings, default `[]`) is written to the plugin setting
`storage_advanced_view` when non-empty.

## 12. Fixtures (owner core)

`tests/fixtures/` holds one example of every document: `status-*.json`
(up_to_date, behind, dots_conflict, running, failed, offline),
`stats.json`, `plan-update-*.json`, `run-*.ndjson`, `storage*.json`
(§14; generated by `tools/make-storage-fixtures.py`). They are the contract in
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

## 14. Storage analysis (`nixctl storage`, owner E)

The Storage tab answers *how much*; this answers *what holds it, why, and what
could go*. It reads the store's reference graph, attributes every byte to the
packages a person declared, finds patterns worth acting on (three versions of
LLVM, a tool that drags a JDK, a forgotten `result` link) and estimates what a
set of changes would free before anything is touched. It never deletes or
edits anything itself: actions become repo diffs and ordinary runs (§9).

### 14.1 Commands

| Command | Result |
|---|---|
| `storage [--json]` | The cached document (§14.2) from `cache_dir/storage.json`. Never blocks; `scan.state` says whether it is fresh. Missing cache → the document with `scan.state:"missing"` and empty lists. |
| `storage --refresh [--json] [--progress]` | Recomputes and atomically rewrites `cache_dir/storage.json`, then prints it. `--progress` writes NDJSON progress events to **stderr**: `{"type":"progress","phase":"graph\|roots\|attribution\|detectors\|provenance","done":N,"total":N}`. Holds `Lock("storage")`; a second refresh waits. |
| `storage why <ID> [--depth N] [--json]` | §14.4 why document for a node, app, family version or root (default depth 3, max 6). |
| `storage simulate (--action ID)… [--plan FILE] [--json]` | §14.5 simulation of a set of actions from the cached document. Must answer in < 300 ms on a 10 000-node graph. |
| `storage diff (--action ID)… [--plan FILE] [--json]` | §14.5 repo edits that would carry the actions out (nothing is written). |

`--plan FILE` is `{"actions":["a:…", …]}`. Viewers may watch
`cache_dir/storage.json` (inotify) instead of polling: its content is exactly
what `storage --json` prints.

### 14.2 Storage document

```json
{
  "schema": 1,
  "lang": "en",
  "generated_at": "…",
  "host": "desktop",
  "scan": {"state": "ready|stale|missing|error", "measured_at": "…|null", "duration_s": 0, "error": null},
  "disk": {
    "mounts": [{"mount": "/", "source": "/dev/…", "size": 0, "used": 0, "free": 0}],
    "boot": {"mount": "/boot", "size": 0, "used": 0, "free": 0}
  },
  "totals": {"store": 0, "live": 0, "current": 0, "old_generations": 0, "other_roots": 0, "dead": 0, "nodes": 0},
  "categories": [{"id": "dev", "label": "Development"}],
  "roots": [{"id": "r:system-412", "kind": "system", "label": "…", "path": "/nix/store/…", "node": "n:…",
             "link": null, "generation": 412, "current": true, "protected": true,
             "exclusive": 0, "closure": 0}],
  "apps": [{"id": "app:firefox", "name": "firefox", "version": "148.0", "node": "n:<hash>",
            "kind": "package|font|service|kernel|firmware|base", "scope": "system|home|profile",
            "category": "net",
            "declared": {"file": "hosts/desktop/packages.nix", "line": 12, "origin": "repo|inline|<input>",
                         "attr": "firefox|null", "via": "programs.firefox.enable|null",
                         "enabled_at": {"file": "modules/home/firefox.nix", "line": 12},
                         "line_match": "out|position|pname|null", "path_match": "out|name|pname|propagated",
                         "propagated_by": "…", "also": [{"file": "…", "line": 0, "origin": "…", "via": null}]},
            "source": {"input": "nixpkgs|self|<input>|<input>/<nested>", "follows": true,
                       "deliberate": false, "how": "position|expression|null"},
            "bytes": {"own": 0, "exclusive": 0, "attributed": 0, "closure": 0},
            "drag": 1.0, "last_used": null, "families": ["fam:icu4c"]}],
  "families": [{"id": "fam:llvm", "name": "llvm", "label": "LLVM", "duplication": 0,
                "keep": "23.1.3",
                "versions": [{"id": "fam:llvm@21.1.8", "version": "21.1.8", "nodes": ["n:…"], "size": 0, "exclusive": 0,
                              "pulled_by": ["app:clang-wrapper"], "cause": "release",
                              "freed_by": ["a:unify:llvm"]}]}],
  "nodes": [{"id": "n:<hash>", "name": "llvm", "version": "21.1.8", "output": "lib",
             "size": 0, "family": "fam:llvm", "app": "app:clang-wrapper", "dom": "n:…|null",
             "refs": [12, 40]}],
  "findings": [{"id": "f:runtime_versions:llvm", "detector": "runtime_versions",
                "severity": "info|suggest|warn", "title": "…", "explanation": "…",
                "recoverable": 0, "confidence": "estimated|verified", "risk": "low|medium|high",
                "subject": ["fam:llvm"], "evidence": {"chain": ["app:…", "n:…"]},
                "actions": ["a:swap:clang-wrapper"]}],
  "actions": [{"id": "a:swap:clang-wrapper", "kind": "swap_package", "label": "…",
               "params": {}, "targets": ["app:clang-wrapper"], "recoverable": 0, "risk": "low|medium|high", "edits_repo": true}],
  "generations": {"system": [{"number": 412, "date": "…", "current": true, "booted": true,
                              "root": "r:system-412", "exclusive": 0}], "home": []},
  "history": [{"t": "…", "bytes": 0}],
  "provenance": {"inputs": {"ags": {"node": "ags", "follows": false, "nixpkgs": "nixpkgs_2", "rev": "…",
                                    "last_modified": 0, "same_rev": false, "is_nixpkgs": false, "flake": true,
                                    "deliberate": false, "comment": null}},
                 "nixpkgs": {"nixpkgs_2": {"rev": "…", "last_modified": 0, "main": false, "inputs": ["ags"]}}}
}
```

- `declared` (provenance.py): `file` is relative to `origin` — the config
  repo only when `origin` is `"repo"`; otherwise a path inside nixpkgs, Home
  Manager or that input (the app comes from a module, and `via` /
  `enabled_at` say which option in the repo turns it on). `line` is `null`
  rather than a guess. `also` lists other places that declare it.
  `propagated_by` only with `path_match: "propagated"`. `null` = unknown.
- `source.how` says how the input was found (`meta.position` inside the
  input, or the declaration naming `inputs.<x>`); it is a heuristic.
- `provenance` is `null` when the evaluation failed (`scan.error` has
  `provenance_no_host|provenance_no_flake|provenance_eval_failed|provenance_eval_timeout|provenance_eval_bad_output`).
- `nodes[].refs`: indices into `nodes` of the node's references, so a viewer
  can draw edges (pipes) without another command.
- Ids: family versions are `<family id>@<version>`; `roots[].node` is the
  node the root points at; `app:_system` has `node: null`.
- `actions[].targets`: the apps, versions, nodes and roots the action
  touches (viewers highlight them; e.g. `add_follows` lists the input's
  apps, `delete_generations` the generation roots).

- Every size is an integer number of bytes. Human text (`label`, `title`,
  `explanation`) is localized and `lang` says in which language; ids, kinds
  and codes are stable English.
- `disk.boot` is `null` when `/boot` is not a separate filesystem.
- `totals.store` comes from the stats cache (§6) and may be `null`;
  `totals.dead` (`nix-store --gc --print-dead`) may be `null`.
- Lists are sorted: `apps` by `bytes.attributed`, `families` by
  `duplication`, `findings` by `recoverable`, all descending; `nodes` by id.
- A section that cannot be computed keeps its key with an empty list or
  `null` and adds its code to `scan.error`; the rest of the document stands.

### 14.3 Definitions

- **Size** of a node: its NAR size. These are *logical* bytes, before
  `auto-optimise-store` hard links or filesystem compression; `disk` holds the
  physical numbers. Interfaces must not add the two.
- **Roots** (`nix-store --gc --print-roots`, grouped): the current system
  and Home Manager generations and user profiles form the **current scope**;
  every root (old generations, `result` links, direnv, temporary) forms the
  **live scope**. `protected` = current or booted, any root pointing at the
  same store path as those (a duplicate frees nothing), and roots the user
  cannot delete (root's channels). Ids: `r:system-<N>` (`r:system-current` /
  `r:system-booted` only when no generation matches), `r:home-<N|current>`,
  `r:profile-<name>[-<N>]`, `r:result-<slug>`, `r:direnv-<slug>`,
  `r:temp-<hash8>`, `r:other-<slug>`; slugs come from the link path relative
  to `$HOME`. Temporary roots whose path another root already reaches are
  dropped (they hold nothing on their own).
- **Apps**: the direct references of the current `system-path` and
  `home-manager-path` (plus kernel and firmware), one per store path. Ids are
  `app:<pname>`, or `app:<pname>@<version>` when two versions are declared.
  A pseudo-app `app:_system` (kind `base`) takes the bytes no app reaches,
  so attribution adds up.
- **closure(x)**: bytes reachable from x. **own(x)**: size of x itself.
- **exclusive(app)**: bytes that stop being reachable in the current scope
  when the app's **declaration edges** are removed (system-path → app,
  home-manager-path → app…), not the app node: whatever else references the
  app keeps it, so an app that others need (Mesa under Qt) frees 0. Computed
  as the dominator subtree of a virtual size-0 node inserted on those edges
  (`attribution.declared_exclusive`). It never exceeds `attributed`.
- **exclusive(x)** for any other node or root: bytes that stop being
  reachable in the scope when x is cut out, i.e. the size of x's subtree in the dominator tree of the scope
  (with a virtual super-root over its roots). For a set of nodes (a family
  version with variants, a cut) it is the bytes freed by cutting the whole
  set, which is not the sum of their subtrees. Apps and family versions use
  the current scope: what removing them frees *once older generations are
  collected*. Roots and generations use the live scope.
- **attributed(app)**: each node in the current scope is split evenly between
  the apps whose closure contains it (integer shares; the remainder goes one
  byte each to its first owners in **app id order** — callers pass the apps
  sorted by id). `Σ attributed = totals.current`.
- **drag(app)** = closure / own, `null` when own is 0.
- **nodes[].dom**: immediate dominator in the live scope, `null` when it is
  the super-root. **nodes[].app**: the app whose declaration dominates the
  node in the current scope (removing that app frees it; nearest one when
  nested), else `null` (shared). Note the scopes differ: `dom` is live
  scope, `app` current scope, so `dom: null` with an `app` is normal (a node
  an old generation also holds). The node list covers the current scope plus
  whatever only non-current roots keep.
- **Family**: nodes with the same `naming.family_key` — the pname, plus a
  qualifier when the version carries one (`beeper-extracted`,
  `steam-fhsenv-rootfs`), so a wrapper never counts as a second version of
  its app; `None` (no family) for units, `etc`, sources, `*-env` and
  unversioned names. It is listed when it
  has two or more versions or variants in the current scope. A variant is the
  same version under another hash; its `version` gets the suffix `#<hash[:4]>`.
  `keep` is the version pulled by the most apps (tie → newest);
  `duplication` = Σ exclusive of the other versions.
  A version that reaches another version of its family wraps it (a symlink
  farm, `wrapProgram`, a build around the plain one): it is not a copy, so its
  nodes join the version it reaches (the largest when several) and it is not
  listed on its own; a family left with one version is not listed. No version
  reaches another.
- **versions[].cause**: why the version is a copy of `keep` — `keep` (the
  kept one), `release` (another release), `build` (the same release built
  again: other inputs, overrides, another architecture) or `flavour` (a
  flavoured build such as `22.0.0-rocm`).
- **versions[].freed_by**: ids of the document's actions whose cut frees every
  node of the version (the same simulation as `recoverable`, §14.5), sorted;
  `[]` for `keep`. An action needs not name the family: `add_follows` or
  `remove_app` often remove copies.
- **totals**: `live`/`current` = bytes reachable in each scope;
  `old_generations` / `other_roots` = bytes only non-current generation roots /
  other roots keep alive (exclusive of the set, not a sum of exclusives).

### 14.4 Findings and why

Detectors are functions `(Graph, Analysis) → [Finding]`. Codes:

| Detector | Fires when | Typical action |
|---|---|---|
| `runtime_versions` | a runtime family (python3, llvm, clang, qtbase, gtk+3, gtk4, ffmpeg, icu4c, perl, boost, nodejs, openjdk, glib, gcc…) has 2+ versions | `swap_package`, `unify_family` |
| `nixpkgs_universe` | nodes link against a different glibc than the system: another nixpkgs | `add_follows` |
| `bundled_runtime` | an app carries its own Chromium/Electron/JRE/Python (AppImage `-extracted`, `*-fhs`, bundled `libcef`, …) | `remove_app` |
| `twin_variants` | near-identical packages (`nerd-fonts-iosevka` / `-term`, `ffmpeg` / `ffmpeg-full`) | `remove_app`, `swap_package` |
| `bloated_data` | data an app rarely needs in full (all OCR languages, all locales, all firmware) | `trim_data` |
| `drag` | drag ≥ 10, exclusive − own ≥ 200 MB and one dependency holding ≥ 200 MB of it (own seen through thin wrappers) | `remove_app`, `swap_package` |
| `build_leak` | compilers, `-dev` outputs or build tools (≥ 50 MB kept only by them) in the runtime closure of an app that is not a dev tool and does not declare them | `remove_app` (and report upstream) |
| `heavy_own` | own ≥ 1 GB **and** exclusive ≥ 1 GB (kernel and firmware excluded) | `remove_app` |
| `forgotten_root` | a `result`/direnv/other root outside the current scope that frees > 0 and that the user can delete (not under `~/.cache/nix/`); severity by link age (> 30 days: suggest) | `drop_root` |
| `old_generations` | non-current, non-protected generations of one profile free ≥ 1 GB together | `delete_generations` |
| `reboot_pending` | the booted generation is not the current one and, once it is no longer protected, deleting old generations would free ≥ 1 GB more | none: `recoverable` is that potential (§14.8) |
| `unused` | (later) a heavy app not launched in 60 days | `remove_app` |

`recoverable` of a finding is the simulation (§14.5) of its first action.
A detector must not fire for choices the config documents as deliberate
(e.g. an input without `follows` that has a comment saying why).

`storage why <ID>`:

```json
{
  "schema": 1, "focus": "n:…",
  "up": [{"chain": ["app:ags", "n:…gvfs", "n:…samba", "n:…python3"]}],
  "down": {"id": "n:…", "children": [{"id": "n:…", "children": [], "more": 0}], "more": 0},
  "nodes": {"n:…": {"name": "python3", "version": "3.12.5", "output": "out", "size": 0, "family": "fam:python3"}}
}
```

`up`: up to 8 shortest chains from an app (or a root when no app reaches it)
down to the focus. `down`: what the focus pulls, to `--depth`, each level
sorted by subtree size; `more` counts children left out (at most 12 per
level). `nodes` describes every `n:` id mentioned; app and root ids are
described by the storage document.

### 14.5 Actions, simulation and diffs

| Kind | params | Simulated as |
|---|---|---|
| `remove_app` | `{"app"}` | cut the app's declaration edges (from the current roots) |
| `swap_package` | `{"app", "to", "replacement"}` | cut the declaration edges, add `replacement` bytes (estimate) |
| `unify_family` | `{"family", "keep"}` | cut the other versions' nodes |
| `trim_data` | `{"app", "node", "keep", "replacement"}` | cut the data node, add `replacement` |
| `add_follows` | `{"input", "apps", "replacement"}` | cut the nodes of the app's closure that link against the input's glibc, add `replacement` |
| `drop_root` | `{"root"}` | remove the root from the live scope (deletes the link, never the project) |
| `delete_generations` | `{"profile", "keep_current" \| "older_than_days", "roots"}` | remove those generation roots |

```json
{"schema": 1, "lang": "en", "actions": ["a:…"], "recoverable": 0, "removed": ["app:…", "n:…"],
 "by_category": {"dev": 0}, "confidence": "estimated", "requires": ["apply", "gc"],
 "notes": [{"code": "needs_gc", "message": "…"}]}
```

`recoverable` = bytes reachable from the roots before − bytes reachable
after, minus the `replacement` estimates. Cut nodes are only cut from the
current roots (a `result` link that also holds them keeps them). When an
action needs a new generation (`requires` has `apply`), the generation roots
the plan does not drop are left out of both sides: the bytes only they hold
belong to the `old_generations` finding, not to this plan. Generations the
plan drops (`delete_generations`, even a partial one) stay on the before side. Diffs only edit files with `origin: "repo"` (or the
`enabled_at` file of a module-provided app). `requires` lists what has to happen for the bytes to
come back (`apply`, `gc`, `drop_root`). Actions on the same nodes are counted
once. `removed` lists the apps, roots and family versions that disappear
(not every node).

`storage diff`:

```json
{"schema": 1, "lang": "en", "edits": [{"file": "hosts/desktop/packages.nix", "diff": "--- a/…\n+++ b/…\n@@ …"}],
 "unsupported": [{"action": "a:…", "code": "manual|not_declared|ambiguous", "message": "…"}]}
```

Verification (build the edited config and compare with `nix store
diff-closures`) will be a run goal `storage-verify` (§9); its `end` event
carries `{"recoverable": N}` and the finding's `confidence` becomes
`verified`.

### 14.6 Internal interfaces (package `nixctl_lib/storage/`)

| Module | Exposes | Part |
|---|---|---|
| `model.py` | `Graph`, `Root`, `Name`, `Dominators` | core of E (A0) |
| `contract.py` | `validate(doc) -> list[str]` (§14.2 shape + invariants) | A0 |
| `graph.py`, `naming.py`, `cache.py` | `load_graph(config, progress) -> Graph`, `collect_roots()`, `graph_from_pathinfo()`, `graph_from_fixture()`; `parse_name(store_name) -> Name`, `family_key(name)`; path-info cache keyed by store path | A1 |
| `dominators.py`, `reach.py`, `attribution.py` | `dominators(g, starts)`, `owners(dom, targets)`; `reach_mask`, `freed`, `simulate_cut(g, blocked, dropped, needs_apply, replacement, cut_edges)`; `attribute(g, starts, apps)`, `closures`, `declared_exclusive(g, starts, decls)`, `declared_owners(g, starts, decls)` | A2 |
| `detectors/*.py` | `detect(g, analysis) -> list[dict]` per detector | A3 |
| `provenance.py` | `analyse(config, store_paths) -> Provenance(declared, source, inputs, error, …)` (one cached `nix eval` of the host), `inputs(repo)`, `nixpkgs_universes(repo)` | A4 |
| `simulate.py`, `patches.py` | `simulate(doc_or_analysis, actions)`, `diff(repo, actions)` | A5 |
| `__init__.py` | `register(subparsers)`, `build_document()` | A6 |

`tests/storage_oracle.py` computes every number by brute force from its
definition; the engine's tests compare against it on the graphs in
`tests/fixtures/storage-graph-*.json`. Their format is Nix's path-info JSON
plus roots: `{"schema":1,"roots":[Root…],"paths":{"/nix/store/…":{"narSize":N,"references":[…]}}}`.

### 14.7 Viewers

The Storage tab (§11) keeps its summary and gains an **Advanced view** button
when the plugin setting `storage_advanced_view` (Home Manager:
`programs.nixctl.storage.advancedView`) is a non-empty list of strings:
program first, run detached and without a shell; clicking it closes the
panel (a launch failure notifies and keeps it open). Default empty: no
button. Any other value: no button and one warning in Noctalia's log. A viewer only
reads §14.2/§14.4 documents and calls the commands above; it computes
nothing and runs nothing privileged.

### 14.8 Rules settled while building it

Commands and files
- Global `--lang` goes before the subcommand (`nixctl --lang es storage …`);
  viewers ask for their own language.
- `--refresh` writes `cache_dir/storage-cuts.json` (each action's cut in
  ids: `blocked` nodes, `cut_edges` as `[parent, child]`, `dropped` roots,
  `needs_apply`, `replacement`; same `generated_at`) **before**
  `storage.json`, both atomic, so a watcher of `storage.json` always finds
  matching cuts. `simulate`/`diff` read only these two files.
- Progress phases are emitted in the order they run: `graph`, `provenance`,
  `attribution`, `detectors`, `roots`.
- `storage --json` reports `scan.state: "stale"` when `generated_at` is older
  than 24 h (the file keeps `ready`).
- Error codes: `no_scan` (no cache: simulate/why/diff), `plan_invalid`,
  `unknown_id` (why), `storage_no_repo` (diff without a flake repo; the Home
  Manager wrapper exports `NIXCTL_REPO`), `storage_graph` (refresh failed, the
  old cache is kept). Simulate/diff error documents exit 2; a diff with
  `unsupported` entries exits 1; a diff of an unknown action returns the
  simulate error document.

Document
- `scan.error` is a comma-separated list of codes (`provenance_*`,
  `no_current_roots`, `detector_failed:<module>`; one broken detector does not
  sink the document).
- `categories` is always the nine ids base, desktop, dev, media, office,
  fonts, net, games, other.
- `totals.dead` is measured only by `--refresh` (120 s timeout, else `null`).
- `generations` are sorted newest first.
- `evidence` may carry extra keys: `also` (ids of findings merged into this
  one), `nodes`, `how`, `keep`, `relation`, `universes`.
- A finding with no action has `recoverable` 0, except `reboot_pending`,
  whose `recoverable` is the potential it describes.

Scope and apps
- Temporary roots that are `.drv` files (a running build) are ignored.
- Fonts: `fonts.packages` is not in `system-path`; the references of
  `X11-fonts` are font apps, and removing one cuts every edge that list
  generates (X11-fonts, the fontconfig cache and its conf, FHS rootfs copies).
  For `kind: "font"`, `exclusive` may exceed `attributed` (an FHS environment
  shares the font in attribution, but removing it from the list frees it).
- App ids: `app:<pname>`; on a clash `@<version>`; then `:<output>`; then
  `#<hash4>`.
- Families: a variant (same version and output under another hash) is
  `<version>#<hash4>`; a family version id `fam:F@V` names every variant of
  that plain version.

Detectors
- Findings are merged across detectors: one whose subjects and actions are
  subsets of an earlier finding's (precedence `bundled_runtime`,
  `twin_variants`, `bloated_data`, `nixpkgs_universe`, `runtime_versions`,
  `drag`, `build_leak`, `heavy_own`, `forgotten_root`, `old_generations`,
  `reboot_pending`) is listed in that finding's `evidence.also` instead.
  Actions with the same id are one action.
- A nixpkgs universe is a glibc **release** (the same release under another
  hash, e.g. 32-bit, is not one). The main one is the release most apps link.
  Suppressed when the input is `deliberate` or `same_rev`. Without provenance,
  a universe pulled by one app is named after it, marked as a guess.
- `runtime_versions` counts only main-universe releases of a group's leader
  family (`llvm` covers clang, compiler-rt, lld…; Qt 5/6 and Lua 5.x are
  separate runtimes); an interpreter whose extra version only a reported
  universe brings gets a short finding pointing at that universe's action;
  libraries a foreign universe brings get none. A finding needs one action
  freeing ≥ 200 MB. `unify_family` cuts only the leader family's other
  versions; `swap_package` is offered when a declared app pins the odd
  version, its replacement rounded up to 100 MB.
- `bundled_runtime` decides by probing the app's own files (cached per store
  path in `cache_dir/storage-bundled.json`), a name table only as fallback;
  runtimes in nixpkgs (electron, openjdk…) and the runtimes themselves don't
  count.
- `trim_data`: `params.app` may be `null` (shared data: doc outputs,
  locales, voices) and `params.nodes` may list several paths; `params.recipe`
  is a NixOS option line or an expression replacing the declaration. Always
  simulate from the cut, never from params.

Simulation and diffs
- A plan's freed bytes can exceed the sum of its actions' (two apps sharing a
  library free it only together).
- `removed` lists, in plan order: apps whose node is freed; dropped roots;
  family versions whose nodes are all freed; freed `n:` ids the plan names
  (action targets, and the evidence of the findings offering those actions).
- Note `estimate_includes_replacement` accompanies `swap_package` and
  `add_follows` replacements.
- `unsupported` codes: `manual`, `not_declared`, `ambiguous` (also: already
  follows, `flake = false`, two actions editing one place), `module` (the app
  also comes from a module, or its `enable` line is not a plain toggle).


## 15. Configuration graph (`nixctl graph`, owner F)

Storage answers *what the store holds*; this answers *what each machine is made
of and why*. The flake splits its configuration into **primitives** (a service,
a program, a package list…) whose modules stay general, and **spec files** that
fill the primitives' **slots** per machine, per user, per user on one machine,
or in **sets** (named groups of values that anyone can attach). The flake
compiles all of that and publishes the result; nixctl reads it, shows it at any
depth, explains a value and edits the spec files. nixctl never decides a value
itself and never applies anything: an edit only changes a file, and only if the
flake still compiles afterwards.

The graph is produced by nixctl's own compiler (§16), which a flake imports as
`nixctl.lib.compiler`; the CLI only depends on this contract, so another generator
that writes it works too.

### 15.1 Where the graph comes from

`nix eval --json --no-write-lock-file .#nixctl.graph` in the repo (a top-level
flake output, not per system: it holds no derivations). No attribute →
`graph_unsupported`; evaluation error → `graph_eval_failed` with the tail of
Nix's error; wrong shape → `graph_invalid`. nixctl never reads its graph from a
cache (Nix's evaluation cache already makes it fast, and every edit changes it),
but it **writes** one for watchers: every successful evaluation (`graph`, `check`,
`explain`, `spec` and `spec batch`, before and after an edit) replaces
`cache_dir/graph.json` (`~/.cache/nixctl/graph.json`) atomically (temporary file
and rename) with the same bytes `graph --json` prints. After `spec --yes` or
`spec batch --yes` it is the graph of what is on disk: the new one if the edit is
kept, the one from before if it was undone. A failed evaluation leaves it as it
was, and a cache that cannot be written does not fail the command. A viewer
(Atlas-Config) watches that file to see edits made from anywhere.

### 15.2 Graph document (schema 1)

```json
{
  "schema": 1,
  "generator": "nixctl compiler",
  "namespace": "nixctl",
  "files": {"host": "hosts/{host}/host.toml", "user": "users/{user}/user.toml",
            "user@host": "users/{user}/on/{host}.toml", "set": "sets/{set}.toml"},
  "frame_keys": {"host": ["users", "use", "off"], "user": ["use", "off"], "user@host": ["use", "off"],
                 "set": ["use", "off", "description"]},
  "accepts": {"host": ["host"], "user": ["user"], "user@host": ["user", "user@host"],
              "set": ["host", "user", "user@host"]},
  "catalog": [{
    "name": "engine", "kind": "service", "path": "modules/engine", "level": "host",
    "description": "…", "halves": ["system"], "needs": [],
    "owns": [{"name": "engine/wipe", "kind": "fragment", "level": "user", "into": "shell",
              "description": "…", "halves": ["user"]}],
    "slots": {"access": {"scope": "user", "type": "boolean", "required": false,
                         "merge": "single", "default": true, "description": "…"}}
  }],
  "sets": {"studio": {"path": "sets/studio.toml", "description": "…", "use": ["engine", "base"],
                      "off": [], "values": {"engine": {"extra": ["gimp"]}},
                      "used_by": [{"host": "desktop", "user": null, "cuts": ["tui/aliases"]}]}},
  "hosts": {"desktop": {
    "ok": true, "file": "hosts/desktop/host.toml",
    "errors": [{"code": "scope", "file": "hosts/desktop/host.toml", "message": "error[scope]: …"}],
    "warnings": [{"file": "…", "message": "…"}],
    "users": ["alice"], "use": ["studio"], "off": ["tui/aliases"],
    "active": ["engine", "tui"],
    "tree": [{"name": "studio", "kind": "set", "via": ["studio"], "file": "hosts/desktop/host.toml", "on": false}],
    "cuts": [{"node": "tui/aliases", "via": ["studio", "base", "tui", "tui/aliases"], "file": "hosts/desktop/host.toml", "by": "hosts/desktop/host.toml"}],
    "deviations": [{"ref": "engine.x", "value": 2, "set": "studio", "set_value": 1, "file": "hosts/desktop/host.toml"}],
    "sets": [{"name": "studio", "via": ["studio"], "attached_in": "hosts/desktop/host.toml"}],
    "values": {"engine": {}},
    "user_values": {"alice": {"files": {"user": "…", "user@host": "…"}, "use": [], "off": [],
                              "off_by_file": {"user": [], "user@host": []},
                              "use_by_file": {"user": [], "user@host": []}, "own_sets": [],
                              "active": ["engine", "tui"], "tree": [Node], "cuts": [Cut], "deviations": [Deviation],
                              "sets": [SetUse], "values": {"engine": {"access": Slot}}}}
  }},
  "suggestions": [{"code": "unused_set", "set": "old", "message": "…"}],
  "conformance": {"files": 80, "in_primitives": 10, "pending": 70, "debt": 27, "by_kind": {"program": 28}}
}
```

- The same document is kept in `cache_dir/graph.json` (§15.1).
- `files`: where each kind of spec file lives (`{host}`, `{user}`, `{set}` are
  replaced). `frame_keys`: keys of the file itself rather than of a primitive:
  `use` (the nodes it uses) and `off` (the nodes it cuts). `accepts`: which slot
  scopes a file of that kind may write.
- Nodes are sets, primitives and the nodes primitives own (`<primitive>/<name>`),
  each name unique. `level`: where a node is switched, `host` (it has a system
  half) or `user`. `active`: nodes on for the host (for a user: `user_values.<u>.active`).
- `tree`: every node reachable from `use`, with the first path to it (`via`) and
  the file that started that path. `cuts`: every place a cut stopped a path;
  `file` is where that path started and `by` the file whose `off` stopped it (the
  host's, the user's, `on/<host>.toml` or a set's). `off_by_file`: a user's own
  `off`, per file (`off` is both together); `use_by_file` the same for `use`. `own_sets`: the sets the
user brings through their own `use`, even when the host brings them too.
  `deviations`: values the own file decides against its sets. `used_by`: who
  uses a set (a host, or a user whose `own_sets` has it) and what each of them cuts below it.
- `kind` ∈ `fact | policy | package | program | service | setting` (owned:
  `fragment | effect`). `scope` ∈ `host | user | user@host`. `merge` ∈ `single`
  (the nearest decides) | `union` (lists: every layer adds its items).
- `Slot` = `{"value", "defined": bool, "layers": [Layer…]}`. `Layer` =
  `{"level", "value", "wins": bool, "source"}`; levels are 0 default < 1 set
  < 2 own file < 3 the user's file for this machine. `source` is
  `{"kind": "default"}`, `{"kind": "file", "path"}` or `{"kind": "set", "path",
  "set", "via", "attached_in"}`.
- `suggestions[].code` ∈ `drop_member` (everyone who uses the set cuts that
  node in their own file — a cut made by the set itself or by a set inside it does
  not count, and a node the set already cuts is never suggested) | `unused_set`. `conformance` is null unless the flake asks for it (§16.3).
- `errors[].code` ∈ `scope | unknown | shape | type | missing | catalog |
  visibility | hosting | requirement | conflict | cycle | dependency |
  conformance`; `message` is the compiler's own text, in the language the flake
  chose (§16.4). A host with errors does not build.

### 15.3 Views

| Command | Text | `--json` |
|---|---|---|
| `graph` | one line per machine (ok or N errors, users, sets, active primitives) and where each set is used; exit 1 if a machine has errors | the whole document |
| `graph HOST` | users, sets (with `via`), each active primitive with its values and their winning source (or, for `union`, how many layers add to it), off primitives, errors and warnings | `{"schema":1,"host",…the host object}` |
| `graph HOST PRIMITIVE` | every slot with scope, type, merge, description and values | `{"schema":1,"host","primitive":catalog entry,"active","values","user_values"}` |
| `graph --sets` | each set: description, includes, values, where it is used | `{"schema":1,"sets","used_by":{set:[{"host","user","via","attached_in"}]}}` |
| `check` | per machine: ok / errors / warnings; exit 1 if any error | `{"schema":1,"ok","hosts":{H:{"ok","errors","warnings"}}}` |
| `explain HOST P.S [--user U]` | the value and every layer, the winner marked ✓ | `{"schema":1,"host","user","primitive","slot","scope","merge","type","active","value","defined","layers"}` |

A user-scope slot needs `--user` unless the machine hosts exactly one user.

### 15.4 Guarded edits (`spec`)

`nixctl spec OP TARGET … [--yes] [--json]`. TARGET is `host:NAME`,
`user:NAME`, `user:NAME@HOST` or `set:NAME`; its file comes from `files`.

| OP | Arguments | Change in the target file |
|---|---|---|
| `set` | `P.S VALUE` | `[P] S = VALUE`; VALUE is a TOML literal (`true`, `3`, `"x"`, `["a"]`), anything else a string |
| `unset` | `P.S` | removes `S` (and `[P]` if nothing is left in it) |
| `add` / `remove` | `P.S ITEM` | adds / removes ITEM in the file's own list; only for list slots. `remove` of an item that comes from elsewhere is refused (`graph_noop`), pointing at `explain` |
| `attach` / `detach` | `NODE` | adds / removes NODE (a set or a primitive) in the top-level `use` list |
| `off` / `on` | `NODE` | adds / removes NODE (any node, at any depth) in the top-level `off` list; a user may not cut a host-level node (`graph_wrong_scope`) |

Before writing: the target must exist (`graph_unknown_host`, a user must be
hosted somewhere, `graph_unknown_user`), the slot must exist and its scope be in
`accepts` for that kind of file (`graph_wrong_scope`, saying where it goes),
`attach`, `detach`, `off` and `on` need an existing node, and a set may not use itself. An edit that would change
nothing is `graph_noop`.

Without `--yes` nothing is written: the unified diff is printed (`--json`:
`{"schema":1,"op","file","created","diff","written":false,…}`). With `--yes`,
under `Lock("graph")`: the file is written atomically (a new file, and its
directories, are created and registered with `git add --intent-to-add`, since a
flake only sees files Git knows), the graph is evaluated again, and if that
fails or any machine has an error it did not have before, the file is put back
byte for byte (a new file is removed and unregistered) and the command exits 1.
Errors that were already there do not block an edit; errors it fixes are
counted. Result fields: `written`, `reverted`, `failure` (`{code,message}` or
null), `new_errors` (`[{host,message}]`), `fixed_errors` (count),
`new_warnings`.

**Batches.** `nixctl spec batch [--yes] [--json]` reads from stdin a JSON array of
edits, `[{"op", "target", "args": [str…]}]` (other keys, such as a `label`, are
ignored). `op` is one of the eight above and `args` are its arguments as strings,
exactly as on the command line (`set`: `["P.S", "VALUE"]` with VALUE a TOML
literal; `unset`: `["P.S"]`; `add`/`remove`: `["P.S", "ITEM"]`; `attach`,
`detach`, `off`, `on`: `["NODE"]`). The edits are planned in order, each on the
files as the edits before it left them (several may touch the same file), with
the same checks as the single op. **Any edit that fails, including one that is a
noop given the earlier ones** (say, the same `add` twice), fails the whole batch:
nothing is written and the command exits 2 with
`{"schema":1,"op":"batch","error":{"code","message","index"}}`, `index` being
the edit's place in the array (0-based; `null` when stdin is not a JSON array,
code `graph_batch_invalid`, which also covers a bad op, target or argument list).
A noop is refused rather than skipped because it means the caller's picture of
the files is out of date.

Without `--yes` nothing is written. Otherwise the whole batch runs under one
`Lock("graph")`: evaluate, plan, write every file (new files and directories
created and registered as above), evaluate **once**, and if that fails or any
machine has an error it did not have before, every file is put back byte for
byte, new files are unregistered and removed with the directories made for them,
and the command exits 1. Output:
`{"schema":1,"op":"batch","count":N,"files":[{"file","created","diff"}],
"written","reverted","failure","new_errors","fixed_errors","new_warnings"}`, one
entry and one unified diff per file in the order the batch first touches them,
covering all of its changes; a file whose edits cancel out is not listed (and not
written). An empty batch, or one whose edits all cancel out, writes nothing and
does not evaluate again (`written: false`, `reverted: false`).

### 15.5 Editing TOML (`nixctl_lib/tomledit.py`)

Spec files are small and hand-written, so edits keep their comments and layout:
a replaced one-line value keeps its trailing comment, a new key goes after the
table's last key, a new top-level key stays above the first table (with a blank
line before it), a new table goes at the end. Only bare keys, top-level and one
`[table]` level. Every edit is checked: the new text is parsed and must equal the
old data with exactly that change (an empty table counts as absent), otherwise
`TomlEditError` and nothing is written (`graph_cannot_edit`). That check is what
protects files the line scanner misreads (dotted keys, inline tables, a
`[table]`-looking line inside a multi-line string).

## 16. Configuration compiler (`nix/compiler`, owner F)

Design and philosophy, which every change must follow: `docs/DESIGN.es.md`.

The compiler turns a flake's primitives and spec files into NixOS and Home
Manager modules and into the graph of §15. A flake is one *instance*: it says
which primitives it has and keeps their spec files; the rules, the checks and
their tests live here.

### 16.1 Use

```nix
c = nixctl.lib.compiler {
  lib = nixpkgs.lib;
  root = ./.;                 # where the spec files are
  primitives = [ ./modules/services/engine ./modules/programs/tui ];
  namespace = "my";           # options: my.<primitive>.<slot>   (default "nixctl")
  language = "es";            # messages; "en" by default, unknown → "en"
  inputs = { inherit (inputs) ags; };   # optional: flake inputs halves may use
  conformance = { modules = [ ./modules ]; pending = ./pending.toml; };  # optional
};
# NixOS:         modules = [ (c.nixos "desktop") … ];
# Home Manager:  modules = [ (c.home "desktop" "alice") … ];
# For nixctl:    nixctl.graph = c.graph [ "desktop" "laptop" ];
```

Also exported, for tests and tools: `catalog`, `declare`, `load`, `diagnose`
(pure, never throws), `resolve` (throws every error at once), `validateCatalog`,
`wrap`, `nixosModule`, `homeModule`, `debtOf`.

### 16.2 Declarations and files

One vocabulary: declarations and spec files always use these names.

A primitive is a directory: `default.nix` is `{ lib }: { name; kind;
description; slots; owns?; needs?; }`; `nixos.nix` and `home.nix` are its halves
(both optional); each owned node `<name>` has its halves in `<name>/nixos.nix`
and `<name>/home.nix`.

| Key | Values |
|---|---|
| `kind` | `fact`, `policy`, `package`, `program`, `service`, `setting` |
| `slots.<s>` | `{ scope; type; default?; merge?; description?; }` |
| `scope` | `host`, `user`, `user@host` |
| `merge` | `single` (default) or `union` (lists only) |
| `owns.<o>` | `{ kind = "fragment" \| "effect"; into?; description?; }` — node `<name>/<o>` |
| `needs` | primitives that must be on wherever this one is |

A primitive's system half is switched per host and its home half per user (the
graph's `level` is `host` when it has a system half). An owned node with a
system half needs an origin switched per host. A name may not
be `users`, `use`, `off`, `description`, `host` or `on`, nor contain `/`; a set
may not be called like a primitive.

Spec files, under `root`:

| File | Frame keys | Slot scopes it may write | Level |
|---|---|---|---|
| `hosts/{host}/host.toml` | `users` (required), `use`, `off` | host | 2 |
| `users/{user}/user.toml` | `use`, `off` | user | 2 |
| `users/{user}/on/{host}.toml` | `use`, `off` | user, user@host | 3 |
| `sets/{set}.toml` | `use`, `off`, `description` | all | 1 |

Every other key is a `[primitive]` table of slot values.

### 16.3 Rules

- **On is reachable.** A node is on for a host if it is reachable from the
  host file's `use`; for a user, from the host's `use` plus their own. Sets lead
  to what they `use`; a primitive leads to the nodes it owns. A set reached by
  two paths counts once.
- **Cuts.** `off` removes nodes at any depth: a node is reached if at least one
  path to it passes no cut; a set's `off` applies only below that set; the
  host file's `off` also cuts what its users bring. A user may cut only nodes
  with a home half, and that cuts only their home half. Cutting something nothing brings warns.
  A node on whose `needs` is off is an error (`dependency`).
- **Requirements.** A node without a home half that only a user's own `use`
  brings is not switched on: it is an error until the host uses it. With a home
  half, the user's `use` turns that half on for them (the system half stays
  the host's). Values a
  user's own sets give to host-scope slots must match the host's (lists: every
  item present).
- **The nearest decides.** Defaults < sets < own file < the user's file for the
  machine. Among sets, a set beats the sets it contains; two sets that do not
  contain each other and disagree are a `conflict`, which any file or set above
  both settles. An own file deciding against its sets is a deviation (in the
  graph), not a warning. `union` lists add every layer's items.
- Every file is checked against the declared slots (unknown primitive, slot or
  node; a table that is not one; wrong type; wrong scope, saying which file it
  goes in). Sets are checked even when unused; each cycle is reported once. All
  errors are reported together.
- A required slot (no default) without a value is an error only where its
  primitive is on. Values for a primitive that is off warn (except in the user
  file, which travels with the user).
- **Visibility.** Halves may ask only for `config`, `options`, `lib`, `pkgs`,
  `modulesPath`, `utils` and `inputs`, which is the compiler's `inputs` argument
  (the flake inputs the instance chooses, `{ }` by default), never the
  specialArgs one; anything else (`host`, `username`, `osConfig`, any other
  specialArg) does not compile. They may not return `options`, `imports` or
  `config`; they are mounted under `mkIf` of their node being on.
- **Single writer.** Values land in read-only options
  `<namespace>.<primitive>.<slot>`; NixOS also gets `<namespace>.host.users`, `<namespace>.host.name`
  (data, never to branch on),
  `<namespace>.on` and `<namespace>.users.<user>.{<primitive>.<slot>, on}`, Home
  Manager `<namespace>.on` and `<namespace>.host.name`. Any other module writing them fails, `mkForce`
  included.
- **Analysis.** On each host, no `.nix` file of a primitive may name that host
  or a user it hosts (as a whole word, in code: `#` comments aside) or contain an
  absolute path under `/home/` (`modules/home/x` is not one).
- **Conformance** (when asked). Every `.nix` file under `conformance.modules` is
  part of a primitive or listed under `[pending]` in `conformance.pending` as
  `"<path>" = { kind, debt }` (`kind`: a primitive or owned kind, `glue` or
  `mixed`). `debt` = how often the file names `host` or `username` in code
  (comments and attribute paths aside). Unlisted files, a higher debt than
  recorded, unknown kinds and stale entries are errors; a lower debt warns to
  record it. The graph's `conformance` sums it up.

### 16.4 Messages

From `nixctl_lib/i18n/<language>/compiler.json`, like the CLI's, so both
languages keep the same keys and placeholders (`tests/test_i18n.py`); every key
the compiler uses and every error code it emits must exist
(`tests/test_compiler.py`). A message reads `error[<code name>]: <text>`; the
code in the graph stays the English one.

### 16.5 Tests

`nix/compiler/tests` (run by `tools/test-compiler.sh` and the flake's
`checks.<system>.compiler`) returns the names of the failing tests. Exhaustive
where it can be: scope (every slot of every test primitive in each kind of
file, against a table written apart from the compiler), precedence over every
subset of layers, and a cut at every node of a nested tree (against an
independent reachability oracle); the suite runs in each language. A fixture
repo (`nix/compiler/tests/repo`) covers files on disk → graph and modules, and
its graph is the CLI's fixture (`tools/make-graph-fixture.sh` →
`tests/fixtures/graph.json`).
