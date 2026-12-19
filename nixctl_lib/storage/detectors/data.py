"""`bloated_data` detector (SPEC §14.4): data an app rarely needs in full —
every OCR language, every locale, every voice, all firmware, documentation
outputs nobody reads.

Known cases come from `PATTERNS`, each with the Nix change that trims it
(`recipe`) and an estimate of what the trimmed data still weighs
(`replacement`):

- tesseract `all` languages: `enableLanguages`; replacement = the measured
  size of the kept `.traineddata` files when the path is on disk, else 15 MB
  per language (tessdata_fast averages 8–15 MB, eng ≈ 15 MB);
- mbrola-voices: `languages`; 10 MB per voice kept;
- glibc-locales with every locale: `i18n.supportedLocales`; 4 MB. When only
  FHS environments (AppImages, Steam) pull it there is no option to trim it
  without rebuilding half of nixpkgs: finding without action;
- `-doc`/`-info`/`-debug` outputs the system profile installs for every
  package (`documentation.*.enable`, `environment.enableDebugInfo`):
  replacement 0;
- texlive scheme-full, many spelling dictionaries: which part is needed is
  not knowable from the store, so no action. linux-firmware is skipped.

A generic rule reports (without action) any other leaf path ≥ 300 MB under
an app much smaller than it, skipping fonts, unpacked AppImages and sources.

Actions are `trim_data` with params {app, node, keep, replacement, recipe}
(plus `nodes` when several paths go), cut = the data path(s), needs a new
generation.
"""

from __future__ import annotations

import os
import re
from collections import deque

from ... import i18n
from ...common import t
from ..analysis import Cut
from ..model import node_id
from ..naming import qualifier
from .bundled import default_probe, join
from .drag import finding, human

MB = 1_000_000
GB = 1_000_000_000

GENERIC_MIN = 300 * MB
PATTERN_MIN = 100 * MB
OUTPUTS_MIN = 300 * MB

TESSERACT_LANG_BYTES = 15 * MB
TESSERACT_DEFAULT_COUNT = 127          # nixpkgs tesseract5 `languages.all`
MBROLA_VOICE_BYTES = 10 * MB
LOCALES_BYTES = 4 * MB

# English plus Spanish (nixctl's two UI languages), plus the user's language.
KEEP_DEFAULT = ("eng", "spa")
_TESS = {"en": "eng", "es": "spa", "fr": "fra", "de": "deu", "pt": "por", "it": "ita",
         "nl": "nld", "pl": "pol", "ru": "rus", "ca": "cat", "gl": "glg", "eu": "eus"}
_LOCALE = {"eng": "en_US", "spa": "es_ES", "fra": "fr_FR", "deu": "de_DE", "por": "pt_BR",
           "ita": "it_IT", "nld": "nl_NL", "pol": "pl_PL", "rus": "ru_RU", "cat": "ca_ES",
           "glg": "gl_ES", "eus": "eu_ES"}

_MBROLA = {"eng": "en1", "spa": "es1", "fra": "fr1", "deu": "de1", "por": "pt1", "ita": "it1",
           "nld": "nl1", "pol": "pl1"}

# Output → NixOS option that installs it for every system package.
OUTPUT_TOGGLES = {
    "doc": "documentation.doc.enable = false;",
    "info": "documentation.info.enable = false;",
    "devdoc": "documentation.dev.enable = false;",
    "debug": "environment.enableDebugInfo = false;",
}

_FONT_NAME = re.compile(r"(font|nerd-fonts|^iosevka|^noto|^ttf-|-ttf$|^otf-)", re.I)
_FONT_EXT = (".ttf", ".otf", ".ttc", ".woff", ".woff2", ".pcf", ".bdf")
_DICT_NAME = re.compile(r"^(hunspell-dict|aspell-dict)-")


def keep_languages() -> list[str]:
    out = list(KEEP_DEFAULT)
    for tag in (i18n.current(), os.environ.get("LC_ALL"), os.environ.get("LANG")):
        code = _TESS.get((tag or "")[:2].lower())
        if code and code not in out:
            out.append(code)
    return out


def lang_names(codes: list[str]) -> str:
    cat = i18n.catalog("en")
    return join([t(f"storage_bundled.lang.{c}") if f"storage_bundled.lang.{c}" in cat else c for c in codes])


def _reverse(a) -> list[list[int]]:
    rev: list[list[int]] = [[] for _ in range(len(a.g))]
    for i, rs in enumerate(a.g.refs):
        for j in rs:
            rev[j].append(i)
    return rev


def nearest_apps(a, node: int, rev) -> list[int]:
    """The app that frees the node, else the apps first met walking up from it."""
    if a.owner[node] >= 0:
        return [a.owner[node]]
    found, seen, q = [], {node}, deque([node])
    while q:
        i = q.popleft()
        if i in a.decls and i != node:
            found.append(i)
            continue
        for p in rev[i]:
            if p not in seen and a.current_mask[p]:
                seen.add(p)
                q.append(p)
    return sorted(found, key=lambda x: a.app_id[x])


def _trim(a, slug: str, label: str, app: int | None, nodes: list[int], keep: list[str],
          replacement: int, recipe: str, risk: str = "low", cut: Cut | None = None) -> dict:
    nid = [node_id(a.g.paths[n]) for n in nodes]
    aid = a.app_id[app] if app is not None else None
    params = {"app": aid, "node": nid[0], "keep": keep, "replacement": replacement, "recipe": recipe}
    if len(nid) > 1:
        params["nodes"] = nid
    return {"id": f"a:trim:{slug}", "kind": "trim_data", "label": label, "params": params,
            "targets": ([aid] if aid else []) + nid, "recoverable": 0, "risk": risk, "edits_repo": True,
            "_cut": cut or Cut(blocked=list(nodes), needs_apply=True, replacement=replacement)}


class _Ctx:
    def __init__(self, a, probe):
        self.a, self.probe = a, probe
        self.rev = _reverse(a)
        self.used: set[str] = set()
        self.seen_nodes: set[int] = set()

    def slug(self, app: int | None, fallback: str) -> str:
        s = self.a.app_id[app][4:] if app is not None else fallback
        if s in self.used:
            s = f"{s}-{fallback}"
        self.used.add(s)
        return s

    def head(self, node: int) -> tuple[int | None, list[str], list[str]]:
        """(app for params, subject, chain) for a data node."""
        a = self.a
        apps = nearest_apps(a, node, self.rev)
        app = apps[0] if apps else None
        nid = node_id(a.g.paths[node])
        subj = [a.app_id[x] for x in apps] or [nid]
        return app, subj, [a.app_id[x] for x in apps] + [nid]


# -- known patterns --------------------------------------------------------------------

def _tesseract(c: _Ctx) -> list[dict]:
    a, out = c.a, []
    for i in range(len(a.g)):
        if not a.current_mask[i] or a.names[i].pname != "tesseract":
            continue
        for d in a.g.refs[i]:
            if a.g.refs[d] or a.g.size[d] < PATTERN_MIN or d in c.seen_nodes:
                continue
            c.seen_nodes.add(d)
            keep = keep_languages()
            got = c.probe(a.g.paths[d]) or {}
            td = got.get("traineddata") or {}
            count = len(td) or TESSERACT_DEFAULT_COUNT
            repl = sum(td.get(k, 0) for k in keep) if td else TESSERACT_LANG_BYTES * len(keep)
            app, subj, chain = c.head(d)
            langs = " ".join(f'"{k}"' for k in keep)
            if app is not None and a.names[app].pname == "tesseract":
                recipe = f"(tesseract.override {{ enableLanguages = [ {langs} ]; }})"
            else:
                recipe = ("nixpkgs.overlays = [ (final: prev: { tesseract = prev.tesseract.override "
                          f"{{ enableLanguages = [ {langs} ]; }}; }}) ];")
            slug = c.slug(app, "tesseract")
            names = lang_names(keep)
            act = _trim(a, slug, t("storage_bundled.data.keep", langs=names), app, [d], keep, repl, recipe)
            out.append(finding(
                "bloated_data", slug, "suggest", t("storage_bundled.data.tesseract.title"),
                t("storage_bundled.data.tesseract.explanation", count=count, n=human(a.g.size[d]), langs=names),
                "low", subj, {"chain": chain}, [act]))
    return out


def _mbrola(c: _Ctx) -> list[dict]:
    a, out = c.a, []
    for i in range(len(a.g)):
        if (a.current_mask[i] and a.names[i].pname == "mbrola-voices" and a.g.size[i] >= PATTERN_MIN
                and i not in c.seen_nodes):
            c.seen_nodes.add(i)
            keep = [_MBROLA[k] for k in keep_languages() if k in _MBROLA]   # first voice per language
            app, subj, chain = c.head(i)
            voices = " ".join(f'"{k}"' for k in keep)
            recipe = ("nixpkgs.overlays = [ (final: prev: { mbrola-voices = prev.mbrola-voices.override "
                      f"{{ languages = [ {voices} ]; }}; }}) ];")
            slug = c.slug(None, "mbrola-voices")
            act = _trim(a, slug, t("storage_bundled.data.keep_voices", voices=", ".join(keep)), app, [i], keep,
                        MBROLA_VOICE_BYTES * len(keep), recipe, risk="medium")
            out.append(finding(
                "bloated_data", slug, "suggest", t("storage_bundled.data.mbrola.title"),
                t("storage_bundled.data.mbrola.explanation", n=human(a.g.size[i]),
                  apps=join([a.app_id[x][4:] for x in nearest_apps(a, i, c.rev)]) or "?"),
                "medium", subj, {"chain": chain}, [act]))
    return out


def _locales(c: _Ctx) -> list[dict]:
    a, out = c.a, []
    for i in range(len(a.g)):
        if not (a.current_mask[i] and a.names[i].pname == "glibc-locales" and a.g.size[i] >= PATTERN_MIN):
            continue
        if i in c.seen_nodes:
            continue
        c.seen_nodes.add(i)
        app, subj, chain = c.head(i)
        users = [p for p in c.rev[i] if a.current_mask[p]]
        fhs = [p for p in users if (qualifier(a.names[p]) or "").startswith("fhs")]
        size = human(a.g.size[i])
        if users and len(fhs) == len(users):
            names = join(sorted({a.names[p].pname for p in fhs}))
            slug = c.slug(None, "glibc-locales")
            out.append(finding("bloated_data", slug, "info", t("storage_bundled.data.locales.title"),
                               t("storage_bundled.data.locales.fhs", n=size, apps=names),
                               "low", subj, {"chain": chain}, []))
            continue
        keep = ["C.UTF-8"] + [_LOCALE[k] + ".UTF-8" for k in keep_languages() if k in _LOCALE]
        recipe = "i18n.supportedLocales = [ " + " ".join(f'"{k}/UTF-8"' for k in keep) + " ];"
        slug = c.slug(None, "glibc-locales")
        act = _trim(a, slug, t("storage_bundled.data.keep_locales", locales=", ".join(keep)), None, [i], keep,
                    LOCALES_BYTES, recipe)
        out.append(finding("bloated_data", slug, "suggest", t("storage_bundled.data.locales.title"),
                           t("storage_bundled.data.locales.explanation", n=size), "low", subj,
                           {"chain": chain}, [act]))
    return out


def _outputs(c: _Ctx) -> list[dict]:
    """Doc/info/debug outputs the system profile installs for every package."""
    a, out = c.a, []
    for output, recipe in OUTPUT_TOGGLES.items():
        nodes = [x for x in a.apps if a.names[x].output == output and a.scope.get(x) == "system"]
        if not nodes:
            continue
        cut = Cut(cut_edges=[(p, x) for x in nodes for p in a.decls[x]], needs_apply=True)
        total = sum(a.exclusive.get(x, 0) for x in nodes)
        if total < OUTPUTS_MIN:
            continue
        nodes.sort(key=lambda x: (-a.exclusive.get(x, 0), -a.g.size[x], a.name(x)))
        for x in nodes:
            c.seen_nodes.add(x)
            c.seen_nodes.update(a.g.refs[x])          # `rustc-wrapper-doc` → `rustc-doc`
        slug = c.slug(None, f"outputs-{output}")
        nid = [node_id(a.g.paths[x]) for x in nodes]
        top = join([a.names[x].pname for x in nodes[:3]])
        act = _trim(a, slug, t("storage_bundled.data.outputs.label", option=recipe.split(" ")[0]), None,
                    nodes, [], 0, recipe, cut=cut)
        act["targets"] = nid
        out.append(finding(
            "bloated_data", slug, "suggest", t(f"storage_bundled.data.outputs.title_{output}"),
            t("storage_bundled.data.outputs.explanation", count=len(nodes), n=human(total), top=top,
              option=recipe.split(" ")[0]),
            "low", nid[:12], {"chain": nid[:12]}, [act]))
    return out


def _info_only(c: _Ctx) -> list[dict]:
    """texlive full, piles of dictionaries: report, nothing to click.
    linux-firmware is left out on purpose: which part a machine needs is not
    knowable from the store, and a finding nobody can act on is noise."""
    a, out = c.a, []
    dicts = [i for i in range(len(a.g)) if a.current_mask[i] and _DICT_NAME.match(a.names[i].pname)]
    for i in range(len(a.g)):
        if not a.current_mask[i] or i in c.seen_nodes:
            continue
        n = a.names[i]
        key = None
        if n.pname.startswith("texlive") and "full" in a.name(i) and a.g.size[i] >= GB:
            key = "texlive"
        if key is None:
            continue
        c.seen_nodes.add(i)
        app, subj, chain = c.head(i)
        slug = c.slug(None, n.pname)
        out.append(finding("bloated_data", slug, "info", t(f"storage_bundled.data.{key}.title"),
                           t(f"storage_bundled.data.{key}.explanation", n=human(a.g.size[i])),
                           "low", subj, {"chain": chain}, []))
    if len(dicts) >= 15:
        total = sum(a.g.size[i] for i in dicts)
        c.seen_nodes.update(dicts)
        nid = sorted(node_id(a.g.paths[i]) for i in dicts)
        out.append(finding("bloated_data", c.slug(None, "dictionaries"), "info",
                           t("storage_bundled.data.dicts.title"),
                           t("storage_bundled.data.dicts.explanation", count=len(dicts), n=human(total)),
                           "low", nid[:12], {"chain": nid[:12]}, []))
    return out


# -- generic rule --------------------------------------------------------------------

def is_font(a, i: int, probe) -> bool:
    if _FONT_NAME.search(a.names[i].pname):
        return True
    got = probe(a.g.paths[i])
    if not got:
        return False
    ext = got.get("ext") or {}
    fonts = sum(v for k, v in ext.items() if k in _FONT_EXT)
    return fonts * 2 >= max(1, sum(ext.values()))


def _generic(c: _Ctx) -> list[dict]:
    a, out = c.a, []
    for i in range(len(a.g)):
        if (not a.current_mask[i] or a.g.refs[i] or a.g.size[i] < GENERIC_MIN or i in c.seen_nodes
                or i in a.decls):
            continue
        n = a.names[i]
        name = a.name(i)
        if (qualifier(n) in ("extracted", "source", "src") or n.pname in ("source", "linux-firmware")
                or name.endswith(("-src", "-source")) or n.output in OUTPUT_TOGGLES or n.output == "man"
                or n.pname.endswith("-modules") or is_font(a, i, c.probe)):
            continue
        apps = nearest_apps(a, i, c.rev)
        if not apps or any(a.g.size[x] * 4 > a.g.size[i] for x in apps):
            continue                    # the app is not small next to it: it is the app's payload
        c.seen_nodes.add(i)
        app, subj, chain = c.head(i)
        slug = c.slug(app, n.pname)
        out.append(finding("bloated_data", slug, "info", t("storage_bundled.data.generic.title", name=n.pname),
                           t("storage_bundled.data.generic.explanation", n=human(a.g.size[i]),
                             apps=join([a.app_id[x][4:] for x in apps])),
                           "low", subj, {"chain": chain}, []))
    return out


def detect(a, probe=None) -> list[dict]:
    own = probe is None
    probe = default_probe() if own else probe
    c = _Ctx(a, probe)
    out = []
    for step in (_tesseract, _mbrola, _locales, _outputs, _info_only, _generic):
        out += step(c)
    if own:
        probe.save()
    return out
