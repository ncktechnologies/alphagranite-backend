"""Every data set a custom report can use, in the order the builder lists them."""
from src.app.custom_reports.catalog import FABS, INSTALLS, JOBS, SHOP_ACTIVITY, DataSet
from src.app.custom_reports.records import RECORDS
from src.app.custom_reports.report_data import REPORT_DATA

DATA_SETS: dict[str, DataSet] = {
    item.key: item for item in (FABS, JOBS, INSTALLS, SHOP_ACTIVITY, *RECORDS, *REPORT_DATA)
}
