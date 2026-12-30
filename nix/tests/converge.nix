# `nixctl converge` on a machine that has nothing it needs: a NixOS without nixctl, without
# polkit and with flakes off, and a person typing in a real terminal (SPEC §17). The
# configuration is a stand-in with no nixpkgs, so the VM needs no network: its "systems" only
# record who activated them, but the disks, sudo, git, Nix, the helper and
# nixos-generate-config are the real ones.
{ pkgs, nixctl }:
let
  # Another build of nixctl: the one the repo starts asking for halfway.
  newer = nixctl.overrideAttrs { NIXCTL_TEST_BUILD = "newer"; doCheck = false; doInstallCheck = false; };

  flake = pkgs.writeText "flake.nix" ''
    {
      outputs = { self }:
        let
          dirs = d: builtins.filter (n: (builtins.readDir d).''${n} == "directory") (builtins.attrNames (builtins.readDir d));
          build = name: script: derivation {
            inherit name; system = "x86_64-linux"; builder = "${pkgs.runtimeShell}";
            PATH = "${pkgs.coreutils}/bin"; args = [ "-ec" script ];
          };
          machine = host:
            let
              spec = builtins.fromTOML (builtins.readFile (./hosts + "/''${host}/host.toml"));
              hw = import (./hosts + "/''${host}/hardware.nix") { config = { hardware.enableRedistributableFirmware = false; }; pkgs = { }; modulesPath = "/x"; lib.mkDefault = x: x; };
            in {
              users.users = builtins.listToAttrs (map (name: { inherit name; value = { uid = 1000; isNormalUser = true; }; }) spec.users)
                // { root = { uid = 0; isNormalUser = false; }; };
              fileSystems = builtins.mapAttrs (_: f: { options = [ ]; } // f) hw.fileSystems;
              nix.settings = { substituters = [ ]; trusted-public-keys = [ ]; };
              system.build.toplevel = build "nixos-system-''${host}" '''
                # ''${builtins.readFile ./version}
                ''${builtins.readFile ./slow}
                mkdir -p $out/bin; echo test > $out/nixos-version
                ln -s @SYSTEM@/sw $out/sw
                printf '#!%s\necho "$1 by $(${pkgs.coreutils}/bin/id -u) ''${host}" >> /var/log/switched\n${pkgs.coreutils}/bin/ln -sfn %s /run/current-system\n' ${pkgs.runtimeShell} $out > $out/bin/switch-to-configuration
                chmod +x $out/bin/switch-to-configuration
              ''';
            };
        in {
          nixosConfigurations = builtins.listToAttrs (map (h: { name = h; value.config = machine h; }) (dirs ./hosts));
        } // (if builtins.pathExists ./newer then {
          packages.x86_64-linux.nixctl = build "nixctl-of-the-repo" "mkdir $out; ln -s ${newer}/bin $out/bin";
        } else { });
    }
  '';
  hardware = pkgs.writeText "hardware.nix" ''
    { ... }: { fileSystems."/" = { device = "/dev/disk/by-label/TPL-root"; fsType = "ext4"; }; }
  '';
in
pkgs.testers.runNixOSTest {
  name = "nixctl-converge";
  nodes.machine = { lib, ... }: {
    users.users.ana = { isNormalUser = true; uid = 1000; password = "secret"; extraGroups = [ "wheel" ]; };
    environment.systemPackages = [ pkgs.git ];
    environment.variables.LANG = lib.mkForce "C";
    security.polkit.enable = lib.mkForce false;
    system.switch.enable = true;
    system.includeBuildDependencies = false;
    nix.settings = { sandbox = false; substituters = lib.mkForce [ ]; experimental-features = lib.mkForce [ ]; };
    virtualisation = { writableStore = true; memorySize = 2048; cores = 2;
      additionalPaths = [ nixctl newer pkgs.runtimeShellPackage pkgs.coreutils ]; };
    programs.git.config.safe.directory = "*";
  };

  testScript = ''
    import shlex

    def ana(cmd):
        return machine.succeed("su - ana -c " + shlex.quote(cmd))

    def typed(text):
        machine.send_chars(text + "\n")

    def see(regexp):
        machine.wait_until_tty_matches("1", regexp, timeout=90)

    def converge():
        # A clean screen first: what the previous run printed must not answer for this one.
        machine.succeed("printf '\\033[2J\\033[H' > /dev/tty1")
        machine.wait_until_fails("grep -aqE 'EXIT=|y/N|Choose' /dev/vcs1", timeout=10)
        typed("${nixctl}/bin/nixctl converge; echo EXIT=$?")

    machine.wait_for_unit("multi-user.target")
    machine.fail("systemctl is-active polkit")
    machine.fail("test -e /run/wrappers/bin/pkexec")
    machine.succeed("""
      mkdir -p /srv/seed && cd /srv/seed
      mkdir -p hosts/TPL hosts/BOB users/persona users/bob sets
      sed "s|@SYSTEM@|$(readlink -f /run/current-system)|" ${flake} > flake.nix
      cp ${hardware} hosts/TPL/hardware.nix; cp ${hardware} hosts/BOB/hardware.nix
      echo 'users = ["persona"]' > hosts/TPL/host.toml; echo 'users = ["bob"]' > hosts/BOB/host.toml
      printf 'name = "@git-name@"\nemail = "@git-email@"\n' > users/persona/user.toml; touch users/bob/user.toml
      echo 'use = []' > sets/persona.toml; echo 1 > version; touch slow
      printf '[converge]\ntemplate = "TPL"\nperson = "persona"\nnotes = ["REMEMBER-THE-ENV"]\n' > .nixctl.toml
      git init -qb main . && git add -A && git -c user.name=t -c user.email=t@t commit -qm seed
      git clone -q --bare . /srv/config.git && chown -R ana /srv
    """)
    ana("git clone -q /srv/config.git ~/config")

    machine.wait_until_tty_matches("1", "login: ")
    typed("ana"); see("Password: "); typed("secret"); see(r"ana@machine")
    typed("cd ~/config")

    with subtest("someone else's machine is refused"):
        converge()
        see("Choose .1-2"); typed("")            # the language, first time only
        see("Which machine is this"); typed("1")  # BOB
        see("belongs to bob"); see("EXIT=2")

    def create():
        converge()
        see("Which machine is this"); typed("2")
        see("Name of the new"); typed("bob"); see("already a machine"); typed("CASA")
        see("Name for their Git"); typed("Ana"); see("Email for"); typed("ana@example.invalid")

    with subtest("saying no leaves nothing"):
        create()
        see("password for ana"); typed("secret")
        see("s/N|y/N"); typed("n"); see("EXIT=1")
        assert ana("cd ~/config && git status --porcelain") == ""
        machine.fail("test -e /var/log/switched")

    with subtest("a new machine, without polkit and without nixctl"):
        create()
        see("s/N|y/N"); typed("y"); see("REMEMBER-THE-ENV"); see("EXIT=0")
        assert machine.succeed("cat /var/log/switched") == "switch by 0 CASA\n"
        assert "CASA" in machine.succeed("readlink -f /run/current-system")
        machine.succeed("readlink -f /nix/var/nix/profiles/system | grep CASA")
        hw = machine.succeed("cat /home/ana/config/hosts/CASA/hardware.nix")
        assert "TPL" not in hw and "/dev/disk/by-" in hw, hw
        assert "Ana" in machine.succeed("cat /home/ana/config/users/ana/user.toml")
        assert ana("cd ~/config && git log --oneline | wc -l").strip() == "1"  # it commits nothing

    with subtest("up to date: it asks nothing"):
        converge(); see("already up to date"); see("EXIT=0")
        assert machine.succeed("wc -l < /var/log/switched").strip() == "1"

    with subtest("outdated: received, and the repo's nixctl builds"):
        ana("cd /srv/seed && echo 2 > version && touch newer && git add -A && git -c user.name=t -c user.email=t@t commit -qm two && git push -q /srv/config.git main")
        converge()
        see("Choose .1-2"); typed("")  # the new machine's files, not committed: keep them
        see("s/N|y/N"); typed("y"); see("nixctl-of-the-repo"); see("EXIT=0")
        assert machine.succeed("wc -l < /var/log/switched").strip() == "2"
        machine.succeed("test -e /home/ana/config/hosts/CASA/host.toml")
        assert "already" in ana("cd ~/config && ${nixctl}/bin/nixctl runs >&2; echo already")

    with subtest("Ctrl-C stops a build that runs as root"):
        ana("cd ~/config && echo 'sleep 7654' > slow")
        converge(); see("s/N|y/N"); typed("y")
        machine.wait_until_succeeds("pgrep -f '[s]leep 7654'", timeout=60)  # not the shell running pgrep
        machine.send_key("ctrl-c"); see("EXIT=130")
        machine.wait_until_fails("pgrep -f '[s]leep 7654'", timeout=30)
        assert machine.succeed("wc -l < /var/log/switched").strip() == "2"
  '';
}
