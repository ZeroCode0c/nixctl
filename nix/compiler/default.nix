# The configuration compiler (SPEC §16). A flake is one instance: it brings its
# primitives and spec files, this checks them and turns them into modules and into
# the graph that `nixctl graph|check|explain|spec` reads (SPEC §15).
#
# A primitive is split in three:
#   interface       <dir>/default.nix   `{ lib }: { name; kind; description; slots; }`
#   implementation  <dir>/nixos.nix     system half (optional)
#                   <dir>/home.nix      user half (optional)
#   spec            files.host          host scope
#                   files.user          user scope (follows the user to every host)
#                   files."user@host"   user and user@host scope (tunes one host)
#                   files.set           any scope: a set anyone can attach
#
# Guarantees:
#   - every spec file is checked against the declared slots and ALL errors are reported
#     together; sets are expanded (with includes), and what they ask outside the
#     attacher's scope becomes a requirement; conflicts and cycles are errors;
#   - values land in read-only options `<namespace>.<primitive>.<slot>`: one writer;
#   - halves never receive host, username, osConfig, nixosConfig or specialArgs, and
#     are only on when their primitive's enable slot is true.
#
# Usage, in a flake:
#   c = nixctl.lib.compiler {
#     lib = nixpkgs.lib; root = ./.; namespace = "my"; language = "es";
#     primitives = [ ./modules/services/docker ];
#   };
#   nixosConfigurations.H = nixosSystem { modules = [ (c.nixos "H") … ]; };
#   home-manager modules: (c.home "H" "user")
#   nixctl.graph = c.graph [ "H" … ];
{ lib
, root
, primitives
, language ? "en"
, namespace ? "nixctl"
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
  kinds = [ "fact" "policy" "package" "program" "service" ];
  merges = [ "single" "union" ];
  enable = "enable";
  # Frame keys of the files and the namespace's own options: no primitive may be called like them.
  reserved = [ "users" "sets" "description" "host" ];

  # ---------------------------------------------------------------------------
  # Messages: nixctl's own catalogs (nixctl_lib/i18n/<lang>/compiler.json), so the
  # compiler speaks the same languages as the CLI and its keys are checked the same way.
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

  # Which scopes each kind of file accepts, which frame keys it has and its level
  # (default 0 < set 1 < host / user file 2 < user@host file 3).
  fileKinds = {
    host = { accepts = [ "host" ]; frame = [ "users" "sets" ]; level = 2; };
    user = { accepts = [ "user" ]; frame = [ "sets" ]; level = 2; };
    "user@host" = { accepts = [ "user" "user@host" ]; frame = [ "sets" ]; level = 3; };
    set = { accepts = scopes; frame = [ "sets" "description" ]; level = 1; };
  };
  fileOf = { host ? "<host>", user ? "<user>", set ? "<set>" }: kind:
    builtins.replaceStrings [ "{host}" "{user}" "{set}" ] [ host user set ] files.${kind};
  setFile = s: fileOf { set = s; } "set";
  # Where a slot is written, by its scope.
  fileKindOf = scope: { host = "host"; user = "user"; "user@host" = "user@host"; }.${scope};

  err = code: file: message: { inherit code file message; };
  warn = file: message: { inherit file message; };
  format = e: "error[${M "compiler.code.${e.code}" { }}]: ${e.message}";
  names = xs: lib.concatMapStringsSep ", " (x: "`${x}`") xs;
  relative = path: lib.removePrefix (toString root + "/") (toString path);
  isNameList = v: isList v && lib.all isString v;
  isUnion = s: s.merge == "union";

  # Unknown scope, kind or merge become null (keeping what was written, to name it).
  checkWord = valid: w: if elem w valid then w else null;
  normalizeSlot = s:
    s // {
      scopeWord = s.scope or null;
      scope = checkWord scopes (s.scope or null);
      mergeWord = s.merge or "single";
      merge = checkWord merges (s.merge or "single");
    };
  normalizePrimitive = p:
    p // {
      kindWord = p.kind or null;
      kind = checkWord kinds (p.kind or null);
      slots = lib.mapAttrs (_: normalizeSlot) (p.slots or { });
    };

  # Every .nix file of a primitive, for the leak check.
  nixFiles = dir: lib.filter (f: lib.hasSuffix ".nix" (toString f)) (lib.filesystem.listFilesRecursive dir);

  # Analysis: a primitive's code must not name a host or a user, nor hard-code a home.
  # Names are matched as whole words (`laptop` does not match `laptop2`).
  mentions = text: n: length (builtins.split "(^|[^A-Za-z0-9_])${lib.escapeRegex n}([^A-Za-z0-9_]|$)" text) > 1;
  leaks = { catalog, host, users }: concatMap (p:
    concatMap (f:
      let
        text = builtins.readFile f;
        file = relative f;
        named = filter (mentions text) ([ host ] ++ users);
      in
      map (n: err "visibility" file (M "compiler.leak_name" { inherit file; name = n; })) named
      ++ lib.optional (lib.hasInfix "/home/" text) (err "visibility" file (M "compiler.leak_home" { inherit file; }))
    ) (p.sources or [ ])
  ) catalog;

  loadPrimitive = dir:
    let
      nixos = dir + "/nixos.nix";
      home = dir + "/home.nix";
    in
    normalizePrimitive (import dir { inherit lib; })
    // { path = relative dir; sources = nixFiles dir; }
    // lib.optionalAttrs (builtins.pathExists nixos) { inherit nixos; }
    // lib.optionalAttrs (builtins.pathExists home) { inherit home; };

  catalog = map loadPrimitive primitives;

  # ---------------------------------------------------------------------------
  # Interface: the catalog is checked too, so a badly declared primitive does not
  # compile even before anyone uses it.
  validateCatalog = cat:
    let
      allNames = map (p: p.name or "?") cat;
      repeated = lib.unique (filter (n: length (filter (m: m == n) allNames) > 1) allNames);
      ofPrimitive = p:
        let
          where = p.path or p.name or "?";
          e = err "catalog" where;
          slots = p.slots;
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
        in
        lib.optional (!(p ? name)) (e (M "compiler.no_name" { inherit where; key = "name"; }))
        ++ lib.optional (elem (p.name or null) reserved)
          (e (M "compiler.reserved_name" { inherit where; name = p.name; reserved = names reserved; }))
        ++ lib.optional (p.kind == null)
          (e (M "compiler.bad_kind" { inherit where; kind = toString (p.kindWord or "-"); valid = names kinds; }))
        ++ lib.optional (!(slots ? ${enable}))
          (e (M "compiler.no_enable" { inherit where; slot = enable; }))
        ++ lib.optional (slots ? ${enable} && !(slots.${enable} ? default))
          (e (M "compiler.enable_default" { inherit where; slot = enable; }))
        ++ lib.optional (p ? nixos && (slots.${enable}.scope or null) != "host")
          (e (M "compiler.enable_scope" { inherit where; slot = enable; scope = "host"; }))
        ++ concatMap (h: ofSlot h slots.${h}) (attrNames slots);
    in
    map (n: err "catalog" "<catalog>" (M "compiler.duplicate" { name = n; })) repeated
    ++ concatMap ofPrimitive cat;

  # ---------------------------------------------------------------------------
  # Spec: checks one file and returns { errors; values = { <p>.<s> = v; }; sets; }.
  checkFile = { kind, file, data, byName, where }:
    let
      accepts = fileKinds.${kind}.accepts;
      e = code: err code file;
      own = removeAttrs data fileKinds.${kind}.frame;
      frame =
        lib.optional (data ? sets && !(isNameList data.sets))
          (e "type" (M "compiler.sets_not_list" { inherit file; key = "sets"; }))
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
      sets = if isNameList (data.sets or null) then data.sets else [ ];
    };

  # Expands the sets a file attaches, with what they include, in order and without
  # repeats. Each entry knows the path it came by (`via`) and which file attached it.
  # Only the names the file itself writes are reported here; what is inside the sets
  # (missing includes, cycles) is checked once, for everyone (`checkSets`).
  expand = { sets, roots, attachedIn }:
    let
      step = state: { name, path }:
        if elem name path then
          state // lib.optionalAttrs (path != [ ]) { cycles = state.cycles ++ [ (path ++ [ name ]) ]; }
        else if !(sets ? ${name}) then
          state // lib.optionalAttrs (path == [ ]) {
            errors = state.errors ++ [
              (err "unknown" attachedIn (M "compiler.unknown_set" { file = attachedIn; name = name; missing = setFile name; known = names (attrNames sets); }))
            ];
          }
        else if elem name state.seen then state
        else
          lib.foldl' step
            (state // {
              seen = state.seen ++ [ name ];
              list = state.list ++ [ { inherit name attachedIn; via = path ++ [ name ]; } ];
            })
            (map (n: { name = n; path = path ++ [ name ]; }) sets.${name}.sets);
    in
    lib.foldl' step { seen = [ ]; list = [ ]; errors = [ ]; cycles = [ ]; } (map (n: { name = n; path = [ ]; }) roots);

  # Set files, checked even when nobody uses them: a broken set does not compile.
  checkSets = { byName, setData }:
    let
      checked = lib.mapAttrs (s: data: checkFile {
        kind = "set";
        file = setFile s;
        inherit data;
        inherit byName;
        where = fileOf { };
      }) setData;
      # The repeating stretch: from the first appearance of the last name to it.
      stretch = p: lib.drop (lib.lists.findFirstIndex (x: x == lib.last p) 0 p) p;
      # Each cycle is reported once: from its lexicographically smallest member.
      owns = s: cyc: head cyc == s && s == head (lib.sort (a: b: a < b) (lib.init cyc));
      ofOne = s:
        let x = expand { sets = checked; roots = [ s ]; attachedIn = setFile s; }; in
        map (cyc: err "cycle" (setFile s) (M "compiler.cycle" { file = setFile s; name = s; path = concatStringsSep " → " cyc; }))
          (lib.unique (filter (owns s) (map stretch x.cycles)))
        ++ concatMap (n:
          lib.optional (!(checked ? ${n}))
            (err "unknown" (setFile s) (M "compiler.unknown_include" { file = setFile s; name = n; missing = setFile n; }))
        ) checked.${s}.sets;
    in {
      inherit checked;
      errors = concatMap (s: checked.${s}.errors) (attrNames checked) ++ concatMap ofOne (attrNames checked);
    };

  sourceDefault = { kind = "default"; };
  sourceFile = path: { kind = "file"; inherit path; };
  sourceSet = c: { kind = "set"; set = c.name; via = c.via; attached_in = c.attachedIn; path = setFile c.name; };

  # What a list of expanded sets brings to a slot (level 1).
  fromSets = checked: expanded: np: h:
    concatMap (c:
      let vals = checked.${c.name}.values.${np} or { }; in
      lib.optional (vals ? ${h}) { level = 1; value = vals.${h}; source = sourceSet c; }
    ) expanded;
  fromFile = level: rev: path: np: h:
    let vals = rev.values.${np} or { }; in
    lib.optional (vals ? ${h}) { inherit level; value = vals.${h}; source = sourceFile path; };

  # Joins a slot's layers. Union: all add up. Single: the highest level wins; if that
  # level is sets that disagree, it is a conflict the attacher's own file decides.
  resolveSlot = { np, h, s, layersIn, ownFile }:
    let
      layers = lib.optional (s ? default) { level = 0; value = s.default; source = sourceDefault; }
        ++ lib.sort (a: b: a.level < b.level) layersIn;
      union = isUnion s;
      top = lib.foldl' (m: a: if a.level > m then a.level else m) (-1) layers;
      highest = filter (a: a.level == top) layers;
      conflict = !union && top == 1 && length (lib.unique (map (a: a.value) highest)) > 1;
      winner = if layers == [ ] then null else head highest;
      # The own file wins, but what a set asked and does not get is reported.
      overridden = lib.optionals (!union && top > 1)
        (filter (a: a.level == 1 && a.value != winner.value) layers);
    in {
      defined = layers != [ ];
      value =
        if layers == [ ] then null
        else if union then lib.unique (concatMap (a: a.value) layers)
        else winner.value;
      layers = map (a: a // { wins = union || a == winner; }) layers;
      warnings = map (a: warn ownFile (M "compiler.overrides_set" {
        file = winner.source.path; ref = "${np}.${h}"; value = toJSON winner.value; set = a.source.set; asked = toJSON a.value;
      })) overridden;
      errors = lib.optional conflict (err "conflict" ownFile (M "compiler.conflict" {
        ref = "${np}.${h}"; values = lib.concatMapStringsSep ", " (a: "${a.source.set} = ${toJSON a.value}") highest; file = ownFile;
      }));
    };

  # diagnose: the pure function the tests exercise. Reads no file and never throws.
  #   host       the host's name (for messages and paths)
  #   hostData   contents of files.host
  #   users      { <u> = { data = files.user; dataOnHost = files."user@host"; }; }
  #   sets       { <s> = contents of files.set; }
  #   loadErrors errors from loading (missing files)
  # Spec data is in the flake's words; it is normalized here.
  # Returns { errors; warnings; host = { <p>.<s> }; users.<u> = { <p>.<s> }; detail }.
  diagnose = { catalog, host, hostData, users, sets ? { }, loadErrors ? [ ] }:
    let
      byName = lib.listToAttrs (map (p: lib.nameValuePair p.name p) (filter (p: p ? name) catalog));
      hostFile = fileOf { inherit host; } "host";
      hd = hostData;
      onlyUser = if length (attrNames users) == 1 then head (attrNames users) else "<user>";

      frame =
        lib.optional (!(hd ? users))
          (err "missing" hostFile (M "compiler.no_users" { file = hostFile; key = "users"; }))
        ++ lib.optional (hd ? users && !(isNameList hd.users))
          (err "type" hostFile (M "compiler.users_not_list" { file = hostFile; key = "users"; }));

      cs = checkSets { inherit byName; setData = sets; };
      revHost = checkFile {
        kind = "host";
        file = hostFile;
        data = hd;
        inherit byName;
        # With a single hosted user, the help names them.
        where = fileOf { inherit host; user = onlyUser; };
      };
      hostSets = expand { sets = cs.checked; roots = revHost.sets; attachedIn = hostFile; };

      slotsOf = keep: p: lib.filterAttrs (_: s: keep s.scope) p.slots;
      warningsOf = detail: concatMap (np: concatMap (h: detail.${np}.${h}.warnings) (attrNames detail.${np})) (attrNames detail);
      errorsOf = detail: concatMap (np: concatMap (h: detail.${np}.${h}.errors) (attrNames detail.${np})) (attrNames detail);
      isHost = sc: sc == "host";
      isUser = sc: sc != "host";

      # Host scope: default < the host's sets < the host file
      hostDetail = lib.mapAttrs (np: p:
        lib.mapAttrs (h: s: resolveSlot {
          inherit np h s;
          ownFile = hostFile;
          layersIn = fromSets cs.checked hostSets.list np h ++ fromFile 2 revHost hostFile np h;
        }) (slotsOf isHost p)
      ) byName;
      hostValues = lib.mapAttrs (_: lib.mapAttrs (_: r: r.value)) hostDetail;
      on = np: (hostValues.${np}.${enable} or false) == true;

      missing = where: detail: concatMap (np:
        lib.optionals (on np) (concatMap (h:
          lib.optional (!detail.${np}.${h}.defined)
            (err "missing" (where np h) (M "compiler.missing_value" { file = where np h; primitive = np; inherit host; ref = "${np}.${h}"; }))
        ) (attrNames detail.${np}))
      ) (attrNames detail);

      # A spec for a primitive that is off has no effect.
      dead = file: rev: except: concatMap (np:
        let extra = attrNames (removeAttrs rev.values.${np} except); in
        lib.optional (!(on np) && extra != [ ])
          (warn file (M "compiler.dead_spec" { inherit file host; primitive = np; slots = names extra; }))
      ) (attrNames rev.values);

      ofUser = u: spec:
        let
          where = fileOf { inherit host; user = u; };
          fileU = where "user";
          fileUH = where "user@host";
          revU = checkFile { kind = "user"; file = fileU; data = spec.data or { }; inherit byName where; };
          revUH = checkFile { kind = "user@host"; file = fileUH; data = spec.dataOnHost or { }; inherit byName where; };
          setsU = expand { sets = cs.checked; roots = revU.sets; attachedIn = fileU; };
          setsUH = expand { sets = cs.checked; roots = revUH.sets; attachedIn = fileUH; };
          ownSets = setsU.list ++ filter (c: !(elem c.name (map (x: x.name) setsU.list))) setsUH.list;

          # User scope: default < sets (the host's and theirs) < user file < user@host file
          detail = lib.mapAttrs (np: p:
            lib.mapAttrs (h: s: resolveSlot {
              inherit np h s;
              ownFile = where (fileKindOf s.scope);
              layersIn = fromSets cs.checked (hostSets.list ++ ownSets) np h
                ++ fromFile 2 revU fileU np h
                ++ fromFile 3 revUH fileUH np h;
            }) (slotsOf isUser p)
          ) byName;

          # What their sets ask of host scope is a requirement, not an order.
          requirements = concatMap (c:
            concatMap (np:
              concatMap (h:
                let
                  s = byName.${np}.slots.${h};
                  asked = cs.checked.${c.name}.values.${np}.${h};
                  has = hostValues.${np}.${h};
                  met = if isUnion s then lib.all (x: elem x has) asked else has == asked;
                in
                lib.optional (s.scope == "host" && !met)
                  (err "requirement" c.attachedIn (M "compiler.requirement" {
                    file = c.attachedIn; set = head c.via;
                    through = lib.optionalString (length c.via > 1) (M "compiler.through" { path = concatStringsSep " → " c.via; });
                    ref = "${np}.${h}"; asked = toJSON asked; inherit host; has = toJSON has; host_file = hostFile;
                  }))
              ) (attrNames cs.checked.${c.name}.values.${np})
            ) (attrNames cs.checked.${c.name}.values)
          ) ownSets;
        in {
          errors = revU.errors ++ revUH.errors ++ setsU.errors ++ setsUH.errors
            ++ errorsOf detail
            ++ missing (np: h: where (fileKindOf byName.${np}.slots.${h}.scope)) detail ++ requirements;
          warnings = dead fileUH revUH [ ] ++ warningsOf detail;
          sets = ownSets;
          inherit detail;
          values = lib.mapAttrs (_: lib.mapAttrs (_: r: r.value)) detail;
        };
      perUser = lib.mapAttrs ofUser users;
      fromAll = field: concatMap (u: perUser.${u}.${field}) (attrNames perUser);
    in {
      errors = loadErrors ++ validateCatalog catalog
        ++ leaks { inherit catalog host; users = if isNameList (hd.users or null) then hd.users else [ ]; }
        ++ frame ++ cs.errors ++ revHost.errors ++ hostSets.errors
        ++ errorsOf hostDetail
        ++ missing (_: _: hostFile) hostDetail
        ++ fromAll "errors";
      warnings = dead hostFile revHost [ enable ] ++ warningsOf hostDetail ++ fromAll "warnings";
      host = hostValues;
      users = lib.mapAttrs (_: x: x.values) perUser;
      detail = {
        host = hostDetail;
        hostSets = hostSets.list;
        users = lib.mapAttrs (_: x: { inherit (x) detail sets; }) perUser;
        sets = cs.checked;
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
      userNames = let u = hostData.users or null; in if isNameList u then u else [ ];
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
        lib.optional (!hasHost)
          (err "missing" hostFile (M "compiler.no_host_file" { file = hostFile; }))
        ++ concatMap (u: lib.optional (!(exists (fileU u)))
          (err "missing" hostFile (M "compiler.no_user_file" { file = hostFile; user = u; missing = fileU u; }))) userNames;
    };

  # ---------------------------------------------------------------------------
  # Implementation: mounts a half without what identifies the host or the user.
  forbidden = [ "host" "username" "osConfig" "nixosConfig" "specialArgs" ];

  wrap = { path, on }:
    let
      f = import path;
      where = relative path;
      asked = if isFunction f then builtins.functionArgs f else { };
      bad = filter (a: asked ? ${a}) forbidden;
    in
    if !(isFunction f) then
      throw (format (err "shape" where (M "compiler.half_not_function" { file = where; })))
    else if bad != [ ] then
      throw (format (err "visibility" where (M "compiler.half_asks" { file = where; arg = head bad; })))
    else
      lib.setDefaultModuleLocation path (lib.setFunctionArgs
        (args:
          let
            r = f (removeAttrs args forbidden);
            extra = filter (k: elem k [ "options" "imports" "config" ]) (attrNames r);
          in
          if extra != [ ] then
            throw (format (err "shape" where (M "compiler.half_returns" { file = where; key = head extra; })))
          else { config = lib.mkIf (on args.config) r; })
        (asked // { config = false; }));

  option = s: mkOption {
    type = s.type;
    readOnly = true;
    description = s.description or "";
  };
  optionsOf = cat: keep: lib.listToAttrs (map (p:
    lib.nameValuePair p.name (lib.mapAttrs (_: option) (lib.filterAttrs (_: s: keep s.scope) p.slots))
  ) cat);
  onOf = p: config: config.${namespace}.${p.name}.${enable};

  # NixOS module from a resolved spec.
  nixosModule = { catalog, resolved }: {
    _file = "nixctl/nix/compiler";
    imports = map (p: wrap { path = p.nixos; on = onOf p; }) (filter (p: p ? nixos) catalog);
    options.${namespace} = optionsOf catalog (sc: sc == "host") // {
      host.users = mkOption {
        type = types.listOf types.str;
        readOnly = true;
        description = "Users this host hosts.";
      };
      users = mkOption {
        type = types.attrsOf (types.submodule { options = optionsOf catalog (sc: sc != "host"); });
        readOnly = true;
        description = "User-scope values of each hosted user, resolved for this host.";
      };
    };
    config = {
      ${namespace} = resolved.host // {
        host.users = attrNames resolved.users;
        users = resolved.users;
      };
      warnings = map (w: w.message) resolved.warnings;
    };
  };

  # Home Manager module: sees the host-scope values (read only) and its own.
  homeModule = { catalog, resolved, host, user }:
    if !(resolved.users ? ${user}) then
      let file = fileOf { inherit host; } "host"; in
      throw (format (err "hosting" file (M "compiler.not_hosted" { inherit file user; key = "users"; users = names (attrNames resolved.users); })))
    else {
      _file = "nixctl/nix/compiler";
      imports = map (p: wrap { path = p.home; on = onOf p; }) (filter (p: p ? home) catalog);
      options.${namespace} = optionsOf catalog (_: true);
      config.${namespace} = lib.mapAttrs (np: v: v // resolved.users.${user}.${np}) resolved.host;
    };

  # ---------------------------------------------------------------------------
  # The graph (SPEC §15.2): what nixctl reads. Keys and codes in English; names,
  # paths and messages are the flake's.
  toContract = {
    error = e: { inherit (e) code file; message = format e; };
    warning = w: { inherit (w) file message; };
    slot = r: {
      value = r.value;
      defined = r.defined;
      layers = map (c: { inherit (c) level value wins source; }) r.layers;
    };
    values = lib.mapAttrs (_: lib.mapAttrs (_: toContract.slot));
    attached = c: { inherit (c) name via; attached_in = c.attachedIn; };
  };

  graph = hosts:
    let
      byName = lib.listToAttrs (map (p: lib.nameValuePair p.name p) (filter (p: p ? name) catalog));
      perHost = lib.genAttrs hosts (h:
        let d = diagnose (load h); in {
          ok = d.errors == [ ];
          errors = map toContract.error d.errors;
          warnings = map toContract.warning d.warnings;
          file = fileOf { host = h; } "host";
          users = attrNames d.users;
          active = filter (np: (d.host.${np}.${enable} or false) == true) (attrNames d.host);
          sets = map toContract.attached d.detail.hostSets;
          values = toContract.values d.detail.host;
          user_values = lib.mapAttrs (u: x: {
            files = { user = fileOf { host = h; user = u; } "user"; "user@host" = fileOf { host = h; user = u; } "user@host"; };
            sets = map toContract.attached x.sets;
            values = toContract.values x.detail;
          }) d.detail.users;
        });
      cs = checkSets { inherit byName setData; };
    in {
      schema = 1;
      generator = "nixctl compiler";
      inherit namespace files;
      frame_keys = lib.mapAttrs (_: fk: fk.frame) fileKinds;
      accepts = lib.mapAttrs (_: fk: fk.accepts) fileKinds;
      catalog = map (p: {
        name = p.name;
        kind = p.kind;
        path = p.path;
        description = p.description or "";
        halves = lib.optional (p ? nixos) "system" ++ lib.optional (p ? home) "user";
        slots = lib.mapAttrs (_: s: {
          inherit (s) scope merge;
          type = s.type.description or "?";
          required = !(s ? default);
          description = s.description or "";
        } // lib.optionalAttrs (s ? default) { inherit (s) default; }) p.slots;
      }) (filter (p: p ? name) catalog);
      sets = lib.mapAttrs (s: r: {
        path = setFile s;
        description = setData.${s}.description or "";
        includes = r.sets;
        values = r.values;
      }) cs.checked;
      hosts = perHost;
    };
in
{
  inherit catalog diagnose resolve validateCatalog wrap nixosModule homeModule graph load;
  # A declaration as the compiler reads it (what `catalog` holds), for tests and tools.
  declare = normalizePrimitive;

  nixos = host: nixosModule { inherit catalog; resolved = resolve (load host); };
  home = host: user: homeModule {
    inherit catalog host user;
    resolved = resolve (load host);
  };
}
