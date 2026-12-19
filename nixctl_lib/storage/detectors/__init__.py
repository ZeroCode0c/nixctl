"""Detectors (SPEC §14.4). Each module exposes `detect(a: Analysis) -> list[dict]`
returning findings shaped like §14.2 with their actions inline under
`"_actions"` (each with a private `"_cut": analysis.Cut`). The document builder
assigns `recoverable`, sorts, deduplicates actions and drops private keys.
`ALL` lists the modules in the order they run."""

ALL = ("runtimes", "universes", "bundled", "twins", "data", "drag", "buildleak", "heavy", "roots")
