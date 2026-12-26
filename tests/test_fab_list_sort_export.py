"""SOW M1 T1/T2: the FAB lists sort over every matching FAB and export them all to CSV."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

import src.app.database.model_registry  # noqa: F401
from src.app.database import get_db
from src.app.database.fab import Fab
from src.app.interface.generated_schemas import Templating
from src.app.middleware.jwt_auth import get_current_user
from src.app.routers import fabs
from src.app.service import fab_list_export as export
from src.app.utils.csv_export import resolve_export_columns


def _latest_templating():
    return (
        select(Templating).where(Templating.fab_id == Fab.id).order_by(Templating.id.desc()).limit(1).lateral("latest_templating")
    )


def _sql(statement) -> str:
    return " ".join(str(statement.compile(dialect=postgresql.dialect())).split())


def _paged(sort_by=None, sort_dir=None, current_stage=None):
    latest_templating = _latest_templating()
    query = fabs._build_fab_list_query(None, None, None, None, current_stage, None, None, None, latest_templating)
    order_by, joins = fabs._fab_list_order_by(sort_by, sort_dir, latest_templating)
    return _sql(fabs._paginate_fab_list_query(
        query, 25, 25, current_stage, latest_templating, sort_by=sort_by, order_by=order_by, sort_joins=joins,
    ))


# ---------- T1: sorting ----------

def test_a_column_sort_orders_the_page_selection_and_the_rows_with_an_id_tie_break():
    sql = _paged("total_sq_ft", "desc")
    assert sql.count("ORDER BY fabs.total_sqft DESC NULLS LAST, fabs.id DESC") == 2
    # the stage ordering is not mixed in
    assert "fabs.updated_at ASC" not in sql


def test_ascending_is_the_default_direction_and_blanks_sort_last():
    assert _paged("no_of_pieces").count("ORDER BY fabs.no_of_pieces ASC NULLS LAST, fabs.id ASC") == 2


def test_text_columns_sort_without_regard_to_case():
    assert "ORDER BY lower(fabs.fab_type) ASC NULLS LAST, fabs.id ASC" in _paged("fab_type", "asc")


@pytest.mark.parametrize("sort_by, join, order", [
    ("job_no", "LEFT OUTER JOIN business_jobs", "ORDER BY length(business_jobs.job_number) ASC NULLS LAST, business_jobs.job_number ASC NULLS LAST, fabs.id ASC"),
    ("job_name", "LEFT OUTER JOIN business_jobs", "ORDER BY lower(business_jobs.name) ASC NULLS LAST, fabs.id ASC"),
    ("acct_name", "LEFT OUTER JOIN accounts", "ORDER BY lower(accounts.name) ASC NULLS LAST, fabs.id ASC"),
    ("sales_person_name", "LEFT OUTER JOIN users", "ORDER BY lower(users.first_name) ASC NULLS LAST, lower(users.last_name) ASC NULLS LAST, fabs.id ASC"),
    ("template_schedule", "LEFT OUTER JOIN LATERAL", "ORDER BY latest_templating.schedule_start_date ASC NULLS LAST, fabs.id ASC"),
    # Drafting shows the job's project value under REVENUE
    ("job_project_value", "LEFT OUTER JOIN business_jobs", "ORDER BY business_jobs.project_value ASC NULLS LAST, fabs.id ASC"),
])
def test_sorting_by_a_related_column_joins_it_into_the_page_selection(sort_by, join, order):
    latest_templating = _latest_templating()
    query = fabs._build_fab_list_query(None, None, None, None, None, None, None, None, latest_templating)
    order_by, joins = fabs._fab_list_order_by(sort_by, "asc", latest_templating)
    ids_sql = _sql(fabs._fab_list_ids_query(query, 0, 25, None, latest_templating, order_by=order_by, sort_joins=joins))
    assert ids_sql.startswith("SELECT fabs.id FROM fabs")
    assert join in ids_sql
    assert order in ids_sql


def test_every_sort_column_compiles():
    for key in [*fabs.FAB_SORT_COLUMNS, "template_schedule"]:
        assert "ORDER BY" in _paged(key, "desc"), key


def test_no_sort_keeps_each_stage_default_order():
    assert "fabs.updated_at ASC NULLS FIRST, fabs.created_at ASC, fabs.id ASC" in _paged(None)
    assert "ORDER BY fabs.predraft_completed_date ASC NULLS FIRST" in _paged(None, current_stage="drafting")
    assert fabs._fab_list_order_by(None, None, _latest_templating()) == (None, ())


def test_the_fixed_orders_still_work_and_ignore_sort_dir():
    assert _paged("fab_id_desc", "asc").count("ORDER BY fabs.id DESC") == 2
    assert "CASE WHEN (fabs.status_id = " in _paged("on_hold_first")


def test_an_unknown_sort_column_is_refused_and_names_the_choices():
    with pytest.raises(fabs.HTTPException) as error:
        fabs._fab_list_order_by("password; drop table fabs", "asc", _latest_templating())
    assert error.value.status_code == 400
    assert "Cannot sort by" in error.value.detail
    assert "job_no" in error.value.detail and "on_hold_first" in error.value.detail


def test_an_unknown_direction_is_refused():
    with pytest.raises(fabs.HTTPException) as error:
        fabs._fab_list_order_by("fab_id", "sideways", _latest_templating())
    assert error.value.status_code == 400


def test_export_of_all_rows_selects_every_matching_id_without_a_page_limit():
    latest_templating = _latest_templating()
    query = fabs._build_fab_list_query(None, "standard", 7, None, "drafting", None, None, None, latest_templating)
    order_by, joins = fabs._fab_list_order_by("job_no", "desc", latest_templating)
    sql = _sql(fabs._fab_list_ids_query(query, 0, None, "drafting", latest_templating, order_by=order_by, sort_joins=joins))
    assert "LIMIT" not in sql.split("ORDER BY")[-1] and "OFFSET" not in sql.split("ORDER BY")[-1]
    # same filters as the list
    assert "fabs.sales_person_id = " in sql and "fabs.fab_type ILIKE" in sql
    # default order, all rows
    default_sql = _sql(fabs._fab_list_ids_query(query, 0, None, "drafting", latest_templating))
    assert "ORDER BY fabs.predraft_completed_date ASC NULLS FIRST" in default_sql
    # "LIMIT ALL" is Postgres for no limit
    assert default_sql.endswith("fabs.created_at ASC, fabs.id ASC LIMIT ALL OFFSET %(param_1)s")


# ---------- T2: request checks (before any query runs) ----------

@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(fabs.router, prefix="/api/v1")

    async def no_db():
        yield None  # these requests must be refused before the database is used

    app.dependency_overrides[get_db] = no_db
    return app


def _signed_in(app) -> TestClient:
    app.dependency_overrides[get_current_user] = lambda: type("U", (), {"id": 1})()
    return TestClient(app)


def test_the_export_needs_a_signed_in_user_like_the_list(client):
    response = TestClient(client).get("/api/v1/fabs", params={"format": "csv", "scope": "all"})
    assert response.status_code == 401


@pytest.mark.parametrize("params, message", [
    ({"sort_by": "nope"}, "Cannot sort by 'nope'"),
    ({"sort_by": "fab_id", "sort_dir": "up"}, "sort_dir must be 'asc' or 'desc'"),
    ({"format": "xlsx"}, "format must be 'json' or 'csv'"),
    ({"format": "csv", "scope": "everything"}, "scope must be 'page' or 'all'"),
    ({"scope": "all"}, "scope=all is only available with format=csv"),
    ({"format": "csv", "scope": "all", "list": "nope"}, "Unknown list 'nope'"),
    ({"format": "csv", "scope": "all", "columns": "fab_id,job_no", "headers": '["Only one"]'}, "one heading for each column"),
    ({"format": "csv", "scope": "all", "columns": "nope,also_nope"}, "None of the requested columns can be exported"),
])
def test_bad_sort_and_export_options_are_refused_with_a_clear_message(client, params, message):
    response = _signed_in(client).get("/api/v1/fabs", params=params)
    assert response.status_code == 400
    assert message in response.json()["detail"]


# ---------- T2: what the columns export ----------

FAB = {
    "id": 15961, "fab_type": "standard", "status_id": 1, "current_stage": "sales_ct",
    "total_sqft": 42.0, "no_of_pieces": 3, "revenue": 1250.5, "input_area": "Kitchen",
    "account_name": "Smith Homes", "stone_type_name": "Quartz", "stone_color_name": "Calacatta",
    "stone_thickness_value": "3cm", "edge_name": "Eased", "sales_person_name": "Anna Sales",
    "technician_name": "Tom Field", "sct_completed_date": "2026-01-05T14:30:00",
    "templating_schedule_start_date": "2026-01-02T09:00:00-06:00",
    "job_details": {"job_number": "21076-A", "name": "Smith Kitchen"},
    "percentage_completion": 37.5, "shop_current_stage": None,
    "install_details": {"is_completed": False, "scheduled_install_date": "2026-02-10", "installer_name": "Crew 2"},
    "fab_notes": [
        {"stage": "sales_ct", "note": "Latest SCT note"},
        {"stage": "drafting", "note": "Draft note"},
        {"stage": "sales_ct", "note": "Older SCT note"},
    ],
}


def _cells(list_key, columns, row=FAB):
    export_set = export.fab_export_list(list_key)
    resolved, skipped = resolve_export_columns(export_set.columns, export_set.default_columns, columns, None)
    return [getter(row) for _, getter in resolved], skipped


def test_view_all_fabs_columns_read_as_the_table_shows_them():
    cells, skipped = _cells(
        "view_all_fabs", "fab_type,fab_id,job_no,fab_info,no_of_pieces,total_sq_ft,percent_complete,sct_completed,current_stage,on_hold"
    )
    assert skipped == []
    assert cells == [
        "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased",
        "3", "42", "37.50%", "Jan 05, 2026", "SCT", "Active",
    ]


def test_blank_values_and_on_hold():
    row = {"id": 7, "fab_type": None, "status_id": 0, "current_stage": None, "total_sqft": None, "job_details": None}
    cells, _ = _cells(
        "view_all_fabs", "fab_type,job_no,fab_info,no_of_pieces,total_sq_ft,percent_complete,sct_completed,current_stage,on_hold", row
    )
    assert cells == ["", "", "", "-", "", "-", "-", "-", "On Hold"]


def test_current_stage_shows_the_shop_stage_and_install_complete():
    in_shop = {**FAB, "current_stage": "shop", "shop_current_stage": "edging"}
    assert export.current_stage(in_shop) == "Shop (Edging)"
    done = {**FAB, "percentage_completion": 100, "install_details": {"is_completed": True}}
    assert export.current_stage(done) == "Install Complete"


@pytest.mark.parametrize("stage, label", [
    ("sales_ct", "SCT"), ("pre_draft_review", "Pre-Draft Review"), ("install_scheduling", "Install To Schedule"),
    ("install_completion", "Install Scheduled"), ("cnc", "CNC Programming"), ("slab_smith_request", "SlabSmith"),
    ("final_programming", "Final Programming"), ("cut_list", "Cut List"), (None, ""),
])
def test_stage_names_match_the_tables(stage, label):
    assert export.stage_label(stage) == label


@pytest.mark.parametrize("value, text", [
    ("2026-01-05T14:30:00", "Jan 05, 2026"),
    ("2026-02-10", "Feb 10, 2026"),
    ("2026-01-06T03:00:00+00:00", "Jan 05, 2026"),  # shown in the shop's time zone
    (None, ""), ("", ""), ("not a date", "not a date"),
])
def test_dates_read_as_the_tables_show_them(value, text):
    assert export.display_date(value) == text


def test_notes_columns_export_the_latest_note_for_their_stage():
    cells, _ = _cells("fabs", "sct_notes,drafting_notes,templating_notes")
    assert cells == ["Latest SCT note", "Draft note", "No notes"]


def test_columns_the_server_does_not_know_are_reported_not_guessed():
    cells, skipped = _cells("view_all_fabs", "fab_id,actions,made_up")
    assert cells == ["15961"]
    assert skipped == ["actions", "made_up"]


def test_an_unknown_list_is_refused():
    with pytest.raises(ValueError, match="Unknown list"):
        export.fab_export_list("nope")
    assert export.fab_export_list(None).filename == "fabs"


# ---------- Job Status ----------

JOB_STATUS_COLUMNS = (
    "fab_type,fab_id,job_no,fab_info,sales_person_name,pieces,total_sq_ft,revenue,cost_of_stone,template,"
    "pre_draft_review,draft,sct,been_revised,slabsmith,final_programming,shop_date,est_completion_date,"
    "percent_complete,shop_completion_date,install_date,install_confirmed,installed"
)


class _InstallDetails:
    """Stands in for the InstallSchedulingResponse model the list attaches."""

    def __init__(self, **values):
        self._values = values

    def model_dump(self):
        return dict(self._values)


def test_job_status_columns_read_as_the_table_shows_them():
    from datetime import datetime

    row = {
        **FAB,
        "template_needed": True, "template_completed_date": "2026-01-03T10:00:00",
        "drafting_needed": False, "predraft_completed_date": "2026-01-04T10:00:00",
        "sct_needed": True, "sct_completed_date": None,
        "revised": True, "slab_smith_used": False, "slab_smith_ag_needed": True, "slabsmith_completed_date": None,
        "final_programming_needed": True, "final_programming_completed_date": "2026-01-09T08:00:00",
        "shop_date_schedule": "2026-01-12T00:00:00", "estimated_completion_date": None,
        "shop_est_completion_date": "2026-01-20", "cost_of_stone": None, "install_confirm": True,
        "install_details": _InstallDetails(scheduled_end_date=datetime(2026, 2, 11, 16, 0), is_completed=False),
    }
    cells, skipped = _cells("job_status", JOB_STATUS_COLUMNS, row)
    assert skipped == []
    assert cells == [
        "STANDARD", "15961", "21076-A", "Smith Homes - Smith Kitchen - Kitchen | Quartz - Calacatta - 3cm - Eased",
        "Anna Sales", "3", "42.00", "1250.50", "\u2014",
        "01/03/2026",   # template done
        "Not Needed",   # pre-draft review follows "drafting needed"
        "Not Needed",   # draft
        "\u2014",       # SCT needed, not done yet
        "Yes",
        "\u2014",       # SlabSmith needed, not done yet
        "01/09/2026",
        "01/12/2026",
        "01/12/2026",   # no estimate yet: the shop date
        "37.50%", "01/20/2026", "02/11/2026", "Yes", "No",
    ]


def test_job_status_blank_fab():
    cells, _ = _cells("job_status", "fab_type,job_no,sales_person_name,pieces,total_sq_ft,revenue,slabsmith,install_date,installed", {"id": 1})
    assert cells == ["N/A", "N/A", "\u2014", "\u2014", "0.00", "\u2014", "Not Needed", "\u2014", "No"]


def test_install_date_filter_uses_the_latest_install_schedule_end_date():
    from datetime import date

    conditions = fabs._install_end_date_conditions(date(2026, 2, 1), date(2026, 2, 28))
    assert len(conditions) == 2
    sql = _sql(conditions[0])
    assert "SELECT install_schedulings.scheduled_end_date" in sql or "scheduled_end_date" in sql
    assert "ORDER BY" in sql and "DESC LIMIT" in sql and "AS DATE) >=" in sql
    assert fabs._install_end_date_conditions(None, None) == []


# ---------- Pre-draft widget ----------

def test_pre_draft_columns_read_as_the_widget_shows_them():
    row = {**FAB, "current_stage": "pre_draft_review", "template_needed": True, "template_received": False,
           "fab_notes": [{"stage": "pre_draft_review", "note": "Check the sink cut-out"}]}
    cells, skipped = _cells(
        "pre_draft", "on_hold,template_needed,template_received,fab_type,fab_id,job_no,fab_info,total_sq_ft,pre_draft_notes,review_completed", row
    )
    assert skipped == []
    assert cells == [
        "Active", "No", "No", "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased",
        "42", "Check the sink cut-out", "No",
    ]
    # "Template not needed" reads Yes when the FAB needs no template; no square footage shows a dash
    cells, _ = _cells("pre_draft", "template_needed,total_sq_ft,pre_draft_notes", {"id": 1, "template_needed": False, "total_sqft": 0})
    assert cells == ["Yes", "-", "No notes"]


def test_resurfacing_columns_read_as_the_widget_shows_them():
    row = {**FAB, "current_stage": "resurface_scheduling", "status_id": 0,
           "fab_notes": [{"stage": "resurface_scheduling", "note": "Polish the island"}]}
    cells, skipped = _cells("resurfacing", "on_hold,fab_type,fab_id,job_no,fab_info,total_sq_ft,resurfacing_notes", row)
    assert skipped == []
    assert cells == [
        "On Hold", "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased", "42", "Polish the island",
    ]


# ---------- Drafting, Revisions, SCT, Templating, Install Scheduled widgets ----------

class _Model:
    """Stands in for a response model attached to the row (attribute access, no .get)."""

    def __init__(self, **values):
        self.__dict__.update(values)


def test_drafting_columns_read_as_the_widget_shows_them():
    row = {**FAB, "job_details": {**FAB["job_details"], "project_value": 8200.0},
           "drafting_session": {"status": "paused"}, "draft_data": {"drafter_name": "Dana Draft"}}
    cells, skipped = _cells(
        "drafting", "on_hold,fab_type,fab_id,job_no,fab_info,total_sq_ft,revenue,drafting_notes,draft_completed,drafter", row
    )
    assert skipped == []
    assert cells == [
        "Active", "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased",
        "42", "8200", "Draft note", "Paused", "Dana Draft",
    ]
    blank, _ = _cells("drafting", "total_sq_ft,revenue,draft_completed,drafter", {"id": 1, "total_sqft": 0})
    assert blank == ["-", "-", "Not Started", "-"]
    assert _cells("drafting", "draft_completed", {"drafting_session": {"status": "drafting"}})[0] == ["Drafting"]


def test_revisions_columns_read_as_the_widget_shows_them():
    row = {**FAB, "draft_data": {"drafter_name": "Rita Revise"}, "drafting_session": {"status": "drafting"},
           "sales_ct_data": {"revision_reason": None, "draft_note": "Move the seam", "revision_type": "Customer"},
           "fab_notes": [{"stage": "revisions", "note": "Seam moved"}, {"stage": "drafting", "note": "Draft note"}]}
    cells, skipped = _cells(
        "revisions",
        "on_hold,fab_type,fab_id,job_no,fab_info,revision_reason,total_sq_ft,draft_notes,sales_person_name,revisor,revision_type,revision_notes,timer_status",
        row,
    )
    assert skipped == []
    assert cells[5:] == ["Move the seam", "42", "Draft note", "Anna Sales", "Rita Revise", "Customer", "Seam moved", "Running"]
    blank, _ = _cells("revisions", "revision_reason,revisor,revision_type,revision_notes,timer_status", {"id": 1})
    assert blank == ["N/A", "\u2014", "-", "No notes", "Not Started"]


@pytest.mark.parametrize("session, expected", [
    ({"status": "active", "user_name": "Sam Smith"}, "Running (Sam Smith)"),
    ({"status": "on_hold", "user_name": "Sam Smith"}, "Paused (Sam Smith)"),
    ({"status": "Paused"}, "Paused"),
    ({"status": "ended", "user_name": "Sam Smith"}, "Not Started"),
    (None, "Not Started"),
])
def test_timer_status_reads_as_the_column_does(session, expected):
    assert export.timer_status("session")({"session": session}) == expected


@pytest.mark.parametrize("row, expected", [
    ({"slab_smith_cust_needed": False, "slab_smith_ag_needed": False}, "Not Needed"),
    ({"slab_smith_cust_needed": True, "slab_smith_ag_needed": False}, "Cust - Not Completed"),
    ({"slab_smith_cust_needed": True, "slab_smith_ag_needed": True, "slabsmith_completed_date": "2026-01-05"}, "Completed (Cust & AG)"),
    ({"slab_smith_ag_needed": True}, "AG - Not Completed"),
    ({}, "-"),
])
def test_sct_slabsmith_status(row, expected):
    assert export.slabsmith_status(row) == expected


def test_sct_columns_read_as_the_widget_shows_them():
    row = {**FAB, "slab_smith_cust_needed": False, "slab_smith_ag_needed": True,
           "sales_ct_data": {"is_revision_needed": True},
           "fab_notes": [{"stage": "sales_ct", "note": "Customer approved"}, {"stage": "revisions", "note": "Second pass"}]}
    cells, skipped = _cells(
        "sct", "on_hold,fab_type,fab_id,job_no,fab_info,total_sq_ft,slabsmith_status,sct_notes,revenue,sales_person_name,draft_revision_notes,revised", row
    )
    assert skipped == []
    assert cells[5:] == ["42", "AG - Not Completed", "Customer approved", "1250.5", "Anna Sales", "Second pass", "Yes"]
    blank, _ = _cells("sct", "total_sq_ft,revenue,revised,sct_notes", {"id": 1})
    assert blank == ["-", "-", "No", "No notes"]


def test_templating_columns_read_as_the_widget_shows_them():
    cells, skipped = _cells("templating", "on_hold,fab_type,fab_id,job_no,fab_info,total_sq_ft,templating_notes,templater")
    assert skipped == []
    assert cells == [
        "Active", "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased", "42", "No notes", "Tom Field",
    ]
    # a FAB whose job has no number or name falls back to the job id, as on screen
    no_job, _ = _cells("templating", "job_no,fab_info,templater", {"id": 1, "job_id": 77, "account_name": "Smith Homes"})
    assert no_job == ["77", "Smith Homes - Job 77", "-"]


def test_install_scheduled_columns_read_as_the_widget_shows_them():
    from datetime import datetime

    row = {**FAB, "gp": 410.25, "install_confirm": True, "shop_current_stage": "edging",
           "install_details": _Model(
               installer_name="Crew 2", extra_crew_1_name="Ed", extra_crew_2_name=None, extra_crew_3_name="Flo",
               scheduled_install_date=datetime(2026, 2, 10, 8, 0), is_completed=False),
           "fab_notes": [{"stage": "install_scheduling", "note": "Gate code 1234"}]}
    cells, skipped = _cells(
        "install_scheduled",
        "on_hold,fab_type,fab_id,job_no,fab_info,total_sq_ft,revenue,gp,percent_complete,install_scheduling_notes,"
        "install_completion_notes,installer,extra_crew,install_date,install_confirmed,install_completed,shop_status",
        row,
    )
    assert skipped == []
    assert cells[5:] == ["42", "1250.5", "410.25", "37.5%", "Gate code 1234", "No notes", "Crew 2", "Ed, Flo",
                         "Feb 10, 2026", "Yes", "No", "edging"]
    blank, _ = _cells(
        "install_scheduled", "revenue,gp,percent_complete,installer,extra_crew,install_date,install_confirmed,install_completed,shop_status",
        {"id": 1, "percentage_completion": 100.0, "gp": 0},
    )
    assert blank == ["-", "", "100%", "-", "-", "-", "-", "-", "-"]


# ---------- Cut List ----------

def test_cut_list_columns_read_as_the_table_shows_them():
    row = {**FAB, "final_programming_completed_date": "2026-01-07T10:00:00", "cutlist_complete": True,
           "wj_linft": 1234.5, "wj_miter_lnft": None, "edging_linft": 12, "cnc_linft": 0.125, "miter_linft": 3.0,
           "saw_cut_lnft": 7.25, "saw_miter_lnft": 0, "cost_of_stone": 2100, "gp": 410.256,
           "fab_notes": [{"stage": "cut_list", "note": "Cut the island first", "created_by_name": "Pat Shop"},
                         {"stage": "cut_list", "note": "Older"}]}
    cells, skipped = _cells(
        "cut_list",
        "on_hold,fab_type,fab_id,job_name,job_no,fab_info,fp_completed,shop_ready,no_of_pcs,total_sq_ft,wl_ln_ft,"
        "wj_miter_lnft,edging_ln_ft,cnc_ln_ft,milter_ln_ft,saw_cut_lnft,saw_miter_lnft,cost_of_stone,revenue,gp,"
        "sales_person,fab_notes",
        row,
    )
    assert skipped == []
    assert cells == [
        "Active", "STANDARD", "15961", "Smith Kitchen", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased",
        "Jan 07, 2026", "Yes", "3", "42.00", "1,234.50", "0.00", "12.00", "0.13", "3.00", "7.25", "0.00",
        "$2,100.00", "$1,250.50", "$410.26", "Anna Sales", "Cut the island first (by Pat Shop)",
    ]


def test_cut_list_blanks_read_as_the_table_shows_them():
    cells, _ = _cells(
        "cut_list", "fp_completed,shop_ready,no_of_pcs,total_sq_ft,cost_of_stone,revenue,gp,sales_person,fab_notes,fab_info",
        {"id": 1, "gp": 0, "job_details": {"account_id": 44, "name": "Lake House"},
         "fab_notes": [{"stage": "cut_list", "note": "Check seams"}]},
    )
    assert cells == ["Not Completed", "-", "0", "0.00", "$0.00", "$0.00", "", "N/A", "Check seams (by Unknown)",
                     "44 - Lake House"]
    assert export._dollars(1234.5678) == "$1,234.568" and export._dollars(1234.5) == "$1,234.50"


def test_cut_list_measurements_sort_with_a_missing_value_as_zero():
    assert "ORDER BY coalesce(fabs.wj_linft, %(coalesce_1)s) DESC NULLS LAST, fabs.id DESC" in _paged("wj_linft", "desc")
    # gross profit sorts on what the list shows: revenue less cost of stone, or the stored value
    gp_sql = _paged("gp", "asc")
    assert "ORDER BY CASE WHEN (fabs.revenue IS NULL AND fabs.cost_of_stone IS NULL) THEN fabs.gp ELSE coalesce(fabs.revenue" in gp_sql
    assert "ASC NULLS LAST, fabs.id ASC" in gp_sql


# ---------- Shop Planning ----------
# Cell-for-cell equality with the web table is proved in tests/test_shop_planning_export_postgres.py.

def _plan(plan_id, section, sequence, start):
    return {"id": plan_id, "planning_section_id": section, "sequence": sequence, "scheduled_start_date": start}


@pytest.mark.parametrize("plans, expected", [
    ([], None),
    (None, None),
    ([_plan(1, 3, 1, "2026-01-05T08:00:00")], None),                                              # no cut plan
    ([_plan(1, 3, 1, "2026-01-05T08:00:00"), _plan(2, 8, 2, None)], 2),                            # waterjet only
    ([_plan(1, 8, 2, "2026-01-05T08:00:00"), _plan(2, 7, 1, "2026-01-09T08:00:00")], 2),          # lowest sequence
    ([_plan(1, 7, 1, "2026-01-09T08:00:00"), _plan(2, 8, 1, "2026-01-05T08:00:00")], 2),          # then earliest start
    ([_plan(1, 7, 1, None), _plan(2, 8, 1, "2026-01-05T08:00:00")], 2),                            # unscheduled last
    ([_plan(5, 7, 1, "2026-01-05T08:00:00"), _plan(4, 8, 1, "2026-01-05T08:00:00")], 4),          # then plan id
    ([_plan(1, 7, None, "2026-01-05T08:00:00"), _plan(2, 8, 9, "2026-01-09T08:00:00")], 2),       # no sequence last
])
def test_first_cut_plan_is_picked_as_the_web_picks_it(plans, expected):
    plan = export.first_cut_plan(plans)
    assert (plan or {}).get("id") == expected


@pytest.mark.parametrize("value, expected", [
    (None, "0.00"), (0, "0.00"), ("", "0.00"), (7, "7.00"), (0.125, "0.13"), (2.675, "2.67"), (1234.5, "1234.50"),
    (-0.125, "-0.13"), (99.999, "100.00"),
])
def test_two_decimals_round_as_the_browser_does(value, expected):
    assert export._fixed2(value) == expected


def test_shop_planning_columns_read_as_the_table_shows_them():
    row = {**FAB, "shop_est_completion_date": None, "needs_shop_est_date": True, "shop_date_schedule": "2026-01-12T23:00:00-06:00",
           "plans": [_plan(1, 3, 1, "2026-01-05T08:00:00"), _plan(2, 7, 2, "2026-01-08T23:59:00-06:00")],
           "wj_linft": 0.125, "saw_cut_lnft": None, "total_cut_lnft": 0.125, "percentage_completion": 44.333,
           "no_of_pieces": None, "fab_notes": [{"stage": "shop", "note": "Check seams", "created_by_name": None}]}
    cells, skipped = _cells(
        "shop_planning",
        "shop_est_completion_date,shop_cut_date_scheduled,shop_office_date_scheduled,fab_id,job_no,fab_info,total_sq_ft,"
        "wl_ln_ft,sl_ln_ft,total_cut_ln_ft,percent_complete,fab_type,pieces,shop_fab_notes",
        row,
    )
    assert skipped == []
    assert cells == [
        "Date needed", "01/08/2026", "01/12/2026", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Kitchen - Quartz - Calacatta - 3cm - Eased",
        "42.00", "0.13", "0.00", "0.13", "44.33%", "STANDARD", "0", "Check seams (by Unknown)",
    ]
    blank, _ = _cells("shop_planning", "shop_est_completion_date,shop_cut_date_scheduled,shop_office_date_scheduled,job_no,fab_info,fab_type,shop_fab_notes", {"id": 1})
    assert blank == ["-", "-", "-", "N/A", "N/A", "N/A", "No notes"]


def test_shop_planning_sort_keys_compile():
    cut_date = _paged("shop_cut_date", "asc")
    assert "shop_cut_plans.planning_section_id IN" in cut_date
    assert "ORDER BY shop_cut_plans.sequence ASC NULLS LAST, shop_cut_plans.scheduled_start_date ASC NULLS LAST, shop_cut_plans.id ASC" in cut_date
    assert "coalesce(fabs.saw_cut_lnft, %(coalesce_1)s) + coalesce(fabs.wj_linft, %(coalesce_2)s) DESC NULLS LAST" in _paged("total_cut_lnft", "desc")
    assert "coalesce(fabs.no_of_pieces" in _paged("pieces", "asc")


# ---------- Widgets with their own endpoint ----------

def _widget_options(**overrides):
    values = {"sort_by": None, "sort_dir": None, "export_format": None, "scope": None, "columns": None, "headers": None}
    values.update(overrides)
    return fabs._fab_widget_options("cnc", latest_templating=_latest_templating(), **values)


def _latest_templating():
    return select(Templating).where(Templating.fab_id == Fab.id).order_by(Templating.id.desc()).limit(1).lateral("latest_templating")


def _widget_sql(options, limit=25):
    own_order = lambda query, skip, page_limit: query.offset(skip).limit(page_limit).order_by(Fab.updated_at.asc())  # noqa: E731
    query = fabs._page_fab_widget(select(Fab.id), options, 50, limit, own_order)
    return str(query.compile(dialect=postgresql.dialect()))


def test_cnc_columns_read_as_the_widget_shows_them():
    row = {**FAB, "cnc_linft": 12.5, "cnc_session": {"status": "drafting", "user_name": "Cora Cnc"},
           "cnc_data": {"drafter_name": "Cora Cnc"},
           "fab_notes": [{"stage": "cnc", "note": "Check the sink cut-out", "created_by_name": "Cora Cnc"}]}
    cells, skipped = _cells("cnc", "on_hold,fab_type,fab_id,job_no,cnc_operator,timer_status,cnc_ln_ft", row)
    assert skipped == []
    assert cells == ["Active", "STANDARD", "15961", "21076-A", "Cora Cnc", "Running (Cora Cnc)", "12.5"]
    assert "Check the sink cut-out" in _cells("cnc", "cnc_notes", row)[0][0]
    blank, _ = _cells("cnc", "cnc_operator,timer_status,cnc_ln_ft", {"id": 1, "cnc_linft": 0, "cnc_data": None})
    assert blank == ["-", "Not Started", "-"]
    assert _cells("cnc", "cnc_ln_ft", {"cnc_linft": 30.0})[0] == ["30"]
    assert [export.FAB_EXPORT_LISTS["cnc"].columns[c].label for c in ("cnc_operator", "timer_status", "cnc_ln_ft")] == [
        "CNC Programmer", "CNC Status", "CNC LIN FT",
    ]


def test_a_widget_sort_orders_the_whole_list_and_no_sort_keeps_the_widgets_own_order():
    sorted_sql = _widget_sql(_widget_options(sort_by="cnc_linft", sort_dir="desc"))
    assert "ORDER BY coalesce(fabs.cnc_linft, %(coalesce_1)s) DESC NULLS LAST, fabs.id" in sorted_sql
    assert "fabs.updated_at" not in sorted_sql
    assert "CASE WHEN (fabs.status_id = %(status_id_1)s)" in _widget_sql(_widget_options(sort_by="on_hold_first"))
    own = _widget_sql(_widget_options())
    assert "ORDER BY fabs.updated_at ASC, fabs.id ASC" in own  # FAB id only breaks ties
    assert "LIMIT %(param_1)s" in own
    assert "LIMIT ALL" in _widget_sql(_widget_options(), limit=None)  # the export: every row


def test_widget_options_refuse_what_the_list_cannot_do():
    from fastapi import HTTPException

    for bad in ({"sort_by": "nonsense"}, {"sort_by": "fab_id", "sort_dir": "sideways"}, {"export_format": "xlsx"},
                {"export_format": "csv", "scope": "everything"}):
        with pytest.raises(HTTPException) as refused:
            _widget_options(**bad)
        assert refused.value.status_code == 400
    plain = _widget_options()
    assert plain.export is None and plain.order_by is None
    chosen = _widget_options(export_format="csv", scope="all", columns="fab_id,not_a_column,cnc_ln_ft")
    assert chosen.export == "all" and chosen.filename == "cnc-programming"
    assert chosen.skipped_columns == ["not_a_column"]


def test_install_to_schedule_columns_read_as_the_widget_shows_them():
    row = {**FAB, "shop_est_completion_date": "2026-01-08T23:30:00-06:00", "estimated_completion_date": "2026-02-01T08:00:00",
           "revenue": 1200.0, "gp": 0, "percentage_completion": 33.5, "shop_current_stage": "Edging",
           "fab_notes": [{"stage": "install_scheduling", "note": "Call before coming"}]}
    columns = "on_hold,shop_est_completion_date,fab_type,fab_id,total_sq_ft,revenue,gp,install_scheduling_notes,percent_complete,shop_status"
    cells, skipped = _cells("install_to_schedule", columns, row)
    assert skipped == []
    assert cells == ["Active", "Jan 08, 2026", "STANDARD", "15961", "42", "1200", "", "Call before coming", "33.5%", "Edging"]
    # No shop date: the date the plans end; neither: a dash.
    assert _cells("install_to_schedule", "shop_est_completion_date", {**row, "shop_est_completion_date": None})[0] == ["Feb 01, 2026"]
    blank, _ = _cells("install_to_schedule", "shop_est_completion_date,total_sq_ft,revenue,gp,percent_complete,shop_status", {"id": 1})
    assert blank == ["-", "-", "-", "-", "-", "-"]
    labels = export.FAB_EXPORT_LISTS["install_to_schedule"].columns
    assert [labels[c].label for c in ("shop_est_completion_date", "percent_complete", "install_scheduling_notes")] == [
        "Est Shop Date", "% COMPLETE", "Install Notes",
    ]


def test_slabsmith_columns_read_as_the_widget_shows_them():
    row = {**FAB, "slabsmith_session": {"status": "active", "user_name": "Sam Slab"},
           "slabsmith_data": {"drafter_name": "Sam Slab"},
           "fab_notes": [{"stage": "slab_smith_request", "note": "Match the veining"}]}
    cells, skipped = _cells("slabsmith", "on_hold,fab_type,fab_id,job_no,slabsmith_operator,total_sq_ft,timer_status,slabsmith_notes", row)
    assert skipped == []
    assert cells == ["Active", "STANDARD", "15961", "21076-A", "Sam Slab", "42", "Running (Sam Slab)", "Match the veining"]
    blank, _ = _cells("slabsmith", "slabsmith_operator,total_sq_ft,timer_status", {"id": 1, "slabsmith_data": None})
    assert blank == ["-", "-", "Not Started"]
    labels = export.FAB_EXPORT_LISTS["slabsmith"].columns
    assert [labels[c].label for c in ("slabsmith_operator", "timer_status", "slabsmith_notes")] == [
        "SlabSmith Drafter", "SlabSmith Status", "SlabSmith Notes",
    ]


def test_cost_of_stone_columns_read_as_the_queue_shows_them():
    row = {"fab_id": 15961, "fab_type": "standard", "job_number": "21076-A", "job_name": "Smith Kitchen",
           "account_name": "Smith Homes", "stone_type_name": "Quartz", "stone_color_name": "Calacatta",
           "stone_thickness_value": "3cm", "input_area": "Kitchen", "edge_name": "Eased",
           "total_sqft": 42.0, "revenue": 1200.5, "cost_of_stone": None}
    cells, skipped = _cells("cost_of_stone", "on_hold,fab_type,fab_id,job_no,fab_info,stone_cost,total_sq_ft,revenue", row)
    assert skipped == []
    assert cells == [
        "Active", "STANDARD", "15961", "21076-A",
        "Smith Homes - Smith Kitchen - Quartz - Calacatta - 3cm - Kitchen - Eased", "-", "42", "1200.5",
    ]
    blank, _ = _cells("cost_of_stone", "job_no,fab_info,stone_cost,total_sq_ft,revenue", {"fab_id": 1, "cost_of_stone": 12.345})
    assert blank == ["", "", "12.35", "0", "0"]
    assert export.FAB_EXPORT_LISTS["cost_of_stone"].columns["stone_cost"].label == "Cost Of Stone"
