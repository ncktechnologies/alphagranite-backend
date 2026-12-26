# Customizable reports (M7): switching off and removing

## Switch it off (no code change)

Set `CUSTOM_REPORTS_ENABLED=false` in the environment file, or remove the line, and recreate the `web` container. The endpoints answer 404 and the web app hides the feature. Saved reports stay in the database.

Off is the default, so a server that never sets the variable never shows the feature.

## Take the code out

1. API: delete `src/app/custom_reports/`, `tests/test_custom_report*.py`, `tests/custom_report_checks.py`, and the two lines marked `custom reports (M7)` in `src/app/main.py`.
2. Web: delete `src/features/custom-reports/` and the lines marked `custom reports (M7)` (`grep -rn "custom reports (M7)" src`).
3. Database: **leave the migration file `20261226_150000_create_saved_reports.py` in place.** A database that has run it needs the file to be there. The table on its own does nothing.
   To drop the table as well, add a new migration that does what the file's `downgrade()` does.

The API and the web can be released or removed in either order. A web app that gets no answer from `/custom-reports/status` hides the feature.

## Where things are

- `catalog.py`, `records.py`: the data sets that read tables directly.
- `report_data.py`: the data sets that call the current reports' own functions, so their figures match. Postgres only.
- `data_sets.py`: every data set together. `templates.py`: the current reports as starting points.
- `service.py`: checks a definition and turns it into a query. `router.py`: the endpoints and permissions.

When a current report changes, run `tests/test_custom_report_templates.py` with `FAB_LIST_TEST_DATABASE_URL` set to a throwaway Postgres database. It compares every starting point with its report.
