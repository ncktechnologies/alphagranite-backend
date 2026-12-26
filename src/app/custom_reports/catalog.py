"""The building blocks of the data sets, and the FAB, job, install and shop ones.

The other data sets are in ``records.py`` (one table each) and ``report_data.py`` (the figures
of the current reports); ``data_sets.py`` lists them all.

This is the whitelist. A user picks data sets and columns by key; the SQL for each key is
written here, so nothing a user types ever becomes SQL. To offer another column, add a line.

``access`` marks money columns. They follow the permissions that already guard the same
figures elsewhere (see ``MONEY_ACCESS`` in service.py), on top of the Custom Reports permission.
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import aliased

from src.app.database.account import Account
from src.app.database.business_job import BusinessJob
from src.app.database.department import Department
from src.app.database.edge import Edge
from src.app.database.fab import Fab
from src.app.database.fab_visibility import REMOVED_FAB_STATUS_SLUGS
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
PERCENT = "percent"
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
    #: Whether a total of the column means anything. By default money does, and numbers do
    #: unless they are an id.
    total: Optional[bool] = None

    @property
    def adds_up(self) -> bool:
        if self.total is not None:
            return self.total
        return self.type == MONEY or (self.type == NUMBER and not self.key.endswith("_id"))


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
    #: Heading in the builder's list of data.
    group: str = "Jobs and FABs"
    #: Any one of these ("menu:action") opens the data set. Empty: Custom Reports is enough.
    access: tuple[str, ...] = ()
    #: For figures worked out in Python: loads the rows for (db, user, first day, last day).
    loader: Optional[Callable] = None
    #: The date column that limits what the loader reads, and the most days it may cover.
    period: Optional[str] = None
    max_days: int = 1100
    default_filters: tuple[dict, ...] = ()


def _index(*columns: ReportColumn) -> dict[str, ReportColumn]:
    return {column.key: column for column in columns}


def _full_name(user) -> Any:
    return func.trim(func.coalesce(user.first_name, "") + " " + func.coalesce(user.last_name, ""))


def _person(user) -> Any:
    """The person's name, or nothing when no one is assigned."""
    return case((user.id.is_(None), None), else_=_full_name(user))


def person_name(user_id) -> Any:
    """The name for a user id, without a join."""
    user = aliased(User)
    return select(_full_name(user)).where(user.id == user_id).scalar_subquery()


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
_REDO = "AG redo"


RedoPerson = aliased(User)
CreatedBy = aliased(User)

#: Deleted and archived FABs are left out everywhere.
FAB_KEPT = func.coalesce(FabStatus.slug, "").notin_(REMOVED_FAB_STATUS_SLUGS)


def fab_kept_or_none(fab_id) -> Any:
    """For rows that may not belong to a FAB: keep those, but not the rows of a removed FAB."""
    return or_(fab_id.is_(None), Fab.id.is_not(None) & FAB_KEPT)


def fab_details(statement, job_id=None):
    """Everything known about the FAB (already joined): its job, account, people and stone.
    ``job_id`` is the job to use when the row's FAB can be missing."""
    sales_person = Fab.sales_person_id
    if job_id is not None:
        sales_person = func.coalesce(sales_person, BusinessJob.sales_person_id)
    return (
        statement
        .join(BusinessJob, BusinessJob.id == (Fab.job_id if job_id is None else job_id), isouter=True)
        .join(Account, Account.id == BusinessJob.account_id, isouter=True)
        .join(FabStatus, FabStatus.value_id == Fab.status_id, isouter=True)
        .join(SalesPerson, SalesPerson.id == sales_person, isouter=True)
        .join(Drafter, Drafter.id == Fab.drafter_id, isouter=True)
        .join(RedoPerson, RedoPerson.id == Fab.redo_requested_by, isouter=True)
        .join(CreatedBy, CreatedBy.id == Fab.created_by, isouter=True)
        .join(Department, Department.id == Fab.redo_department, isouter=True)
        .join(StoneType, StoneType.id == Fab.stone_type_id, isouter=True)
        .join(StoneColor, StoneColor.id == Fab.stone_color_id, isouter=True)
        .join(StoneThickness, StoneThickness.id == Fab.stone_thickness_id, isouter=True)
        .join(Edge, Edge.id == Fab.edge_id, isouter=True)
    )


def _fabs_source(statement):
    return fab_details(statement.select_from(Fab))


def _jobs_source(statement):
    return (
        statement.select_from(BusinessJob)
        .join(Account, Account.id == BusinessJob.account_id, isouter=True)
        .join(JobStatus, JobStatus.value_id == BusinessJob.status_id, isouter=True)
        .join(SalesPerson, SalesPerson.id == BusinessJob.sales_person_id, isouter=True)
    )


def _installs_source(statement):
    return fab_details(
        statement.select_from(InstallScheduling).join(Fab, Fab.id == InstallScheduling.fab_id)
    ).join(Installer, Installer.id == InstallScheduling.installer_id, isouter=True)


def _shop_source(statement):
    return (
        fab_details(statement.select_from(ShopCutPlan).join(Fab, Fab.id == ShopCutPlan.fab_id))
        .join(PlanningSection, PlanningSection.id == ShopCutPlan.planning_section_id, isouter=True)
        .join(WorkStation, WorkStation.id == ShopCutPlan.workstation_id, isouter=True)
        .join(Operator, Operator.id == ShopCutPlan.user_id, isouter=True)
    )


_AG_REDO = func.lower(func.coalesce(Fab.fab_type, "")) == "ag redo"
_REDO_SQFT = case((func.coalesce(Fab.redo_total_sqft, 0) > 0, Fab.redo_total_sqft), else_=Fab.total_sqft)

#: Every FAB column. All FAB-based data sets offer them after their own.
FAB_COLUMNS: tuple[ReportColumn, ...] = (
    ReportColumn("fab_id", "FAB ID", NUMBER, Fab.id, _FAB, link="fab"),
    ReportColumn("fab_type", "FAB type", CHOICE, Fab.fab_type, _FAB),
    ReportColumn("current_stage", "Current stage", CHOICE, Fab.current_stage, _FAB, display=stage_label),
    ReportColumn("next_stage", "Next stage", CHOICE, Fab.next_stage, _FAB, display=stage_label),
    ReportColumn("fab_status", "FAB status", CHOICE, FabStatus.name, _FAB),
    ReportColumn("on_hold", "On hold", YES_NO, func.coalesce(_ON_HOLD, False), _FAB),
    ReportColumn("job_number", "Job number", TEXT, BusinessJob.job_number, _JOB, link="job"),
    ReportColumn("job_name", "Job name", TEXT, BusinessJob.name, _JOB, link="job"),
    ReportColumn("account", "Account", CHOICE, Account.name, _JOB),
    ReportColumn("sales_person", "Sales person", CHOICE, _person(SalesPerson), _JOB),
    ReportColumn("job_priority", "Job priority", CHOICE, BusinessJob.priority, _JOB),
    ReportColumn("total_sqft", "Total sq ft", NUMBER, Fab.total_sqft, _FAB),
    ReportColumn("pieces", "Pieces", NUMBER, Fab.no_of_pieces, _FAB),
    ReportColumn("input_area", "Area", TEXT, Fab.input_area, _FAB),
    ReportColumn("drafter", "Drafter", CHOICE, _person(Drafter), _FAB),
    ReportColumn("fab_created_by", "FAB created by", CHOICE, _person(CreatedBy), _FAB),
    ReportColumn("revised", "Sent back for revision", YES_NO, Fab.revised, _FAB),
    ReportColumn("template_needed", "Template needed", YES_NO, Fab.template_needed, _FAB),
    ReportColumn("template_received", "Template received", YES_NO, Fab.template_received, _FAB),
    ReportColumn("draft_done", "Drafting done", YES_NO, Fab.draft_completed, _FAB),
    ReportColumn("sct_done", "SCT done", YES_NO, Fab.sct_completed, _FAB),
    ReportColumn("slabsmith_used", "SlabSmith used", YES_NO, Fab.slab_smith_used, _FAB),
    ReportColumn("slabsmith_approved", "SlabSmith approved", YES_NO, Fab.slab_smith_approved, _FAB),
    ReportColumn("block_drawing_approved", "Block drawing approved", YES_NO, Fab.block_drawing_approved, _FAB),
    ReportColumn("fp_done", "Final programming done", YES_NO, Fab.final_programming_complete, _FAB),
    ReportColumn("fp_not_needed", "Final programming not needed", YES_NO, Fab.fp_not_needed, _FAB),
    ReportColumn("cutlist_done", "Cut list done", YES_NO, Fab.cutlist_complete, _FAB),
    ReportColumn("imported", "Imported from Caspio", YES_NO, Fab.is_migrated, _FAB),
    ReportColumn("stone_type", "Stone type", CHOICE, StoneType.name, _STONE),
    ReportColumn("stone_color", "Stone color", CHOICE, StoneColor.name, _STONE),
    ReportColumn("stone_thickness", "Thickness", CHOICE, StoneThickness.thickness, _STONE),
    ReportColumn("edge", "Edge", CHOICE, Edge.name, _STONE),
    ReportColumn("saw_cut_lnft", "Saw cut ln ft", NUMBER, Fab.saw_cut_lnft, _SHOP),
    ReportColumn("wj_lnft", "WJ ln ft", NUMBER, Fab.wj_linft, _SHOP),
    ReportColumn("edging_lnft", "Edging ln ft", NUMBER, Fab.edging_linft, _SHOP),
    ReportColumn("cnc_lnft", "CNC ln ft", NUMBER, Fab.cnc_linft, _SHOP),
    ReportColumn("miter_lnft", "Miter ln ft", NUMBER, Fab.miter_linft, _SHOP),
    ReportColumn("saw_miter_lnft", "Saw miter ln ft", NUMBER, Fab.saw_miter_lnft, _SHOP),
    ReportColumn("wj_miter_lnft", "WJ miter ln ft", NUMBER, Fab.wj_miter_lnft, _SHOP),
    ReportColumn("wj_minutes", "WJ time (minutes)", NUMBER, Fab.wj_time_minutes, _SHOP),
    ReportColumn("slabsmith_minutes", "SlabSmith time (minutes)", NUMBER, Fab.slabsmith_time_minutes, _SHOP),
    ReportColumn("fab_created_at", "FAB created", DATE, Fab.created_at, _DATES),
    ReportColumn("drafter_assigned_at", "Drafter assigned", DATE, Fab.drafter_assigned_at, _DATES),
    ReportColumn("template_completed", "Templating completed", DATE, Fab.template_completed_date, _DATES),
    ReportColumn("predraft_completed", "Pre-draft completed", DATE, Fab.predraft_completed_date, _DATES),
    ReportColumn("draft_completed", "Drafting completed", DATE, Fab.draft_completed_date, _DATES),
    ReportColumn("slabsmith_completed", "SlabSmith completed", DATE, Fab.slabsmith_completed_date, _DATES),
    ReportColumn("sct_completed", "SCT completed", DATE, func.coalesce(Fab.sales_ct_completed_date, Fab.sct_completed_date), _DATES),
    ReportColumn("revision_completed", "Revision completed", DATE, Fab.revision_completed_date, _DATES),
    ReportColumn("confirmed_date", "Confirmed", DATE, Fab.confirmed_date, _DATES),
    ReportColumn("fp_completed", "Final programming completed", DATE, Fab.final_programming_completed_date, _DATES),
    ReportColumn("shop_date", "Shop date", DATE, Fab.shop_date_schedule, _DATES),
    ReportColumn("shop_est_completion", "Shop est. completion", DATE, Fab.shop_est_completion_date, _DATES),
    ReportColumn("installation_date", "Installation date", DATE, Fab.installation_date, _DATES),
    ReportColumn("fab_updated_at", "FAB last updated", DATE, Fab.updated_at, _DATES),
    ReportColumn("ag_redo", "AG redo", YES_NO, _AG_REDO, _REDO),
    ReportColumn("redo_department", "Redo department", CHOICE, Department.name, _REDO),
    ReportColumn("redo_person", "Redo requested by", CHOICE, _person(RedoPerson), _REDO),
    ReportColumn("redo_sqft", "Redo sq ft", NUMBER, case((_AG_REDO, _REDO_SQFT), else_=None), _REDO),
    ReportColumn("redo_total_cost", "Redo total cost", MONEY,
                 case((_AG_REDO, func.coalesce(Fab.cost_per_sqft, 0) * 2.1 * _REDO_SQFT), else_=None), _REDO, access=COST),
    ReportColumn("revenue", "Revenue", MONEY, Fab.revenue, _MONEY, access=REVENUE),
    ReportColumn("gp", "Gross profit", MONEY, Fab.gp, _MONEY, access=REVENUE),
    ReportColumn("cost_of_stone", "Cost of stone", MONEY, Fab.cost_of_stone, _MONEY, access=COST),
    ReportColumn("cost_per_sqft", "Cost per sq ft", MONEY, Fab.cost_per_sqft, _MONEY, access=COST, total=False),
)


def with_fab_columns(*own: ReportColumn) -> dict[str, ReportColumn]:
    """A data set's own columns, then every FAB column it doesn't have itself."""
    columns = _index(*own)
    for column in FAB_COLUMNS:
        columns.setdefault(column.key, column)
    return columns


def _fabs_columns() -> dict[str, ReportColumn]:
    # In the FABs data itself the date is just "Created".
    created = ReportColumn("created_at", "Created", DATE, Fab.created_at, _DATES)
    return _index(*(created if column.key == "fab_created_at" else column for column in FAB_COLUMNS))


FABS = DataSet(
    key="fabs",
    label="FABs",
    description="One row for each FAB. Deleted and archived FABs are left out.",
    source=_fabs_source,
    row_id=Fab.id,
    fab_id=Fab.id,
    job_id=Fab.job_id,
    conditions=(FAB_KEPT,),
    default_columns=("fab_id", "fab_type", "job_number", "job_name", "account", "current_stage", "total_sqft"),
    columns=_fabs_columns(),
)


def _job_total(expression) -> Any:
    """A figure added up over the job's FABs (deleted and archived ones are left out)."""
    removed = select(Status.value_id).where(Status.slug.in_(REMOVED_FAB_STATUS_SLUGS))
    return (
        select(expression)
        .where(Fab.job_id == BusinessJob.id, func.coalesce(Fab.status_id, -1).notin_(removed))
        .correlate(BusinessJob)
        .scalar_subquery()
    )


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
        ReportColumn("invoice_note", "Invoice note", TEXT, BusinessJob.invoice_note, _JOB),
        ReportColumn("job_description", "Description", TEXT, BusinessJob.description, _JOB),
        ReportColumn("job_sqft", "Job sq ft", NUMBER, BusinessJob.sq_ft, _JOB),
        ReportColumn("fab_count", "Number of FABs", NUMBER, _job_total(func.count(Fab.id)), "FAB totals"),
        ReportColumn("fab_sqft", "FAB total sq ft", NUMBER, _job_total(func.coalesce(func.sum(Fab.total_sqft), 0)), "FAB totals"),
        ReportColumn("created_at", "Created", DATE, BusinessJob.created_at, _DATES),
        ReportColumn("start_date", "Start date", DATE, BusinessJob.start_date, _DATES, plain_date=True),
        ReportColumn("due_date", "Due date", DATE, BusinessJob.due_date, _DATES, plain_date=True),
        ReportColumn("invoiced_at", "Invoiced", DATE, BusinessJob.invoiced_at, _DATES),
        ReportColumn("updated_at", "Last updated", DATE, BusinessJob.updated_at, _DATES),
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
    conditions=(FAB_KEPT,),
    group="Install",
    columns=with_fab_columns(
        ReportColumn("scheduled_date", "Scheduled install date", DATE, InstallScheduling.scheduled_install_date, _INSTALL),
        ReportColumn("scheduled_end", "Scheduled end date", DATE, InstallScheduling.scheduled_end_date, _INSTALL),
        ReportColumn("actual_date", "Actual install date", DATE, InstallScheduling.actual_install_date, _INSTALL),
        ReportColumn("completed", "Completed", YES_NO, InstallScheduling.is_completed, _INSTALL),
        ReportColumn("installer", "Lead installer", CHOICE, _person(Installer), _INSTALL),
        ReportColumn("crew_1", "Extra crew 1", CHOICE, person_name(InstallScheduling.extra_crew_1_id), _INSTALL),
        ReportColumn("crew_2", "Extra crew 2", CHOICE, person_name(InstallScheduling.extra_crew_2_id), _INSTALL),
        ReportColumn("crew_3", "Extra crew 3", CHOICE, person_name(InstallScheduling.extra_crew_3_id), _INSTALL),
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
    conditions=(FAB_KEPT,),
    group="Shop",
    columns=with_fab_columns(
        ReportColumn("activity", "Shop activity", CHOICE, PlanningSection.plan_name, _SHOP),
        ReportColumn("workstation", "Workstation", CHOICE, WorkStation.name, _SHOP),
        ReportColumn("operator", "Operator", CHOICE, _person(Operator), _SHOP),
        ReportColumn("step", "Step", NUMBER, ShopCutPlan.sequence, _SHOP, total=False),
        ReportColumn("estimated_hours", "Estimated hours", NUMBER, ShopCutPlan.estimated_hours, _SHOP),
        ReportColumn("percent_complete", "% complete", NUMBER, ShopCutPlan.work_percentage, _SHOP, total=False),
        ReportColumn("scheduled_start", "Scheduled start", DATE, ShopCutPlan.scheduled_start_date, _DATES),
        ReportColumn("scheduled_end", "Scheduled end", DATE, ShopCutPlan.scheduled_end_date, _DATES),
        ReportColumn("actual_start", "Actual start", DATE, ShopCutPlan.actual_start_date, _DATES),
        ReportColumn("actual_end", "Actual end", DATE, ShopCutPlan.actual_end_date, _DATES),
        ReportColumn("plan_notes", "Step notes", TEXT, ShopCutPlan.notes, _SHOP),
    ),
)
