"""Workstations listed under their shop activity, for the Shop Plan calendar's workstation filter.

A machine's shop activity is its planning section (work_stations.planning_section_id), the same link
Shop Settings uses. Nothing here depends on record ids: activities are recognised by name.
"""
import re
from typing import Any, Iterable, List, Mapping, Optional

# AG's shop activities in the order of their "Shop Activities" sheet: (activity, filter heading, legacy names).
# Same order as SHOP_PLAN_RULES + HANDWORK_PLAN in routers/fabs.py (a test keeps the two in step).
SHOP_ACTIVITY_GROUPS = (
    ("CUT - WJ", "All Cut - WJ", ("WJ", "WATERJET")),
    ("CUT - SAW", "All Cut - Saw", ("CUT",)),
    ("EDGING", "All Edging", ()),
    ("CNC", "All CNC", ()),
    ("MITER", "All Miter", ()),
    ("HANDWORK", "All Handwork", ("HANDWORK/TOUCHUP", "TOUCHUP")),
)
OTHER_GROUP_KEY = "other"
OTHER_GROUP_LABEL = "Other"


def _name_key(name: Optional[str]) -> str:
    """Compare activity names by letters and digits only ("Cut - Saw" == "CUT-SAW"), like the shop plan rules."""
    return "".join(character for character in (name or "").upper() if character.isalnum())


def _natural_key(name: Optional[str]) -> list:
    """Sort "CNC 2" before "CNC 10", ignoring case."""
    return [
        (0, int(part), "") if part.isdigit() else (1, 0, part)
        for part in re.split(r"(\d+)", (name or "").strip().lower())
        if part
    ]


_KNOWN_ACTIVITIES = {
    _name_key(alias): position
    for position, (name, _label, legacy) in enumerate(SHOP_ACTIVITY_GROUPS)
    for alias in (name, *legacy)
}


def group_workstations_by_activity(
    workstations: Iterable[Any],
    sections_by_id: Mapping[int, Any],
) -> List[dict]:
    """Group workstations under shop activity headings.

    AG's six activities come first in their order, then any other shop activity by name, then "Other"
    for machines with no shop activity. Headings with no machines are left out.
    """
    groups: dict[str, dict] = {}

    for workstation in workstations:
        section = sections_by_id.get(workstation.planning_section_id)
        plan_name = (section.plan_name or "").strip() if section is not None else ""

        if not plan_name:
            key, label, activity_name, order = OTHER_GROUP_KEY, OTHER_GROUP_LABEL, None, (2, [])
        else:
            position = _KNOWN_ACTIVITIES.get(_name_key(plan_name))
            if position is not None:
                activity_name, label, _legacy = SHOP_ACTIVITY_GROUPS[position]
                order = (0, [(0, position, "")])
            else:
                activity_name, label = plan_name, f"All {plan_name}"
                order = (1, _natural_key(plan_name))
            key = f"activity-{_name_key(activity_name)}"

        group = groups.setdefault(key, {
            "key": key,
            "label": label,
            "activity_name": activity_name,
            "planning_section_ids": set(),
            "workstations": [],
            "_order": order,
        })
        if activity_name is not None:
            group["planning_section_ids"].add(section.id)
        group["workstations"].append({
            "id": workstation.id,
            "name": workstation.name,
            "is_active": bool(workstation.is_active),
            "planning_section_id": workstation.planning_section_id,
            "planning_section_name": plan_name or None,
        })

    ordered = sorted(groups.values(), key=lambda group: (group["_order"], group["key"]))
    for group in ordered:
        del group["_order"]
        group["planning_section_ids"] = sorted(group["planning_section_ids"])
        group["workstations"].sort(key=lambda item: (_natural_key(item["name"]), item["id"] or 0))
    return ordered
