# Board registry

`greenhouse-us.ndjson` and `ashby.ndjson` are derived from the employer board registry of
[career-ops](https://github.com/career-ops-hq/career-ops) (`employers/boards/`), by
Santiago Fernández de Valderrama and contributors, used under
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).

Changes made: only the `board`, `name` and `careers_url` fields are kept, Greenhouse is
limited to `region: "us"`, and the per-letter files are concatenated into one file per ATS.

Regenerate with `python tools/import_boards.py <path to a career-ops checkout>`.
The scanner's own code is not derived from career-ops; see the module docstrings in
`jobFilter/greenhouse.py` and `jobFilter/descriptions.py` for what was ported in design.
