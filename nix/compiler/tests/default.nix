# Compiler tests (SPEC §16). Returns the names of the failing tests: [] is success.
# Run: tools/test-compiler.sh (or `nix build .#checks.<system>.compiler`).
#
# Scope tests are exhaustive: every slot of every test primitive is written in each of
# the four kinds of spec file and compared with the table below, written apart from
# the compiler. Precedence is exhaustive too: every combination of present layers.
# The same suite runs with messages in every language the catalogs have.
{ lib }:
let
  inherit (lib) types;
  mk = language: import ../. { inherit lib language; root = ./repo; namespace = "t"; primitives = [ ./repo/modules/engine ]; };
  C = mk "en";

  # Test primitives: the three scopes and required slots.
  a = {
    name = "a";
    kind = "service";
    slots = {
      enable = { scope = "host"; type = types.bool; default = false; };
      e = { scope = "host"; type = types.int; default = 1; };
      u = { scope = "user"; type = types.int; default = 10; };
      ue = { scope = "user@host"; type = types.int; default = 100; };
    };
  };
  b = {
    name = "b";
    kind = "program";
    slots = {
      enable = { scope = "host"; type = types.bool; default = false; };
      required = { scope = "user"; type = types.str; };
      ofHost = { scope = "host"; type = types.str; };
    };
  };
  # Lists that add up (merge = "union"), host and user.
  c = {
    name = "c";
    kind = "package";
    slots = {
      enable = { scope = "host"; type = types.bool; default = true; };
      list = { scope = "host"; type = types.listOf types.str; default = [ ]; merge = "union"; };
      mine = { scope = "user"; type = types.listOf types.str; default = [ ]; merge = "union"; };
    };
  };
  fx = [ a b c ];

  # The spec's table (SPEC §16.2), independent of the compiler's.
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
        ) (builtins.attrNames p.slots)
      ) cat;

      # Evaluates a test module with a wrapped half, as NixOS would.
      evaluate = { half, on ? true, e ? 1, extra ? [ ] }:
        (lib.evalModules {
          specialArgs = { host = "H"; username = "u"; osConfig = { }; };
          modules = [
            (C.nixosModule {
              catalog = [ (declare a // { nixos = half; }) ];
              resolved = {
                host.a = { enable = on; inherit e; };
                users.u.a = { u = 10; ue = 100; };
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

      tests = scopeTests fx ++ scopeTests C.catalog ++ [
        # --- values and precedence
        { name = "defaults without spec"; ok = let d = diag { }; in d.host.a.e == 1 && d.users.u.a.u == 10 && d.users.u.a.ue == 100; }
        { name = "host file beats default"; ok = (diag { host.a.e = 5; }).host.a.e == 5; }
        { name = "user file beats default"; ok = (diag { user.a.u = 20; }).users.u.a.u == 20; }
        { name = "user@host file beats user file"; ok = (diag { user.a.u = 20; onHost.a.u = 30; }).users.u.a.u == 30; }
        { name = "user@host scope only in the user@host file"; ok = (diag { onHost.a.ue = 300; }).users.u.a.ue == 300; }
        { name = "one user's values do not touch another";
          ok = let d = diag { users = { u.data.a.u = 20; v.data = { }; }; host.users = [ "u" "v" ]; }; in d.users.u.a.u == 20 && d.users.v.a.u == 10; }

        # --- sets: what they apply, to whom
        { name = "host set applies its host value"; ok = (diag { host.sets = [ "s" ]; sets.s.a.e = 5; }).host.a.e == 5; }
        { name = "host set applies its user value to every hosted user";
          ok = let d = diag { host = { sets = [ "s" ]; users = [ "u" "v" ]; }; users = { u.data = { }; v.data = { }; }; sets.s.a.u = 20; };
               in d.users.u.a.u == 20 && d.users.v.a.u == 20; }
        { name = "user set applies its user value"; ok = (diag { user.sets = [ "s" ]; sets.s.a.u = 20; }).users.u.a.u == 20; }
        { name = "set in the user@host file applies only there"; ok = (diag { onHost.sets = [ "s" ]; sets.s.a.ue = 300; }).users.u.a.ue == 300; }
        { name = "a set nobody attaches applies nothing"; ok = (diag { sets.s.a.e = 5; }).host.a.e == 1; }
        { name = "one user's set does not touch another";
          ok = let d = diag { host.users = [ "u" "v" ]; users = { u.data.sets = [ "s" ]; v.data = { }; }; sets.s.a.u = 20; }; in d.users.u.a.u == 20 && d.users.v.a.u == 10; }
        { name = "own file beats a set and warns";
          ok = let d = diag { host = { sets = [ "s" ]; a = { enable = true; e = 7; }; }; sets.s.a.e = 5; }; in d.host.a.e == 7 && clean d && warnings d == 1; }
        { name = "own file agreeing with the set does not warn"; ok = warnings (diag { host = { sets = [ "s" ]; a = { enable = true; e = 5; }; }; sets.s.a.e = 5; }) == 0; }
        { name = "the source says which set and by which path";
          ok = let
            d = diag { host.sets = [ "s1" ]; sets = { s1.sets = [ "s2" ]; s2.a.e = 5; }; };
            w = lib.findFirst (x: x.wins) null d.detail.host.a.e.layers;
          in w.source.set == "s2" && w.source.via == [ "s1" "s2" ] && w.source.attached_in == "hosts/H/host.toml"; }

        # --- composition
        { name = "a set includes another"; ok = (diag { host.sets = [ "s1" ]; sets = { s1.sets = [ "s2" ]; s2.a.e = 5; }; }).host.a.e == 5; }
        { name = "diamond: the same set by two paths counts once";
          ok = let d = diag { host.sets = [ "s1" ]; sets = { s1.sets = [ "s2" "s3" ]; s2.sets = [ "s4" ]; s3.sets = [ "s4" ]; s4.a.e = 5; }; };
               in clean d && d.host.a.e == 5 && map (x: x.name) d.detail.hostSets == [ "s1" "s2" "s4" "s3" ]; }
        { name = "two-set cycle: one error"; ok = only "cycle" (diag { sets = { s1.sets = [ "s2" ]; s2.sets = [ "s1" ]; }; }); }
        { name = "set including itself: one error"; ok = only "cycle" (diag { sets.s1.sets = [ "s1" ]; }); }
        { name = "three-set cycle attached to the host: one error";
          ok = only "cycle" (diag { host.sets = [ "s1" ]; sets = { s1.sets = [ "s2" ]; s2.sets = [ "s3" ]; s3.sets = [ "s1" ]; }; }); }
        { name = "cycle hanging from another set: one error"; ok = only "cycle" (diag { sets = { s0.sets = [ "s1" ]; s1.sets = [ "s2" ]; s2.sets = [ "s1" ]; }; }); }
        { name = "attaching a set that does not exist"; ok = only "unknown" (diag { host.sets = [ "zzz" ]; }); }
        { name = "including a set that does not exist, even unused"; ok = only "unknown" (diag { sets.s.sets = [ "zzz" ]; }); }
        { name = "broken set, even unused"; ok = only "unknown" (diag { sets.s.zzz.enable = true; }); }
        { name = "sets that is not a list"; ok = only "type" (diag { host.sets = "s"; }); }
        { name = "description only in sets"; ok = clean (diag { sets.s.description = "hi"; }) && only "unknown" (diag { host.description = "hi"; }); }

        # --- requirements: what a user's set asks of the host
        { name = "unmet requirement"; ok = only "requirement" (diag { user.sets = [ "s" ]; sets.s.a.enable = true; }); }
        { name = "met requirement"; ok = clean (diag { host.a.enable = true; user.sets = [ "s" ]; sets.s.a.enable = true; }); }
        { name = "an unmet requirement does not change the host"; ok = (diag { user.sets = [ "s" ]; sets.s.a.enable = true; }).host.a.enable == false; }
        { name = "a requirement through composition names the path";
          ok = let d = diag { user.sets = [ "s1" ]; sets = { s1.sets = [ "s2" ]; s2.a.enable = true; }; }; in only "requirement" d && lib.hasInfix "s1 → s2" (firstMessage d); }
        { name = "list requirement: included is enough"; ok = clean (diag { host.c.list = [ "x" "y" ]; user.sets = [ "s" ]; sets.s.c.list = [ "x" ]; }); }
        { name = "list requirement: an item is missing"; ok = only "requirement" (diag { host.c.list = [ "y" ]; user.sets = [ "s" ]; sets.s.c.list = [ "x" ]; }); }
        { name = "attached to the host, host values apply (no requirement)"; ok = let d = diag { host.sets = [ "s" ]; sets.s.a.enable = true; }; in clean d && d.host.a.enable; }

        # --- conflicts
        { name = "conflict between host sets"; ok = only "conflict" (diag { host.sets = [ "s1" "s2" ]; sets = { s1.a.e = 1; s2.a.e = 2; }; }); }
        { name = "conflict between a host set and a user set"; ok = only "conflict" (diag { host.sets = [ "s1" ]; user.sets = [ "s2" ]; sets = { s1.a.u = 1; s2.a.u = 2; }; }); }
        { name = "two agreeing sets: no conflict"; ok = clean (diag { host.sets = [ "s1" "s2" ]; sets = { s1.a.e = 3; s2.a.e = 3; }; }); }
        { name = "the own file settles a conflict";
          ok = let d = diag { host = { sets = [ "s1" "s2" ]; a = { enable = true; e = 9; }; }; sets = { s1.a.e = 1; s2.a.e = 2; }; }; in clean d && d.host.a.e == 9 && warnings d == 2; }
        { name = "the conflict message says where to decide"; ok = lib.hasInfix "hosts/H/host.toml" (firstMessage (diag { host.sets = [ "s1" "s2" ]; sets = { s1.a.e = 1; s2.a.e = 2; }; })); }

        # --- union
        { name = "union of sets and file";
          ok = let d = diag { host = { sets = [ "s1" "s2" ]; c.list = [ "z" "x" ]; }; sets = { s1.c.list = [ "x" ]; s2.c.list = [ "y" "x" ]; }; }; in clean d && d.host.c.list == [ "x" "y" "z" ]; }
        { name = "user union from a host set and a user set";
          ok = (diag { host.sets = [ "s1" ]; user = { sets = [ "s2" ]; c.mine = [ "z" ]; }; sets = { s1.c.mine = [ "x" ]; s2.c.mine = [ "y" ]; }; }).users.u.c.mine == [ "x" "y" "z" ]; }
        { name = "union: the own file does not warn"; ok = warnings (diag { host = { sets = [ "s" ]; c.list = [ "y" ]; }; sets.s.c.list = [ "x" ]; }) == 0; }
        { name = "catalog: union on a type that is not a list"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { merge = "union"; }; }; }) ]) == 1; }
        { name = "catalog: unknown merge"; ok = lib.length (validate [ (c // { slots = c.slots // { list = c.slots.list // { merge = "sum"; }; }; }) ]) == 1; }

        # --- spec errors
        { name = "unknown primitive"; ok = only "unknown" (diag { host.zzz.enable = true; }); }
        { name = "unknown slot"; ok = only "unknown" (diag { user.a.zzz = 1; }); }
        { name = "primitive that is not a table"; ok = only "shape" (diag { host.a = 3; }); }
        { name = "value of another type"; ok = only "type" (diag { host.a.e = "five"; }); }
        { name = "users missing"; ok = only "missing" (C.diagnose { catalog = map declare fx; host = "H"; hostData = { }; users = { }; }); }
        { name = "users not a list"; ok = only "type" (C.diagnose { catalog = map declare fx; host = "H"; hostData.users = "u"; users = { }; }); }
        { name = "every error at once, from different files"; ok = codes (diag { host.a.u = 1; user.a.e = 1; onHost.zzz = { }; }) == [ "scope" "scope" "unknown" ]; }
        { name = "every error at once, from one file"; ok = lib.sort (x: y: x < y) (codes (diag { host = { a.u = 1; a.e = "x"; zzz = { }; }; })) == [ "scope" "type" "unknown" ]; }
        { name = "the scope message says which file it goes in"; ok = lib.hasInfix "users/u/user.toml" (firstMessage (diag { host.a.u = 1; })); }

        # --- required slots count only when the primitive is on
        { name = "required, no value, off: no error"; ok = clean (diag { }); }
        { name = "required user slot, no value, on: error"; ok = codes (diag { host.b = { enable = true; ofHost = "x"; }; }) == [ "missing" ]; }
        { name = "required host slot, no value, on: error"; ok = codes (diag { host.b.enable = true; user.b.required = "x"; }) == [ "missing" ]; }
        { name = "required given in the user file"; ok = clean (diag { host.b = { enable = true; ofHost = "x"; }; user.b.required = "x"; }); }
        { name = "required given in the user@host file"; ok = clean (diag { host.b = { enable = true; ofHost = "x"; }; onHost.b.required = "x"; }); }

        # --- dead spec: warns, does not break
        { name = "host file tunes an off primitive: warning"; ok = let d = diag { host.a.e = 5; }; in clean d && warnings d == 1; }
        { name = "user@host file tunes an off primitive: warning"; ok = let d = diag { onHost.a.u = 5; }; in clean d && warnings d == 1; }
        { name = "user file for an off primitive does not warn (the user travels)"; ok = (diag { user.a.u = 5; }).warnings == [ ]; }
        { name = "tuned primitive that is on: no warning"; ok = (diag { host.a = { enable = true; e = 5; }; }).warnings == [ ]; }

        # --- catalog
        { name = "fixture catalog without errors"; ok = C.validateCatalog C.catalog == [ ] && validate fx == [ ]; }
        { name = "catalog: no enable"; ok = lib.length (validate [ (a // { slots = removeAttrs a.slots [ "enable" ]; }) ]) == 1; }
        { name = "catalog: enable without default"; ok = lib.length (validate [ (a // { slots = a.slots // { enable = { scope = "host"; type = types.bool; }; }; }) ]) == 1; }
        { name = "catalog: invalid scope"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { scope = "world"; }; }; }) ]) == 1; }
        { name = "catalog: default of another type"; ok = lib.length (validate [ (a // { slots = a.slots // { e = a.slots.e // { default = "one"; }; }; }) ]) == 1; }
        { name = "catalog: invalid kind"; ok = lib.length (validate [ (a // { kind = "ecosystem"; }) ]) == 1; }
        { name = "catalog: reserved name"; ok = lib.length (validate [ (a // { name = "users"; }) ]) == 1; }
        { name = "catalog: repeated name"; ok = lib.length (validate [ a a ]) == 1; }
        { name = "catalog: system half with a user-scope enable";
          ok = lib.length (C.validateCatalog [ (declare (a // { slots = a.slots // { enable = a.slots.enable // { scope = "user"; }; }; }) // { nixos = H + "/good.nix"; }) ]) == 1; }

        # --- visibility: a half does not see the host or the user
        { name = "good half, on: mounted and reads its slots"; ok = gives "mounted:7" (evaluate { half = H + "/good.nix"; e = 7; }); }
        { name = "good half, off: not mounted"; ok = gives "not-mounted" (evaluate { half = H + "/good.nix"; on = false; }); }
        { name = "half asking for host: does not compile"; ok = fails (evaluate { half = H + "/asks-host.nix"; }); }
        { name = "half asking for username: does not compile"; ok = fails (evaluate { half = H + "/asks-username.nix"; }); }
        { name = "half asking for osConfig: does not compile"; ok = fails (evaluate { half = H + "/asks-osconfig.nix"; }); }
        { name = "half asking for specialArgs: does not compile"; ok = fails (evaluate { half = H + "/asks-specialargs.nix"; }); }
        { name = "half looking for host in its arguments: does not find it"; ok = gives "no-host" (evaluate { half = H + "/sneaks-host.nix"; }); }
        { name = "half declaring options: does not compile"; ok = fails (evaluate { half = H + "/declares-options.nix"; }); }
        { name = "half that is not a function: does not compile"; ok = fails (evaluate { half = H + "/not-a-function.nix"; }); }

        # --- single writer
        { name = "another module writes a slot: does not compile"; ok = fails (evaluate { half = H + "/good.nix"; extra = [ { t.a.e = 9; } ]; }); }
        { name = "another module forces a slot with mkForce: does not compile"; ok = fails (evaluate { half = H + "/good.nix"; extra = [ { t.a.e = lib.mkForce 9; } ]; }); }
      ];

      # Exhaustive precedence for a user slot (a.u): every combination of present
      # layers. Oracle: the highest present layer wins (default < set < user file <
      # user@host file), each with its own value to tell which one won.
      layerValue = { set = 20; user = 30; onHost = 40; };
      subsets = xs: if xs == [ ] then [ [ ] ] else
        let rest = subsets (lib.tail xs); in rest ++ map (r: [ (lib.head xs) ] ++ r) rest;
      order = [ "set" "user" "onHost" ];
      precedence = map (present:
        let
          has = n: lib.elem n present;
          d = diag {
            user = lib.optionalAttrs (has "set") { sets = [ "s" ]; } // lib.optionalAttrs (has "user") { a.u = layerValue.user; };
            onHost = lib.optionalAttrs (has "onHost") { a.u = layerValue.onHost; };
            sets.s.a.u = layerValue.set;
          };
          want = lib.foldl' (v: n: if has n then layerValue.${n} else v) 10 order;
        in {
          name = "precedence with [${lib.concatStringsSep " " present}] -> ${toString want}";
          ok = clean d && d.users.u.a.u == want;
        }) (subsets order);
    in
    tests ++ precedence;

  # The fixture repo, end to end: files on disk → graph and modules.
  graph = C.graph [ "desktop" "laptop" ];
  repoTests = [
    { name = "graph is JSON"; ok = (builtins.tryEval (builtins.toJSON graph)).success; }
    { name = "graph: schema 1, catalog, files"; ok = graph.schema == 1 && map (p: p.name) graph.catalog == [ "engine" ] && graph.files.host == "hosts/{host}/host.toml"; }
    { name = "graph: desktop compiles, with its set"; ok = graph.hosts.desktop.ok && map (s: s.name) graph.hosts.desktop.sets == [ "studio" ]; }
    { name = "graph: alice's set asks laptop for engine.enable"; ok = !graph.hosts.laptop.ok && map (e: e.code) graph.hosts.laptop.errors == [ "requirement" ]; }
    { name = "graph: union from a set"; ok = graph.hosts.desktop.user_values.alice.values.engine.extra.value == [ "gimp" ]; }
    { name = "graph: set description"; ok = graph.sets.studio.description == "Tools for the studio."; }
    { name = "resolve throws for a host with errors"; ok = fails (C.resolve (C.load "laptop")) && !(fails (C.resolve (C.load "desktop"))); }
    { name = "messages come in the language asked, codes do not change";
      ok = let
        en = builtins.head (C.diagnose (C.load "laptop")).errors;
        es = builtins.head ((mk "es").diagnose ((mk "es").load "laptop")).errors;
      in lib.hasInfix "uses set `studio`" en.message && lib.hasInfix "usa el conjunto `studio`" es.message && en.code == es.code; }
    { name = "an unknown language falls back to English"; ok = builtins.head ((mk "xx").diagnose ((mk "xx").load "laptop")).errors == builtins.head (C.diagnose (C.load "laptop")).errors; }
    { name = "nixos module of a host that compiles";
      ok = (lib.evalModules { modules = [ (C.nixos "desktop") { options.out = lib.mkOption { type = types.str; }; } { options.warnings = lib.mkOption { type = types.listOf types.str; default = [ ]; }; } ]; }).config.out == "engine on, users: alice"; }
    { name = "home module of a user the host does not host"; ok = fails (C.home "desktop" "bob"); }
    { name = "leak: a primitive naming the host does not compile";
      ok = let d = C.diagnose ((C.load "desktop") // { host = "engine"; }); in lib.elem "visibility" (map (e: e.code) d.errors); }
    { name = "leak: names are whole words"; ok = (C.diagnose ((C.load "desktop") // { host = "engin"; })).errors == [ ]; }
    { name = "leak: a primitive naming a hosted user does not compile";
      ok = lib.elem "visibility" (map (e: e.code) (C.diagnose ((C.load "desktop") // { hostData = { users = [ "alice" "users" ]; }; users = { alice = { }; users = { }; }; })).errors); }
    { name = "a missing host file is a load error, not a crash"; ok = (C.diagnose (C.load "nowhere")).errors != [ ] && (builtins.head (C.diagnose (C.load "nowhere")).errors).code == "missing"; }
  ];
  fails = x: !(builtins.tryEval (builtins.deepSeq x x)).success;

  languages = [ "en" "es" ];
  all = lib.concatMap (l: map (t: t // { name = "[${l}] ${t.name}"; }) (suite (mk l))) languages ++ repoTests;
in
map (t: t.name) (lib.filter (t: !t.ok) all)
