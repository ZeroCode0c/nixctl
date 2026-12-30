# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Fixed
- `nixctl_lib/storage/graph.py` nested one f-string inside another using the same quote and
  carrying a backslash, which needs PEP 701 (**Python 3.12**) while the project supports
  3.11 (`requires-python = ">=3.11"`). It was a syntax error there, so the six
  `test_storage_*` files that import the module failed at collection and the `test (3.11)`
  CI job had been red since it was introduced, on every commit. The digest now goes in a
  local, and the whole tree parses and the suite runs under 3.11 (799 passed, 57 skipped;
  the skips are luau and `NOCTALIA_SRC`, not the version). No behaviour change: the id is
  the same string. Note for the future: this class of error cannot be caught from a newer
  interpreter — `ast.parse(..., feature_version=(3, 11))` accepts it — so the 3.11 job is
  the only guard, and a red one must not be left unread.
- A failed build reported **the first `error:` nix printed**, not the last message it
  happened to emit (`actions.failure_detail`). With `auto-optimise-store` on, nix relays the
  daemon's store-optimiser progress (`linking '…' to '/nix/store/.links/…'`) at error level,
  so the last entry was routinely not the failure: one real case blamed the store while the
  cause — a substituter whose 123.6 MB NAR kept dying over a VPN tunnel — sat a hundred lines
  above, and sent the diagnosis to the disk and the daemon instead. A progress line is never
  a cause. nix's own suggestion (`(try '--fallback')`) is now repeated instead of swallowed.

### Added
- **`nixctl converge`** (SPEC §17): one command that installs a machine, rescues an outdated
  one or does nothing on one that is up to date. It needs only Nix, git, the network and
  `sudo`: never polkit, nor a nixctl already installed. It corrects made-up hardware (disks,
  and whatever the repo's own detector recognises) and creates machines from a template one
  (`[converge]` in `.nixctl.toml`). Tested in a VM with a person typing (`checks.converge`).
- **The repo decides which nixctl builds it** (SPEC §17.1): a flake that exposes
  `packages.<system>.nixctl` gets its systems built by that one. An outdated nixctl used to
  build the new system by its own old rules, and only the next build had the new ones.
- Storage and network additions that a configuration carried as patches: grouped store links
  in the displayed log and the optional *Network* button (`network_view`).
- **Rolling inputs** (SPEC §7 rule 13): `[lock] rolling = [NAMES]` in `.nixctl.toml` names
  top-level inputs that are brought from upstream **before every build**, not only when
  someone asks for `flake-update` — a rolling release inside a pinned system. Goals that
  build (`update`, `apply`, `apply-home`) get a `roll` step before `build`, which runs
  `nix flake update <names>` into this machine's lock and merges again (rule 10), so a
  rolled input is simply one where this machine is ahead of the factory lock. **It never
  touches the repo's `flake.lock`, on any machine:** a machine with rolling inputs keeps a
  lock of its own even when it is the authority, so the published factory lock stays put
  and `flake-update` on the authority behaves exactly as before.

  Rolling is **the one place where nixctl stops being reproducible, and it is
  deliberate.** Everywhere else the same checkout builds the same system; a rolling input
  gives that up for itself alone. It exists because the only other way to keep a handful
  of daily-moving packages current is `flake-update`, which moves *every* input, nixpkgs
  included — so keeping one tool fresh drags in a whole-system rebuild, the update gets
  postponed, and the tool goes stale anyway. A purist would keep the list empty and accept
  the staleness; this is the best trade found, and it is confined to exactly the names in
  that list. Every build plan says so (`rolling_unreproducible`, danger `low`, never
  `high`, or every apply would be confirmed twice and the warning would stop being read).

  Naming an input in **both** `rolling` and `follow_repo` is the strongest setting, not a
  contradiction: it rolls *and* cannot be held, which is what the system's own tools (its
  compiler, its manager) want — a roll is never older than the factory pin, so it already
  gives what follow_repo is for. Rolling wins for merging and for the status
  (`effective_follow`); the hold refusal still covers every declared follow_repo name. A
  **hold otherwise wins over rolling** (`lock-hold` is the machine-local exception,
  `lock-release` lets it roll again); a name the flake does not have is pointed out and
  skipped (`rolling_missing`). Status carries `rolling`, `rolling_missing`,
  `rolling_targets` and a per-input `rolls`, and the panel's Versions card shows them.
- Ariadne bumped to c32b6ac: two verbs that nixctl relays as its own (`nixctl disconnected`,
  what is in the catalog and in use on no machine with the date it stopped and why; and
  `nixctl uses NAME`, which halves name something), `[pending]` entries with their age, and
  a half asking for an input the instance does not pass now being a named error.
- The repo is also looked for **upwards from the current directory**: a directory with both
  `flake.nix` and `.nixctl.toml` is an instance of the compiler, and `load_config()` uses the
  nearest one when neither the environment nor `config.toml` names a repo (SPEC §3).
  `Config.repo_source` says where the repo came from (`env|config|cwd|default`). Before this,
  `nixctl explain` run from inside the repo being edited answered that there is no flake in
  `/etc/nixos`, while `make` worked only because it passes `NIXCTL_REPO` itself.
- Plugin: an optional *Configuration* button («Configuración») in the panel's header opens an external configuration viewer, like Storage's *Advanced view*: setting `config_view` (a program and its arguments, run detached without a shell; empty = no button), Home Manager option `programs.nixctl.config.view` (SPEC §15.1).
- Commits carry `Ariadne-Op` trailers: spec edits that are exactly ops (`ariadne ops infer`) go in a commit of their own, the rest in a second one, so receive can replay them. Ariadne bumped to 584fc14.
- Receive replays this machine's spec edits as Ariadne ops when the text rebase clashes and every local commit is only ops (two machines adding different packages to one list no longer conflict); clashing ops are kept in `replay-pending.json` for the machine to decide (SPEC §7 rule 12). Ariadne bumped to a8b06b2.
- Actions catalog (SPEC §5.1): `status --json` has `actions`, one entry per goal in nixctl's order with its localized `label`/`description`, `group`, `danger` (`none|low|high`), `needs_password`, `confirm` (`simple|double`), `available` and `reason` (`{code, message}`), `badge` and `variant` (`flake-update`: `repo|local`). Each entry is the goal's own plan computed without the costly facts, so interfaces stop copying the planner's rules. `texts` names the engine's codes (levels, steps, step states, resolutions, dangers).
- Plans: `decisions[].choices` (`{id, label, description, danger, style}`) and `warnings[].danger`; a plan with a `high` warning is confirmed twice. Steps that count carry `count`.
- Suggested colours: actions, choices, warnings, levels and steps carry `style: {tone, color}` from one palette (`nixctl_lib/style.py`), configurable per tone in `config.toml` `[ui.colors]`; interfaces may override a tone.
- `lock-hold` with nothing holdable blocks with `nothing_to_hold`; the CLI lists each decision option with its name.
- `tools/make-action-fixtures.py` keeps the fixtures' engine-described parts in sync (checked by the tests).
- Cleanup presets, one list for every interface: `clean --preset [NAME]` (`recommended`, the default: keep the newest `gc_keep` (5) generations and those younger than `gc_older_than_days`, boot entries, collect; `deep`; `garbage`), listed localized in `status --json` (`cleanup`) and in the plan of `gc`/`clean` (`presets`, `preset`). New config key `gc_keep`.
- Every cleanup that deletes generations warns that they cannot be rolled back to (`clean_no_return`, `gc_no_return`; `gc --keep-current` warns `clean_no_rollback`).
- Partial sends (SPEC §7 rule 11): before `sync`/`publish` push, every machine's system and Home Manager configuration and Ariadne's `check` are evaluated in a temporary worktree with what would be sent. If something breaks (or, off the authority, is shared), the plan asks, file by file and with the error: send the part that evaluates (`partial`), also propose the held part on `proposals/<host>` (`propose`), or keep everything here (`keep_local`). Outgoing commits are never rewritten: the largest prefix that evaluates is what can go. `--no-check` skips it.
- Versions per machine, like a distribution (SPEC §7 rule 10): the repo's `flake.lock` is the factory lock, which only the authority updates; every other machine keeps a full lock of its own outside the repo (`~/.local/state/nixctl/locks/<repo-id>/flake.lock`), updated by `flake-update` and never committed or sent. Each input uses the newer of the two, so newer factory versions come in by themselves; Nix builds the merged lock (`nix flake lock --reference-lock-file … --override-input …`) and every build and evaluation uses it (`--reference-lock-file`). `.nixctl.toml` `[lock] follow_repo` lists the inputs the whole system depends on, which always take the factory version. Holds (`lock-hold`, `lock-release`) are the explicit exceptions, like `apt-mark hold`; `lock-reset [--input NAME]` returns to the factory versions. The repo's `flake.lock` is never committed off the authority.
- Every command `ariadne commands --json` lists is handed to Ariadne (`ops`, `diff`, …), not only `graph|check|explain|spec`; an unknown schema is refused (`graph_schema`).
- Authority: the config repo's `.nixctl.toml` may name the one machine that updates `flake.lock` and publishes changes outside each machine's own files (`[authority] host`, `local`); the others keep committing and applying locally (SPEC §7 rule 9).
- `commit --only PATH` (repeatable): commit just those paths, whatever else is staged.

### Changed
- Plugin: goals, their names, hints, availability, badges, danger, decision options, resolutions and level names come from nixctl (`status.actions`, `texts`, plan `choices`); `GOAL_RISK` and those translations are gone. Colours are nixctl's suggestion (`style.color`) unless `fmt.TONE_OVERRIDE` overrides a tone. Unavailable actions are shown disabled with nixctl's reason; sync, publish, rollback and plans with high-danger warnings need a second press. With a nixctl older than the catalog the Status tab asks to update nixctl instead of guessing.
- `config.toml` is the only place the host profile lives: an older menu's `~/.config/nix-menu/host` is moved into it once (renamed `host.migrated`).
- Plugin: the panel is titled «Estado de Nix» / "Nix status" (ids unchanged); cleanup offers nixctl's presets or a custom age; the plan is asked again when a decision changes; commit is not offered when only the repo's `flake.lock` changed off the authority; texts for the `watch` and `receive` resolutions.
- Off the authority, `flake-update` no longer stops with `lock_authority`: it updates this machine's own lock.
- `sync` runs `fetch` before committing, then `send_check`; a plan prints its warnings' paths.
- Ariadne input bumped to 0785130.
- Receiving when this machine and the remote both moved no longer stops with `diverged`: the receive step puts the local commits on top of the remote (nothing is pushed). A real conflict aborts and changes nothing (`rebase_conflict`); uncommitted tracked edits must be committed or backed up first (`reconcile_dirty`).
- The `local_changes=stash` backup goes to a branch `nixctl/backup/<stamp>` instead of a stash entry (restore with `git stash apply BRANCH`); the newest 10 are kept.
- Commits made by nixctl carry a `Nixctl-Host` trailer and are made under Ariadne's edit lock (`<git common dir>/ariadne.flock`).
- The configuration compiler and the graph CLI moved to their own repository, Ariadne (history kept). `nixctl graph|check|explain|spec` call Ariadne's CLI with the same arguments and JSON; `~/.cache/nixctl/graph.json` is kept as a copy of Ariadne's cache. `nixctl.lib.compiler` re-exports Ariadne's with the `nixctl` namespace and a deprecation warning.

### Added
- Graph: `spec batch [--yes]` reads several edits as JSON from stdin and applies them with one lock and one evaluation, undoing every file byte for byte if the configuration stops compiling; without `--yes` it shows one diff per file. Every evaluation keeps `~/.cache/nixctl/graph.json` (the document `graph --json` prints) up to date for viewers to watch.
- Graph: each cut says which file declares it (`cuts[].by`), and a user's `off` and `use` come split per file (`off_by_file`, `use_by_file`), with the sets they bring themselves (`own_sets`).
- Compiler: halves may use the flake inputs the instance passes (`inputs`), and nothing else from specialArgs; the host's name is data in `<ns>.host.name`; a user brings or cuts the home half of a two-half primitive; a host's `off` also cuts what its users bring; the leak check ignores comments and repo paths such as `modules/home/`.
- Configuration compiler (SPEC §16, design in `docs/DESIGN.es.md`), `nixctl.lib.compiler`: a flake lists its primitives (one kind each, with the fragments and effects they own) and keeps their spec in `hosts/{host}/host.toml`, `users/{user}/user.toml`, `users/{user}/on/{host}.toml` and `sets/{set}.toml`. A node is on where it is reachable from `use`, and `off` cuts any node at any depth; the nearest file or set decides each value. The compiler reports every error at once (in English or Spanish), hides the host and user from the halves, gives each slot a single writer, and can check that every module of the repository is a primitive or listed as pending, with a debt that can only go down.
- Configuration graph (SPEC §15), for flakes that publish `nixctl.graph`: `graph` shows each machine's sets, primitives and values with where each value comes from, at any depth (`graph`, `graph HOST`, `graph HOST PRIMITIVE`, `graph --sets`); `check` lists every machine's spec errors and warnings; `explain HOST PRIMITIVE.SLOT` shows every layer behind a value. `spec set|unset|add|remove|attach|detach|off|on TARGET … --yes` edits the spec files (`host:`, `user:`, `user:U@H`, `set:`), keeping their comments, and undoes the edit byte for byte if the flake stops compiling or a machine gains an error; without `--yes` it only shows the diff.
- Goal `commit` («Guardar en un commit» in the panel): commits everything pending on this machine, named after it, and stops there: no fetch, no push, nothing applied. It is blocked when there is nothing to commit.
- Goal `clean`, a custom cleanup where every step is opt-in: delete generations (`--keep N`, `--older-than DAYS`, both — a generation stays if either keeps it — or `--keep-current`), rewrite the boot menu without them (`--boot-entries`), collect garbage (`--collect`) and deduplicate (`--optimise`). The plan lists, per profile, which generations go and which stay, and warns when no rollback is left, when deleting frees nothing without collecting, when the boot menu would keep dead entries and when `auto-optimise-store` makes optimising pointless. The current generation and the booted system always stay. `gc --keep N` deletes by count and then collects.
- Helper calls `generations current | keep N [days D] | days D` (the helper decides again, as root, what goes), `collect` (`nix-store --gc`) and `bootloader` (`switch-to-configuration boot` of the current system, no new generation). The user's own profiles (`~/.local/state/nix/profiles`) are cleaned as the user.
- Engine: `status`, `stats`, `hosts`, `generations`, `plan`, `run`, `watch`, `runs`, `cancel`, `dots` and `lang`, all with `--json`.
- Goals: `update` (self-correcting), `sync`, `receive`, `apply`, `apply-home`, `publish`, `rollback`, `gc`, `optimise`, `flake-update`.
- Runs as transient `systemd --user` units with NDJSON event logs.
- `nixctl-helper`, authorised by polkit, for the steps that need root.
- Noctalia plugin: bar widget, panel (status, run, storage, history), control-center tile and background service.
- NixOS and Home Manager modules; English and Spanish messages.

### Fixed
- Graph: `used_by` lists a user who uses a set the host already uses.
- Graph: `drop_member` no longer counts cuts that the set itself, or a set inside it, declares, and never suggests a node the set already cuts.
- `storage`: a wrapper with the same name and version as what it wraps (neovim's symlink farm around haskell-language-server, an app's `wrapProgram`, `quickshell-0.3.2-multimedia`) was counted as a second copy, so families reported gigabytes of duplication that did not exist (5.5 GB of 16.8 GB on a real desktop). A version that reaches another version of its family now joins it.

### Added
- `storage`: every family version says why it is a copy (`cause`: `release`, `build`, `flavour`, or `keep`) and which of the document's actions remove it (`freed_by`), so a family shows that, say, an input's `follows` already drops its old Python.

### Fixed
- `sync` no longer fails with "Could not commit:" when another git process holds `.git/index.lock`: read-only queries (the panel's status poll) no longer take optional locks, and `add`/`commit` wait up to ~5 s for a busy index.
- A failed commit now says why (git's own error), and a lock that never goes away names the file to remove.
- Commit messages name paths with spaces or accents unquoted.
- `nixctl report ID [--copy]`: a run as plain text (steps and the full log), printed or put on the clipboard with wl-copy (the package brings wl-clipboard as a fallback).
- Noctalia plugin: copy buttons for failures — the whole run (copied by the engine with `report --copy`, so neither the 25 ms CPU budget nor the 1 MiB output cap of a plugin call applies), error cards with the full engine output and plan blockers; a failed copy says why; the failed-run notification offers *Copy log*.

- Noctalia panel: *Apply system* is the highlighted first action; the others follow from the least to the most risky (Home Manager only, get changes, get and apply, update versions, commit and push, roll back), each saying what it does and its risk, with names that say it ("Commit and push to GitHub" instead of "Sync").

### Fixed
- NixOS module: NixOS restarts polkit on almost every switch and the session's authentication agent lost its registration, so the next privileged step failed ("Error creating textual authentication agent"). Two layers now: polkit.service restarts the active agents of open sessions when it starts (`programs.nixctl.polkitAgentUnits`; runs as root with `+`, since polkit.service itself runs as polkituser in a sandbox), and before every privileged step the engine restarts the user's agent if polkitd started after it, retrying once if pkexec still finds none. A missing agent is reported as such (`no_polkit_agent`) instead of "authorisation cancelled or denied".
- Home Manager module: the plugin runs the exact `nixctl` of its package (`command` setting). Before, after a switch the reloaded plugin kept talking to the old `nixctl` on Noctalia's PATH until Noctalia restarted.
