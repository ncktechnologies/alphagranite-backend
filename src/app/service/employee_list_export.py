"""The Employees table as a CSV export (SOW M1 T2): each cell as the web table writes it.

Web: src/pages/employers/components/employer.tsx. The list does not return a role name,
so the table shows "-" under ROLE for everyone and the file does the same.
"""
from typing import Any, Mapping

from src.app.utils.csv_export import ExportColumn

EmployeeRow = Mapping[str, Any]


def _or(field: str, fallback: str = "") -> Any:
    return lambda row: row.get(field) or fallback


EMPLOYEE_EXPORT_COLUMNS: dict[str, ExportColumn] = {
    "hcp_employee_id": ExportColumn("HCP EMPLOYEE ID", _or("hcp_employee_id")),
    "name": ExportColumn("EMPLOYEE NAME", lambda row: f"{row.get('first_name')} {row.get('last_name')}"),
    "email": ExportColumn("EMAIL", _or("email")),
    "department": ExportColumn("DEPARTMENT", _or("department_name", "-")),
    "phone": ExportColumn("PHONE NO", _or("phone", "-")),
    "role": ExportColumn("ROLE", _or("role_name", "-")),
    "status": ExportColumn("STATUS", _or("status_name", "-")),
}

EMPLOYEE_EXPORT_DEFAULT_COLUMNS = ("hcp_employee_id", "name", "email", "department", "phone", "role", "status")
