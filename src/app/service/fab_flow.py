"""Where a FAB goes next, for steps that more than one router needs to agree on."""


def requires_final_programming(fab) -> bool:
    """False when the FAB was created with "No FP needed" or the cut list marked FP not needed."""
    return fab.final_programming_needed is not False and not fab.fp_not_needed


def stage_after_cut_list(fab) -> str:
    """The stage a FAB heads to once it's in the cut list: Final Programming, or straight to the Shop."""
    return "final_programming" if requires_final_programming(fab) else "shop"
