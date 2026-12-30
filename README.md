# nixctl

**English** · [Español](README.es.md)

[![CI](https://github.com/ZeroCode0c/nixctl/actions/workflows/ci.yml/badge.svg)](https://github.com/ZeroCode0c/nixctl/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white)
![NixOS](https://img.shields.io/badge/NixOS-flakes-5277C3?logo=nixos&logoColor=white)
![dependencies: none](https://img.shields.io/badge/dependencies-none-brightgreen)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

**A control plane for the NixOS machines you configure from one Git flake: it tells you how far each machine is from the repo and brings it back, safely, from the bar or the terminal.**

- **One picture of the machine.** Remote commit, local checkout, applied generation (and the commit it came from), dotfiles, failed units, disks and the Nix store, all in one JSON document.
- **Self-correcting updates.** `update` fetches, fast-forwards, re-plans with the code it just received, builds, and only then switches. If the build fails, the previous generation stays active.
- **Several machines, one hub.** `sync` commits what changed on this machine, rebases it onto GitHub and pushes. Edits on different lines merge by themselves; the same line edited on two machines stops cleanly and tells you where.
- **Only what works is sent.** Before pushing, every machine is evaluated with what would go. If one file breaks a machine (or only the authority machine may share it), nixctl says which, why and where, and offers to send the rest; nothing that stays is touched.
- **Versions per machine, like a distribution.** The repo's `flake.lock` is the factory lock; any machine may run newer inputs in a lock of its own, outside the repo and never pushed, and newer factory versions still come in. What the whole system depends on always follows the repo; holding an input back is an explicit exception, and **rolling** an input (`[lock] rolling`) brings it from upstream before every build. Rolling is the one place this scheme is not reproducible, deliberately: without it the only way to keep a few daily-moving tools current is to update everything, nixpkgs included.
- **Nothing by surprise.** Every action shows its plan first. Publishing, rolling back, deleting generations and updating inputs only happen when you ask.
- **Runs outlive the UI.** Each run is a `systemd --user` unit with a live event log you can follow from anywhere.
- **Root only where needed.** Switching, rollback, garbage collection and store optimisation go through a tiny helper that polkit authorises; everything else runs as you.
- **A Noctalia plugin** (bar widget, panel «Nix status» with status, live run, storage charts and history, control-center tile). The engine knows nothing about it: any interface can use the same JSON.

## Install

nixctl is a flake. Add it to your system flake and enable both modules:

```nix
# flake.nix
inputs.nixctl = {
  url = "github:ZeroCode0c/nixctl";
  inputs.nixpkgs.follows = "nixpkgs";
};

# NixOS module list
inputs.nixctl.nixosModules.default
{ programs.nixctl.enable = true; }

# Home Manager module list
inputs.nixctl.homeModules.default
{ programs.nixctl.enable = true; }
```

The NixOS module installs `nixctl` and the polkit-authorised `nixctl-helper` (members of `wheel` only). The Home Manager module adds the Noctalia plugin (if Noctalia's module is present) and a daily timer that measures the store.

nixctl manages the flake checkout given by `programs.nixctl.repo` (Home Manager), `NIXCTL_REPO`, or `repo = "…"` in `~/.config/nixctl/config.toml`; without any of them it uses `/etc/nixos`.

If the flake also exposes that nixctl, the repo decides which one builds each system, however old the installed one is, and a new machine needs nothing but Nix, git and `sudo` ([SPEC §17](docs/SPEC.md)):

```nix
packages.x86_64-linux.nixctl = inputs.nixctl.packages.x86_64-linux.default;
apps.x86_64-linux.default = {   # nix run .
  type = "app";
  program = toString (pkgs.writeShellScript "converge" ''exec ${inputs.nixctl.packages.x86_64-linux.default}/bin/nixctl converge "$@"'');
};
```

## Usage

| Command | What it does |
|---|---|
| `nixctl converge` | Take this machine to what the repo declares, whether it is new, outdated or up to date (asks; uses `sudo`, not polkit) |
| `nixctl status [--fetch]` | Where this machine stands (`--json` for the full document) |
| `nixctl sync` | Commit local changes, rebase onto GitHub, push |
| `nixctl plan update` | Show what `update` would do, blockers and decisions included |
| `nixctl run update --yes` | Receive, reload, build, switch and verify |
| `nixctl run flake-update` / `lock-reset [--input NAME]` | Update the inputs (the factory lock on the authority, this machine's lock elsewhere) / back to the factory versions |
| `nixctl run lock-hold --input NAME` / `lock-release` | Keep an input at its current version on this machine / let it move again |
| `nixctl run apply` / `apply-home` | Build and activate the system / Home Manager |
| `nixctl run rollback` | Back to the previous system generation |
| `nixctl run gc --older-than 14d` / `optimise` | Clean and deduplicate the store |
| `nixctl plan clean --keep 5 --collect --boot-entries` | Custom cleanup: pick the steps, see which generations go |
| `nixctl watch --current` | Follow the running action (NDJSON events) |
| `nixctl runs`, `stats`, `generations`, `hosts`, `host set NAME` | History, storage, generations, profiles |
| `nixctl graph [HOST [PRIMITIVE]]`, `check`, `explain HOST P.S` | The configuration graph, when the flake publishes one (with Ariadne's compiler; these commands call its CLI, SPEC §15): what each machine is made of and why |
| `nixctl spec set\|add\|attach\|off … --yes` | Edit the spec files behind the graph (`off` cuts a node at any depth); an edit that breaks the build is undone |
| `nixctl spec batch --yes < edits.json` | Several spec edits with one evaluation; if one breaks the build, all are undone |

Every command takes `--json`. Exit codes: 0 ok, 1 the plan has blockers, 2 error.

## Environment variables

| Variable | Meaning |
|---|---|
| `NIXCTL_REPO` (or `NIX_MENU_REPO`) | Path of the flake checkout |
| `NIXCTL_HOST` | `nixosConfigurations` attribute to use |
| `NIXCTL_LANG` | Message language (`en`, `es`) |

## Security

- The helper accepts a fixed set of calls (`switch`/`boot <store path>`, `rollback`, `gc <days>`, `generations <retention>`, `collect`, `bootloader`, `optimise`), validates that a path is a NixOS system closure in the store, runs with a fixed environment, and exits without doing anything for anything else.
- `nixctl converge` runs that same helper through `sudo` instead. Root never evaluates the flake: it gets a finished derivation.
- polkit asks for an administrator password and keeps it for a few minutes (`auth_admin_keep`), like `sudo`. Anyone who controls your session during that window can switch to a system they built. That is the same trust `sudo` gives a `wheel` user.
- Report vulnerabilities privately through GitHub's security advisories, not in issues.

## Languages

Messages follow `--lang`, `NIXCTL_LANG`, `lang` in `config.toml` (`nixctl lang es`), then the system locale. JSON `code` fields are always English.

**Adding a language:** copy `nixctl_lib/i18n/en/` to `nixctl_lib/i18n/<code>/` and `plugin/nixctl/translations/en.json` to `<code>.json`, translate the values, and run the tests (they check that every catalog has the same keys and placeholders).

## Development

```sh
nix shell nixpkgs#python3Packages.pytest -c pytest
nix build                      # runs the tests in the sandbox
```

The contract between the engine and its interfaces is [docs/SPEC.md](docs/SPEC.md); `tests/fixtures/` has an example of every document, and `tools/fake-nixctl` serves them so the Noctalia plugin can be developed without touching the system.

## License

[MIT](LICENSE)
