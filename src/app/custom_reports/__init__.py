"""Customizable reports (SOW M7): users build, save, share and export their own reports.

Everything the feature needs on the API side is in this package, so it can be switched off
or taken out without touching anything else:

* Off / on: ``CUSTOM_REPORTS_ENABLED`` in the environment. Anything but ``true`` is off, and
  off is the default. When off, every endpoint except ``/custom-reports/status`` answers 404
  and the web app hides the feature. Saved reports are kept and come back when it is on again.
* Outside this package: the ``include_router`` line in ``main.py`` and the migration
  ``20261226_150000_create_saved_reports.py``. No existing table, model or endpoint changes.

Removing it for good: see ``README.md`` next to this file.
"""
import os

FLAG = "CUSTOM_REPORTS_ENABLED"


def custom_reports_enabled() -> bool:
    return os.getenv(FLAG, "false").strip().lower() == "true"
