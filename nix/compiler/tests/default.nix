# Compiler tests (SPEC §16, docs/DESIGN.es.md). Returns the names of the failing tests:
# [] is success. Run: tools/test-compiler.sh (or `nix build .#checks.<system>.compiler`).
#
# Exhaustive where it can be: every slot of every test primitive in each kind of file
# (against a table written apart from the compiler), precedence over every subset of
# layers, and cuts at every node of a nested tree (against a reachability oracle
# written here, independently). The suite runs in every language the catalogs have.
{ lib }:
let
  inherit (lib) types;
  mkWith = extra: language: import ../. ({ inherit lib language; root = ./repo; namespace = "t"; primitives = [ ./repo/modules/engine ./repo/modules/tui ]; } // extra);
  mk = mkWith { };
  # Conformance (DESIGN §8) over repo/modules and repo/legacy, with a given pending list.
  withPending = file: mkWith { conformance = { modules = [ ./repo/modules ./repo/legacy ]; pending = file; }; } "en";
  confCodes = file: let c = withPending file; d = c.diagnose (c.load "desktop"); in { errors = map (e: e.code) d.errors; warnings = lib.length d.warnings; };
  C = mk "en";
  dummy = ./halves/good.nix; # diagnose never imports halves: any path marks one

  # Test primitives. a, b, c and n are on per host (system half); t per user.
  a = {
    name = "a"; kind = "service"; nixos = dummy;
    slots = {
      e = { scope = "host"; type = types.int; default = 1; };
      u = { scope = "user"; type = types.int; default = 10; };
      ue = { scope = "user@host"; type = types.int; default = 100; };
    };
  };
  b = {
    name = "b"; kind = "program"; nixos = dummy;
    slots = {
      required = { scope = "user"; type = types.str; };
      ofHost = { scope = "host"; type = types.str; };
    };
  };
  c = {
    name = "c"; kind = "package"; nixos = dummy;
    slots = {
      list = { scope = "host"; type = types.listOf types.str; default = [ ]; merge = "union"; };
      mine = { scope = "user"; type = types.listOf types.str; default = [ ]; merge = "union"; };
    };
  };
  t = {
    name = "t"; kind = "program"; home = dummy;
    slots.x = { scope = "user"; type = types.int; default = 0; };
    owns.al = { kind = "fragment"; into = "shell"; home = dummy; };
  };
  n = { name = "n"; kind = "service"; nixos = dummy; needs = [ "a" ]; };
  # Both halves: the host switches the system half, each user the home half.
  w = {
    name = "w"; kind = "package"; nixos = dummy; home = dummy;
    slots.mine = { scope = "user"; type = types.listOf types.str; default = [ ]; merge = "union"; };
  };
  fx = [ a b c t n w ];

  expectedAccepts = {
    host = [ "host" ];
    user = [ "user" ];
    "user@host" = [ "user" "user@host" ];
    set = [ "host" "user" "user@host" ];
  };

  suite = C:
    let
      declare = p: C.declare p;
      validate = ps: C.validateCatalog (map declare ps);
      diag = { catalog ? fx, host ? { }, user ? { }, onHost ? { }, users ? null, sets ? { } }:
        C.diagnose {
          catalog = map declare catalog;
          inherit sets;
          host = "H";
          hostData = { users = [ "u" ]; } // host;
          users = if users != null then users else { u = { data = user; dataOnHost = onHost; }; };
        };
      warnings = d: lib.length d.warnings;
      codes = d: map (e: e.code) d.errors;
      clean = d: d.errors == [ ];
      only = code: d: codes d == [ code ];
      firstMessage = d: (lib.head d.errors).message;
      on = d: lib.sort (x: y: x < y) d.on;
      userOn = d: lib.sort (x: y: x < y) d.usersOn.u;

      sample = s: s.default or ({ bool = true; int = 0; str = "x"; listOf = [ ]; }.${s.type.name});
      scopeTests = cat: lib.concatMap (p:
        lib.concatMap (h:
          lib.mapAttrsToList (kind: accepts:
            let
              s = p.slots.${h};
              spec = { ${p.name} = { ${h} = sample s; }; };
              d = diag {
                catalog = cat;
                host = lib.optionalAttrs (kind == "host") spec;
                user = lib.optionalAttrs (kind == "user") spec;
                onHost = lib.optionalAttrs (kind == "user@host") spec;
                sets = lib.optionalAttrs (kind == "set") { s = spec; };
              };
              accepted = lib.elem s.scope accepts;
              hasScope = lib.elem "scope" (codes d);
            in {
              name = "scope: ${p.name}.${h} (${s.scope}) in ${kind} -> ${if accepted then "accepted" else "refused"}";
              ok = if accepted then !hasScope else hasScope;
            }
          ) expectedAccepts
        ) (builtins.attrNames (p.slots or { }))
      ) cat;

      # --- cuts at every node of a nested tree, against an independent oracle.
      # top uses [ mid c ]; mid uses [ a leaf ]; leaf uses [ t ]; t owns t/al.
      treeSets = { top.use = [ "mid" "c" ]; mid.use = [ "a" "leaf" ]; leaf.use = [ "t" ]; };
      children = { top = [ "mid" "c" ]; mid = [ "a" "leaf" ]; leaf = [ "t" ]; t = [ "t/al" ]; };
      below = x: [ x ] ++ lib.concatMap below (children.${x} or [ ]);
      prims = [ "a" "c" "t" "t/al" ];
      cutTests = map (cut:
        let
          d = diag { host = { use = [ "top" ]; off = [ cut ]; }; sets = treeSets; };
          want = lib.sort (x: y: x < y) (lib.filter (p: !(lib.elem p (below cut))) prims);
        in {
          name = "cut ${cut} in a nested tree -> on: ${lib.concatStringsSep " " want}";
          ok = clean d && on d == want;
        }) [ "top" "mid" "leaf" "a" "c" "t" "t/al" ];

      evaluate = { half, isOn ? true, e ? 1, extra ? [ ], compiler ? C }:
        (lib.evalModules {
          specialArgs = { host = "H"; username = "u"; osConfig = { }; system = "x86_64-linux"; inputs = { tool = "from-specialArgs"; }; };
          modules = [
            (compiler.nixosModule {
              catalog = [ (declare (a // { nixos = half; })) ];
              resolved = {
                host.a = { inherit e; };
                users.u.a = { u = 10; ue = 100; };
                on = lib.optional isOn "a";
                usersOn.u = [ ];
                warnings = [ ];
              };
            })
            { options.out = lib.mkOption { type = types.str; default = "not-mounted"; }; }
            { options.warnings = lib.mkOption { type = types.listOf types.str; default = [ ]; }; }
          ] ++ extra;
        }).config.out;
      fails = x: !(builtins.tryEval (builtins.deepSeq x x)).success;
      gives = v: x: let r = builtins.tryEval (builtins.deepSeq x x); in r.success && r.value == v;
      H = ./halves;

      tests = scopeTests fx ++ scopeTests C.catalog ++ cutTests ++ [
        # --- on is reachable (DESIGN §4.1)
        { name = "nothing used: nothing on"; ok = on (diag { }) == [ ]; }
        { name = "a primitive used directly is on"; ok = on (diag { host.use = [ "a" ]; }) == [ "a" ]; }
        { name = "a primitive through a set is on"; ok = on (diag { host.use = [ "s" ]; sets.s.use = [ "a" ]; }) == [ "a" ]; }
        { name = "through nested sets"; ok = on (diag { host.use = [ "s1" ]; sets = { s1.use = [ "s2" ]; s2.use = [ "a" ]; }; }) == [ "a" ]; }
        { name = "a set nobody uses turns nothing on"; ok = on (diag { sets.s.use = [ "a" ]; }) == [ ]; }
        { name = "owned nodes come with their origin"; ok = userOn (diag { host.use = [ "t" ]; }) == [ "t" "t/al" ]; }
        { name = "a user-level primitive used by the host is on for every user";
          ok = let d = diag { host = { use = [ "t" ]; users = [ "u" "v" ]; }; users = { u.data = { }; v.data = { }; }; }; in d.usersOn.u != [ ] && d.usersOn.v != [ ]; }
        { name = "a user uses a user-level primitive: only for them";
          ok = let d = diag { host.users = [ "u" "v" ]; users = { u.data.use = [ "t" ]; v.data = { }; }; }; in lib.elem "t" d.usersOn.u && d.usersOn.v == [ ]; }

        # --- cuts (DESIGN §4.2, §4.3)
        { name = "cut on one path of a diamond, reachable by the other: stays on";
          ok = on (diag { host.use = [ "s1" ]; sets = { s1.use = [ "s2" "s3" ]; s2 = { use = [ "a" ]; off = [ "a" ]; }; s3.use = [ "a" ]; }; }) == [ "a" ]; }
        { name = "a host cut beats every path"; ok = on (diag { host = { use = [ "s2" "s3" ]; off = [ "a" ]; }; sets = { s2.use = [ "a" ]; s3.use = [ "a" ]; }; }) == [ ]; }
        { name = "a set cuts one of its own members"; ok = on (diag { host.use = [ "s" ]; sets.s = { use = [ "a" "c" ]; off = [ "a" ]; }; }) == [ "c" ]; }
        { name = "a set cuts deep inside what it includes"; ok = userOn (diag { host.use = [ "s" ]; sets = { s = { use = [ "k" ]; off = [ "t/al" ]; }; k.use = [ "t" ]; }; }) == [ "t" ]; }
        { name = "diamond: one path cuts a child, the other does not: the child stays on";
          ok = userOn (diag { host.use = [ "s1" "s2" ]; sets = { s1 = { use = [ "t" ]; off = [ "t/al" ]; }; s2.use = [ "t" ]; }; }) == [ "t" "t/al" ]
            && userOn (diag { host.use = [ "s2" "s1" ]; sets = { s1 = { use = [ "t" ]; off = [ "t/al" ]; }; s2.use = [ "t" ]; }; }) == [ "t" "t/al" ]; }
        { name = "a set's cut applies only below it";
          ok = on (diag { host.use = [ "s1" "a" ]; sets.s1 = { use = [ "c" "a" ]; off = [ "a" ]; }; }) == [ "a" "c" ]; }
        { name = "a cut does not change the set itself";
          ok = (diag { host = { use = [ "s" ]; off = [ "a" ]; }; sets.s.use = [ "a" "c" ]; }).detail.sets.s.use == [ "a" "c" ]; }
        { name = "a user cuts a user-level node from the host's tree";
          ok = let d = diag { host = { use = [ "t" ]; users = [ "u" "v" ]; }; users = { u.data.off = [ "t" ]; v.data = { }; }; }; in clean d && d.usersOn.u == [ ] && lib.elem "t" d.usersOn.v; }
        { name = "a user cuts only a fragment"; ok = userOn (diag { host.use = [ "t" ]; user.off = [ "t/al" ]; }) == [ "t" ]; }
        { name = "a user cannot cut a host-level node"; ok = only "scope" (diag { host.use = [ "a" ]; user.off = [ "a" ]; }); }
        { name = "cutting something nothing brings warns"; ok = let d = diag { host.off = [ "c" ]; }; in clean d && warnings d == 1; }
        { name = "unknown node in use"; ok = only "unknown" (diag { host.use = [ "zzz" ]; }); }
        { name = "unknown node in off"; ok = only "unknown" (diag { host.off = [ "zzz" ]; }); }
        { name = "unknown node in a set, even unused"; ok = only "unknown" (diag { sets.s.use = [ "zzz" ]; }); }
        { name = "use that is not a list"; ok = only "type" (diag { host.use = "a"; }); }
        { name = "a set called like a primitive"; ok = only "catalog" (diag { sets.a.use = [ ]; }); }

        # --- dependencies
        { name = "a node whose need is off: error"; ok = only "dependency" (diag { host.use = [ "n" ]; }); }
        { name = "a node whose need is on: fine"; ok = clean (diag { host.use = [ "n" "a" ]; }); }
        { name = "cutting a need breaks its dependent, with an error"; ok = only "dependency" (diag { host = { use = [ "s" ]; off = [ "a" ]; }; sets.s.use = [ "n" "a" ]; }); }

        # --- requirements: what a user's sets bring at host level
        { name = "a user's set brings a host-level node the host lacks"; ok = only "requirement" (diag { user.use = [ "s" ]; sets.s.use = [ "a" ]; }); }
        { name = "the host has it: fine"; ok = clean (diag { host.use = [ "a" ]; user.use = [ "s" ]; sets.s.use = [ "a" ]; }); }
        { name = "the requirement names the path"; ok = lib.hasInfix "s1 → s2 → a" (firstMessage (diag { user.use = [ "s1" ]; sets = { s1.use = [ "s2" ]; s2.use = [ "a" ]; }; })); }
        { name = "a user's set never turns a host-level node on, not even for that user";
          ok = let d = diag { user.use = [ "s" ]; sets.s.use = [ "a" ]; }; in on d == [ ] && !(lib.elem "a" d.usersOn.u); }
        { name = "a user's set asks a host value"; ok = only "requirement" (diag { host.use = [ "a" ]; user.use = [ "s" ]; sets.s.a.e = 5; }); }
        { name = "a user's set asks a host list item that is there"; ok = clean (diag { host = { use = [ "c" ]; c.list = [ "x" "y" ]; }; user.use = [ "s" ]; sets.s.c.list = [ "x" ]; }); }

        # --- values: the nearest decides (DESIGN §5)
        { name = "defaults"; ok = let d = diag { host.use = [ "a" ]; }; in d.host.a.e == 1 && d.users.u.a.u == 10; }
        { name = "a set gives a value"; ok = (diag { host.use = [ "s" ]; sets.s = { use = [ "a" ]; a.e = 5; }; }).host.a.e == 5; }
        { name = "a set beats the sets it contains";
          ok = let d = diag { host.use = [ "s1" ]; sets = { s1 = { use = [ "s2" ]; a.e = 5; }; s2 = { use = [ "a" ]; a.e = 7; }; }; }; in clean d && d.host.a.e == 5; }
        { name = "two sets that do not contain each other and disagree: conflict";
          ok = only "conflict" (diag { host.use = [ "s1" "s2" "a" ]; sets = { s1.a.e = 1; s2.a.e = 2; }; }); }
        { name = "a set containing both decides the conflict";
          ok = let d = diag { host.use = [ "p" ]; sets = { p = { use = [ "s1" "s2" "a" ]; a.e = 9; }; s1.a.e = 1; s2.a.e = 2; }; }; in clean d && d.host.a.e == 9; }
        { name = "the own file decides the conflict"; ok = let d = diag { host = { use = [ "s1" "s2" "a" ]; a.e = 9; }; sets = { s1.a.e = 1; s2.a.e = 2; }; }; in clean d && d.host.a.e == 9; }
        { name = "the conflict message says where to decide"; ok = lib.hasInfix "hosts/H/host.toml" (firstMessage (diag { host.use = [ "s1" "s2" "a" ]; sets = { s1.a.e = 1; s2.a.e = 2; }; })); }
        { name = "two agreeing sets: no conflict"; ok = clean (diag { host.use = [ "s1" "s2" "a" ]; sets = { s1.a.e = 3; s2.a.e = 3; }; }); }
        { name = "the own file beats a set: a deviation, not a warning";
          ok = let d = diag { host = { use = [ "s" ]; a.e = 7; }; sets.s = { use = [ "a" ]; a.e = 5; }; }; in
            clean d && d.host.a.e == 7 && warnings d == 0 && d.detail.deviations == [ { ref = "a.e"; value = 7; set_value = 5; set = "s"; file = "hosts/H/host.toml"; } ]; }
        { name = "the own file agreeing with the set: no deviation"; ok = (diag { host = { use = [ "s" ]; a.e = 5; }; sets.s = { use = [ "a" ]; a.e = 5; }; }).detail.deviations == [ ]; }
        { name = "a cut set gives no values"; ok = (diag { host = { use = [ "s" "a" ]; off = [ "s" ]; }; sets.s.a.e = 5; }).host.a.e == 1; }
        { name = "the source says which set and by which path";
          ok = let
            d = diag { host.use = [ "s1" ]; sets = { s1.use = [ "s2" ]; s2 = { use = [ "a" ]; a.e = 5; }; }; };
            w = lib.findFirst (x: x.wins) null d.detail.host.a.e.layers;
          in w.source.set == "s2" && w.source.via == [ "s1" "s2" ] && w.source.attached_in == "hosts/H/host.toml"; }
        { name = "user values: user file beats sets, user@host beats user file";
          ok = let d = diag { host.use = [ "s" ]; sets.s = { use = [ "a" ]; a.u = 20; }; user.a.u = 30; onHost.a.u = 40; }; in d.users.u.a.u == 40; }
        { name = "one user's values do not touch another";
          ok = let d = diag { host = { use = [ "a" ]; users = [ "u" "v" ]; }; users = { u.data.a.u = 20; v.data = { }; }; }; in d.users.u.a.u == 20 && d.users.v.a.u == 10; }

        # --- union
        { name = "union of sets and file";
          ok = let d = diag { host = { use = [ "s1" "s2" ]; c.list = [ "z" "x" ]; }; sets = { s1 = { use = [ "c" ]; c.list = [ "x" ]; }; s2.c.list = [ "y" "x" ]; }; }; in clean d && d.host.c.list == [ "x" "y" "z" ]; }
        { name = "user union from host sets and user sets";
          ok = (diag { host.use = [ "s1" ]; user = { use = [ "s2" ]; c.mine = [ "z" ]; }; sets = { s1 = { use = [ "c" ]; c.mine = [ "x" ]; }; s2.c.mine = [ "y" ]; }; }).users.u.c.mine == [ "x" "y" "z" ]; }
        { name = "catalog: union on a type that is not a list"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { merge = "union"; }; }; }) ]) == 1; }
        { name = "catalog: unknown merge"; ok = lib.length (validate [ (c // { slots = c.slots // { list = c.slots.list // { merge = "sum"; }; }; }) ]) == 1; }

        # --- spec errors
        { name = "unknown primitive table"; ok = only "unknown" (diag { host.zzz.x = true; }); }
        { name = "unknown slot"; ok = only "unknown" (diag { user.a.zzz = 1; }); }
        { name = "primitive that is not a table"; ok = only "shape" (diag { host.a = 3; }); }
        { name = "value of another type"; ok = only "type" (diag { host = { use = [ "a" ]; a.e = "five"; }; }); }
        { name = "users missing"; ok = only "missing" (C.diagnose { catalog = map declare fx; host = "H"; hostData = { }; users = { }; }); }
        { name = "users not a list"; ok = only "type" (C.diagnose { catalog = map declare fx; host = "H"; hostData.users = "u"; users = { }; }); }
        { name = "every error at once, from different files"; ok = codes (diag { host.a.u = 1; user.a.e = 1; onHost.zzz = { }; }) == [ "scope" "scope" "unknown" ]; }
        { name = "every error at once, from one file"; ok = lib.sort (x: y: x < y) (codes (diag { host = { a.u = 1; a.e = "x"; zzz = { }; }; })) == [ "scope" "type" "unknown" ]; }
        { name = "the scope message says which file it goes in"; ok = lib.hasInfix "users/u/user.toml" (firstMessage (diag { host.a.u = 1; })); }
        { name = "cycles: two sets, one error"; ok = only "cycle" (diag { sets = { s1.use = [ "s2" ]; s2.use = [ "s1" ]; }; }); }
        { name = "cycles: a set including itself"; ok = only "cycle" (diag { sets.s1.use = [ "s1" ]; }); }
        { name = "cycles: three sets used by the host, one error"; ok = only "cycle" (diag { host.use = [ "s1" ]; sets = { s1.use = [ "s2" ]; s2.use = [ "s3" ]; s3.use = [ "s1" ]; }; }); }
        { name = "diamond: the same set by two paths, no error"; ok = clean (diag { host.use = [ "s1" ]; sets = { s1.use = [ "s2" "s3" ]; s2.use = [ "s4" ]; s3.use = [ "s4" ]; s4.use = [ "a" ]; }; }); }
        { name = "description only in sets"; ok = clean (diag { sets.s.description = "hi"; }) && only "unknown" (diag { host.description = "hi"; }); }

        # --- required slots count only when the primitive is on
        { name = "required, no value, off: no error"; ok = clean (diag { }); }
        { name = "required user slot, on: error"; ok = codes (diag { host = { use = [ "b" ]; b.ofHost = "x"; }; }) == [ "missing" ]; }
        { name = "required host slot, on: error"; ok = codes (diag { host.use = [ "b" ]; user.b.required = "x"; }) == [ "missing" ]; }
        { name = "required given"; ok = clean (diag { host = { use = [ "b" ]; b.ofHost = "x"; }; onHost.b.required = "x"; }); }

        # --- two halves: the host switches the system half, the user the home half
        { name = "two halves, a user brings it: home half on for them, system half off, no error";
          ok = let d = diag { user = { use = [ "w" ]; w.mine = [ "x" ]; }; }; in clean d && lib.elem "w" (userOn d) && !(lib.elem "w" (on d)); }
        { name = "two halves, the host uses it, a user cuts it: system half stays, home half off";
          ok = let d = diag { host.use = [ "w" ]; user.off = [ "w" ]; }; in clean d && lib.elem "w" (on d) && !(lib.elem "w" (userOn d)); }
        { name = "only a system half: a user still cannot cut it"; ok = only "scope" (diag { host.use = [ "a" ]; user.off = [ "a" ]; }); }
        { name = "only a system half: a user's use of it is still a requirement"; ok = only "requirement" (diag { user.use = [ "a" ]; }); }
        # --- a cut knows the file that declares it (`by`), not only where its path started
        { name = "cut by: the host's own off is the host file";
          ok = let d = diag { host = { use = [ "s" ]; off = [ "c" ]; }; sets.s.use = [ "a" "c" ]; }; in
            map (h: { inherit (h) name by; }) d.detail.tree.cutHits == [ { name = "c"; by = "hosts/H/host.toml"; } ]; }
        { name = "cut by: a set's own off is the set file, though the path starts in the host";
          ok = let d = diag { host.use = [ "s" ]; sets.s = { use = [ "a" "c" ]; off = [ "c" ]; }; }; in
            map (h: { inherit (h) name file by; }) d.detail.tree.cutHits == [ { name = "c"; file = "hosts/H/host.toml"; by = "sets/s.toml"; } ]; }
        { name = "cut by: a user's cut in on/<H>.toml names that file, and off_by_file splits the two files";
          ok = let d = diag { user = { use = [ "s" ]; off = [ "w" ]; }; onHost.off = [ "t" ]; sets.s.use = [ "t" "w" ]; }; u = d.detail.users.u; in
            lib.sort (x: y: x.name < y.name) (map (h: { inherit (h) name by; }) u.tree.cutHits)
              == [ { name = "t"; by = "users/u/on/H.toml"; } { name = "w"; by = "users/u/user.toml"; } ]
            && u.offByFile == { user = [ "w" ]; "user@host" = [ "t" ]; }; }
        { name = "the host cuts a node only its user brings: it is off and the cut is not dead";
          ok = let d = diag { host.off = [ "t" ]; user.use = [ "t" ]; }; in clean d && !(lib.elem "t" (userOn d)) && warnings d == 0; }

        # --- dead spec
        { name = "host file tunes a primitive that is off: warning"; ok = let d = diag { host.a.e = 5; }; in clean d && warnings d == 1; }
        { name = "user@host file tunes a primitive that is off: warning"; ok = let d = diag { onHost.a.u = 5; }; in clean d && warnings d == 1; }
        { name = "user file for a primitive that is off: no warning (the user travels)"; ok = (diag { user.a.u = 5; }).warnings == [ ]; }
        { name = "tuned primitive that is on: no warning"; ok = (diag { host = { use = [ "a" ]; a.e = 5; }; }).warnings == [ ]; }

        # --- catalog
        { name = "fixture catalogs without errors"; ok = C.validateCatalog C.catalog == [ ] && validate fx == [ ]; }
        { name = "catalog: invalid scope"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { scope = "world"; }; }; }) ]) == 1; }
        { name = "catalog: default of another type"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { default = "one"; }; }; }) ]) == 1; }
        { name = "catalog: invalid kind"; ok = lib.length (validate [ (a // { kind = "ecosystem"; }) ]) == 1; }
        { name = "catalog: reserved name"; ok = lib.length (validate [ (a // { name = "use"; }) ]) == 1; }
        { name = "catalog: name with a slash"; ok = lib.length (validate [ (a // { name = "a/b"; }) ]) == 1; }
        { name = "catalog: repeated name"; ok = lib.length (validate [ a a ]) == 1; }
        { name = "catalog: unknown need"; ok = lib.length (validate [ (n // { needs = [ "zzz" ]; }) ]) == 1; }
        { name = "catalog: owned node of an unknown kind"; ok = lib.length (validate [ (t // { owns.al = { kind = "plugin"; }; }) ]) == 1; }
        { name = "catalog: owned node with a system half under a per-user origin"; ok = lib.length (validate [ (t // { owns.al = { kind = "fragment"; nixos = dummy; }; }) ]) == 1; }

        # --- visibility: a half does not see the host or the user
        { name = "good half, on: mounted and reads its slots"; ok = gives "mounted:7" (evaluate { half = H + "/good.nix"; e = 7; }); }
        { name = "good half, off: not mounted"; ok = gives "not-mounted" (evaluate { half = H + "/good.nix"; isOn = false; }); }
        { name = "half asking for host: does not compile"; ok = fails (evaluate { half = H + "/asks-host.nix"; }); }
        { name = "half asking for username: does not compile"; ok = fails (evaluate { half = H + "/asks-username.nix"; }); }
        { name = "half asking for osConfig: does not compile"; ok = fails (evaluate { half = H + "/asks-osconfig.nix"; }); }
        { name = "half asking for specialArgs: does not compile"; ok = fails (evaluate { half = H + "/asks-specialargs.nix"; }); }
        { name = "half looking for host in its arguments: does not find it"; ok = gives "no-host" (evaluate { half = H + "/sneaks-host.nix"; }); }
        { name = "half asking for another specialArg (system): does not compile"; ok = fails (evaluate { half = H + "/asks-system.nix"; }); }
        { name = "half asking for inputs: gets the instance's, not specialArgs'";
          ok = gives "from-instance" (evaluate { half = H + "/asks-inputs.nix"; compiler = mkWith { inputs.tool = "from-instance"; } "en"; }); }
        { name = "half asking for inputs, instance gives none: an empty set"; ok = gives "none" (evaluate { half = H + "/asks-inputs.nix"; }); }
        { name = "half declaring options: does not compile"; ok = fails (evaluate { half = H + "/declares-options.nix"; }); }
        { name = "half that is not a function: does not compile"; ok = fails (evaluate { half = H + "/not-a-function.nix"; }); }

        # --- single writer
        { name = "another module writes a slot: does not compile"; ok = fails (evaluate { half = H + "/good.nix"; extra = [ { t.a.e = 9; } ]; }); }
        { name = "another module forces a slot with mkForce: does not compile"; ok = fails (evaluate { half = H + "/good.nix"; extra = [ { t.a.e = lib.mkForce 9; } ]; }); }
      ];

      # Exhaustive precedence for a user slot (a.u): every combination of present
      # layers; the nearest present one wins.
      layerValue = { set = 20; user = 30; onHost = 40; };
      subsets = xs: if xs == [ ] then [ [ ] ] else
        let rest = subsets (lib.tail xs); in rest ++ map (r: [ (lib.head xs) ] ++ r) rest;
      order = [ "set" "user" "onHost" ];
      precedence = map (present:
        let
          has = x: lib.elem x present;
          d = diag {
            host.use = [ "a" ];
            user = lib.optionalAttrs (has "set") { use = [ "s" ]; } // lib.optionalAttrs (has "user") { a.u = layerValue.user; };
            onHost = lib.optionalAttrs (has "onHost") { a.u = layerValue.onHost; };
            sets.s.a.u = layerValue.set;
          };
          want = lib.foldl' (v: x: if has x then layerValue.${x} else v) 10 order;
        in {
          name = "precedence with [${lib.concatStringsSep " " present}] -> ${toString want}";
          ok = clean d && d.users.u.a.u == want;
        }) (subsets order);
    in
    tests ++ precedence;

  # The fixture repo, end to end: files on disk → graph and modules.
  graph = C.graph [ "desktop" "laptop" ];
  dropGraph = (mkWith { root = ./repo-drop; } "en").graph [ "one" "two" ];
  repoTests = [
    { name = "graph is JSON"; ok = (builtins.tryEval (builtins.toJSON graph)).success; }
    { name = "graph: schema, catalog, files"; ok = graph.schema == 1 && map (p: p.name) graph.catalog == [ "engine" "tui" ] && graph.files.host == "hosts/{host}/host.toml"; }
    { name = "graph: desktop compiles, with its sets"; ok = graph.hosts.desktop.ok && lib.sort (x: y: x < y) (map (s: s.name) graph.hosts.desktop.sets) == [ "base" "studio" ]; }
    { name = "graph: desktop's deep cut is on its edge"; ok = graph.hosts.desktop.cuts == [ { node = "tui/aliases"; via = [ "studio" "base" "tui" "tui/aliases" ]; file = "hosts/desktop/host.toml"; by = "hosts/desktop/host.toml"; } ]; }
    { name = "graph: desktop's user has the TUI but not its aliases";
      ok = lib.sort (x: y: x < y) graph.hosts.desktop.user_values.alice.active == [ "engine" "tui" ]; }
    { name = "graph: alice's set brings the engine to laptop, which lacks it"; ok = !graph.hosts.laptop.ok && map (e: e.code) graph.hosts.laptop.errors == [ "requirement" ]; }
    { name = "graph: union from a set"; ok = graph.hosts.desktop.user_values.alice.values.engine.extra.value == [ "gimp" ]; }
    { name = "graph: who uses each set, a user who brings it too though the host has it"; ok = map (x: x.host + ":" + toString x.user) graph.sets.studio.used_by == [ "desktop:" "desktop:alice" "laptop:alice" ]; }
    { name = "graph: a user's own sets and use, per file"; ok = let a = graph.hosts.desktop.user_values.alice; in
        lib.elem "studio" a.own_sets && lib.elem "base" a.own_sets && a.use_by_file == { user = [ "studio" ]; "user@host" = [ ]; }; }
    { name = "graph: an unused set is suggested"; ok = lib.any (s: s.code == "unused_set" && s.set == "old") graph.suggestions; }
    { name = "graph: no drop suggestion when only one user of the set cuts"; ok = !(lib.any (s: s.code == "drop_member") graph.suggestions); }
    # repo-drop: hosts one and two use kit → studio → {engine, base → tui}; base cuts
    # tui/aliases itself, studio cuts engine itself, and both hosts cut engine in their own file.
    { name = "drop: every user of kit cuts engine in their own file: drop suggested";
      ok = lib.any (s: s.code == "drop_member" && s.set == "kit" && s.node == "engine") dropGraph.suggestions; }
    { name = "drop: a cut made by a set (base) is nobody's own cut: no suggestion for kit, studio or base";
      ok = !(lib.any (s: s.code == "drop_member" && s.node == "tui/aliases") dropGraph.suggestions); }
    { name = "drop: studio already cuts engine itself: nothing to drop from studio";
      ok = !(lib.any (s: s.code == "drop_member" && s.set == "studio") dropGraph.suggestions); }
    { name = "resolve throws for a host with errors"; ok = fails (C.resolve (C.load "laptop")) && !(fails (C.resolve (C.load "desktop"))); }
    { name = "messages come in the language asked, codes do not change";
      ok = let
        en = builtins.head (C.diagnose (C.load "laptop")).errors;
        es = builtins.head ((mk "es").diagnose ((mk "es").load "laptop")).errors;
      in lib.hasInfix "brings `engine`" en.message && lib.hasInfix "trae `engine`" es.message && en.code == es.code; }
    { name = "an unknown language falls back to English"; ok = builtins.head ((mk "xx").diagnose ((mk "xx").load "laptop")).errors == builtins.head (C.diagnose (C.load "laptop")).errors; }
    { name = "nixos module of a host that compiles";
      ok = (lib.evalModules { modules = [ (C.nixos "desktop") { options.out = lib.mkOption { type = types.str; }; } { options.warnings = lib.mkOption { type = types.listOf types.str; default = [ ]; }; } ]; }).config.out == "engine on, users: alice"; }
    { name = "home module: the TUI is mounted, its cut aliases are not";
      ok = let c = (lib.evalModules { modules = [ (C.home "desktop" "alice")
        { options.tui = lib.mkOption { type = types.str; default = "off"; }; options.aliases = lib.mkOption { type = types.str; default = "off"; }; } ]; }).config;
      in c.tui == "dark" && c.aliases == "off"; }
    { name = "home module of a user the host does not host"; ok = fails (C.home "desktop" "bob"); }
    { name = "leak: a primitive naming the host does not compile";
      ok = lib.elem "visibility" (map (e: e.code) (C.diagnose ((C.load "desktop") // { host = "engine"; })).errors); }
    { name = "leak: a comment naming the host is not a leak"; ok = C.leakCheck { file = "f"; text = "# runs on desktop\n{ }"; names = [ "desktop" ]; } == [ ]; }
    { name = "leak: a repo path with /home/ inside is not a leak"; ok = C.leakCheck { file = "f"; text = "{ x = ./modules/home/a.nix; y = \"dots/home/b\"; }"; names = [ ]; } == [ ]; }
    { name = "leak: an absolute /home/ path is"; ok = map (e: e.code) (C.leakCheck { file = "f"; text = "{ x = \"/home/alice/a\"; }"; names = [ ]; }) == [ "visibility" ]; }
    { name = "leak: code naming the host still is"; ok = map (e: e.code) (C.leakCheck { file = "f"; text = "{ x = \"desktop\"; } # fine"; names = [ "desktop" ]; }) == [ "visibility" ]; }
    { name = "nixos and home modules give the host's name as data";
      ok = let
        opt = { options.out = lib.mkOption { type = types.str; default = ""; }; options.warnings = lib.mkOption { type = types.listOf types.str; default = [ ]; }; };
        nx = (lib.evalModules { modules = [ (C.nixos "desktop") opt ]; }).config.t.host.name;
        hm = (lib.evalModules { modules = [ (C.home "desktop" "alice") { options.tui = lib.mkOption { type = types.str; }; options.aliases = lib.mkOption { type = types.str; default = ""; }; } ]; }).config.t.host.name;
      in nx == "desktop" && hm == "desktop"; }
    { name = "leak: names are whole words"; ok = !(lib.elem "visibility" (map (e: e.code) (C.diagnose ((C.load "desktop") // { host = "engin"; })).errors)); }
    { name = "conformance: everything classified, debt as recorded"; ok = confCodes ./repo/pending.toml == { errors = [ ]; warnings = 0; }; }
    { name = "conformance: debt counts code, not comments"; ok = C.debtOf (builtins.readFile ./repo/legacy/shell.nix) == 2; }
    { name = "conformance: debt ignores attribute paths"; ok = C.debtOf "x = config.services.foo.host; y = cfg.username;" == 0; }
    { name = "conformance: an unclassified file is an error"; ok = (confCodes ./repo/pending-missing.toml).errors == [ "conformance" ]; }
    { name = "conformance: debt going up is an error"; ok = (confCodes ./repo/pending-low.toml).errors == [ "conformance" ]; }
    { name = "conformance: debt going down warns to lower it"; ok = confCodes ./repo/pending-high.toml == { errors = [ ]; warnings = 1; }; }
    { name = "conformance: a stale entry is an error"; ok = (confCodes ./repo/pending-stale.toml).errors == [ "conformance" ]; }
    { name = "conformance: a kind that is not one is an error"; ok = (confCodes ./repo/pending-kind.toml).errors == [ "conformance" ]; }
    { name = "conformance: files of primitives need no entry, and the summary counts them";
      ok = ((withPending ./repo/pending.toml).graph [ "desktop" ]).conformance == { files = 7; in_primitives = 5; pending = 2; debt = 2; by_kind = { glue = 1; program = 1; }; }; }
    { name = "a missing host file is a load error, not a crash"; ok = (builtins.head (C.diagnose (C.load "nowhere")).errors).code == "missing"; }
  ];
  fails = x: !(builtins.tryEval (builtins.deepSeq x x)).success;

  languages = [ "en" "es" ];
  all = lib.concatMap (l: map (x: x // { name = "[${l}] ${x.name}"; }) (suite (mk l))) languages ++ repoTests;
in
map (x: x.name) (lib.filter (x: !x.ok) all)
