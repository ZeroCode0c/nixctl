# Home Manager module: the nixctl CLI, its Noctalia plugin and the daily storage
# measurement. See docs/SPEC.md §11.
#
#   imports = [ inputs.nixctl.homeModules.default ];
#   programs.nixctl.enable = true;
#
# The plugin is served to Noctalia as a read-only `path` source pointing at the package,
# so it follows flake.lock like the CLI. Declaring any `plugins.source` replaces
# Noctalia's built-in sources, so the official and community git sources are declared
# again here (turn that off with `noctalia.keepDefaultSources = false` if you list them
# yourself).
self:
{ config, lib, pkgs, options, ... }:
let
  cfg = config.programs.nixctl;
  system = pkgs.stdenv.hostPlatform.system;
  pluginId = "zerocode0c/nixctl";
  # Decided from the declared options (not config) so it cannot recurse.
  hasNoctalia = options.programs ? noctalia;
  noctalia = if hasNoctalia then config.programs.noctalia else { };
  # With `repo` set, every nixctl on this user's PATH (the shell, Noctalia's plugin, the
  # timer) knows where the flake checkout is without extra configuration.
  finalPackage =
    if cfg.repo == null then cfg.package
    else pkgs.symlinkJoin {
      name = "nixctl-${cfg.package.version or "wrapped"}";
      paths = [ cfg.package ];
      nativeBuildInputs = [ pkgs.makeWrapper ];
      postBuild = ''
        wrapProgram $out/bin/nixctl --set-default NIXCTL_REPO ${lib.escapeShellArg cfg.repo}
      '';
      meta.mainProgram = "nixctl";
    };
in
{
  options.programs.nixctl = {
    enable = lib.mkEnableOption "nixctl, a manager for NixOS machines configured from one Git flake";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${system}.default;
      defaultText = lib.literalExpression "inputs.nixctl.packages.\${system}.default";
      description = "The nixctl package. Its share/nixctl/plugin holds the Noctalia plugin.";
    };

    repo = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = lib.literalExpression ''"''${config.home.homeDirectory}/nixos-config"'';
      description = ''
        Path of the flake checkout nixctl manages. When null, nixctl uses NIXCTL_REPO,
        `repo` in ~/.config/nixctl/config.toml, or /etc/nixos.
      '';
    };

    noctalia = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = hasNoctalia && (noctalia.enable or false);
        defaultText = lib.literalExpression "config.programs.noctalia.enable";
        description = "Add the nixctl plugin (bar widget, panel, tile, service) to Noctalia.";
      };

      keepDefaultSources = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Also declare Noctalia's built-in `official` and `community` git sources. An
          explicit `plugins.source` list replaces the defaults, so without them every
          other plugin from those sources would disappear.
        '';
      };

      settings = lib.mkOption {
        type = with lib.types; attrsOf (oneOf [ str int bool (listOf str) ]);
        default = { };
        example = { poll_seconds = 30; fetch_minutes = 10; };
        description = ''
          Declarative defaults for the plugin's settings
          (`[plugin_settings."${pluginId}"]`). Changes made in Noctalia's settings win
          over these until removed there.
        '';
      };
    };

    storage.advancedView = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "qs" "ipc" "-c" "modals" "call" "atlas-storage" "open" ];
      description = ''
        Command of an external storage viewer, as a program and its arguments (run
        directly, without a shell). When non-empty, the plugin's Storage tab shows an
        "Advanced view" button that starts it detached and closes the panel. Empty: no
        button. Sets the plugin setting `storage_advanced_view`.
      '';
    };

    config.view = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "qs" "ipc" "-c" "modals" "call" "atlas-config" "open" ];
      description = ''
        Command of an external configuration viewer, as a program and its arguments (run
        directly, without a shell). When non-empty, the plugin's panel header shows a
        "Configuration" button that starts it detached and closes the panel. Empty: no
        button. Sets the plugin setting `config_view`.
      '';
    };

    statsTimer = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Measure the Nix store once a day (`nixctl stats --refresh`) for the storage charts.";
      };
      onCalendar = lib.mkOption {
        type = lib.types.str;
        default = "daily";
        description = "systemd OnCalendar expression for the measurement.";
      };
    };
  };

  config = lib.mkIf cfg.enable (lib.mkMerge [
    {
      home.packages = [ finalPackage ];
    }

    (lib.mkIf cfg.statsTimer.enable {
      systemd.user.services.nixctl-stats = {
        Unit.Description = "Measure the Nix store for nixctl";
        Service = {
          Type = "oneshot";
          ExecStart = "${lib.getExe finalPackage} stats --refresh";
          Nice = 19;
          IOSchedulingClass = "idle";
        };
      };
      systemd.user.timers.nixctl-stats = {
        Unit.Description = "Measure the Nix store for nixctl";
        Timer = {
          OnCalendar = cfg.statsTimer.onCalendar;
          Persistent = true;
          RandomizedDelaySec = "30m";
        };
        Install.WantedBy = [ "timers.target" ];
      };
    })

    (lib.mkIf cfg.noctalia.enable (lib.optionalAttrs hasNoctalia {
      assertions = [{
        assertion = noctalia.enable or false;
        message = "programs.nixctl.noctalia.enable needs programs.noctalia.enable.";
      }];

      programs.noctalia.settings = {
        plugins = {
          enabled = [ pluginId ];
          source =
            lib.optionals cfg.noctalia.keepDefaultSources [
              {
                name = "official";
                kind = "git";
                location = "https://github.com/noctalia-dev/official-plugins";
                enabled = true;
              }
              {
                name = "community";
                kind = "git";
                location = "https://github.com/noctalia-dev/community-plugins";
                enabled = true;
              }
            ]
            ++ [{
              name = "nixctl";
              kind = "path";
              location = "${cfg.package}/share/nixctl/plugin";
              enabled = true;
            }];
        };
        # The plugin runs this exact nixctl, not whatever `nixctl` is on Noctalia's PATH:
        # that PATH is fixed when Noctalia starts, while the plugin files reload in place
        # on every switch, so after an update the new plugin would talk to the old engine
        # until Noctalia restarts. A `command` in `settings` still wins.
        # Only written when set, so the default leaves the generated config untouched.
        plugin_settings.${pluginId} =
          { command = lib.getExe finalPackage; }
          // lib.optionalAttrs (cfg.storage.advancedView != [ ]) {
            storage_advanced_view = cfg.storage.advancedView;
          }
          // lib.optionalAttrs (cfg.config.view != [ ]) {
            config_view = cfg.config.view;
          }
          // cfg.noctalia.settings;
      };

    }))

    # The plugin runs `nixctl` from Noctalia's PATH (also under systemd / the launcher).
    # Only Noctalia's own module has extraPackages; Home Manager's built-in one does not.
    (lib.mkIf cfg.noctalia.enable (lib.optionalAttrs (hasNoctalia && options.programs.noctalia ? extraPackages) {
      programs.noctalia.extraPackages = lib.mkIf ((noctalia.package or null) != null) [ finalPackage ];
    }))
  ]);
}
