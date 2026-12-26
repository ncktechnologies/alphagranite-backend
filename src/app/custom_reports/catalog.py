"""What a custom report can be built from: the data sets and their columns.

This is the whitelist. A user picks data sets and columns by key; the SQL for each key is
written here, so nothing a user types ever becomes SQL. To offer another column, add a line.

``access`` marks money columns. They follow the permissions that already guard the same
figures elsewhere (see ``MONEY_ACCESS`` in service.py), on top of the Custom Reports permission.
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.shop_cut_plan import ShopCutPlan
from src.app.database.status import Status
from src.app.database.stone_color import StoneColor
from src.app.database.stone_thickness import StoneThickness
from src.app.database.stone_type import StoneType
from src.app.database.user import User
from src.app.database.work_station import WorkStation
from src.app.interface.generated_schemas import InstallScheduling, PlanningSection
from src.app.service.fab_hold import HOLD_STATUS_SLUGS
from src.app.service.fab_list_export import stage_label

TEXT = "text"
CHOICE = "choice"  # text with a limited set of values, offered as a list
NUMBER = "number"
MONEY = "money"
DATE = "date"
YES_NO = "yes_no"

REVENUE = "revenue"
COST = "cost"
JOB_VALUE = "job_value"


@dataclass(frozen=True)
class ReportColumn:
    key: str
    label: str
    type: str
    expression: Any
    group: str
    access: Optional[str] = None
    #: The database column is a plain date, not a date with a time.
    plain_date: bool = False
    #: Turns a stored value into the text people know ("sales_ct" -> "SCT").
    display: Optional[Callable[[Any], Any]] = None
    #: What the cell opens in the web app: "fab" or "job".
    link: Optional[str] = None


@dataclass(frozen=True)
class DataSet:
    key: str
    label: str
    description: str
    #: Adds FROM and the joins to a select. Joins are on ids, so they never repeat a row.
    source: Callable[[Any], Any]
    row_id: Any
    fab_id: Any
    job_id: Any
    columns: dict[str, ReportColumn]
    default_columns: tuple[str, ...]
    conditions: tuple = field(default=())


def _index(*columns: ReportColumn) -> dict[str, ReportColumn]:
    return {column.key: column for column in columns}


def _full_name(user) -> Any:
    return func.trim(func.coalesce(user.first_name, "") + " " + func.coalesce(user.last_name, ""))


def _person(user) -> Any:
    """The person's name, or nothing when no one is assigned."""
    return case((user.id.is_(None), None), else_=_full_name(user))


SalesPerson = aliased(User)
Drafter = aliased(User)
Installer = aliased(User)
Operator = aliased(User)
FabStatus = aliased(Status)
JobStatus = aliased(Status)

_ON_HOLD = FabStatus.slug.in_(HOLD_STATUS_SLUGS)
_FAB = "FAB"
_JOB = "Job"
_STONE = "Stone"
_SHOP = "Shop"
_DATES = "Dates"
_MONEY = "Money"
_INSTALL = "Install"


def _fab_joins(statement):
    return (
        statement
        .join(BusinessJob, BusinessJob.id == Fab.job_id, isouter=True)
        .join(Account, Account.id == BusinessJob.account_id, isouter=True)
        .join(FabStatus, FabStatus.value_id == Fab.status_id, isouter=True)
        .join(SalesPerson, SalesPerson.id == Fab.sales_person_id, isouter=True)
    )


def _fabs_source(statement):
    return (
        _fab_joins(statement.select_from(Fab))
        .join(Drafter, Drafter.id == Fab.drafter_id, isouter=True)
        .join(StoneType, StoneType.id == Fab.stone_type_id, isouter=True)
        .join(StoneColor, StoneColor.id == Fab.stone_color_id, isouter=True)
        .join(StoneThickness, StoneThickness.id == Fab.stone_thickness_id, isouter=True)
        .join(Edge, Edge.id == Fab.edge_id, isouter=True)
    )


def _jobs_source(statement):
    return (
        statement.select_from(BusinessJob)
        .join(Account, Account.id == BusinessJob.account_id, isouter=True)
        .join(JobStatus, JobStatus.value_id == BusinessJob.status_id, isouter=True)
        .join(SalesPerson, SalesPerson.id == BusinessJob.sales_person_id, isouter=True)
    )


def _installs_source(statement):
    return _fab_joins(
        statement.select_from(InstallScheduling).join(Fab, Fab.id == InstallScheduling.fab_id)
    ).join(Installer, Installer.id == InstallScheduling.installer_id, isouter=True)


def _shop_source(statement):
    return (
        _fab_joins(statement.select_from(ShopCutPlan).join(Fab, Fab.id == ShopCutPlan.fab_id))
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id, isouter=True)
        .join(WorkStation, WorkStation.id == ShopCutPlan.workstation_id, isouter=True)
        .join(Operator, Operator.id == ShopCutPlan.user_id, isouter=True)
    )


def _shared_fab_columns() -> list[ReportColumn]:
    """The FAB and job columns every FAB-based data set has."""
    return [
        ReportColumn("fab_id", "FAB ID", NUMBER, Fab.id, _FAB, link="fab"),
        ReportColumn("fab_type", "FAB type", CHOICE, Fab.fab_type, _FAB),
        ReportColumn("current_stage", "Current stage", CHOICE, Fab.current_stage, _FAB, display=stage_label),
        ReportColumn("on_hold", "On hold", YES_NO, func.coalesce(_ON_HOLD, False), _FAB),
        ReportColumn("job_number", "Job number", TEXT, BusinessJob.job_number, _JOB, link="job"),
        ReportColumn("job_name", "Job name", TEXT, BusinessJob.name, _JOB, link="job"),
        ReportColumn("account", "Account", CHOICE, Account.name, _JOB),
        ReportColumn("sales_person", "Sales person", CHOICE, _person(SalesPerson), _JOB),
        ReportColumn("total_sqft", "Total sq ft", NUMBER, Fab.total_sqft, _FAB),
        ReportColumn("pieces", "Pieces", NUMBER, Fab.no_of_pieces, _FAB),
    ]


FABS = DataSet(
    key="fabs",
    label="FABs",
    description="One row for each FAB. Deleted and archived FABs are left out.",
    source=_fabs_source,
    row_id=Fab.id,
    fab_id=Fab.id,
    job_id=Fab.job_id,
    default_columns=("fab_id", "fab_type", "job_number", "job_name", "account", "current_stage", "total_sqft"),
    columns=_index(
        *_shared_fab_columns(),
        ReportColumn("input_area", "Area", TEXT, Fab.input_area, _FAB),
        ReportColumn("drafter", "Drafter", CHOICE, _person(Drafter), _FAB),
        ReportColumn("revised", "Sent back for revision", YES_NO, Fab.revised, _FAB),
        ReportColumn("stone_type", "Stone type", CHOICE, StoneType.name, _STONE),
        ReportColumn("stone_color", "Stone color", CHOICE, StoneColor.name, _STONE),
        ReportColumn("stone_thickness", "Thickness", CHOICE, StoneThickness.thickness, _STONE),
        ReportColumn("edge", "Edge", CHOICE, Edge.name, _STONE),
        ReportColumn("saw_cut_lnft", "Saw cut ln ft", NUMBER, Fab.saw_cut_lnft, _SHOP),
        ReportColumn("wj_lnft", "WJ ln ft", NUMBER, Fab.wj_linft, _SHOP),
        ReportColumn("edging_lnft", "Edging ln ft", NUMBER, Fab.edging_linft, _SHOP),
        ReportColumn("cnc_lnft", "CNC ln ft", NUMBER, Fab.cnc_linft, _SHOP),
        ReportColumn("miter_lnft", "Miter ln ft", NUMBER, Fab.miter_linft, _SHOP),
        ReportColumn("created_at", "Created", DATE, Fab.created_at, _DATES),
        ReportColumn("template_completed", "Templating completed", DATE, Fab.template_completed_date, _DATES),
        ReportColumn("predraft_completed", "Pre-draft completed", DATE, Fab.predraft_completed_date, _DATES),
        ReportColumn("draft_completed", "Drafting completed", DATE, Fab.draft_completed_date, _DATES),
        ReportColumn("slabsmith_completed", "SlabSmith completed", DATE, Fab.slabsmith_completed_date, _DATES),
        ReportColumn("sct_completed", "SCT completed", DATE, func.coalesce(Fab.sales_ct_completed_date, Fab.sct_completed_date), _DATES),
        ReportColumn("fp_completed", "Final programming completed", DATE, Fab.final_programming_completed_date, _DATES),
        ReportColumn("shop_date", "Shop date", DATE, Fab.shop_date_schedule, _DATES),
        ReportColumn("shop_est_completion", "Shop est. completion", DATE, Fab.shop_est_completion_date, _DATES),
        ReportColumn("installation_date", "Installation date", DATE, Fab.installation_date, _DATES),
        ReportColumn("revenue", "Revenue", MONEY, Fab.revenue, _MONEY, access=REVENUE),
        ReportColumn("gp", "Gross profit", MONEY, Fab.gp, _MONEY, access=REVENUE),
        ReportColumn("cost_of_stone", "Cost of stone", MONEY, Fab.cost_of_stone, _MONEY, access=COST),
    ),
)


def _job_total(expression) -> Any:
    """A figure added up over the job's FABs (deleted and archived ones are left out)."""
    return select(expression).where(Fab.job_id == BusinessJob.id).correlate(BusinessJob).scalar_subquery()


JOBS = DataSet(
    key="jobs",
    label="Jobs",
    description="One row for each job, with totals over its FABs.",
    source=_jobs_source,
    row_id=BusinessJob.id,
    fab_id=None,
    job_id=BusinessJob.id,
    conditions=(func.coalesce(JobStatus.slug, "").notin_(("deleted", "archived")),),
    default_columns=("job_number", "job_name", "account", "sales_person", "fab_count", "fab_sqft"),
    columns=_index(
        ReportColumn("job_number", "Job number", TEXT, BusinessJob.job_number, _JOB, link="job"),
        ReportColumn("job_name", "Job name", TEXT, BusinessJob.name, _JOB, link="job"),
        ReportColumn("account", "Account", CHOICE, Account.name, _JOB),
        ReportColumn("sales_person", "Sales person", CHOICE, _person(SalesPerson), _JOB),
        ReportColumn("status", "Status", CHOICE, JobStatus.name, _JOB),
        ReportColumn("priority", "Priority", CHOICE, BusinessJob.priority, _JOB),
        ReportColumn("need_to_invoice", "Need to invoice", YES_NO, BusinessJob.need_to_invoice, _JOB),
        ReportColumn("fab_count", "Number of FABs", NUMBER, _job_total(func.count(Fab.id)), "FAB totals"),
        ReportColumn("fab_sqft", "FAB total sq ft", NUMBER, _job_total(func.coalesce(func.sum(Fab.total_sqft), 0)), "FAB totals"),
        ReportColumn("created_at", "Created", DATE, BusinessJob.created_at, _DATES),
        ReportColumn("start_date", "Start date", DATE, BusinessJob.start_date, _DATES, plain_date=True),
        ReportColumn("due_date", "Due date", DATE, BusinessJob.due_date, _DATES, plain_date=True),
        ReportColumn("invoiced_at", "Invoiced", DATE, BusinessJob.invoiced_at, _DATES),
        ReportColumn("project_value", "Project value", MONEY, BusinessJob.project_value, _MONEY, access=JOB_VALUE),
        ReportColumn("fab_revenue", "FAB revenue", MONEY, _job_total(func.sum(Fab.revenue)), _MONEY, access=REVENUE),
        ReportColumn("fab_gp", "FAB gross profit", MONEY, _job_total(func.sum(Fab.gp)), _MONEY, access=REVENUE),
    ),
)

INSTALLS = DataSet(
    key="installs",
    label="Installs",
    description="One row for each install schedule.",
    source=_installs_source,
    row_id=InstallScheduling.id,
    fab_id=Fab.id,
    job_id=Fab.job_id,
    default_columns=("scheduled_date", "installer", "fab_id", "job_number", "job_name", "account", "total_sqft", "completed"),
    columns=_index(
        ReportColumn("scheduled_date", "Scheduled install date", DATE, InstallScheduling.scheduled_install_date, _INSTALL),
        ReportColumn("scheduled_end", "Scheduled end date", DATE, InstallScheduling.scheduled_end_date, _INSTALL),
        ReportColumn("actual_date", "Actual install date", DATE, InstallScheduling.actual_install_date, _INSTALL),
        ReportColumn("completed", "Completed", YES_NO, InstallScheduling.is_completed, _INSTALL),
        ReportColumn("installer", "Lead installer", CHOICE, _person(Installer), _INSTALL),
        *_shared_fab_columns(),
        ReportColumn("revenue", "Revenue", MONEY, Fab.revenue, _MONEY, access=REVENUE),
        ReportColumn("gp", "Gross profit", MONEY, Fab.gp, _MONEY, access=REVENUE),
    ),
)

SHOP_ACTIVITY = DataSet(
    key="shop_activity",
    label="Shop activity",
    description="One row for each planned step in the shop: activity, machine and operator.",
    source=_shop_source,
    row_id=ShopCutPlan.id,
    fab_id=Fab.id,
    job_id=Fab.job_id,
    default_columns=("scheduled_start", "activity", "workstation", "operator", "fab_id", "job_number", "estimated_hours", "percent_complete"),
    columns=_index(
        ReportColumn("activity", "Shop activity", CHOICE, PlanningSection.plan_name, _SHOP),
        ReportColumn("workstation", "Workstation", CHOICE, WorkStation.name, _SHOP),
        ReportColumn("operator", "Operator", CHOICE, _person(Operator), _SHOP),
        ReportColumn("step", "Step", NUMBER, ShopCutPlan.sequence, _SHOP),
        ReportColumn("estimated_hours", "Estimated hours", NUMBER, ShopCutPlan.estimated_hours, _SHOP),
        ReportColumn("percent_complete", "% complete", NUMBER, ShopCutPlan.work_percentage, _SHOP),
        ReportColumn("scheduled_start", "Scheduled start", DATE, ShopCutPlan.scheduled_start_date, _DATES),
        ReportColumn("scheduled_end", "Scheduled end", DATE, ShopCutPlan.scheduled_end_date, _DATES),
        ReportColumn("actual_start", "Actual start", DATE, ShopCutPlan.actual_start_date, _DATES),
        ReportColumn("actual_end", "Actual end", DATE, ShopCutPlan.actual_end_date, _DATES),
        *_shared_fab_columns(),
    ),
)

DATA_SETS: dict[str, DataSet] = {item.key: item for item in (FABS, JOBS, INSTALLS, SHOP_ACTIVITY)}
