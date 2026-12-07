"""Scanning thousands of employer boards instead of a hand-kept handful.

`setup/boards/*.ndjson` holds the vendored registry (6,093 US Greenhouse boards and
3,836 Ashby boards; see `setup/boards/ATTRIBUTION.md`). Three things make that
scannable:

* **Pinned boards first.** Whatever is listed in a source's `boards:` is scanned every
  run and never rotated out. The registry is an addition, not a replacement.
* **Rotation.** `registry_per_scan` boards are taken from the registry per run and the
  cursor is saved, so consecutive runs cover different slices and the whole registry is
  swept every `len(registry) / registry_per_scan` runs. 0 means the whole registry every
  run; measured on this install, all 6,093 Greenhouse boards is ~0.25 GB and ~13 minutes
  at 8 requests a second.
* **Dead boards drop out.** A slug that fails three runs in a row is skipped from then
  on. In a registry this size some tokens are stale, and re-fetching them every run is
  the one cost that grows without ever returning a job.

Rotation state and the dead list live in `data/board_rotation.json` next to the
database, not in the config: they are run state, and the config is yours to edit.
"""
from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

ROOT = Path(__file__).resolve().parent.parent
DEAD_AFTER = 3


def load_registry(path: str | Path) -> list[dict[str, Any]]:
    """Registry rows as {slug, name}. A missing file is not an error: no registry, no rotation."""
    p = Path(path)
    if not p.is_absolute():
        p = ROOT / p
    if not p.is_file():
        return []
    rows = []
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        slug = (entry.get("board") or "").strip()
        if slug:
            rows.append({"slug": slug, "name": (entry.get("name") or "").strip() or slug})
    return rows


class RotationState:
    """The saved cursor and dead-board list, one file shared by every ATS."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.data = json.loads(self.path.read_text())
        except (FileNotFoundError, ValueError):
            self.data = {}
        if not isinstance(self.data, dict):
            self.data = {}

    def _section(self, ats: str) -> dict[str, Any]:
        section = self.data.setdefault(ats, {})
        section.setdefault("cursor", 0)
        section.setdefault("failures", {})
        return section

    def cursor(self, ats: str) -> int:
        return int(self._section(ats).get("cursor") or 0)

    def set_cursor(self, ats: str, value: int) -> None:
        self._section(ats)["cursor"] = int(value)

    def is_dead(self, ats: str, slug: str) -> bool:
        return int(self._section(ats)["failures"].get(slug, 0)) >= DEAD_AFTER

    def record(self, ats: str, slug: str, ok: bool) -> None:
        failures = self._section(ats)["failures"]
        if ok:
            failures.pop(slug, None)
        else:
            failures[slug] = int(failures.get(slug, 0)) + 1

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)


def plan(cfg: dict[str, Any], ats: str, state: Optional[RotationState] = None,
         log: Callable[[str], None] = lambda s: None) -> list[dict[str, Any]]:
    """The boards to scan this run: pinned ones, then this run's slice of the registry.

    Entries come back as {slug, name, pinned}. Pinned entries keep whatever shape the
    config used, under "entry", so the existing slug parsing still validates them.
    """
    pinned = [e for e in (cfg.get("boards") or [])
              if not (isinstance(e, dict) and e.get("enabled") is False)]
    out: list[dict[str, Any]] = [{"entry": e, "name": e.get("name") if isinstance(e, dict) else None,
                                  "pinned": True} for e in pinned]
    registry = load_registry(cfg["registry"]) if cfg.get("registry") else []
    if not registry:
        return out

    # Every configured board, including the ones parked with "enabled": false --
    # parking a board means "do not scan this", and the registry holds most of
    # them too, so filtering only the enabled ones would quietly scan it anyway.
    seen = {_slug_of(e) for e in (cfg.get("boards") or [])}
    per_scan = int(cfg.get("registry_per_scan") or 0)
    start = state.cursor(ats) % len(registry) if state else 0
    order = registry[start:] + registry[:start] if start else list(registry)
    live = [r for r in order if r["slug"] not in seen and not (state and state.is_dead(ats, r["slug"]))]
    chosen = live if per_scan <= 0 else live[:per_scan]
    if state:
        # Advance by the slice taken from the full order, not by len(chosen): skipped
        # dead boards must not be revisited first thing next run.
        taken = len(registry) if per_scan <= 0 else _advance(order, chosen, per_scan)
        state.set_cursor(ats, (start + taken) % len(registry))
    dead = sum(1 for r in registry if state and state.is_dead(ats, r["slug"]))
    log(f"    {ats}: {len(out)} pinned + {len(chosen)} from the registry"
        f" ({len(registry)} known{', ' + str(dead) + ' dead' if dead else ''})")
    return out + [{"entry": r["slug"], "name": r["name"], "pinned": False} for r in chosen]


def _advance(order: list[dict[str, Any]], chosen: list[dict[str, Any]], per_scan: int) -> int:
    if not chosen:
        return per_scan
    last = chosen[-1]["slug"]
    for i, row in enumerate(order):
        if row["slug"] == last:
            return i + 1
    return per_scan


def _slug_of(entry: Any) -> str:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        return (entry.get("slug") or "").strip()
    return ""


class RateLimiter:
    """A shared ceiling in requests per second across the worker threads."""

    def __init__(self, per_second: float):
        self.interval = 1.0 / per_second if per_second and per_second > 0 else 0.0
        self.lock = threading.Lock()
        self.next_at = 0.0

    def wait(self) -> None:
        if not self.interval:
            return
        with self.lock:
            now = time.monotonic()
            due = max(now, self.next_at)
            self.next_at = due + self.interval
        if due > now:
            time.sleep(due - now)


def fetch_all(entries: Iterable[dict[str, Any]], fetch_one: Callable[[dict[str, Any]], Any],
              concurrency: int = 6, rate_per_second: float = 8.0) -> list[Any]:
    """Run `fetch_one` over the planned boards, in order, with a rate ceiling.

    Results keep the input order so a scan's log and job list do not reshuffle with
    thread timing. `fetch_one` is expected to handle and log its own failures.
    """
    entries = list(entries)
    if not entries:
        return []
    limiter = RateLimiter(rate_per_second)

    def one(entry: dict[str, Any]) -> Any:
        limiter.wait()
        return fetch_one(entry)

    workers = max(1, min(int(concurrency or 1), len(entries)))
    if workers == 1:
        return [one(e) for e in entries]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, entries))
