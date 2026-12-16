# NixOS module: installs nixctl system-wide and lets it change the system
# generation through polkit (docs/SPEC.md §8).
#
# How the authorisation is matched: pkexec resolves the program with realpath()
# and looks for a polkit action whose `org.freedesktop.policykit.exec.path`
# annotation equals that resolved path. /run/current-system/sw/bin/nixctl-helper
# is a symlink into this package, so the annotation names the helper's store path
# in *this* package. nixctl calls the helper through /run/current-system/sw/bin,
# so the prompt always shows nixctl's own action (not the generic "run a program
# as root"), and only this exact build of the helper gets it. A polkit rule then
# limits the action to members of `allowedGroup`.
self:
{ config, lib, pkgs, ... }:
let
  cfg = config.programs.nixctl;
  helper = "${cfg.package}/bin/nixctl-helper";
  actionId = "dev.zerocode0c.nixctl.helper";

  policy = pkgs.writeTextDir "share/polkit-1/actions/${actionId}.policy" ''
    <?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
      "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
    <policyconfig>
      <vendor>nixctl</vendor>
      <vendor_url>https://github.com/ZeroCode0c/nixctl</vendor_url>
      <action id="${actionId}">
        <description>Change the NixOS system generation with nixctl</description>
        <description xml:lang="es">Cambiar la generación del sistema NixOS con nixctl</description>
        <message>Authentication is required to activate, roll back or clean NixOS generations</message>
        <message xml:lang="es">Se necesita autenticación para activar, revertir o limpiar generaciones de NixOS</message>
        <icon_name>nix-snowflake</icon_name>
        <defaults>
          <allow_any>auth_admin</allow_any>
          <allow_inactive>auth_admin</allow_inactive>
          <allow_active>auth_admin_keep</allow_active>
        </defaults>
        <annotate key="org.freedesktop.policykit.exec.path">${helper}</annotate>
      </action>
    </policyconfig>
  '';
in
{
  options.programs.nixctl = {
    enable = lib.mkEnableOption "nixctl, a manager for NixOS machines configured from one Git flake";

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
      defaultText = lib.literalExpression "nixctl.packages.\${system}.default";
      description = "The nixctl package. Its helper is the only program the polkit action allows.";
    };

    allowedGroup = lib.mkOption {
      type = lib.types.str;
      default = "wheel";
      description = ''
        Only members of this group may ask for nixctl's privileged actions. They
        still authenticate as an administrator (their own password when they are
        administrators, see security.polkit.adminIdentities); the authorisation is
        kept for a few minutes.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    security.polkit.enable = true;
    environment.systemPackages = [ cfg.package policy ];

    security.polkit.extraConfig = ''
      // nixctl: only ${cfg.allowedGroup} may run nixctl-helper.
      polkit.addRule(function (action, subject) {
        if (action.id == "${actionId}" && !subject.isInGroup("${cfg.allowedGroup}")) {
          return polkit.Result.NO;
        }
      });
    '';
  };
}
