# Changelog

All notable changes are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- Engine: `status`, `stats`, `hosts`, `generations`, `plan`, `run`, `watch`, `runs`, `cancel`, `dots` and `lang`, all with `--json`.
- Goals: `update` (self-correcting), `sync`, `receive`, `apply`, `apply-home`, `publish`, `rollback`, `gc`, `optimise`, `flake-update`.
- Runs as transient `systemd --user` units with NDJSON event logs.
- `nixctl-helper`, authorised by polkit, for the steps that need root.
- Noctalia plugin: bar widget, panel (status, run, storage, history), control-center tile and background service.
- NixOS and Home Manager modules; English and Spanish messages.
