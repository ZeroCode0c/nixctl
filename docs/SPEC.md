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
| `nixctl_lib/{plan,runs,actions,helper,authority,flakelock,sendcheck}.py`, `nixctl_lib/i18n/*/actions.json`, `nix/nixos.nix`, `tests/test_actions_*.py` | **B — actions** |
| `plugin/nixctl/**`, `nix/home.nix`, `tools/fake-nixctl`, `tests/test_plugin_*.py` | **C — Noctalia** |
| `nixctl_lib/dots.py`, `nixctl_lib/i18n/*/dots.json`, `tests/test_dots_*.py`, and in the config repo `scripts/nix-dots.py`, `modules/home/dots.nix`, `flake.nix` (`configurationRevision` only) | **D — dotfiles** |
| `nixctl_lib/storage/**`, `nixctl_lib/i18n/*/storage.json`, `tests/test_storage_*.py`, `tests/storage_oracle.py`, `tests/fixtures/storage*.json`, `tools/make-storage-fixtures.py` | **E — storage** (§14) |
| `nixctl_lib/graph.py`, `nixctl_lib/i18n/*/graph.json`, `tests/test_graph_wrapper.py` | **F — configuration graph** (§15: a wrapper of Ariadne's CLI) |

Nobody commits. The lead reviews and commits.

## 3. Shared library (`nixctl_lib/common.py`, owned by core)

Use these instead of re-implementing them:

- `paths()` → `Paths(config_dir, state_dir, runs_dir, cache_dir)`; creates
  `$XDG_STATE_HOME/nixctl` (mode 0700) on demand.
- `load_config()` → `Config(repo: Path, host: str|None, remote_timeout: int,
  dots_command: list[str]|None, home_attr: str, gc_older_than_days: int, gc_keep: int)`.
  Sources, first wins:
  `NIXCTL_REPO` / `NIX_MENU_REPO` env → `config.toml` → **the instance that contains the
  current directory** → defaults (`/etc/nixos`). `repo_source` says which one it was
  (`env|config|cwd|default`). An instance is a directory with both `flake.nix` and
  `.nixctl.toml` (`INSTANCE_MARKERS`), looked for from the current directory upwards: the
  marker is what tells it apart from any other flake, so a neighbouring project is never
  picked. Without this step, a verb run from inside the very repo being edited reported
  that there is no flake in `/etc/nixos`, which is where the applied system lives, not the
  repo. Host:
  `NIXCTL_HOST` → `config.toml` `host`. `config.toml` is the only place the profile
  lives: an older menu's `~/.config/nix-menu/host` is read once, written to
  `config.toml` and renamed `host.migrated` (`host_source: "legacy"` that one time).
  Interfaces read the profile from `status.machine` or `hosts --json` (`current`) and
  change it with `host set`; they keep no copy of their own.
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
| `converge [--host H]` | B | §17: takes this machine to what the repo declares. Interactive; sudo, not polkit |
| `lang [CODE\|--reset]` | core | shipshape language command |
| `storage [--json] [--refresh] [--progress]` | E | §14.2 storage document (cached; `--refresh` recomputes) |
| `storage why\|simulate\|diff …` | E | §14.4 / §14.5 |
| `graph [HOST [PRIMITIVE]] [--sets] [--json]` | F | Ariadne §1.3 views of the configuration graph |
| `check [--json]` | F | Ariadne §1.3 errors and warnings of every machine's spec; exit 1 if any error |
| `explain HOST PRIMITIVE.SLOT [--user U] [--json]` | F | Ariadne §1.3 a slot's value and the layers behind it |
| `spec set\|unset\|add\|remove\|attach\|detach\|off\|on TARGET … [--yes] [--json]` | F | Ariadne §1.4 guarded edit of a spec file |
| `spec batch [--yes] [--json]` (edits as JSON on stdin) | F | Ariadne §1.4 several guarded edits, one evaluation |

Goals: `update` (receive + apply system; the self-correcting path),
`receive`, `apply` (system), `apply-home`, `publish`, `rollback`,
`gc` (`--older-than 14d` default from config), `clean` (§8.1; `--preset [NAME]`), `optimise`, `flake-update`,
`commit` (commit everything pending, or only the `--only PATH` given, named after the machine; no fetch, no push),
`lock-reset [--input NAME]…` (back to the factory lock: drop this machine's lock, or its newer version of the inputs named),
`lock-hold --input NAME… [--reason TEXT]` and `lock-release [--input NAME]…` (keep inputs at their current version on this machine, or let them move again; rule 10).
`sync` and `publish` evaluate what they would send first (rule 11); `--no-check` skips that.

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
  "cleanup": {"default": "recommended",
              "presets": [{"id": "recommended", "label": "localized", "hint": "localized",
                           "default": true, "danger": false,
                           "options": {"keep": 5, "older_than": 14, "boot_entries": true, "collect": true}}]},
  "lock": {"mode": "repo|local", "path": "/home/u/.local/state/nixctl/locks/<repo-id>/flake.lock",
           "updates": "repo|local", "authority": "laptop|null", "follow_repo": ["<input>"],
           "follow_missing": [], "rolling": ["<input>"], "rolling_missing": [],
           "rolling_targets": ["<input>"], "error": null,
           "inputs": [{"name": "nixpkgs", "local": {"rev": "6f5e4d3c2b1a", "date": "2026-12-18"},
                       "repo": {"rev": "1a2b3c4d5e6f", "date": "2026-12-10"},
                       "newer": "local|repo|held", "follows_repo": false, "rolls": false}],
           "ahead": ["nixpkgs"], "repo_newer": [],
           "holds": [{"name": "home-manager", "held": {"rev": "…", "date": "…"}, "since": "…",
                      "reason": "…|null", "skipped": {"rev": "…", "date": "…"}, "applies": true}],
           "holdable": ["home-manager", "nixpkgs"]},
  "summary": {"level": "ok|info|warn|error", "code": "…", "message": "localized", "badge": 2}
}
```

- `system.revision` comes from `nixos-version --configuration-revision`
  (the config repo sets `system.configurationRevision`, owner D). A
  `-dirty` suffix sets `revision_dirty`. `matches_head` is `revision == head.sha`
  (false when unknown).
- `lock` (§7 rule 10): `mode` is `local` when this machine has a lock of its own, else
  `repo` (the factory lock as it is; always on the authority). `inputs`: the top-level
  inputs whose pin differs between the two, with which one is used (`newer`): `ahead`
  lists where this machine is newer (information, the normal case), `repo_newer` where
  the factory version is used (it is newer, or the input follows the repo). `holds`: the
  exceptions, each with the held version, since when, why, and the newer factory
  version it skips (`skipped`, or null). `holdable`: inputs a hold may name.
  `follow_missing`: follow_repo names the flake does not have. `rolling`/
  `rolling_missing`/`rolling_targets` (§7 rule 13, the one place the scheme is not
  reproducible, on purpose): the inputs refreshed from upstream before every build, the
  names the flake does not have, and what the next build here would actually refresh
  (the policy minus holds and missing names). An input's `rolls` says it is one of them;
  rolling wins over follow_repo, so such an input has `follows_repo: false` even when
  both lists name it (it then cannot be held). `error`: an
  unusable lock of its own (the factory lock is used). `updates` is what
  `flake-update` writes here.
- `cleanup`: the cleanup presets (§8.1), the one list every interface offers for
  "clean old generations".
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

### 5.1 Actions and texts (what an interface renders instead of hard-coding)

The status document also says what this machine offers and how to name the engine's
codes, so an interface renders a description instead of keeping its own list of goals,
labels, risk table, availability rules or translations. The pattern is LSP's
`CodeAction` (`title`, `disabled.reason`) and hypermedia actions (HATEOAS, Siren): the
engine says what can be done now and, when not, why.

```json
"actions": [
  {"id": "flake-update", "label": "Update versions (this machine)",
   "description": "Newer inputs in this machine's own lock, outside the repo and never sent; …",
   "group": "lock", "danger": "low", "needs_password": false, "confirm": "simple",
   "available": true, "reason": null, "badge": null, "variant": "local",
   "style": {"tone": "warning", "color": "#ffb224"}},
  {"id": "commit", "label": "Save in a commit", "description": "…",
   "group": "repo", "danger": "none", "needs_password": false, "confirm": "simple",
   "available": false,
   "reason": {"code": "lock_not_committed", "message": "flake.lock is not committed here: …"},
   "badge": null, "variant": null, "style": {"tone": "ok", "color": "#30a46c"}},
  {"id": "receive", "…": "…", "available": true, "badge": {"count": 2, "text": "2 new"}}
],
"texts": {
  "levels": {"warn": {"label": "Needs attention", "style": {"tone": "warning", "color": "#ffb224"}}, "…": {}},
  "steps": {"build": {"label": "building", "running": "building the system",
                      "style": {"tone": "progress", "color": "#12a594"}}, "…": {}},
  "step_states": {"failed": {"label": "failed", "style": {"tone": "danger", "color": "#e5484d"}}, "…": {}},
  "resolutions": {"receive": "receive the changes from GitHub first", "…": "…"},
  "dangers": {"high": {"label": "High risk", "style": {"tone": "danger", "color": "#e5484d"}}, "…": {}},
  "tones": {"neutral": "#8b8d98", "info": "#0090ff", "ok": "#30a46c",
            "warning": "#ffb224", "danger": "#e5484d", "progress": "#12a594"}
}
```

- `actions`: one entry per goal of §7, always all of them, in nixctl's order (system:
  apply, apply-home, update, rollback; repo: receive, commit, sync, publish; lock:
  flake-update, lock-hold, lock-release, lock-reset; store: optimise, gc, clean).
  `label`/`description` are localized (`--lang`). `group` is `system|repo|lock|store`.
- `danger` (`none|low|high`) is engine policy: `none` only touches the checkout or the
  store and can be redone; `low` builds, activates or changes what the next apply brings
  (a rollback undoes it); `high` reaches the other machines, switches at once or deletes.
- `confirm`: `simple` (show the plan, confirm once) or `double` (a second, explicit
  confirmation: sync, publish, rollback); `none` is reserved. Whatever the goal's
  `confirm`, a plan with a warning of `danger: "high"` is confirmed twice (a cleanup
  that leaves nothing to roll back to).
- `needs_password`: the plan has a privileged step.
- `available`/`reason`: `reason` is the plan's first blocker (`{code, message}`) or a
  nothing-to-do warning (`nothing_to_receive`, `nothing_to_sync`); `null` when available.
  Blockers that only ask for an argument the interface supplies (`no_host`, resolved by
  choosing a host; `hold_which`, which input) do not make an action unavailable.
- `badge`: `{count, text}` (incoming commits for receive/update; what commit/sync/publish
  would take; held inputs for lock-release) or `null`.
- `variant`: `flake-update` is `repo` (it updates the factory lock: the authority, or
  every machine without a policy) or `local` (this machine's own lock); the label and
  description follow it. Other goals: `null`.
- How it is computed: each entry **is the plan of its goal** (`make_plan`, the same
  rules `plan` and `run` use) with the cheap inputs only: no send check (rule 11) and no
  profile reads (`clean` uses its default preset), so it costs milliseconds and reads
  nothing beyond the status document. The plan stays the final word: an action listed as
  available may still be blocked by what only its full plan looks at.
- `texts`: names for the codes interfaces show: summary `levels`, plan/run `steps` (by
  step id: `label`, `running`), run `step_states` (`pending|running|ok|failed|skipped`),
  blocker `resolutions` and `dangers`. Shared catalog keys: `state.level.*`,
  `state.step.*`, `state.step_running.*`, `state.step_state.*`, `actions.resolution.*`,
  `actions.danger.*`, `actions.goal.*`, `actions.goal_hint.*`.
- **Colours are suggested, not owned.** Actions, decision choices (§7), warnings,
  levels, steps, step states and dangers carry `style: {tone, color}`. `tone` is one of
  `neutral|info|ok|warning|danger|progress`; `color` is nixctl's suggestion for it, from
  the one palette in `nixctl_lib/style.py` (`texts.tones` lists it), which
  `~/.config/nixctl/config.toml` may change per tone:

  ```toml
  [ui.colors]
  danger = "#ff3b30"   # #rrggbb; anything else is ignored
  ```

  Tones: danger `none→ok`, `low→warning`, `high→danger`; warnings `none|low→warning`,
  `high→danger`; choices `none→neutral`; levels `ok→ok`, `info→info`, `warn→warning`,
  `error→danger`, `unknown→neutral`; steps `progress`; step states `pending|skipped→
  neutral`, `running→progress`, `ok→ok`, `failed→danger`. An interface uses
  `style.color` unless it overrides that **tone** itself (the Noctalia panel: a per-tone
  table, empty by default, §11); it never decides what is dangerous, only how it looks.
- Old clients ignore both keys. A client that finds no `actions` (an older nixctl) says
  so (§11) rather than guessing availability.
- `tools/make-action-fixtures.py` writes `actions`/`texts` into the status fixtures and
  `choices`/`danger`/`style` into the plan fixtures from the engine itself; the test
  suite fails when they are out of date.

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
                 "options": ["keep", "import"], "default": "keep",
                 "choices": [{"id": "keep", "label": "Keep them on this machine", "description": "…",
                              "danger": "none", "style": {"tone": "neutral", "color": "#8b8d98"}},
                             {"id": "import", "label": "Import them into the repository", "description": "…",
                              "danger": "low", "style": {"tone": "warning", "color": "#ffb224"}}]}],
  "steps": [
    {"id": "fetch", "kind": "fetch", "label": "…"},
    {"id": "receive", "kind": "fast_forward", "label": "…", "from": "a1", "to": "b2"},
    {"id": "reload", "kind": "reload", "label": "…"},
    {"id": "dots", "kind": "dots_sync", "label": "…"},
    {"id": "roll", "kind": "roll", "label": "…", "inputs": ["engram"]},
    {"id": "build", "kind": "build", "label": "…", "target": "system"},
    {"id": "switch", "kind": "switch", "label": "…", "privileged": true},
    {"id": "verify", "kind": "verify", "label": "…"}
  ],
  "warnings": [{"code": "offline", "message": "…", "danger": "none",
                "style": {"tone": "warning", "color": "#ffb224"}}]
}
```

`decisions[].choices` names each of `options` (same order) with a localized `label`,
`description`, `danger` and `style`; interfaces show those instead of the ids.
`warnings[].danger` (`none|low|high`, §5.1): `clean_no_rollback` and `clean_boot_stale`
are `high`, deletions (`gc_no_return`, `clean_no_return`) and `reconcile_dirty` `low`.
Blocker `resolutions` stay ids; their names are `texts.resolutions` (§5.1). Steps that
count something carry `count` (`commit`: the paths it takes; `publish`'s `push`: the
commits).

`ok` is `blockers == []`. A run refuses to start when the plan has blockers
or when a decision has no `--decide` value and no default. A `--decide` naming a
decision the plan does not have is an error (`unknown_decision`), except
`send_partial` (the check may no longer find anything to hold back): an interface
reads the plan's `decisions` first and only sends those. `plan --decide` returns the
plan for those choices (`chosen`); an interface plans again when a choice changes
instead of guessing what it changes. The plan of `gc` and `clean` also has `presets`
(§8.1) and `preset` (the one it is, or null). Self-correction
rules for `update` (from the config repo's `docs/NIX.es.md`):

1. Diagnose before importing or building (status with `--fetch`).
2. If only incoming commits are missing, the tree is clean and a
   fast-forward is possible: receive, then **reload** (re-run the plan with
   the received code) before touching dotfiles. Never import local dotfiles
   while behind the remote.
3. Dotfiles: unchanged-locally → accept incoming; changed only locally →
   keep (decision `dots_local`: keep | import); changed on both sides, missing
   baseline, or file/directory clash → blocker `dots_conflict` with the paths.
4. Diverging for a while is normal (each machine commits and applies offline).
   When both sides moved, the receive step puts this machine's commits on top
   of the remote (`rebase`); nothing is pushed (that is `publish` or `sync`).
   A real conflict aborts the rebase, leaves the checkout as it was and blocks
   with `rebase_conflict` naming the paths. Tracked edits must be committed or
   backed up first: warning `reconcile_dirty`, and the step blocks with
   `dirty_tree` if they are still there. Offline → warning `offline`; local
   apply still allowed, but never claim "up to date".
5. Build before switching; verify after (new failed units compared with
   before); on failure the previous generation stays active and the end event
   says `rollback_available`.
6. `update` never runs `nix flake update`.
7. Local edits are never discarded. Decision `local_changes` (`keep` |
   `stash`) when the tree is dirty: `stash` moves every edit, new files too,
   to a branch `nixctl/backup/<YYYYmmdd-HHMMSS-micro>` (a stash-shaped commit:
   `git stash apply BRANCH` restores it) and drops the stash entry; only the
   newest 10 backup branches are kept.
8. Commits made by nixctl carry the trailer `Nixctl-Host: <hostname>`, since
   every machine may commit with the same Git identity.
   nixctl commits under Ariadne's edit lock (`<git common dir>/ariadne.flock`,
   Ariadne SPEC §1.4), so no `spec --yes` writes between reading the changes and
   the commit; it waits up to 300 s, then fails without committing.
9. Authority (a soft policy against accidents, not authentication): the config
   repo's `.nixctl.toml` may name one machine that decides what is shared:
   `[authority] host = "NAME"`, `local = [globs]` (default
   `["hosts/{host}/**", "users/*/on/{host}.toml"]`, `{host}` being the
   machine's profile). On any other machine `flake-update` writes the machine's
   own lock instead of the factory lock (rule 10), the send check holds back what touches a
   path outside `local` (rule 11: it can be proposed on `proposals/<host>`), and, as
   the last guard, the push step of `publish`/`sync` blocks with `authority` when an
   outgoing commit it would push touches such a path; those commits stay local.
   Without a send check (`--no-check`, offline) `sync` warns which edits stay local
   (`authority_shared`). Commit, apply and receive are never restricted, except that
   the repo's `flake.lock` is never committed off the authority. No file or no table:
   no restriction.
10. Versions per machine, like a distribution. The authority (or every machine, without
   a policy) updates and publishes the repo's `flake.lock`: the **factory lock** (`nix
   flake update --commit-lock-file`, as before); it may be older than what machines run.
   Every other machine keeps a full **lock of its own** outside the repo,
   `$XDG_STATE_HOME/nixctl/locks/<repo-id>/flake.lock` (`<repo-id>` = the checkout's
   directory name and the first 12 hex digits of the SHA-256 of its absolute path), and
   being ahead of the factory lock is the normal case, not an exception. Its
   `flake-update` runs `nix flake update --reference-lock-file <its lock, else the
   factory lock> --output-lock-file <its lock> <every top-level input but follow_repo
   and holds>`; the factory lock is only read.
   The version used for each top-level input is the **newer** of the two (by
   `lastModified`), so a newer factory version comes in by itself, as an upgrade does.
   Nix builds the merged lock, not nixctl: `nix flake lock --reference-lock-file
   <factory lock> --output-lock-file <its lock> --override-input NAME URL` for each
   input where this machine is newer or held (`URL` = the node's `locked` as a flake
   reference pinned by `rev` and `narHash`: `github:`/`gitlab:`/`sourcehut:`,
   `git+`/`hg+`, `tarball+`/`file+`, `path:`; another kind keeps the factory version).
   It runs before nixctl evaluates anything whenever the factory lock, the policy, the
   lock of its own or the holds changed since the last merge (`merged.json` next to the
   lock). New inputs come from the factory lock; removed ones go; nested inputs and
   `follows` are Nix's. When nothing here is newer, the lock of its own is removed and the
   factory lock is used as it is. Every build, switch and host list nixctl runs gets
   `--reference-lock-file L` (with `--output-lock-file L` when Nix may have to lock a new
   input, never the repo's file) or, without L, `--no-write-lock-file`. Ariadne gets
   `ARIADNE_REFERENCE_LOCK_FILE=L`, which it must pass to its own `nix eval`. The send
   check merges the same way against each candidate's own flake.lock.
   **follow_repo.** `.nixctl.toml` `[lock] follow_repo = [NAMES]` lists the inputs the
   whole system depends on (its compiler, its manager…): they always take the factory
   version on every machine, since the repo's files are written for them. Whoever adds
   to the flake an input the whole system depends on must add it there. Only the
   authority changes that file, so every machine has the same list; a name the flake does
   not have is pointed out (`follow_missing` in the status, warning `follow_missing` in
   `flake-update`, a line on stderr before `nixctl check`).
   **Holds** are the exceptions, like `apt-mark hold`: `lock-hold --input NAME` keeps an
   input at the version this machine uses now (`holds.json` next to its lock: `{"version":
   1, "inputs": {NAME: {"url", "locked", "since", "reason"}}}`) even when the factory lock
   or a local update brings a newer one; `lock-release` lets it move again. A follow_repo
   input cannot be held (`hold_follow_repo`); the authority holds nothing
   (`hold_authority`). `lock-reset` keeps holds (warning `holds_kept`).
   Nothing of this is in the checkout: a received `flake.lock` never conflicts, and
   `commit`/`sync` never commit `flake.lock` off the authority (warning
   `lock_stays_local`; a commit of only that file is blocked, `lock_not_committed`).
11. Partial sends. Before `sync` and `publish` push, the plan (and again the run, step
   `send_check`) evaluates what would be sent in a temporary detached `git worktree`
   under `cache_dir` (never in the checkout), with rule 10 (the candidate's own
   `flake.lock` as factory lock, merged with this machine's lock and holds): every
   `nixosConfigurations.<H>.config.system.build.toplevel.drvPath`, every
   `homeConfigurations.<U>.activationPackage.drvPath`, and Ariadne's `check --json`
   (its cache redirected to a throwaway directory). The candidate is the remote
   branch, then the outgoing commits (cherry-picked), then the uncommitted edits (as
   patches; untracked files copied). It **breaks** when a target that evaluated on the
   remote branch fails, a new target fails, or Ariadne reports an error the remote
   branch did not have. Units: an uncommitted file (a rename is both paths; a new Nix
   file goes with the changed Nix files that name it); outgoing commits are never
   rewritten: the largest prefix that evaluates is what can go (bisected), and the
   uncommitted edits above a commit that stays, stay. Spec TOML files are one unit
   each (Ariadne-Op granularity is future work). The search removes the units the new
   errors name (a unit path in Nix's message, Ariadne's `file`), evaluates again,
   cascades, bisects an error that names none, and stops after 6 candidate
   evaluations (`NIXCTL_SEND_MAX_EVALS`): what was not verified stays (`unverified`).
   Off the authority, units outside `local` are held (`shared`), and what goes to the
   remote branch is evaluated without them. The repo's `flake.lock` is not a unit off
   the authority. Results are cached in `cache_dir/send-check.json` by a fingerprint
   (remote sha, HEAD, each edited file's content hash, the winning lock, host,
   policy); the base evaluation by remote sha and lock.
   When something cannot go, the plan has decision `send_partial` (no default: the
   user must choose) with options `partial` (commit only what goes, under Ariadne's
   lock, and push it; with commits held, push `HEAD~k`), `propose` (as `partial`, then
   commit the held part separately and push `HEAD` to `proposals/<host>`, forced: the
   machine's own branch, for the authority to review), offered off the authority when
   something is held, and `keep_local` (nothing is committed, rebased or pushed).
   The decision carries `message` (the dialog: "These changes cannot be sent
   because: <per item: reason, machine, error>. Would you rather send the partial
   changes? They would go: … They stay here: …"), `send`, `keep`, `propose`,
   `branch`, `reasons` (`{code: breaks|check|shared|conflict|unverified|above, item,
   host?, error?, authority?, message}`) and `fingerprint`. Nothing can go and nothing
   can be proposed: blocker `send_blocked`. The run re-checks; a different fingerprint
   blocks with `send_breaks` (open the plan again), and a file edited after the check
   blocks the commit with `send_changed`. Edits left uncommitted are stashed around
   the rebase and put back. A check that cannot run (no `nix`, a git failure) is
   warning `send_unchecked`, and sending goes on as before.
12. Replay as edits. When the rebase of rule 4 clashes and every local commit is only
   Ariadne ops (`ariadne ops BASE..HEAD`, Ariadne SPEC §1.6: listed, `manual: false`,
   not a merge, and touching nothing but the four spec-file patterns), the receive
   step replays the ops onto the remote instead of stopping (`ariadne spec replay
   --onto <remote>`, §1.9): a dry run first (if the result would not evaluate, the
   text conflict stands); then the local commits are kept on
   `nixctl/backup/<stamp>-commits`, the branch is `git reset --keep` to the remote,
   `spec replay --yes` writes the files and nixctl commits them under Ariadne's lock
   as `replay(<host>): N ops`, one `Ariadne-Op` trailer per applied op. Ops that clash
   or that the remote no longer allows are not applied: they are kept in
   `state_dir/replay-pending.json` (status `repo.replay_pending`, plan warning
   `replay_pending` on update/receive/sync) for the machine to decide with `spec`. If
   writing fails, the branch goes back to the local commits (`replay_failed`).
   Without an Ariadne that has `ops` (`ariadne commands`), the text conflict stands.
   The run unit gets `NIXCTL_ARIADNE`, so it uses the package's Ariadne.
   Commits get those trailers from `ariadne ops infer --base HEAD <spec files>` (§1.6):
   every commit nixctl makes (`commit`, `sync`, a partial send) puts the spec files
   whose change is exactly some ops in a commit of their own, with one `Ariadne-Op`
   trailer per op, and the rest (inexact spec files, modules, dotfiles) in a second
   commit without them. If Ariadne cannot say, it is one commit without trailers, as
   before (`infer_failed` in the log).

13. Rolling inputs. `.nixctl.toml` `[lock] rolling = [NAMES]` lists top-level inputs
   that are refreshed from upstream **before every build**, not only when someone asks
   for `flake-update`: a rolling release inside a pinned system. It is repo-wide policy,
   like `follow_repo` and the authority, so only the authority changes that file and
   every machine has the same list.

   **This is the one place where nixctl stops being reproducible, and it is deliberate.**
   Everywhere else the scheme is strict: the factory lock pins every input, a machine's
   own lock is a full lock too, and the same checkout builds the same system. A rolling
   input gives that up for itself alone: the same checkout can build two different
   systems, and a bad upstream commit breaks the build until the next one. Nothing else
   in nixctl does that, and nothing else should.

   **Why it exists.** Without it the only way to keep a handful of packages current is
   `flake-update`, which moves **every** input — nixpkgs included — so keeping one
   daily-moving tool fresh drags in a whole-system rebuild. That cost is larger than the
   thing it buys, so in practice the update gets postponed and the tool goes stale
   anyway. Rolling separates the two questions: the system moves when the authority
   decides, and the few pieces that are developed daily move on their own. A purist
   would keep the list empty and accept the staleness; this is the best trade found, not
   an oversight, and it is confined to exactly the names in that list.

   **Where it is written.** A rolling input never touches the repo's `flake.lock`, not
   even on the authority: a machine with rolling inputs keeps a lock of its own (rule
   10) even when it is the authority, and the refresh writes only that file. So the
   factory lock stays whatever the authority last published, and `flake-update` on the
   authority still updates and commits it exactly as before.

   **When it runs.** Goals that build (`update`, `apply`, `apply-home`) get a `roll`
   step, of kind `roll`, before `build` and after `receive`/`dots`, whenever
   `roll_targets` is non-empty. It runs
   `nix flake update --reference-lock-file <the lock in use> --output-lock-file <this
   machine's lock> NAME…` and then merges again (rule 10), so the step is what makes
   the build see the new versions. A refreshed input is simply one where this machine
   is ahead of the factory lock, which is rule 10's normal case; nothing else changes.
   Without network the step fails like any other (`roll_failed`): the build does not
   fall back to the pinned version.

   **Rolling and follow_repo together.** Naming an input in both lists is the strongest
   setting, not a contradiction: it **rolls** and it **cannot be held**. follow_repo
   exists so a machine never builds the new repo with an old tool; a roll brings
   upstream's newest, which is never older than the factory pin, so it already gives
   that and more. What `follow_repo` still contributes is the hold refusal
   (`hold_follow_repo` names every declared follow_repo input), so the system's own
   tools — its compiler, its manager — roll and nobody can pin them back. For merging
   and for the status, rolling wins: the factory lock decides only for
   `follow_repo` minus `rolling` (`effective_follow`), and such an input is reported
   with `follows_repo: false`, `rolls: true` and `newer: "local"` once it is ahead. The
   price is that two machines that build at different times can be on different
   revisions of that tool, which for a forward-compatible tool of one's own is the
   accepted cost.

   **What it will not do.** A **hold wins over rolling** on the machine that holds it
   (`lock-hold` is the explicit, machine-local exception, `lock-release` lets it roll
   again), so a held input is not in `roll_targets` — but a follow_repo input cannot be
   held in the first place. A name the flake does not have is pointed out and skipped
   (`rolling_missing` in the status and as a plan warning), like `follow_missing`.

   **Saying so.** Every plan that builds carries the warning
   `rolling_unreproducible`, listing the inputs, with danger `low` — never `high`, or
   every apply would be confirmed twice and the warning would stop being read.

   **Status.** The `lock` section carries `rolling` (the policy, in file order),
   `rolling_missing` (names the flake does not have) and `rolling_targets` (what the
   next build would refresh here: the policy minus holds and missing names); each entry
   of `inputs` carries `rolls`.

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
the helper call. Warnings: `clean_no_rollback` (only the current one stays; also `gc --keep-current`),
`clean_no_return` (otherwise, whenever generations go: they cannot be rolled back to;
`gc --older-than` says it as `gc_no_return`), `clean_nothing_to_delete`, `clean_no_collect` (generations go but nothing is
collected), `clean_boot_stale` (system generations go without `bootloader`),
`clean_optimise_auto` (`auto-optimise-store = true`) or `clean_optimise_slow`.

**Presets.** `clean --preset NAME` takes the retention and the steps from a preset
(`--preset` alone: the default one); it does not combine with the retention or step
flags (`invalid_preset`) or with another goal. `nixctl_lib/clean.py` holds the list, and
`status.cleanup` and the plan of `gc`/`clean` (`presets`) show it, localized, so no
interface keeps retention numbers of its own: `recommended` (default: keep the newest
`gc_keep` (5) generations and those younger than `gc_older_than_days` (14), boot entries,
collect), `deep` (`danger`: only the current one, boot entries, collect, optimise) and
`garbage` (collect only). Each is `{id, label, hint, default, danger, options}`, `options`
using the plan option names (`keep`, `older_than`, `keep_current`, `boot_entries`,
`collect`, `optimise`).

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
- **panel**, titled «Estado de Nix» / "Nix status" (id `panel`), with sections: *Status* (machine, repo, system, dots, actions with
  plan preview and confirmation), *Run* (live steps + log from
  `nixctl watch --current`), *Storage* (disk rings, store size graph,
  generations with sizes, cleanup with the presets of `status.cleanup` or a custom age (`gc --older-than`), optimise), *History* (runs).
  The panel renders `status.actions` and `texts` (§5.1) and the plan's `choices`: it
  keeps no goal names, hints, risk table, availability rules or translations of engine
  codes. Layout is its own (apply is the main button; store goals in *Storage*;
  `lock-hold`/`lock-release` per input in the versions card; the rest listed in nixctl's
  order, unavailable ones dimmed with `reason.message`), and so are glyphs. Colours are
  `style.color` unless `lib/format.luau` `TONE_OVERRIDE` (per tone, a theme role or
  `#rrggbb`; empty by default) says otherwise. `confirm: "double"` or a plan warning with
  `danger: "high"` needs a second press of Start. A status without `actions` (an older
  nixctl; the plugin ships with nixctl, so this only happens with a hand-set `command`)
  shows "update nixctl" and the terminal button instead of guessing.
  The header (title, refresh, terminal, close) also holds the optional
  **Configuration** button (§15.1).
- **control-center shortcut**: shows summary, click opens the panel.
- Setting `command` (default `"nixctl"`) so development can use
  `tools/fake-nixctl`, which serves `tests/fixtures/*.json`.
- Setting `storage_advanced_view` (`string_list`, default `[]`): command of
  the external storage viewer (§14.7).
- Setting `config_view` (`string_list`, default `[]`): command of the external
  configuration viewer (§15.1).

`nix/home.nix` (`homeModules.default`, option `programs.nixctl.enable`) puts
the package in `home.packages`, adds the plugin as a `path` source and enables
it **while keeping the official and community sources** (an explicit source
list replaces the defaults), and adds `nixctl` to
`programs.noctalia.extraPackages`. It also installs a user timer running
`nixctl stats --refresh` daily. Options `programs.nixctl.storage.advancedView`
and `programs.nixctl.config.view` (lists of strings, default `[]`) are written to
the plugin settings `storage_advanced_view` and `config_view` when non-empty;
the same keys in `programs.nixctl.noctalia.settings` win over them.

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
  `state.step.<step>`, `state.step_running.<step>`; interfaces read them already
  rendered from `status.texts` and `status.actions` (§5.1), not from the catalogs.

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

The configuration compiler and the graph CLI are **Ariadne** now
(github:ZeroCode0c/ariadne; its `docs/SPEC.md` §1 is the graph, the views, the
guarded edits and the cache, §2 the compiler, and `docs/DESIGN.es.md` the design).
nixctl keeps `graph`, `check`, `explain` and `spec` (with `spec batch`) as
wrappers, so the Noctalia plugin and the viewers do not change:

- Which commands: whatever `ariadne commands --json` lists (Ariadne SPEC §1.8), kept
  in `cache_dir/ariadne-commands.json` per Ariadne executable (real path, mtime,
  size); an Ariadne without that command means `graph check explain spec`. nixctl's
  own commands and goals win on a name clash. A `schema` other than 2 is refused
  (`graph_schema`). Interfaces talk only to nixctl, so everything Ariadne offers
  (`ops`, `diff`, …) reaches them this way.
- `nixctl [--lang L] <command> ARGS…` runs `ariadne --lang <nixctl's language>
  --flake <repo> <command> ARGS…` (the program in `$NIXCTL_ARIADNE`, which the
  package sets, else `ariadne` on PATH) with the same stdin, stdout, stderr and
  exit code: the documents and error codes are Ariadne's, which kept nixctl's.
  It adds `ARIADNE_REFERENCE_LOCK_FILE` when this machine has a lock of its own (§7 rule 10).
  Without Ariadne: `graph_no_ariadne` (exit 2, a document with `--json`).
- Ariadne evaluates `.#ariadne.graph` and, failing that, `.#nixctl.graph`.
- The cache: Ariadne keeps `cache.graph` (`$XDG_CACHE_HOME/ariadne/graph.json`); after each call
  nixctl copies it (atomically) over `cache_dir/graph.json`
  (`~/.cache/nixctl/graph.json`) when Ariadne rewrote it, so whoever watches the old
  path still sees every evaluation. Transitional: viewers should move to Ariadne's.
- Ariadne's text messages say `ariadne:` where they said `nixctl:`, and the hint
  after an edit no longer names `nixctl run apply`.

### 15.1 Viewers

The panel's header (§11) gains a **Configuration** button («Configuración»), after
the title and before refresh, when the plugin setting `config_view` (Home Manager:
`programs.nixctl.config.view`) is a non-empty list of strings. The rules are those
of §14.7: program first, run detached and without a shell (a leading `~` in the
program is expanded); clicking it closes the panel (a launch failure notifies and
keeps it open); default empty: no button; any other value: no button and one
warning in Noctalia's log. It sits in the header so it is there on every tab, in a
plan preview and when `status` fails. The panel passes the viewer nothing: a
configuration viewer reads the documents of the commands above (`graph --json`,
`cache_dir/graph.json`) and edits only through them (`spec`, `spec batch`).

## 16. Configuration compiler

Moved to Ariadne (its SPEC §2). `nixctl.lib.compiler` re-exports
`ariadne.lib.compiler` for one version, with `namespace` defaulting to `"nixctl"`
(Ariadne's default is `"ariadne"`) and an evaluation warning.

## 17. Converge (`nixctl converge`)

Takes this machine to what the repo declares, from wherever it is: freshly installed,
outdated or up to date. One operation, because installing and rescuing only differ in the
starting point. A flake offers it as its default app (`nix run .`). It needs Nix, git, the
network, a terminal and `sudo`; nothing the system being built would install, polkit
included. It never commits or pushes.

Order: which machine this is (config.toml, the hostname, or asked) → fetch, and receive if
there is something (accepted with the whole `update` plan) → roll (§7 rule 13) → hardware
(§17.3) → nothing to do if the evaluated system is the running one and no file changed →
the `apply` plan, accepted unless it is what was accepted before receiving → build and switch.
`--host NAME` skips the first question. Exit codes: 0 done or up to date, 1 not confirmed or
the run failed, 2 error, 130 cancelled.

It refuses (`other_user`, `other_uid`, `other_clone`) a machine whose normal users do not
include the person running it, whose uid for them is another, or whose
`programs.nixctl.repo` is not this clone.

### 17.1 The repo decides which nixctl builds

The installed nixctl is replaced only when a build it makes succeeds, so an outdated one
would decide how the new system is built. If the flake exposes `packages.<system>.nixctl`,
every run with a system or home `build` step obtains it first, with the lock of the build
(`nixctl_lib/tool.py`). If it is another package and its `nixctl _handover` prints the same
protocol (`1`), the process becomes it: `_exec ID --resume STEP` makes its own plan and goes on
from STEP, and hands over to nobody. A flake without that attribute, or a nixctl run from a
checkout, goes on as it is. One that does not build stops the run (`tool_build_failed`) before
anything else is built.

### 17.2 Policy and template machine

`.nixctl.toml`:

```toml
[converge]
template = "TEMPLATE"        # the machine new ones are copied from
person = "person"            # the user new people are copied from
detect = "path/to/program.py"
notes = ["shown when a machine converges for the first time"]
```

The template is a real machine of the flake, so it is evaluated with the others, but
`hosts` does not list it and `update`, `apply` and `apply-home` refuse it (`template_host`).
Creating a machine copies the tracked files of `hosts/`, `users/` and `sets/` whose path names
the template, with the name replaced in paths and text, the quoted person's name replaced by
the user's, and `system.stateVersion` set to the installed release. If `users/<user>/user.toml`
does not exist, the person's files are copied too, asking for the `@git-name@` and
`@git-email@` marks. The flake must take its machines from the directories of `hosts/`.

### 17.3 Hardware

A machine is usually declared before it exists, with made-up hardware. The declared
`fileSystems` on `/dev/…` are compared with what is mounted (`hardware.mismatches`; one with
`nofail` or `noauto` may be absent). If they differ, `hosts/<H>/hardware.nix` is replaced by
`nixos-generate-config`'s output, without FUSE mounts; if not, it is left as it is.

`detect` knows the repo's own primitives. It runs with nixctl's Python as `program --host H
--person P --uid N [--new-person]` in the repo, writes nothing, and prints `{"edits": [EDIT…],
"ask": [{"question", "default", "options": [{"label", "edits"}]}]}`, where EDIT is one of
Ariadne's `spec batch`, which applies them.

Files are written, evaluated and shown before asking; a no, an error or Ctrl-C puts every one
back byte for byte. Once accepted they stay, even if the build fails. A build of `converge`
checks the disks again and stops with `hardware_mismatch` before building.

### 17.4 sudo instead of polkit

The run is a child of the terminal, not a user unit (sudo remembers the password per
terminal); its summary has `pid`. The user evaluates; root only realises the derivation, with
the `nix.settings.substituters` of the configuration being built (Nix ignores the ones an
ordinary user asks for, and a new machine does not know them yet), and runs this package's own
`nixctl-helper`, with the validation of §8. The password is asked once and kept fresh until
the end. Ctrl-C cancels, except while switching.
