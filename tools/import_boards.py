"""Vendor career-ops's employer board registry into setup/boards/.

    python tools/import_boards.py ~/Desktop/career-ops

career-ops keeps a registry of public ATS boards under `employers/boards/<ats>/*.ndjson`,
one JSON object per line. This copies the entries this scanner can use into two flat
files, dropping everything but the fields it reads, so the scan never depends on that
checkout being present.

The registry is data, not code: it is licensed CC BY 4.0 separately from the MIT code,
and `setup/boards/ATTRIBUTION.md` carries the required attribution. Re-run this when
you want a newer copy.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "setup" / "boards"
SLUG_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?$")

ATTRIBUTION = """# Board registry

`greenhouse-us.ndjson` and `ashby.ndjson` are derived from the employer board registry of
[career-ops](https://github.com/career-ops-hq/career-ops) (`employers/boards/`), by
Santiago Fernández de Valderrama and contributors, used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

Changes made: only the `board`, `name` and `careers_url` fields are kept, Greenhouse is
limited to `region: "us"`, and the per-letter files are concatenated into one file per ATS.

Regenerate with `python tools/import_boards.py <path to a career-ops checkout>`.
The scanner's own code is not derived from career-ops; see the module docstrings in
`jobFilter/greenhouse.py` and `jobFilter/descriptions.py` for what was ported in design.
"""


def collect(source: Path, ats: str, region: str | None) -> list[dict]:
    rows: dict[str, dict] = {}
    for path in sorted((source / "employers" / "boards" / ats).glob("*.ndjson")):
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            slug = (entry.get("board") or "").strip()
            if not slug or not SLUG_RE.match(slug):
                continue
            if region is not None and entry.get("region") != region:
                continue
            rows.setdefault(slug, {"board": slug,
                                   "name": (entry.get("name") or "").strip() or slug,
                                   "careers_url": entry.get("careers_url") or ""})
    return [rows[k] for k in sorted(rows)]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("source", type=Path, help="path to a career-ops checkout")
    args = ap.parse_args()
    if not (args.source / "employers" / "boards").is_dir():
        print(f"no employers/boards under {args.source}", file=sys.stderr)
        return 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for ats, region, filename in (("greenhouse", "us", "greenhouse-us.ndjson"),
                                  ("ashby", None, "ashby.ndjson")):
        rows = collect(args.source, ats, region)
        (OUT_DIR / filename).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
        print(f"{filename}: {len(rows)} boards")
    (OUT_DIR / "ATTRIBUTION.md").write_text(ATTRIBUTION)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
