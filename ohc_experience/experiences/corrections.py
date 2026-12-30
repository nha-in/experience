"""What a staff correction does to a product's solution type and milestones."""

from . import legacy
from .definitions import readable_list
from .models import AuditEvent

#: The registration form's metadata key for changes the integrator has not seen.
UNSEEN = "staff_changes"


def _same(old, new):
    # Browsers post line breaks as CRLF; imported text holds bare LF.
    if isinstance(old, str) and isinstance(new, str):
        return old.splitlines() == new.splitlines()
    return old == new


def corrected_fields(form):
    """The labels of what staff changed on this valid form."""
    names = {
        name
        for name in form.changed_data
        if not _same(form.initial.get(name), form.cleaned_data.get(name))
    } | {name for name, removed in form.removed_file_ids.items() if removed}
    return [str(field.label) for name, field in form.fields.items() if name in names]


def _type_label(program, types, other):
    labels = [program.solution_types.get(key, key) for key in types]
    described = "other" in types and other not in {"", *legacy.IMPORTED_SOLUTION_NOTES}
    return ", ".join(labels) + (f" ({other})" if described else "")


def type_change(item, data):
    """The solution type's old and new wording, or None while it stays the same."""
    product = item.product
    old = item.selected_submission.data.get("solution_type_other", "")
    new = data["solution_type_other"]
    if set(data["solution_type"]) == set(product.solution_type) and (
        "other" not in product.solution_type or old == new
    ):
        return None
    program = product.definition
    return (
        _type_label(program, product.solution_type, old),
        _type_label(program, data["solution_type"], new),
    )


def keeps_milestones(item, data):
    return set(data["applied_milestones"]) == set(item.product.applied_milestones)


def _missing_needs(item, key, wanted):
    """The other tracks' milestones this one builds on that `wanted` lacks."""
    program = item.product.definition
    milestone = program.milestones[key]
    needs = program.milestone_predecessors(key, item.organisation)
    own = {k for track in program.tracks_with(key) for k in track.keys}
    if milestone.stands_alone or own.intersection(needs):
        return ""
    missing = [need for need in needs if need not in wanted]
    if not missing or (not milestone.requires_all and len(missing) < len(needs)):
        return ""
    return readable_list(
        (program.milestones[need].code for need in missing),
        conjunction="and" if milestone.requires_all else "or",
    )


def _why_kept(review, new_type):
    if not (review.pending or review.status == "approved"):
        return ""
    state = "under review" if review.pending else "approved"
    return f"{new_type} does not need it. It stays because it is {state}."


def planned(item, data):
    """The solution type and milestone changes these answers would make, or None."""
    product = item.product
    program = product.definition
    types = type_change(item, data)
    held = {
        milestone.key: milestone.application.review_item
        for milestone in product.milestones.filter(enabled=True).select_related(
            "application__review_item",
        )
    }
    # Imports can lack a prerequisite, which only a new choice has to put right.
    wanted = (
        set(held)
        if keeps_milestones(item, data)
        else program.milestone_keys(data["applied_milestones"], item.organisation)
    )
    unneeded = program.unneeded_milestones(data["solution_type"]) if types else set()
    added, removed, kept = [], [], []
    for key in program.ordered_milestones():
        review = held.get(key)
        if key not in wanted and not review:
            continue
        milestone = program.milestones[key]
        row = {"title": f"{milestone.code} - {milestone.name}", "review": review}
        if key not in wanted:
            needs = _missing_needs(item, key, wanted)
            row["why"] = f"Removed because it needs {needs}." if needs else ""
            removed.append(row)
        elif review:
            row["why"] = _why_kept(review, types[1]) if key in unneeded else ""
            kept.append(row)
        else:
            recorded = program.application_for(key).forms[0].auto_approve
            row["why"] = "NHA records this one. It is not reviewed." if recorded else ""
            added.append(row)
    if not (types or added or removed):
        return None
    details = []
    if not _same(product.name, data["name"]):
        details.append(f"New product name: {data['name']} (was {product.name}).")
    if not _same(product.description, data["description"]):
        details.append("New description.")
    lines = [
        *([f"Solution type changed from {types[0]} to {types[1]}."] if types else []),
        *(f"{row['title']} was removed." for row in removed),
        *(f"{row['title']} was added." for row in added),
        *details,
    ]
    return {
        "types": types,
        "added": added,
        "removed": removed,
        "kept": kept,
        "details": details,
        "work_changes": bool(added or removed),
        "summary": "\n".join(lines),
        # Posted back with the go-ahead, to prove this is the list staff read.
        "token": " ".join(lines),
    }


def unseen(product):
    """Staff changes the product's team has not acknowledged, oldest first."""
    registration = product.registration
    pks = registration.form.metadata.get(UNSEEN, []) if registration else []
    return AuditEvent.objects.filter(pk__in=pks).order_by("pk") if pks else []
