"""Every CSV export column set the server knows, by table (SOW M1 T2).

The web tables send the ids of the columns they show; a column the server does not
know is left out of the "All pages" file. ``export_column_sets()`` lists what the
server knows so tests on both sides can catch a table and its column set drifting
apart (tests/test_export_column_snapshot.py, and the web's
src/lib/server-export-columns.test.ts against its copy of the same snapshot).
"""
from src.app.service.employee_list_export import EMPLOYEE_EXPORT_COLUMNS
from src.app.service.fab_list_export import FAB_EXPORT_LISTS
from src.app.service.job_list_export import job_export_columns


def export_column_sets() -> dict[str, list[str]]:
    """Table key -> sorted column ids. FAB tables are keyed "fabs/<list>"."""
    sets = {f"fabs/{key}": sorted(export_list.columns) for key, export_list in FAB_EXPORT_LISTS.items()}
    sets["jobs"] = sorted(job_export_columns({}))
    sets["employees"] = sorted(EMPLOYEE_EXPORT_COLUMNS)
    return dict(sorted(sets.items()))
