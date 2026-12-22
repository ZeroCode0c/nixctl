# nixctl for Noctalia

The NixOS manager of the machine you are sitting at, in the bar. A thin client of the
[`nixctl`](https://github.com/ZeroCode0c/nixctl) engine: it shows what nixctl reports and
starts what you confirm, nothing more.

- **Bar widget** — snowflake coloured by the state (up to date, needs attention, problem),
  the number of commits waiting on GitHub, and a spinner while a run is going on.
  Left click opens the panel; right click opens the terminal menu (`NIX`).
- **Panel «Nix status»** («Estado de Nix» in Spanish; its id stays `panel`) — *Status* (repository, GitHub, applied generation, dotfiles, failed units,
  actions), *Run* (live steps and log, cancel), *Storage* (disks, store size over time,
  generations with their sizes, clean-up with nixctl's presets or a custom age) and
  *History* (past runs).
- **Every action is previewed.** Update, Apply, Rollback… first show nixctl's plan:
  blockers, your decisions (for example keep or import a dotfile changed only here) and
  the steps, with the ones that ask for your password marked. Nothing starts until you
  press **Start**.
- **Notifications** when new commits reach GitHub (with *Update now*, which opens the plan)
  and when a run ends.
- **Control-center tile** mirroring the state.
- **Copy what failed.** Error cards, plan blockers, the Run tab and every failed entry in
  History have a copy button. A run is copied whole (steps and the full log, not only the
  lines on screen); the failed-run notification has *Copy log* too.

- **Configuration (optional).** With `config_view` set, the panel's header gets a
  *Configuration* button («Configuración»), next to refresh and the terminal, that opens
  an external viewer of the system's configuration, then closes the panel. It is there on
  every tab, even when nixctl fails.
- **Advanced view (optional).** With `storage_advanced_view` set, the Storage tab gets an
  *Advanced view* button that opens an external viewer of what fills the store and why,
  then closes the panel.

Settings: the `nixctl` command, how often to read the local state and to check GitHub,
which notifications to show, the terminal command, `config_view` and
`storage_advanced_view`.

`config_view` and `storage_advanced_view` (advanced; lists of strings, default empty) are
the commands of the configuration viewer and of the advanced storage viewer: the program
first, then its arguments. Each is started detached and directly, without a shell, so
each item is one argument exactly as written (a leading `~` in the program is expanded).
Empty means no button. Anything else than a list of strings with a program first (for
example one string with spaces) shows no button and logs a warning in Noctalia's log.
With Home Manager:

```nix
programs.nixctl.config.view = [ "qs" "ipc" "-c" "modals" "call" "atlas-config" "open" ];
programs.nixctl.storage.advancedView = [ "qs" "ipc" "-c" "modals" "call" "atlas-storage" "open" ];
```

The options write `config_view` and `storage_advanced_view` into the plugin's settings
only when they are non-empty; the same keys in `programs.nixctl.noctalia.settings` still
win over them.

Install it with the Home Manager module (`programs.nixctl.enable = true`), which adds the
package, this plugin as a Nix-pinned source, and `nixctl` to Noctalia's PATH.

For development, point the `command` setting at `tools/fake-nixctl` in the nixctl repo;
it serves the contract fixtures (`NIXCTL_FAKE_STATUS=behind|dots_conflict|…`). The panel
also answers IPC: `noctalia msg plugin zerocode0c/nixctl:panel all tab storage`,
`… all plan update`, `… all confirm`.
