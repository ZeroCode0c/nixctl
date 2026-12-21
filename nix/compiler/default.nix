# The configuration compiler (SPEC §16; design and philosophy: docs/DESIGN.es.md).
# A flake is one instance: it brings its primitives and spec files; this checks them
# and turns them into modules and into the graph `nixctl graph|check|explain|spec`
# reads (SPEC §15).
#
# The graph: hosts and users *use* nodes (sets, primitives); sets contain nodes;
# primitives own fragments and effects. A node is on for whoever uses it iff it is
# reachable from what they use, after removing the nodes they cut (`off`), at any
# depth. Values: the nearest decides (own file > a set > the sets it includes >
# default); two sets that do not contain each other and disagree are a conflict.
#
# A primitive is a directory:
#   default.nix          `{ lib }: { name; kind; description; slots; owns?; needs?; }`
#   nixos.nix, home.nix  its system and user halves (both optional)
#   <owned>/nixos.nix, <owned>/home.nix   halves of each node it owns (`owns`)
#
# Usage, in a flake:
#   c = nixctl.lib.compiler { lib = nixpkgs.lib; root = ./.; namespace = "my"; language = "es";
#                             primitives = [ ./modules/services/docker-engine … ]; };
#   NixOS: (c.nixos "H")   Home Manager: (c.home "H" "user")   nixctl.graph = c.graph [ "H" … ];
{ lib
, root
, primitives
, language ? "en"
, namespace ? "nixctl"
  # Optional: { modules = [ ./modules ]; pending = ./pending.toml; } (DESIGN §8). Every
  # .nix file under `modules` is part of a primitive or listed in `pending` with its
  # intended kind and its debt, which can only go down.
, conformance ? null
  # Flake inputs the halves may use, chosen by the instance (e.g. { inherit (inputs) ags; }).
  # Halves receive them as `inputs`; nothing else from specialArgs reaches them.
, inputs ? { }
}:
let
  inherit (lib) types mkOption;
  inherit (builtins) attrNames attrValues concatMap concatStringsSep elem filter head isAttrs isFunction isInt isList isString length toJSON;

  # One vocabulary, on purpose: spec files and declarations always use these names.
  # Only the messages are translated (`language`).
  files = {
    host = "hosts/{host}/host.toml";
    user = "users/{user}/user.toml";
    "user@host" = "users/{user}/on/{host}.toml";
    set = "sets/{set}.toml";
  };
  scopes = [ "host" "user" "user@host" ];
  kinds = [ "fact" "policy" "package" "program" "service" "setting" ];
  ownedKinds = [ "fragment" "effect" ];
  merges = [ "single" "union" ];
  # Frame keys of the files and the namespace's own options: no node may be called like them.
  reserved = [ "users" "use" "off" "description" "host" "on" ];

  # ---------------------------------------------------------------------------
  # Messages: nixctl's own catalogs (nixctl_lib/i18n/<lang>/compiler.json).
  catalogs = ../../nixctl_lib/i18n;
  readCatalog = code:
    let p = catalogs + "/${code}/compiler.json"; in
    if builtins.pathExists p then builtins.fromJSON (builtins.readFile p) else { };
  english = readCatalog "en";
  local = readCatalog language;
  show = v: if isString v then v else if isInt v then toString v else toJSON v;
  M = key: args:
    let
      raw = local.${key} or english.${key} or key;
      form = if isAttrs raw then (if (args.n or null) == 1 then raw.one else raw.other) else raw;
    in
    builtins.replaceStrings (map (k: "{${k}}") (attrNames args)) (map show (attrValues args)) form;

  # Which slot scopes each kind of file accepts, its frame keys and its level
  # (default 0 < sets 1 < host / user file 2 < user@host file 3).
  fileKinds = {
    host = { accepts = [ "host" ]; frame = [ "users" "use" "off" ]; level = 2; };
    user = { accepts = [ "user" ]; frame = [ "use" "off" ]; level = 2; };
    "user@host" = { accepts = [ "user" "user@host" ]; frame = [ "use" "off" ]; level = 3; };
    set = { accepts = scopes; frame = [ "use" "off" "description" ]; level = 1; };
  };
  fileOf = { host ? "<host>", user ? "<user>", set ? "<set>" }: kind:
    builtins.replaceStrings [ "{host}" "{user}" "{set}" ] [ host user set ] files.${kind};
  setFile = s: fileOf { set = s; } "set";
  fileKindOf = scope: { host = "host"; user = "user"; "user@host" = "user@host"; }.${scope};

  err = code: file: message: { inherit code file message; };
  warn = file: message: { inherit file message; };
  format = e: "error[${M "compiler.code.${e.code}" { }}]: ${e.message}";
  names = xs: if xs == [ ] then "-" else lib.concatMapStringsSep ", " (x: "`${x}`") xs;
  arrow = concatStringsSep " → ";
  relative = path: lib.removePrefix (toString root + "/") (toString path);
  isNameList = v: isList v && lib.all isString v;
  isUnion = s: s.merge == "union";
  nameList = v: if isNameList v then v else [ ];

  # ---------------------------------------------------------------------------
  # Declarations. Unknown scope, kind or merge become null (keeping what was written).
  checkWord = valid: w: if elem w valid then w else null;
  normalizeSlot = s:
    s // {
      scopeWord = s.scope or null;
      scope = checkWord scopes (s.scope or null);
      mergeWord = s.merge or "single";
      merge = checkWord merges (s.merge or "single");
    };
  halvesOf = dir:
    let n = dir + "/nixos.nix"; h = dir + "/home.nix"; in
    lib.optionalAttrs (builtins.pathExists n) { nixos = n; }
    // lib.optionalAttrs (builtins.pathExists h) { home = h; };
  # Where a node can be on: with a system half, per host; otherwise per user.
  levelOf = x: if x ? nixos then "host" else if x ? home then "user" else "host";
  normalizePrimitive = p:
    let base = p // { kindWord = p.kind or null; kind = checkWord kinds (p.kind or null); }; in
    base // {
      slots = lib.mapAttrs (_: normalizeSlot) (p.slots or { });
      needs = p.needs or [ ];
      level = levelOf p;
      owns = lib.mapAttrs (o: d: d // {
        kindWord = d.kind or null;
        kind = checkWord ownedKinds (d.kind or null);
        id = "${p.name or "?"}/${o}";
        origin = p.name or "?";
        level = levelOf d;
      }) (p.owns or { });
    };

  nixFiles = dir: filter (f: lib.hasSuffix ".nix" (toString f)) (lib.filesystem.listFilesRecursive dir);

  loadPrimitive = dir:
    let
      raw = import dir { inherit lib; };
      withHalves = raw // halvesOf dir // {
        owns = lib.mapAttrs (o: d: d // halvesOf (dir + "/${o}")) (raw.owns or { });
      };
    in
    normalizePrimitive withHalves // { path = relative dir; sources = nixFiles dir; };

  catalog = map loadPrimitive primitives;

  # Analysis: a primitive's code must not name a host or a user, nor hard-code a home.
  # Names are matched as whole words (`laptop` does not match `laptop2`).
  mentions = text: n: length (builtins.split "(^|[^A-Za-z0-9_])${lib.escapeRegex n}([^A-Za-z0-9_]|$)" text) > 1;
  # Code without `#` comments (a `#` inside a string cuts the rest of that line: harmless here).
  codeOf = text: lib.concatMapStringsSep "\n" (l: head (lib.splitString "#" l)) (lib.splitString "\n" text);
  # `/home/` starting a path, not inside one (`modules/home/x` is a repo path).
  hardHome = text: length (builtins.split "(^|[^A-Za-z0-9_.-])/home/" text) > 1;
  leakCheck = { file, text, names }:
    let code = codeOf text; in
    map (n: err "visibility" file (M "compiler.leak_name" { inherit file; name = n; })) (filter (mentions code) names)
    ++ lib.optional (hardHome code) (err "visibility" file (M "compiler.leak_home" { inherit file; }));
  leaks = { catalog, host, users }: concatMap (p:
    concatMap (f: leakCheck { file = relative f; text = builtins.readFile f; names = [ host ] ++ users; }) (p.sources or [ ])
  ) catalog;

  # ---------------------------------------------------------------------------
  # Conformance: the whole repository follows the design, not only what was migrated.
  # Debt = how often a file names `host` or `username` in code (comments aside).
  pendingKinds = kinds ++ ownedKinds ++ [ "glue" "mixed" ];
  debtOf = text:
    let
      code = codeOf text;
      parts = builtins.split "(^|[^A-Za-z0-9_.-])(host|username)([^A-Za-z0-9_-]|$)" code;
    in
    length (filter isList parts);
  conformanceReport =
    if conformance == null then { errors = [ ]; warnings = [ ]; summary = null; }
    else
      let
        pendingFile = relative conformance.pending;
        pending = if builtins.pathExists conformance.pending then (lib.importTOML conformance.pending).pending or { } else { };
        all = lib.unique (concatMap (d: map relative (nixFiles d)) conformance.modules);
        inPrimitives = lib.unique (concatMap (p: map relative (p.sources or [ ])) catalog);
        legacy = filter (f: !(elem f inPrimitives)) all;
        e = err "conformance" pendingFile;
        ofFile = f:
          let
            entry = pending.${f} or null;
            actual = debtOf (builtins.readFile (root + "/${f}"));
            recorded = entry.debt or 0;
          in
          if entry == null then { errors = [ (e (M "compiler.unclassified" { file = f; pending = pendingFile; debt = actual; })) ]; warnings = [ ]; }
          else {
            errors = lib.optional (!(elem (entry.kind or null) pendingKinds))
                (e (M "compiler.bad_pending_kind" { file = f; kind = toString (entry.kind or "-"); valid = names pendingKinds; }))
              ++ lib.optional (actual > recorded) (e (M "compiler.debt_up" { file = f; was = recorded; now = actual; pending = pendingFile; }));
            warnings = lib.optional (actual < recorded) (warn pendingFile (M "compiler.debt_down" { file = f; was = recorded; now = actual; pending = pendingFile; }));
          };
        checked = map ofFile legacy;
        stale = map (f: e (M "compiler.stale_pending" { file = f; pending = pendingFile; }))
          (filter (f: !(elem f legacy)) (attrNames pending));
      in {
        errors = concatMap (x: x.errors) checked ++ stale;
        warnings = concatMap (x: x.warnings) checked;
        summary = {
          files = length all;
          in_primitives = length (filter (f: elem f inPrimitives) all);
          pending = length legacy;
          debt = lib.foldl' (a: f: a + debtOf (builtins.readFile (root + "/${f}"))) 0 legacy;
          by_kind = lib.foldl' (acc: f: let k = (pending.${f} or { }).kind or "unclassified"; in acc // { ${k} = (acc.${k} or 0) + 1; }) { } legacy;
        };
      };

  # The catalog is checked too, so a badly declared primitive does not compile even
  # before anyone uses it.
  validateCatalog = cat:
    let
      allNames = map (p: p.name or "?") cat;
      repeated = lib.unique (filter (n: length (filter (m: m == n) allNames) > 1) allNames);
      ofPrimitive = p:
        let
          where = p.path or p.name or "?";
          e = err "catalog" where;
          ofSlot = h: s:
            let hasType = s ? type && s.type ? check; in
            lib.optional (s.scope == null)
              (e (M "compiler.bad_scope" { inherit where; slot = h; scope = toString (s.scopeWord or "-"); valid = names scopes; }))
            ++ lib.optional (!hasType)
              (e (M "compiler.no_type" { inherit where; slot = h; }))
            ++ lib.optional (s ? default && hasType && !(s.type.check s.default))
              (e (M "compiler.bad_default" { inherit where; slot = h; type = s.type.description; }))
            ++ lib.optional (s.merge == null)
              (e (M "compiler.bad_merge" { inherit where; slot = h; merge = toString s.mergeWord; valid = names merges; }))
            ++ lib.optional (s.merge == "union" && hasType && s.type.name != "listOf")
              (e (M "compiler.union_not_list" { inherit where; slot = h; }));
          ofOwned = o: d:
            lib.optional (d.kind == null)
              (e (M "compiler.bad_owned_kind" { inherit where; node = d.id; kind = toString (d.kindWord or "-"); valid = names ownedKinds; }))
            ++ lib.optional (d ? nixos && p.level == "user")
              (e (M "compiler.owned_level" { inherit where; node = d.id; }));
        in
        lib.optional (!(p ? name)) (e (M "compiler.no_name" { inherit where; key = "name"; }))
        ++ lib.optional (elem (p.name or null) reserved)
          (e (M "compiler.reserved_name" { inherit where; name = p.name; reserved = names reserved; }))
        ++ lib.optional (lib.hasInfix "/" (p.name or ""))
          (e (M "compiler.slash_name" { inherit where; name = p.name; }))
        ++ lib.optional (p.kind == null)
          (e (M "compiler.bad_kind" { inherit where; kind = toString (p.kindWord or "-"); valid = names kinds; }))
        ++ map (n: e (M "compiler.unknown_need" { inherit where; name = n; known = names allNames; }))
          (filter (n: !(elem n allNames)) p.needs)
        ++ concatMap (h: ofSlot h p.slots.${h}) (attrNames p.slots)
        ++ concatMap (o: ofOwned o p.owns.${o}) (attrNames p.owns);
    in
    map (n: err "catalog" "<catalog>" (M "compiler.duplicate" { name = n; })) repeated
    ++ concatMap ofPrimitive cat;

  # ---------------------------------------------------------------------------
  # Spec files: checks one file and returns { errors; values; use; off; }.
  # `nodes` knows every node name (sets, primitives, owned nodes).
  checkFile = { kind, file, data, byName, nodes, where }:
    let
      accepts = fileKinds.${kind}.accepts;
      e = code: err code file;
      own = removeAttrs data fileKinds.${kind}.frame;
      listKey = k:
        lib.optional (data ? ${k} && !(isNameList data.${k})) (e "type" (M "compiler.not_a_name_list" { inherit file; key = k; }))
        ++ map (n: e "unknown" (M "compiler.unknown_node" { inherit file; key = k; name = n; known = names (attrNames nodes); }))
          (filter (n: !(nodes ? ${n})) (nameList (data.${k} or null)));
      frame =
        listKey "use" ++ listKey "off"
        ++ lib.optional (kind == "set" && data ? description && !(isString data.description))
          (e "type" (M "compiler.description_not_text" { inherit file; key = "description"; }));
      ofPrimitive = np: vals:
        if !(byName ? ${np}) then {
          errors = [ (e "unknown" (M "compiler.unknown_primitive" { inherit file; name = np; known = names (attrNames byName); })) ];
          values = { };
        }
        else if !(isAttrs vals) then {
          errors = [ (e "shape" (M "compiler.not_a_table" { inherit file; name = np; })) ];
          values = { };
        }
        else
          let
            prim = byName.${np};
            ofSlot = h: v:
              let s = prim.slots.${h} or null; in
              if s == null then
                { errors = [ (e "unknown" (M "compiler.unknown_slot" { inherit file; primitive = np; slot = h; known = names (attrNames prim.slots); })) ]; }
              else if !(elem s.scope accepts) then
                { errors = [ (e "scope" (M "compiler.wrong_scope" { inherit file; primitive = np; slot = h; scope = s.scope; goes = where (fileKindOf s.scope); })) ]; }
              else if !(s.type.check v) then
                { errors = [ (e "type" (M "compiler.wrong_type" { inherit file; primitive = np; slot = h; type = s.type.description; })) ]; }
              else
                { errors = [ ]; value = { ${h} = v; }; };
            checked = lib.mapAttrsToList ofSlot vals;
          in {
            errors = concatMap (x: x.errors) checked;
            values = { ${np} = lib.foldl' (a: x: a // (x.value or { })) { } checked; };
          };
      perPrimitive = lib.mapAttrsToList ofPrimitive own;
    in {
      errors = frame ++ concatMap (x: x.errors) perPrimitive;
      values = lib.foldl' (a: x: a // x.values) { } perPrimitive;
      use = filter (n: nodes ? ${n}) (nameList (data.use or null));
      off = filter (n: nodes ? ${n}) (nameList (data.off or null));
    };

  # ---------------------------------------------------------------------------
  # Reachability. `roots` = [ { name; file; } ], `cuts` = what the attacher cuts: names,
  # or { name; by; } with `by` the file that declares the cut.
  # Walks sets (their `use`, under their own `off`) and primitives (their owned nodes).
  # A node reached by several paths keeps the first; a node is reached if at least one
  # path to it passes no cut. Returns
  #   reached.<name> = { via; file; }   cutHits = [ { name; via; file; by; } ]   cycles
  # (`file` = where the path started, `by` = the file whose `off` stopped it.)
  walk = { nodes, roots, cuts }:
    let
      childrenOf = n:
        let x = nodes.${n}; in
        if x.node == "set" then { names = x.use; cuts = map (c: { name = c; by = setFile n; }) x.off; }
        else if x.node == "primitive" then { names = map (o: o.id) (attrValues x.owns); cuts = [ ]; }
        else { names = [ ]; cuts = [ ]; };
      norm = c: if builtins.isString c then { name = c; by = null; } else c;
      key = n: cs: n + "|" + concatStringsSep "," (lib.sort (a: b: a < b) (map (c: "${c.name}@${toString c.by}") cs));
      visit = file: state: { name, path, cs }:
        let hit = lib.findFirst (c: c.name == name) null cs; in
        if hit != null then
          state // { cutHits = state.cutHits ++ [ { inherit name file; inherit (hit) by; via = path ++ [ name ]; } ]; }
        else if elem name path then
          state // { cycles = state.cycles ++ [ (path ++ [ name ]) ]; }
        else if elem (key name cs) state.keys then state
        else
          let
            ch = childrenOf name;
            here = path ++ [ name ];
            state' = state // {
              keys = state.keys ++ [ (key name cs) ];
              reached = state.reached // lib.optionalAttrs (!(state.reached ? ${name})) { ${name} = { via = here; inherit file; }; };
            };
          in
          lib.foldl' (visit file) state' (map (c: { name = c; path = here; cs = lib.unique (cs ++ ch.cuts); }) ch.names);
      start = { keys = [ ]; reached = { }; cutHits = [ ]; cycles = [ ]; };
    in
    lib.foldl' (st: r: visit r.file st { name = r.name; path = [ ]; cs = map norm cuts; }) start (filter (r: nodes ? ${r.name}) roots);

  # Every set a set contains, transitively (ignoring cuts): who is "nearer" in §5.
  containsOf = sets:
    let
      go = seen: s:
        if elem s seen || !(sets ? ${s}) then seen
        else lib.foldl' go (seen ++ [ s ]) sets.${s}.use;
    in
    lib.mapAttrs (s: _: lib.remove s (go [ ] s)) sets;

  # Set files, checked even when nobody uses them.
  checkSets = { byName, nodes, setData }:
    let
      checked = lib.mapAttrs (s: data: checkFile { kind = "set"; file = setFile s; inherit data byName nodes; where = fileOf { }; }) setData;
      setNodes = lib.mapAttrs (_: c: { node = "set"; inherit (c) use off; }) checked;
      allNodes = nodes // setNodes;
      stretch = p: lib.drop (lib.lists.findFirstIndex (x: x == lib.last p) 0 p) p;
      owns = s: cyc: head cyc == s && s == head (lib.sort (a: b: a < b) (lib.init cyc));
      cyclesOf = s:
        let w = walk { nodes = allNodes; roots = [ { name = s; file = setFile s; } ]; cuts = [ ]; }; in
        map (cyc: err "cycle" (setFile s) (M "compiler.cycle" { file = setFile s; name = s; path = arrow cyc; }))
          (lib.unique (filter (owns s) (map stretch (filter (c: lib.all (n: setNodes ? ${n}) c) w.cycles))));
      clashes = map (s: err "catalog" (setFile s) (M "compiler.name_clash" { file = setFile s; name = s; }))
        (filter (s: byName ? ${s}) (attrNames checked));
    in {
      inherit checked;
      nodes = allNodes;
      contains = containsOf checked;
      errors = concatMap (s: checked.${s}.errors) (attrNames checked) ++ concatMap cyclesOf (attrNames checked) ++ clashes;
    };

  # Primitive and owned nodes, by name.
  nodesOf = cat: lib.listToAttrs (concatMap (p:
    [ (lib.nameValuePair p.name (p // { node = "primitive"; })) ]
    ++ map (o: lib.nameValuePair o.id (o // { node = "owned"; })) (attrValues p.owns)
  ) (filter (p: p ? name) cat));

  sourceDefault = { kind = "default"; };
  sourceFile = path: { kind = "file"; inherit path; };
  sourceSet = s: r: { kind = "set"; set = s; via = r.via; attached_in = r.file; path = setFile s; };

  # What the reached sets give a slot (level 1), each with the set it came from.
  fromSets = cs: reached: np: h:
    concatMap (s:
      let vals = cs.checked.${s}.values.${np} or { }; in
      lib.optional (vals ? ${h}) { level = 1; value = vals.${h}; set = s; source = sourceSet s reached.${s}; }
    ) (filter (n: cs.checked ? ${n}) (attrNames reached));
  fromFile = level: rev: path: np: h:
    let vals = rev.values.${np} or { }; in
    lib.optional (vals ? ${h}) { inherit level; value = vals.${h}; source = sourceFile path; };

  # Joins a slot's layers. Union: all add up. Single: the nearest decides; among sets, a
  # set beats the sets it contains; two that do not contain each other and disagree,
  # with no file above them, are a conflict.
  resolveSlot = { cs, np, h, s, layersIn, ownFile }:
    let
      fromSetsL = filter (a: a.level == 1) layersIn;
      dominated = a: lib.any (b: b.set != a.set && elem a.set (cs.contains.${b.set} or [ ])) fromSetsL;
      nearestSets = filter (a: !(dominated a)) fromSetsL;
      fileLayers = filter (a: a.level > 1) layersIn;
      layers = lib.optional (s ? default) { level = 0; value = s.default; source = sourceDefault; }
        ++ lib.sort (a: b: a.level < b.level) layersIn;
      union = isUnion s;
      topFile = if fileLayers == [ ] then null else lib.last (lib.sort (a: b: a.level < b.level) fileLayers);
      setValues = lib.unique (map (a: a.value) nearestSets);
      conflict = !union && topFile == null && length setValues > 1;
      winner =
        if topFile != null then topFile
        else if nearestSets != [ ] then head nearestSets
        else if s ? default then head layers
        else null;
    in {
      defined = layers != [ ];
      value =
        if layers == [ ] then null
        else if union then lib.unique (concatMap (a: a.value) layers)
        else winner.value;
      layers = map (a: removeAttrs (a // { wins = union || a == winner; }) [ "set" ]) layers;
      # A file deciding against its sets is a deviation, not a warning (DESIGN §5).
      deviation = lib.optionalAttrs (!union && topFile != null && nearestSets != [ ] && !(elem topFile.value setValues)) {
        ref = "${np}.${h}"; value = topFile.value; set_value = (head nearestSets).value;
        set = (head nearestSets).set; file = topFile.source.path;
      };
      errors = lib.optional conflict (err "conflict" ownFile (M "compiler.conflict" {
        ref = "${np}.${h}"; values = lib.concatMapStringsSep ", " (a: "${a.set} = ${toJSON a.value}") nearestSets; file = ownFile;
      }));
    };

  # diagnose: the pure function the tests exercise. Reads no file and never throws.
  #   host       the host's name        hostData   contents of its host.toml
  #   users      { <u> = { data = user.toml; dataOnHost = on/<host>.toml; }; }
  #   sets       { <s> = contents of sets/<s>.toml; }
  #   loadErrors errors from loading (missing files)
  diagnose = { catalog, host, hostData, users, sets ? { }, loadErrors ? [ ] }:
    let
      prims = filter (p: p ? name) catalog;
      byName = lib.listToAttrs (map (p: lib.nameValuePair p.name p) prims);
      baseNodes = nodesOf catalog;
      cs = checkSets { inherit byName setData; nodes = baseNodes // lib.mapAttrs (_: _: { node = "set"; use = [ ]; off = [ ]; }) setData; };
      setData = sets;
      nodes = cs.nodes;
      hostFile = fileOf { inherit host; } "host";
      onlyUser = if length (attrNames users) == 1 then head (attrNames users) else "<user>";
      hostUsers = nameList (hostData.users or null);

      frame =
        lib.optional (!(hostData ? users))
          (err "missing" hostFile (M "compiler.no_users" { file = hostFile; key = "users"; }))
        ++ lib.optional (hostData ? users && !(isNameList hostData.users))
          (err "type" hostFile (M "compiler.users_not_list" { file = hostFile; key = "users"; }));

      revHost = checkFile {
        kind = "host"; file = hostFile; data = hostData; inherit byName nodes;
        where = fileOf { inherit host; user = onlyUser; };
      };
      hostRoots = map (n: { name = n; file = hostFile; }) revHost.use;
      cutsBy = by: map (name: { inherit name by; });
      hostCuts = cutsBy hostFile revHost.off;
      hostTree = walk { inherit nodes; roots = hostRoots; cuts = hostCuts; };
      hostReached = hostTree.reached;
      kindOfNode = n: let x = nodes.${n}; in if x.node == "set" then "set" else if x.node == "owned" then x.kind else "primitive";
      levelOfNode = n: nodes.${n}.level or "host";
      # A user switches home halves: a node with one is the user's to bring or cut, even
      # when it also has a system half (which only the host's `use` turns on).
      hasHome = n: nodes.${n} ? home;
      isPrimLike = n: (nodes.${n}.node or "") != "set";
      # On at host level: reached, and not a set.
      hostOn = n: hostReached ? ${n} && isPrimLike n;

      deadCuts = file: rev: tree: map (n: warn file (M "compiler.dead_cut" { inherit file; name = n; }))
        (filter (n: !(lib.any (c: c.name == n) tree.cutHits)) rev.off);

      # Host-scope slots: default < reached sets (nearest decides) < host file.
      hostDetail = lib.mapAttrs (np: p:
        lib.mapAttrs (h: s: resolveSlot {
          inherit cs np h s;
          ownFile = hostFile;
          layersIn = fromSets cs hostReached np h ++ fromFile 2 revHost hostFile np h;
        }) (lib.filterAttrs (_: s: s.scope == "host") p.slots)
      ) byName;
      hostValues = lib.mapAttrs (_: lib.mapAttrs (_: r: r.value)) hostDetail;

      slotErrors = detail: concatMap (np: concatMap (h: detail.${np}.${h}.errors) (attrNames detail.${np})) (attrNames detail);
      deviationsOf = detail: concatMap (np: concatMap (h: let d = detail.${np}.${h}.deviation; in lib.optional (d != { }) d) (attrNames detail.${np})) (attrNames detail);

      missing = isOn: where: detail: concatMap (np:
        lib.optionals (isOn np) (concatMap (h:
          lib.optional (!detail.${np}.${h}.defined)
            (err "missing" (where np h) (M "compiler.missing_value" { file = where np h; primitive = np; inherit host; ref = "${np}.${h}"; }))
        ) (attrNames detail.${np}))
      ) (attrNames detail);

      # `needs`: every node that is on needs its dependencies on at the same place.
      needsErrors = file: level: isOn: concatMap (np:
        map (m: err "dependency" file (M "compiler.dependency" { inherit file host; node = np; needs = m; }))
          (filter (m: !(isOn m)) byName.${np}.needs)
      ) (filter (n: isOn n && byName.${n}.level == level) (attrNames byName));

      # A spec for a primitive that is off has no effect.
      dead = file: rev: isOn: concatMap (np:
        lib.optional (!(isOn np) && (rev.values.${np} or { }) != { })
          (warn file (M "compiler.dead_spec" { inherit file host; primitive = np; slots = names (attrNames rev.values.${np}); }))
      ) (attrNames rev.values);

      ofUser = u: spec:
        let
          where = fileOf { inherit host; user = u; };
          fileU = where "user";
          fileUH = where "user@host";
          revU = checkFile { kind = "user"; file = fileU; data = spec.data or { }; inherit byName nodes where; };
          revUH = checkFile { kind = "user@host"; file = fileUH; data = spec.dataOnHost or { }; inherit byName nodes where; };
          ownRoots = map (n: { name = n; file = fileU; }) revU.use ++ map (n: { name = n; file = fileUH; }) revUH.use;
          ownCuts = revU.off ++ revUH.off;
          ownCutsBy = cutsBy fileU revU.off ++ cutsBy fileUH revUH.off;
          tree = walk { inherit nodes; roots = hostRoots ++ ownRoots; cuts = hostCuts ++ ownCutsBy; };
          ownTree = walk { inherit nodes; roots = ownRoots; cuts = hostCuts ++ ownCutsBy; };
          reached = tree.reached;
          on = n: isPrimLike n && reached ? ${n} && (hasHome n || hostOn n);

          # A user cuts only what has a home half (DESIGN §4.3).
          cutsHost = concatMap (f: map (n: err "scope" f (M "compiler.user_cuts_host" { file = f; name = n; host_file = hostFile; }))
            (filter (n: isPrimLike n && !(hasHome n)) (if f == fileU then revU.off else revUH.off))) [ fileU fileUH ];

          # What their own sets bring at host level is a requirement, not an order.
          nodeRequirements = map (n:
            let r = ownTree.reached.${n}; in
            err "requirement" r.file (M "compiler.node_requirement" { file = r.file; node = n; path = arrow r.via; inherit host; host_file = hostFile; })
          ) (filter (n: isPrimLike n && !(hasHome n) && !(hostOn n)) (attrNames ownTree.reached));
          valueRequirements = concatMap (s:
            concatMap (np:
              concatMap (h:
                let
                  sl = byName.${np}.slots.${h};
                  asked = cs.checked.${s}.values.${np}.${h};
                  has = hostValues.${np}.${h};
                  met = if isUnion sl then lib.all (x: elem x has) asked else has == asked;
                  r = ownTree.reached.${s};
                in
                lib.optional (sl.scope == "host" && !met)
                  (err "requirement" r.file (M "compiler.requirement" {
                    file = r.file; set = s; path = arrow r.via; ref = "${np}.${h}"; asked = toJSON asked; inherit host; has = toJSON has; host_file = hostFile;
                  }))
              ) (attrNames cs.checked.${s}.values.${np})
            ) (filter (np: byName ? ${np}) (attrNames cs.checked.${s}.values))
          ) (filter (s: cs.checked ? ${s} && !(hostReached ? ${s})) (attrNames ownTree.reached));

          detail = lib.mapAttrs (np: p:
            lib.mapAttrs (h: s: resolveSlot {
              inherit cs np h s;
              ownFile = where (fileKindOf s.scope);
              layersIn = fromSets cs reached np h ++ fromFile 2 revU fileU np h ++ fromFile 3 revUH fileUH np h;
            }) (lib.filterAttrs (_: s: s.scope != "host") p.slots)
          ) byName;
        in {
          errors = revU.errors ++ revUH.errors ++ cutsHost ++ nodeRequirements ++ valueRequirements
            ++ slotErrors detail
            ++ missing on (np: h: where (fileKindOf byName.${np}.slots.${h}.scope)) detail
            ++ needsErrors fileU "user" on;
          warnings = dead fileUH revUH on ++ deadCuts fileU revU tree ++ deadCuts fileUH revUH tree;
          inherit detail tree reached on;
          use = revU.use ++ revUH.use;
          off = ownCuts;
          offByFile = { user = revU.off; "user@host" = revUH.off; };
          useByFile = { user = revU.use; "user@host" = revUH.use; };
          # What the user brings themselves (from their own `use`), whether or not the
          # host brings it too: who uses a set (DESIGN §6) counts them.
          ownReached = attrNames ownTree.reached;
          active = filter on (attrNames reached);
          deviations = deviationsOf detail;
          values = lib.mapAttrs (_: lib.mapAttrs (_: r: r.value)) detail;
          files = { user = fileU; "user@host" = fileUH; };
        };
      perUser = lib.mapAttrs ofUser users;
      fromAll = field: concatMap (u: perUser.${u}.${field}) (attrNames perUser);
      anyUserOn = n: lib.any (u: perUser.${u}.on n) (attrNames perUser);
    in {
      errors = loadErrors ++ validateCatalog catalog ++ conformanceReport.errors
        ++ leaks { catalog = prims; inherit host; users = hostUsers; }
        ++ frame ++ cs.errors ++ revHost.errors
        ++ slotErrors hostDetail
        ++ missing (np: hostOn np || anyUserOn np) (_: _: hostFile) hostDetail
        ++ needsErrors hostFile "host" hostOn
        ++ fromAll "errors";
      warnings = conformanceReport.warnings ++ dead hostFile revHost (n: hostOn n || anyUserOn n)
        ++ deadCuts hostFile revHost { cutHits = hostTree.cutHits ++ concatMap (u: perUser.${u}.tree.cutHits) (attrNames perUser); }
        ++ fromAll "warnings";
      host = hostValues;
      users = lib.mapAttrs (_: x: x.values) perUser;
      on = filter hostOn (attrNames hostReached);
      usersOn = lib.mapAttrs (_: x: x.active) perUser;
      detail = {
        host = hostDetail;
        tree = hostTree;
        use = revHost.use;
        off = revHost.off;
        deviations = deviationsOf hostDetail;
        users = perUser;
        sets = cs.checked;
        inherit kindOfNode;
      };
    };

  # resolve: like diagnose, but stops the evaluation with every error at once.
  resolve = args:
    let d = diagnose args; in
    if d.errors == [ ] then d
    else throw (M "compiler.does_not_compile" { host = args.host; n = length d.errors; } + "\n\n"
      + lib.concatMapStringsSep "\n\n" format d.errors);

  # Reads the spec of a host, of the users it hosts and the sets. What is missing does
  # not throw: it goes to `loadErrors`, so the graph shows it too.
  setsDir = dirOf (fileOf { set = "x"; } "set");
  setData =
    let dir = root + "/${setsDir}"; in
    if builtins.pathExists dir then
      lib.mapAttrs' (f: _: lib.nameValuePair (lib.removeSuffix ".toml" f) (lib.importTOML (dir + "/${f}")))
        (lib.filterAttrs (f: t: t == "regular" && lib.hasSuffix ".toml" f) (builtins.readDir dir))
    else { };
  load = host:
    let
      exists = rel: builtins.pathExists (root + "/${rel}");
      read = rel: lib.importTOML (root + "/${rel}");
      hostFile = fileOf { inherit host; } "host";
      hasHost = exists hostFile;
      hostData = if hasHost then read hostFile else { users = [ ]; };
      userNames = nameList (hostData.users or null);
      fileU = u: fileOf { inherit host; user = u; } "user";
      fileUH = u: fileOf { inherit host; user = u; } "user@host";
    in {
      inherit catalog host hostData;
      sets = setData;
      users = lib.genAttrs userNames (u: {
        data = if exists (fileU u) then read (fileU u) else { };
        dataOnHost = if exists (fileUH u) then read (fileUH u) else { };
      });
      loadErrors =
        lib.optional (!hasHost) (err "missing" hostFile (M "compiler.no_host_file" { file = hostFile; }))
        ++ concatMap (u: lib.optional (!(exists (fileU u)))
          (err "missing" hostFile (M "compiler.no_user_file" { file = hostFile; user = u; missing = fileU u; }))) userNames;
    };

  # ---------------------------------------------------------------------------
  # Implementation: mounts a half without what identifies the host or the user, and
  # only if its node is on.
  # What a half may ask for: the module system's own arguments and the instance's `inputs`.
  # Everything else (host, username, osConfig, specialArgs, other specialArgs…) is refused.
  allowed = [ "config" "options" "lib" "pkgs" "modulesPath" "utils" "inputs" ];

  wrap = { path, on }:
    let
      f = import path;
      where = relative path;
      asked = if isFunction f then builtins.functionArgs f else { };
      bad = filter (a: !(elem a allowed)) (attrNames asked);
    in
    if !(isFunction f) then
      throw (format (err "shape" where (M "compiler.half_not_function" { file = where; })))
    else if bad != [ ] then
      throw (format (err "visibility" where (M "compiler.half_asks" { file = where; arg = head bad; })))
    else
      lib.setDefaultModuleLocation path (lib.setFunctionArgs
        (args:
          let
            r = f (lib.filterAttrs (n: _: elem n allowed) args // { inherit inputs; });
            extra = filter (k: elem k [ "options" "imports" "config" ]) (attrNames r);
          in
          if extra != [ ] then
            throw (format (err "shape" where (M "compiler.half_returns" { file = where; key = head extra; })))
          else { config = lib.mkIf on r; })
        (removeAttrs asked [ "inputs" ]));

  option = s: mkOption { type = s.type; readOnly = true; description = s.description or ""; };
  optionsOf = cat: keep: lib.listToAttrs (map (p:
    lib.nameValuePair p.name (lib.mapAttrs (_: option) (lib.filterAttrs (_: s: keep s.scope) p.slots))
  ) cat);
  # Every half of the catalog, with its node: primitives and the nodes they own.
  halvesIn = cat: half: concatMap (p:
    lib.optional (p ? ${half}) { node = p.name; path = p.${half}; }
    ++ concatMap (o: lib.optional (o ? ${half}) { node = o.id; path = o.${half}; }) (attrValues p.owns)
  ) cat;
  onList = mkOption { type = types.listOf types.str; readOnly = true; description = "Nodes that are on here."; };

  # NixOS module from a resolved spec.
  hostName = mkOption { type = types.nullOr types.str; readOnly = true; description = "This host's name, as data (never to branch on: that is a slot)."; };
  nixosModule = { catalog, resolved, host ? null }: {
    _file = "nixctl/nix/compiler";
    imports = map (x: wrap { path = x.path; on = elem x.node resolved.on; }) (halvesIn catalog "nixos");
    options.${namespace} = optionsOf catalog (sc: sc == "host") // {
      host.users = mkOption { type = types.listOf types.str; readOnly = true; description = "Users this host hosts."; };
      host.name = hostName;
      on = onList;
      users = mkOption {
        type = types.attrsOf (types.submodule { options = optionsOf catalog (sc: sc != "host") // { on = onList; }; });
        readOnly = true;
        description = "User-scope values of each hosted user, resolved for this host.";
      };
    };
    config = {
      ${namespace} = resolved.host // {
        host.users = attrNames resolved.users;
        host.name = host;
        on = resolved.on;
        users = lib.mapAttrs (u: v: v // { on = resolved.usersOn.${u}; }) resolved.users;
      };
      warnings = map (w: w.message) resolved.warnings;
    };
  };

  # Home Manager module: the host-scope values (read only), its own, and its nodes.
  homeModule = { catalog, resolved, host, user }:
    if !(resolved.users ? ${user}) then
      let file = fileOf { inherit host; } "host"; in
      throw (format (err "hosting" file (M "compiler.not_hosted" { inherit file user; key = "users"; users = names (attrNames resolved.users); })))
    else {
      _file = "nixctl/nix/compiler";
      imports = map (x: wrap { path = x.path; on = elem x.node resolved.usersOn.${user}; }) (halvesIn catalog "home");
      options.${namespace} = optionsOf catalog (_: true) // { on = onList; host.name = hostName; };
      config.${namespace} = lib.mapAttrs (np: v: v // resolved.users.${user}.${np}) resolved.host // { on = resolved.usersOn.${user}; host.name = host; };
    };

  # ---------------------------------------------------------------------------
  # The graph (SPEC §15.2): what nixctl reads. Keys and codes in English; names,
  # paths and messages are the flake's.
  toContract = {
    error = e: { inherit (e) code file; message = format e; };
    warning = w: { inherit (w) file message; };
    slot = r: { inherit (r) value defined layers; };
    values = lib.mapAttrs (_: lib.mapAttrs (_: toContract.slot));
    tree = kindOfNode: on: t: map (n: { name = n; kind = kindOfNode n; inherit (t.reached.${n}) via file; on = on n; }) (attrNames t.reached);
    cuts = t: map (c: { node = c.name; inherit (c) via file by; }) t.cutHits;
    sets = kindOfNode: t: map (n: { name = n; via = t.reached.${n}.via; attached_in = t.reached.${n}.file; })
      (filter (n: kindOfNode n == "set") (attrNames t.reached));
  };

  graph = hosts:
    let
      prims = filter (p: p ? name) catalog;
      byName = lib.listToAttrs (map (p: lib.nameValuePair p.name p) prims);
      diagnosed = lib.genAttrs hosts (h: diagnose (load h));
      perHost = lib.mapAttrs (h: d:
        let k = d.detail.kindOfNode; in {
          ok = d.errors == [ ];
          errors = map toContract.error d.errors;
          warnings = map toContract.warning d.warnings;
          file = fileOf { host = h; } "host";
          users = attrNames d.users;
          use = d.detail.use;
          off = d.detail.off;
          active = d.on;
          tree = toContract.tree k (n: elem n d.on) d.detail.tree;
          cuts = toContract.cuts d.detail.tree;
          deviations = d.detail.deviations;
          sets = toContract.sets k d.detail.tree;
          values = toContract.values d.detail.host;
          user_values = lib.mapAttrs (u: x: {
            inherit (x) files use off active deviations;
            off_by_file = x.offByFile;
            use_by_file = x.useByFile;
            own_sets = filter (n: k n == "set") x.ownReached;
            tree = toContract.tree k x.on x.tree;
            cuts = toContract.cuts x.tree;
            sets = toContract.sets k x.tree;
            values = toContract.values x.detail;
          }) d.detail.users;
        }) diagnosed;

      cs = checkSets { inherit byName setData; nodes = nodesOf catalog // lib.mapAttrs (_: _: { node = "set"; use = [ ]; off = [ ]; }) setData; };
      # Who uses each set, and what each of them cuts below it (DESIGN §6). Only the
      # attacher's own cuts count: the set's own `off` (or a nested set's) is not theirs.
      ownCutsUnder = s: files: cuts: lib.unique (map (c: c.node) (filter (c: elem s c.via && elem c.by files) cuts));
      attachers = s: concatMap (h:
        let hv = perHost.${h}; in
        lib.optional (lib.any (x: x.name == s) hv.sets) { host = h; user = null; cuts = ownCutsUnder s [ hv.file ] hv.cuts; }
        ++ concatMap (u:
          let uv = hv.user_values.${u}; in
          lib.optional (elem s uv.own_sets)
            { host = h; user = u; cuts = ownCutsUnder s ([ hv.file ] ++ attrValues uv.files) uv.cuts; }
        ) hv.users
      ) hosts;
      usage = lib.mapAttrs (s: _: attachers s) cs.checked;
      cutByAll = s: let a = usage.${s}; in
        # A node the set already cuts itself has nothing left to drop.
        if a == [ ] then [ ] else filter (n: lib.all (x: elem n x.cuts) a && !(elem n cs.checked.${s}.off))
          (lib.unique (concatMap (x: x.cuts) a));
      suggestions =
        concatMap (s: map (n: { code = "drop_member"; set = s; node = n; message = M "compiler.suggest_drop" { set = s; node = n; file = setFile s; }; }) (cutByAll s)) (attrNames cs.checked)
        ++ map (s: { code = "unused_set"; set = s; message = M "compiler.suggest_unused" { set = s; file = setFile s; }; })
          (filter (s: usage.${s} == [ ] && !(lib.any (o: elem s cs.checked.${o}.use) (attrNames cs.checked))) (attrNames cs.checked));
    in {
      schema = 1;
      generator = "nixctl compiler";
      inherit namespace files suggestions;
      conformance = conformanceReport.summary;
      frame_keys = lib.mapAttrs (_: fk: fk.frame) fileKinds;
      accepts = lib.mapAttrs (_: fk: fk.accepts) fileKinds;
      catalog = map (p: {
        inherit (p) name kind path needs level;
        description = p.description or "";
        halves = lib.optional (p ? nixos) "system" ++ lib.optional (p ? home) "user";
        owns = map (o: {
          name = o.id; inherit (o) kind level; into = o.into or null; description = o.description or "";
          halves = lib.optional (o ? nixos) "system" ++ lib.optional (o ? home) "user";
        }) (attrValues p.owns);
        slots = lib.mapAttrs (_: s: {
          inherit (s) scope merge;
          type = s.type.description or "?";
          required = !(s ? default);
          description = s.description or "";
        } // lib.optionalAttrs (s ? default) { inherit (s) default; }) p.slots;
      }) prims;
      sets = lib.mapAttrs (s: r: {
        path = setFile s;
        description = setData.${s}.description or "";
        inherit (r) use off values;
        used_by = usage.${s};
      }) cs.checked;
      hosts = perHost;
    };
in
{
  inherit catalog diagnose resolve validateCatalog wrap nixosModule homeModule graph load debtOf leakCheck;
  # A declaration as the compiler reads it (what `catalog` holds), for tests and tools.
  declare = normalizePrimitive;

  nixos = host: nixosModule { inherit catalog host; resolved = resolve (load host); };
  home = host: user: homeModule { inherit catalog host user; resolved = resolve (load host); };
}
