"""Human text helpers shared by the storage engine: one byte formatter, one
list joiner and a way to render a catalog key in a given language without
changing the process language (SPEC §14.2: human text is localized, `lang`
says in which language)."""

from __future__ import annotations

from .. import i18n

MB = 1_000_000
GB = 1_000_000_000


def _lang(lang: str | None) -> str:
    return (i18n.match(lang) or "en") if lang else i18n.current()


def t_in(lang: str | None, key: str, **vars) -> str:
    """`common.t` rendered in `lang` (None: the current language). The process
    language is left alone."""
    code = _lang(lang)
    text = i18n.catalog(code).get(key)
    if text is None:
        text = i18n.catalog("en").get(key, key)
    text = i18n._pick(text, vars)
    return i18n._PLACEHOLDER.sub(lambda m: str(vars.get(m.group(1), m.group(0))), text)


def human(n: int | None, lang: str | None = None) -> str:
    """Bytes as "688.0 MB" / "2.9 GB" (decimal SI units; decimal comma in Spanish)."""
    if n is None:
        return "?"
    unit, div = ("GB", GB) if n >= GB else ("MB", MB)
    s = f"{n / div:.1f}"
    return (s.replace(".", ",") if _lang(lang) == "es" else s) + " " + unit


def _conjunction(code: str, last: str) -> str:
    if code != "es":
        return t_in(code, "storage.and")
    # Spanish "y" becomes "e" before an /i/ sound (i-, hi-), not before a diphthong (hie-, hia-)
    low = last.lower()
    if low.startswith("i") or (low.startswith("hi") and low[2:3] not in ("a", "e", "o", "u")):
        return " e "
    return t_in(code, "storage.and")


def join(items, limit: int | None = None, *, lang: str | None = None) -> str:
    """"A, B and C" ("A, B y C"); past `limit` items the tail becomes "N more"."""
    code = _lang(lang)
    items = [str(x) for x in items]
    if limit and len(items) > limit:
        rest = len(items) - (limit - 1)
        items = items[:limit - 1] + [t_in(code, "storage.more", count=rest)]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + _conjunction(code, items[-1]) + items[-1]
