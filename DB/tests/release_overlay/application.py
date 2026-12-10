"""Adapt only the temporary B2 application's queries to its renamed column."""
from pathlib import Path
import sys

path = Path(sys.argv[1]) / "DB/people_pubs/api/database.py"
original = '_PUBLICATION_SELECT = sql.SQL(", ").join(sql.Identifier("v", name) for name in PUBLICATION_COLUMNS)'
replacement = ('_PUBLICATION_SELECT = sql.SQL(", ").join(sql.SQL("v.test_overlay_title AS title") if name == "title" '
               'else sql.Identifier("v", name) for name in PUBLICATION_COLUMNS)')
text = path.read_text(encoding="utf-8")
if text.count(original) != 1:
    raise SystemExit("the temporary application overlay cannot find the column query")
path.write_text(text.replace(original, replacement), encoding="utf-8")
