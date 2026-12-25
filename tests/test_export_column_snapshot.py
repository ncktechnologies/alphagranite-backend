"""Guard: the export column sets must not drift from the web tables without anyone noticing.

tests/snapshots/export_columns.json records every column id each server export knows.
The web app keeps a copy (src/lib/server-export-columns.json) and its own test fails
when a converted table shows an exportable column that is not in it.

* Changing a column set here fails the first test until the snapshot is updated:
  UPDATE_EXPORT_SNAPSHOT=1 pytest tests/test_export_column_snapshot.py
  then copy the file over the web's copy.
* When the web repository sits next to this one (or WEB_REPO points at it), the second
  test checks the two copies are identical.
"""
import json
import os
from pathlib import Path

import pytest

from src.app.service.export_column_sets import export_column_sets

SNAPSHOT = Path(__file__).parent / "snapshots" / "export_columns.json"
WEB_COPY = Path("src") / "lib" / "server-export-columns.json"


def _web_repo() -> Path | None:
    backend = Path(__file__).resolve().parents[1]
    candidates = [
        os.getenv("WEB_REPO"),
        backend.parent / "web",                                    # side-by-side worktrees
        backend.parent.parent / "Web" / "alphagranite-web",        # the usual checkout layout
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / WEB_COPY).is_file():
            return Path(candidate)
    return None


def test_export_column_sets_match_the_snapshot():
    current = export_column_sets()
    if os.getenv("UPDATE_EXPORT_SNAPSHOT"):
        SNAPSHOT.write_text(json.dumps(current, indent=2) + "\n")
    recorded = json.loads(SNAPSHOT.read_text())
    assert current == recorded, (
        "The export column sets changed. If that is intended, update the snapshot with "
        "UPDATE_EXPORT_SNAPSHOT=1 and copy it to the web app's src/lib/server-export-columns.json."
    )


def test_every_list_has_default_columns_it_knows():
    from src.app.service.fab_list_export import FAB_EXPORT_LISTS

    for key, export_list in FAB_EXPORT_LISTS.items():
        unknown = [column for column in export_list.default_columns if column not in export_list.columns]
        assert not unknown, f"{key}: default columns {unknown} are not in its column set"


def test_the_web_copy_of_the_snapshot_is_identical():
    web = _web_repo()
    if web is None:
        pytest.skip("web repository not found next to this one (set WEB_REPO to check)")
    assert json.loads((web / WEB_COPY).read_text()) == json.loads(SNAPSHOT.read_text()), (
        f"{web / WEB_COPY} differs from {SNAPSHOT}: copy the snapshot over it."
    )
