import logging
from collections import defaultdict
from functools import partial
from uuid import uuid4

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Exists
from django.db.models import Max
from django.db.models import OuterRef
from django.db.models import Q
from django.utils import timezone
from django.utils.text import capfirst

from ohc_experience.experiences.definitions import Prerequisite
from ohc_experience.experiences.definitions import readable_list
from ohc_experience.experiences.models import ApplicationDependency
from ohc_experience.experiences.models import ApplicationFormUse
from ohc_experience.experiences.models import ApplicationInstance
from ohc_experience.experiences.models import FormRecord
from ohc_experience.experiences.models import FormReuseScope
from ohc_experience.experiences.models import FormSubmission
from ohc_experience.experiences.models import Product
from ohc_experience.experiences.services import clone_current_attachments
from ohc_experience.experiences.services import create_application
from ohc_experience.experiences.services import form_field_schema
from ohc_experience.experiences.services import store_uploads
from ohc_experience.experiences.services import submission_payload
from ohc_experience.experiences.services import synchronize_attachment_data
from ohc_experience.organisations.models import Organisation

from . import corrections
from .models import REVIEWER_ASSIGNED
from .models import REVIEWER_UNASSIGNED
from .models import AuditEvent
from .models import Milestone
from .models import Notification
from .models import ProductCredential
from .models import ReviewItem
from .models import ReviewQuery
from .notifications import notify_decision
from .notifications import notify_review
from .permissions import can_assign
from .permissions import can_correct_details
from .permissions import eligible_reviewer
from .permissions import require_decider
from .permissions import require_integrator
from .permissions import visible_reviews
from .registry import get_program
from .registry import registry
from .services import issue_outcome

logger = logging.getLogger(__name__)

MAX_REVIEW_TEXT = 10000
#: A note only has to be long enough to say something. The floor applies where
#: the note is required, which is where "ok" gets typed to get past the field.
MIN_REVIEW_TEXT = 10
SHORT_NOTE = f"Use at least {MIN_REVIEW_TEXT} characters."
#: Chosen when no listed reason fits. The reviewer then has to write the reason.
OTHER_REASON = "Other"
#: Taking a request back to edit was logged so until the action was named Edit.
#: Saved history keeps its words, so both mean the same event.
REQUEST_WITHDRAWN = "Request withdrawn"
REQUEST_OPENED_FOR_EDITING = "Opened for editing"
#: Logged with the version each submit saves; drafts are logged otherwise.
FORM_SUBMITTED = "Form submitted"
#: Decisions logged with the version they were taken on.
REVIEWER_DECISIONS = ("Approved", "Approved (prerequisites overridden)", "Rejected")
PENDING_STATUSES = (
    ReviewItem.Status.IN_REVIEW,
    ReviewItem.Status.QUERY,
)


def _notice(item, event, *, note="", reason="", questions=(), after_commit=False):  # noqa: PLR0913
    if after_commit:
        transaction.on_commit(
            partial(
                _notice,
                item,
                event,
                note=note,
                reason=reason,
                questions=questions,
            ),
        )
        return
    try:
        notify_review(item, event, note=note, reason=reason, questions=questions)
    except Exception:
        # Email must never break a workflow transition.
        logger.exception("Failed to email the %s notice for %s", event, item.reference)


def _announce(item, action, note, reason="", *, after_commit=False):
    """Only an approval leaves the review thread; a rejection keeps its subject."""
    if after_commit:
        transaction.on_commit(partial(_announce, item, action, note, reason))
        return
    if action != "approve":
        _notice(item, "rejected", note=note, reason=reason)
        return
    try:
        notify_decision(item, note)
    except Exception:
        logger.exception("Failed to email the approval for %s", item.reference)


def _lock_review(pk):
    item = ReviewItem.objects.only("organisation_id").get(pk=pk)
    # Product changes and milestone submissions share an eligibility lock.
    Organisation.objects.select_for_update().get(pk=item.organisation_id)
    return (
        ReviewItem.objects.select_for_update(of=("self",))
        .select_related(
            "selected_submission",
            "form",
            "organisation",
            "product",
            "application",
        )
        .get(pk=pk)
    )


def audit(*, actor, action, item=None, product=None, organisation=None, detail=None):  # noqa: PLR0913
    product = product or (item.product if item else None)
    organisation = organisation or (item.organisation if item else product.organisation)
    return AuditEvent.objects.create(
        actor=actor,
        action=action,
        item=item,
        product=product,
        organisation=organisation,
        detail=detail or {},
    )


def integrator_emails(organisation):
    return (
        organisation.memberships.filter(user__is_active=True)
        .values_list("user__email", flat=True)
        .distinct()
    )


def notify_integrators(organisation, subject, body):
    Notification.objects.bulk_create(
        [
            Notification(recipient=email, subject=subject, body=body)
            for email in integrator_emails(organisation)
        ],
    )


def notify_reviewers(item, subject, body):
    recipients = (
        [item.assignee.email]
        if item.assignee_id
        and visible_reviews(item.assignee).filter(pk=item.pk).exists()
        else list(
            get_user_model()
            .objects.filter(is_active=True, is_superuser=True)
            .values_list("email", flat=True),
        )
    )
    Notification.objects.bulk_create(
        [
            Notification(recipient=email, subject=subject, body=body)
            for email in recipients
        ],
    )


@transaction.atomic
def organisation_review(organisation, user):
    require_integrator(user, organisation)
    type(organisation).objects.select_for_update().get(pk=organisation.pk)
    program = get_program()
    definition = program.organisation_form
    record, _ = FormRecord.objects.get_or_create(
        organisation=organisation,
        reuse_scope=FormReuseScope.ORGANISATION,
        form_key=definition.key,
        defaults={
            "reference": f"FORM-{uuid4().hex[:16].upper()}",
            "name": definition.name,
            "created_by": user,
            "metadata": {"program": program.key},
        },
    )
    item, _ = ReviewItem.objects.get_or_create(
        organisation=organisation,
        kind=ReviewItem.Kind.ORGANISATION,
        defaults={"form": record},
    )
    return item


def build_form(item, *, data=None, files=None, draft=False, correcting=False):
    submission = item.selected_submission
    inherited = bool(
        submission
        and item.definition.allow_reuse
        and getattr(item.application, "milestone", None)
        and _fresh_evidence_target(item),
    )
    if inherited:
        source_milestone = getattr(submission.origin_application, "milestone", None)
        if (
            not source_milestone
            or source_milestone.key not in _evidence_track_keys(item)
            or submission.origin_application.product_id != item.product_id
        ):
            # Application creation can pin a product-wide form's last revision.
            # That pin is still the concurrency token, not permission to copy
            # another category's answers or functional-testing documents.
            submission = None
    existing = defaultdict(list)
    if submission:
        for attachment in submission.attachments.filter(is_current=True):
            existing[attachment.field_key].append(attachment)
    initial = dict(submission.data) if submission else {}
    if not submission:
        initial.update(item.definition.initial_data(item))
    if inherited and data is None:
        # Shared documents do not imply shared testing dates for a new milestone.
        initial.pop("start_date", None)
        initial.pop("end_date", None)
    form_class = item.definition.form_class
    for key, field in form_class.base_fields.items():
        if isinstance(field, forms.FileField):
            initial.pop(key, None)
    form = form_class(
        data=data,
        files=files,
        initial=initial,
        existing_files=dict(existing),
        draft=draft,
        **item.definition.form_kwargs(item),
        **(item.definition.correction_kwargs if correcting else {}),
    )
    form.schema_version = item.definition.schema_version
    return form


def _record_correction(item, actor, form, before, reason):
    """A staff correction leaves the request's decision as it was.

    It is not a submission: `earlier_queries` counts those, and a reviewer's
    open queries must survive it.
    """
    changes = form.planned_changes
    detail = {
        "submission_id": item.selected_submission_id,
        "before": before,
        "after": item.selected_submission.data,
    }
    if not changes:
        note = f"Changed: {', '.join(form.corrected_fields)}."
        audit(
            actor=actor,
            action="Details corrected",
            item=item,
            detail=detail | {"note": note},
        )
        return
    event = audit(
        actor=actor,
        action="Solution type or milestones changed",
        item=item,
        detail=detail | {"reason": reason, "note": changes["summary"]},
    )
    item.form.metadata.setdefault(corrections.UNSEEN, []).append(event.pk)
    item.form.save(update_fields=["metadata", "updated_at"])
    _notice(
        item,
        "corrected",
        note=changes["summary"],
        reason=reason,
        after_commit=True,
    )


@transaction.atomic
def acknowledge_corrections(product, actor, seen):
    """Clear the staff changes this member was shown, for the whole team."""
    require_integrator(actor, product.organisation)
    item = _lock_review(product.registration.pk)
    unseen = item.form.metadata.get(corrections.UNSEEN, [])
    kept = [pk for pk in unseen if str(pk) not in seen]
    if kept == unseen:
        return
    item.form.metadata[corrections.UNSEEN] = kept
    item.form.save(update_fields=["metadata", "updated_at"])
    audit(actor=actor, action="NHA changes acknowledged", item=item)


def _complete_submission(item, actor, *, defer_notifications=False):
    resubmitting = item.submitted_at is not None
    updating = item.status == ReviewItem.Status.APPROVED
    item.resubmission_count += int(resubmitting)
    item.submitted_at = timezone.now()
    if item.definition.auto_approve and not pending_prerequisites(item):
        _auto_approve(item, actor, defer_notifications=defer_notifications)
        action = "Record updated" if updating else "Recorded"
    else:
        _request_review(item, defer_notifications=defer_notifications)
        action = "Resubmitted for review" if resubmitting else "Requested review"
    audit(actor=actor, action=action, item=item)


def _request_review(item, *, defer_notifications=False):
    item.status = ReviewItem.Status.IN_REVIEW
    item.decided_at = None
    item.decided_by = None
    item.decision_note = ""
    item.decision_reason = ""
    _set_application_status(item, "under_review")
    _notice(item, "received", after_commit=defer_notifications)


def _snapshot(item, form, actor, *, completed, correction=False):
    record = FormRecord.objects.select_for_update().get(pk=item.form_id)
    old = item.selected_submission
    data, uploads, multiple = submission_payload(form, old.data if old else {})
    record.submissions.filter(is_current=True).update(
        is_current=False,
        updated_at=timezone.now(),
    )
    # A new application gets a new occurrence; edits remain revisions of its pin.
    if old and old.origin_application_id == item.application_id:
        number = old.submission_number
        revision = (
            record.submissions.filter(submission_number=number).aggregate(
                value=Max("revision"),
            )["value"]
            + 1
        )
    else:
        number = (
            record.submissions.aggregate(value=Max("submission_number"))["value"] or 0
        ) + 1
        revision = 1
    snapshot = FormSubmission.objects.create(
        form=record,
        form_key=record.form_key,
        origin_application=item.application,
        data=data,
        field_schema=form_field_schema(form),
        schema_version=form.schema_version,
        metadata={"complete": completed}
        | ({"corrected_by": actor.display_name} if correction else {}),
        valid_until=item.definition.snapshot_valid_until(form),
        status="completed" if completed else "needs_changes",
        submission_number=number,
        revision=revision,
        # The applicant stays the contact for emails, exports and review pages.
        submitted_by=old.submitted_by if correction else actor,
    )
    clone_current_attachments(source=old, destination=snapshot, form=form)
    store_uploads(
        submission=snapshot,
        uploads=uploads,
        multiple_upload_fields=multiple,
        stored_data=data,
        user=actor,
    )
    synchronize_attachment_data(submission=snapshot, form=form, stored_data=data)
    snapshot.data = data
    snapshot.save(update_fields=["data", "updated_at"])
    item.selected_submission = snapshot
    if item.application_id:
        ApplicationFormUse.objects.filter(
            application=item.application,
            form=record,
        ).update(selected_submission=snapshot, updated_at=timezone.now())
    if correction:
        return snapshot
    audit(
        actor=actor,
        action=FORM_SUBMITTED if completed else "Draft saved",
        item=item,
        detail={
            "submission_id": snapshot.pk,
            "before": old.data if old else {},
            "after": data,
        },
    )
    return snapshot


REGISTRATION_REJECTED = (
    "{title} cannot be submitted: this product's registration was rejected. "
    "Raise a support ticket to have it looked at again."
)


def registration_rejected(product):
    """A rejected registration locks the product's milestones while it stands."""
    registration = product.registration if product else None
    return bool(registration and rejected_for_good(registration))


def milestone_unavailable(item):
    milestone = (
        getattr(item.application, "milestone", None) if item.application_id else None
    )
    if milestone and not milestone.enabled:
        return "This milestone is not applied for. Edit the product to add it."
    if registration_rejected(item.product):
        return REGISTRATION_REJECTED.format(title=item.application.title)
    unsubmitted = unsubmitted_prerequisites(item)
    if unsubmitted:
        names = readable_list(review.title for review in unsubmitted)
        verb = "is" if len(unsubmitted) == 1 else "are"
        submitted = "resubmitted" if all_resubmissions(unsubmitted) else "submitted"
        return f"{item.application.title} opens once {names} {verb} {submitted}."
    return ""


def callback_missing(item):
    """This milestone's flows call back and no URL is saved."""
    if not item.application.milestone.definition.needs_callback:
        return False
    credential = ProductCredential.objects.filter(product=item.product).first()
    return credential is not None and not credential.callback_url


def _prerequisite_applications(application):
    """Everything an application builds on, directly or not, earliest first."""
    ordered, seen = [], {application.pk}

    def visit(current):
        for dependency in current.dependencies.select_related(
            "review_item",
            "milestone",
        ).order_by("pk"):
            if dependency.pk not in seen:
                seen.add(dependency.pk)
                visit(dependency)
                ordered.append(dependency)

    visit(application)
    return ordered


def _dependant_applications(application):
    """Everything built on an application, directly or not, earliest first."""
    ordered, seen = [], {application.pk}

    def visit(current):
        for dependant in current.dependent_applications.select_related(
            "review_item",
        ).order_by("pk"):
            if dependant.pk not in seen:
                seen.add(dependant.pk)
                ordered.append(dependant)
                visit(dependant)

    visit(application)
    return ordered


def _reviews(applications):
    return [
        review
        for review in (
            getattr(application, "review_item", None) for application in applications
        )
        if review
    ]


def unsubmitted_prerequisites(item):
    """Reviews this one builds on that were never submitted, were withdrawn, or
    were rejected and not resubmitted.

    A form opens once everything before it is submitted, so a chain is worked
    through in order.
    """
    if not item.application_id:
        return []
    return [
        review
        for review in _reviews(_prerequisite_applications(item.application))
        if review.status in {ReviewItem.Status.DRAFT, ReviewItem.Status.REJECTED}
    ]


def all_resubmissions(reviews):
    """Whether each review was submitted before, after a rejection or an edit,
    and so is resubmitted, not submitted."""
    return bool(reviews) and all(review.submitted_at for review in reviews)


def pending_dependants(item):
    """Open reviews built on this one, directly or not, earliest first.

    None of them can be decided before this review is approved, and it cannot be
    withdrawn while they wait on it.
    """
    if not item.application_id:
        return []
    return [
        review
        for review in _reviews(_dependant_applications(item.application))
        if review.pending
    ]


def pending_prerequisites(item):
    """What must be approved before this review can be decided.

    A decision keeps the order: the program's own prerequisites, such as a
    verified organisation, then every unapproved application this one builds
    on, earliest first. `waiting_reviews` is the same test as a filter.
    """
    pending = list(item.definition.pending_prerequisites(item))
    if item.application_id:
        pending.extend(
            Prerequisite(application.title, getattr(application, "review_item", None))
            for application in _prerequisite_applications(item.application)
            if application.status
            not in registry.get(application.application_type).success_statuses
        )
    return pending


def override_blockers(item):
    """What still holds an auto-approved item back even when a reviewer overrides it.

    Overriding waives only the one prerequisite this program lets a reviewer
    skip: the milestones an auto-approved item builds on. Organisation
    verification, and anything else the form itself requires, is not skipped.
    """
    return list(item.definition.pending_prerequisites(item))


def overridden_prerequisites(item):
    """What approving an auto-recorded item early waives, or nothing at all.

    Empty when the approval skips nothing, so a decision that happens to land
    on a recorded item is a plain approval rather than an override.
    """
    if not item.definition.auto_approve or override_blockers(item):
        return []
    return pending_prerequisites(item)


def waiting_reviews(settled_with=None):
    """Open reviews that cannot be decided yet: `pending_prerequisites` as a filter.

    The queue sorts ready reviews from waiting ones in the database. A join per
    level reaches as far back as the longest chain in any catalog, since
    dependencies only ever follow a catalog's predecessors. A prerequisite whose
    review is in `settled_with` is decided in the same batch, so it holds
    nothing.
    """
    unsettled = Q(pk__in=[])
    for definition in registry.all():
        unsettled |= Q(application_type=definition.key) & ~Q(
            status__in=definition.success_statuses,
        )
    held = Q(pk__in=[])
    for form in registry.forms():
        due = form.prerequisites_due()
        if due is not None:
            held |= Q(form__form_key=form.key) & due
    depth = max((program.longest_chain() for program in registry.programs()), default=0)
    for level in range(1, depth + 1):
        lookup = "__".join(["dependent_applications"] * level)
        prerequisites = ApplicationInstance.objects.filter(
            unsettled,
            **{lookup: OuterRef("application")},
        )
        if settled_with is not None:
            prerequisites = prerequisites.exclude(review_item__in=settled_with)
        held |= Exists(prerequisites)
    return Q(status__in=PENDING_STATUSES) & held


def actionable_reviews():
    """Reviews a reviewer can decide now: under review, and held by nothing."""
    return Q(status=ReviewItem.Status.IN_REVIEW) & ~waiting_reviews()


def prerequisite_names(prerequisites):
    """ "M1 is" / "M1 and organisation verification are"."""
    verb = "is" if len(prerequisites) == 1 else "are"
    return f"{readable_list(item.name for item in prerequisites)} {verb}"


def withdrawn_hold(item, prerequisites):
    """Why `item` waits on the integrator, or "" when nothing was withdrawn.

    A withdrawn prerequisite is not waiting on a reviewer, so the hold must not
    ask one to approve it.
    """
    withdrawn = [
        prerequisite for prerequisite in prerequisites if prerequisite.withdrawn
    ]
    if not withdrawn:
        return ""
    outcome = (
        "This request is recorded automatically"
        if item.definition.auto_approve
        else "Approve or reject this request"
    )
    names = capfirst(readable_list(prerequisite.name for prerequisite in withdrawn))
    if len(withdrawn) == 1:
        return (
            f"{names} is being edited by the integrator. "
            f"{outcome} once it is resubmitted and approved."
        )
    return (
        f"{names} are being edited by the integrator. "
        f"{outcome} once they are resubmitted and approved."
    )


def withdrawn_at(item):
    """When the integrator last took this request back to edit, if they did."""
    return (
        item.history.filter(action__in=[REQUEST_WITHDRAWN, REQUEST_OPENED_FOR_EDITING])
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )


def earlier_queries(item):
    """The queries a reviewer left unresolved on the version taken back to edit.

    A query stays with the version it was asked of, and every save makes a new
    version, so once the integrator takes a request back its queries are no
    longer live. They still say what to look at: on the form while it is
    edited, and on the version that replaces it until a reviewer decides that.
    Only the version just before counts: once a reviewer has had the version
    that replaced theirs, a later resubmission does not bring its queries back.
    """
    if not (item.editable or item.pending):
        return []
    submitted = list(
        item.history.filter(action=FORM_SUBMITTED)
        .order_by("-created_at", "-pk")
        .values_list("detail__submission_id", flat=True)[:2],
    )
    if item.pending:
        # The newest is the version under review, which answers the one before.
        if submitted[:1] != [item.selected_submission_id]:
            return []
        submitted = submitted[1:]
    if not submitted:
        return []
    return list(
        item.queries.filter(submission_id=submitted[0])
        .exclude(status="resolved")
        .select_related("submission", "raised_by"),
    )


def reviewed_submission(item):
    """The version a reviewer last acted on, by a decision or a query.

    Versions saved after it never reached a reviewer, so the version under
    review is compared with this one.
    """
    marks = [
        mark
        for mark in (
            item.history.filter(
                action__in=REVIEWER_DECISIONS,
                detail__has_key="submission_id",
            )
            .order_by("-created_at", "-pk")
            .values_list("created_at", "detail__submission_id")
            .first(),
            item.queries.order_by("-raised_at", "-pk")
            .values_list("raised_at", "submission_id")
            .first(),
        )
        if mark
    ]
    if not marks:
        return None
    return FormSubmission.objects.filter(pk=max(marks)[1]).first()


def rejected_for_good(item):
    """Whether this request was rejected and editing cannot put it right."""
    return item.status == ReviewItem.Status.REJECTED and not (
        item.definition.allow_rejected_updates
    )


def edit_blocked_reason(item):
    """Why this request cannot be edited, in the words its screens show."""
    if rejected_for_good(item):
        return (
            f"{item.definition.name} was rejected and cannot be edited. "
            "Raise a support ticket to have it looked at again."
        )
    return ""


def can_edit_review(item):
    if item.status == ReviewItem.Status.REJECTED:
        return item.definition.allow_rejected_updates
    return item.editable or (
        item.status == ReviewItem.Status.APPROVED
        and item.definition.allow_approved_updates
    )


def _set_application_status(item, status):
    if item.application_id:
        item.application.status = status
        item.application.submitted_at = item.submitted_at
        item.application.decided_at = item.decided_at
        item.application.decided_by = item.decided_by
        item.application.save(
            update_fields=[
                "status",
                "submitted_at",
                "decided_at",
                "decided_by",
                "updated_at",
            ],
        )


def project_product(item, actor, *, product_values, solution_type, selections):
    product = item.product
    Product.objects.select_for_update().get(pk=product.pk)
    program = product.definition
    new_keys = program.milestone_keys(selections, item.organisation)
    approved = set(
        product.milestones.filter(application__status="approved").values_list(
            "key",
            flat=True,
        ),
    )
    required_selections = {
        value
        for value in product.applied_milestones
        if value.split(":", 1)[1] in approved
    }
    if not required_selections.issubset(selections):
        msg = "Approved milestones cannot be removed from the product."
        raise ValidationError(msg)
    removed_under_review = [
        program.milestones[key].code
        for key in product.milestones.filter(
            application__review_item__status__in=PENDING_STATUSES,
        )
        .exclude(key__in=new_keys)
        .values_list("key", flat=True)
    ]
    if removed_under_review:
        msg = (
            f"{readable_list(removed_under_review)} "
            f"{'is' if len(removed_under_review) == 1 else 'are'} under review. "
            "Edit the request before removing the milestone."
        )
        raise ValidationError(msg)
    for key, value in product_values.items():
        setattr(product, key, value)
    product.solution_type = solution_type
    product.applied_milestones = selections
    product.save(
        update_fields=[
            "name",
            "description",
            "solution_type",
            "applied_milestones",
            "updated_at",
        ],
    )
    product.milestones.exclude(key__in=new_keys).update(enabled=False)
    returning = set(
        product.milestones.filter(key__in=new_keys, enabled=False).values_list(
            "key",
            flat=True,
        ),
    )
    for key in program.ordered_milestones():
        if key not in new_keys:
            continue
        milestone = product.milestones.filter(key=key).first()
        if milestone:
            milestone.enabled = True
            milestone.save(update_fields=["enabled"])
            continue
        definition = program.milestones[key]
        dependencies = list(
            product.milestones.filter(
                key__in=program.milestone_predecessors(key, item.organisation),
            ).values_list("application_id", flat=True),
        )
        application = create_application(
            application_type=program.application_for(key).key,
            product=product,
            user=actor,
        )
        application.title = f"{definition.code} - {definition.name}"
        application.metadata["milestone"] = key
        application.save()
        for dependency_id in dependencies:
            ApplicationDependency.objects.create(
                application=application,
                depends_on_id=dependency_id,
            )
        Milestone.objects.create(product=product, key=key, application=application)
        use = application.form_uses.get()
        ReviewItem.objects.create(
            kind=ReviewItem.Kind.APPLICATION,
            organisation=item.organisation,
            product=product,
            application=application,
            form=use.form,
            selected_submission=use.selected_submission,
        )
        audit(
            actor=actor,
            action=f"Milestone added: {definition.name}",
            item=item,
            detail={"milestone": key},
        )
    _relink_dependants(product, program, item.organisation, returning)


def _relink_dependants(product, program, organisation, returning):
    """Point milestones waiting on one just removed at what replaced it.

    UHI builds on M1 or P1, so it would stay locked behind M1 on a move to PHR.
    One in `returning` was removed earlier and is waited on again.
    """
    enabled = product.milestones.filter(enabled=True)
    stale = ApplicationDependency.objects.filter(
        application__milestone__in=enabled,
        depends_on__milestone__enabled=False,
    )
    waiting = set(
        enabled.filter(application__dependency_links__in=stale).values_list(
            "key",
            flat=True,
        ),
    )
    for milestone in enabled.exclude(application__status="approved"):
        needs = set(program.milestone_predecessors(milestone.key, organisation))
        if milestone.key not in waiting:
            needs &= returning
        for replacement in enabled.filter(key__in=needs):
            ApplicationDependency.objects.get_or_create(
                application=milestone.application,
                depends_on=replacement.application,
            )
    stale.delete()


def _require_editable_submission(item, *, submit):
    if not can_edit_review(item):
        msg = "Use Edit on this request before changing the submitted form."
        raise ValidationError(msg)
    if (
        item.status == ReviewItem.Status.APPROVED
        and item.definition.auto_approve
        and not submit
    ):
        msg = "Submit your updated answers to keep participation recorded."
        raise ValidationError(msg)


def _save_correction(item, actor, form, reason, confirmed):
    """Save what staff changed. False while a planned change needs confirming."""
    form.corrected_fields = corrections.corrected_fields(form)
    form.planned_changes = changes = (
        corrections.planned(item, form.cleaned_data)
        if item.kind == ReviewItem.Kind.PRODUCT
        else None
    )
    if changes and not (reason and confirmed == changes["token"]):
        return False
    if not (changes or form.corrected_fields):
        return True
    before = item.selected_submission.data
    item.definition.on_submit(item, form.cleaned_data, actor)
    _snapshot(item, form, actor, completed=True, correction=True)
    _record_correction(item, actor, form, before, reason)
    item.save()
    if changes:
        _record_released(item.organisation, defer_notifications=True)
    return True


@transaction.atomic
def save_review_form(  # noqa: PLR0913
    item,
    actor,
    *,
    data,
    files=None,
    submit=False,
    expected_revision=None,
    correction_reason="",
    confirmed="",
):
    """Save this form. Returns the item, the form and whether it was saved.

    A staff change to the solution type or milestones saves only with a reason
    and the token of the list they confirmed. After a staff save the form says
    what it did: that list as `planned_changes`, and the `corrected_fields`.
    """
    item = _lock_review(item.pk)
    correcting = can_correct_details(actor, item)
    if not correcting:
        require_integrator(actor, item.organisation)
    _require_editable_submission(item, submit=submit)
    if expected_revision is not None and str(item.selected_submission_id or "") != str(
        expected_revision,
    ):
        msg = "A teammate updated this form. Reload the page before saving."
        raise ValidationError(
            msg,
        )
    reason = milestone_unavailable(item)
    if reason:
        raise ValidationError(reason)
    if submit:
        reason = item.definition.submission_block_reason(item)
        if reason:
            raise ValidationError(reason)
    form = build_form(
        item,
        data=data,
        files=files,
        draft=not submit,
        correcting=correcting,
    )
    if not form.is_valid():
        return item, form, False
    if not correcting:
        _save_valid_review_form(item, actor, form, submit=submit)
        return item, form, True
    saved = _save_correction(item, actor, form, correction_reason, confirmed)
    return item, form, saved


def _save_valid_review_form(item, actor, form, *, submit, defer_notifications=False):
    if submit:
        item.definition.on_submit(item, form.cleaned_data, actor)
    _snapshot(item, form, actor, completed=submit)
    if submit:
        _complete_submission(item, actor, defer_notifications=defer_notifications)
    else:
        if item.status != ReviewItem.Status.REJECTED:
            item.status = ReviewItem.Status.DRAFT
        _set_application_status(item, "draft")
    item.save()
    if item.status == ReviewItem.Status.APPROVED:
        _record_released(item.organisation, defer_notifications=defer_notifications)


def _fresh_evidence_target(item):
    """A new request may inherit a source pin, but must not contain its own work."""
    return (
        item.status == ReviewItem.Status.DRAFT
        and not item.submitted_at
        and (
            not item.selected_submission_id
            or item.selected_submission.origin_application_id != item.application_id
        )
    )


def _evidence_track_keys(item):
    """The milestones the program lets share this milestone's evidence."""
    milestone = getattr(item.application, "milestone", None)
    if not milestone:
        return set()
    return item.program.evidence_keys(milestone.key)


def submission_choices(item, page_keys):
    """Milestones one submission of this evidence can also cover, and their state."""
    if not item.definition.allow_reuse or not item.product_id or not item.editable:
        return []
    members = [
        candidate
        for candidate in ReviewItem.objects.filter(
            product_id=item.product_id,
            form_id=item.form_id,
            status=ReviewItem.Status.DRAFT,
            application__milestone__enabled=True,
            application__milestone__key__in=set(page_keys) & _evidence_track_keys(item),
        )
        .exclude(pk=item.pk)
        .select_related("selected_submission", "form", "application__milestone")
        .order_by("pk")
        if candidate.definition.allow_reuse
        and candidate.definition.schema_version == item.definition.schema_version
    ]
    for candidate in members:
        candidate.submission_blocked = candidate.definition.submission_block_reason(
            candidate,
        )
    joinable = _joinable(item, members)
    for candidate in members:
        if candidate.pk not in joinable and not candidate.submission_blocked:
            candidate.submission_blocked = _prerequisites_left_behind(
                item,
                candidate,
                joinable,
            )
    return members


def _joinable(item, members):
    """Members whose own prerequisites can join too, so the batch stays in order."""
    candidates = [
        candidate for candidate in members if not candidate.submission_blocked
    ]
    while True:
        selected = {item.pk, *(candidate.pk for candidate in candidates)}
        possible = [
            candidate
            for candidate in candidates
            if all(
                prerequisite.pk in selected
                for prerequisite in unsubmitted_prerequisites(candidate)
            )
        ]
        if len(possible) == len(candidates):
            return {candidate.pk for candidate in possible}
        candidates = possible


def _prerequisites_left_behind(item, candidate, joinable):
    """What this milestone waits on, when the batch cannot carry it."""
    names = readable_list(
        review.application.milestone.definition.code
        for review in unsubmitted_prerequisites(candidate)
        if review.pk != item.pk and review.pk not in joinable
    )
    return f"Submit {names} first." if names else ""


def submission_targets(item, page_keys):
    """The milestones this submission may be sent for, beside the one shown."""
    return [
        candidate
        for candidate in submission_choices(item, page_keys)
        if not candidate.submission_blocked
    ]


def _evidence_form(item, source, *, data, files=None, draft=False):
    """Validate another request using the displayed evidence, without changing pins."""
    original = item.selected_submission
    item.selected_submission = source
    try:
        return build_form(item, data=data, files=files, draft=draft)
    finally:
        item.selected_submission = original


def _require_evidence_revision(item, expected_revision):
    if str(item.selected_submission_id or "") != str(expected_revision or ""):
        msg = "A teammate updated this form. Reload the page before submitting."
        raise ValidationError(msg)


def _submission_batch(item, additional_revisions, page_keys):
    try:
        revisions = {int(pk): revision for pk, revision in additional_revisions.items()}
    except (AttributeError, TypeError, ValueError) as error:
        msg = "Choose valid additional milestones. Reload the page before submitting."
        raise ValidationError(msg) from error
    eligible = {candidate.pk for candidate in submission_targets(item, page_keys)}
    if len(revisions) != len(additional_revisions) or not set(revisions) <= eligible:
        msg = "An additional milestone changed. Reload the page."
        raise ValidationError(msg)
    additional = list(
        ReviewItem.objects.select_for_update(of=("self",))
        .filter(pk__in=revisions)
        .select_related(
            "selected_submission",
            "form",
            "organisation",
            "product",
            "application",
        )
        .order_by("pk"),
    )
    for candidate in additional:
        _require_evidence_revision(candidate, revisions[candidate.pk])
    selected = {item.pk, *revisions}
    for candidate in [item, *additional]:
        if any(
            prerequisite.pk not in selected
            for prerequisite in unsubmitted_prerequisites(candidate)
        ):
            raise ValidationError(milestone_unavailable(candidate))
        milestone = getattr(candidate.application, "milestone", None)
        if milestone and not milestone.enabled:
            raise ValidationError(milestone_unavailable(candidate))
        reason = candidate.definition.submission_block_reason(candidate)
        if reason:
            raise ValidationError(reason)
    return [item, *additional]


def _use_uploaded_evidence(form, source):
    """Upload once; every selected milestone gets independent attachment rows."""
    existing = defaultdict(list)
    for attachment in source.attachments.filter(is_current=True):
        existing[attachment.field_key].append(attachment)
    form.existing_files = dict(existing)
    for key, field in form.fields.items():
        if isinstance(field, forms.FileField):
            form.cleaned_data[key] = None
            form.removed_file_ids[key] = set()


@transaction.atomic
def save_review_forms(  # noqa: PLR0913
    item,
    actor,
    *,
    data,
    files=None,
    expected_revision=None,
    additional_revisions=None,
    page_keys,
):
    """Submit the displayed evidence for the milestones chosen beside it."""
    item = _lock_review(item.pk)
    require_integrator(actor, item.organisation)
    _require_editable_submission(item, submit=True)
    _require_evidence_revision(item, expected_revision)
    items = _submission_batch(item, additional_revisions or {}, page_keys)
    evidence = item.selected_submission
    form = build_form(item, data=data, files=files)
    valid = form.is_valid()
    form.additional_forms = {}
    validated = {item.pk: form}
    for candidate in items[1:]:
        candidate_data = data.copy()
        for field in ("start_date", "end_date"):
            candidate_data[field] = data.get(f"milestone_{candidate.pk}_{field}", "")
        candidate_form = _evidence_form(
            candidate,
            evidence,
            data=candidate_data,
            files=files,
        )
        form.additional_forms[candidate.pk] = candidate_form
        if not candidate_form.is_valid():
            valid = False
            for errors in candidate_form.errors.values():
                for error in errors:
                    form.add_error(None, f"{candidate.title}: {error}")
        validated[candidate.pk] = candidate_form
    if not valid:
        return item, form, False
    source = None
    while items:
        ready = next(
            (
                candidate
                for candidate in items
                if not unsubmitted_prerequisites(candidate)
            ),
            None,
        )
        if ready is None:
            raise ValidationError(milestone_unavailable(items[0]))
        ready_form = validated[ready.pk]
        if source:
            _use_uploaded_evidence(ready_form, source)
        _save_valid_review_form(
            ready,
            actor,
            ready_form,
            submit=True,
            defer_notifications=True,
        )
        source = source or ready.selected_submission
        items.remove(ready)
    return item, form, True


@transaction.atomic
def certification_review(product, actor):
    """Continue an open certification request, or begin a new review cycle."""
    require_integrator(actor, product.organisation)
    Organisation.objects.select_for_update().get(pk=product.organisation_id)
    definition = product.definition.applications.certification
    if definition is None:
        msg = "This program does not offer product certification reviews."
        raise ValidationError(msg)
    existing = (
        product.review_items.filter(application__application_type=definition.key)
        .exclude(status=ReviewItem.Status.APPROVED)
        .order_by("-created_at", "-pk")
        .first()
    )
    if existing:
        return existing
    application = create_application(
        application_type=definition.key,
        product=product,
        user=actor,
    )
    use = application.form_uses.get()
    # Renewals share their form identity, but start with fresh evidence. Never
    # turn the previous certificate into a newly submitted renewal by default.
    use.selected_submission = None
    use.save(update_fields=["selected_submission", "updated_at"])
    item = ReviewItem.objects.create(
        kind=ReviewItem.Kind.APPLICATION,
        organisation=product.organisation,
        product=product,
        application=application,
        form=use.form,
    )
    audit(actor=actor, action="Certification review started", item=item)
    return item


@transaction.atomic
def register_product(organisation, actor, *, data, program=None):
    require_integrator(actor, organisation)
    organisation = Organisation.objects.select_for_update().get(pk=organisation.pk)
    program = program or get_program()
    definition = program.applications.product
    form = definition.forms[0].form_class(
        data=data,
        **program.product_form_kwargs(organisation),
    )
    if not form.is_valid():
        return None, form
    limit = settings.EXPERIENCE_MAX_PRODUCTS_PER_ORGANISATION
    if organisation.products.count() >= limit:
        form.add_error(
            None,
            f"An organisation can register up to {limit} products. "
            "Raise a support ticket if you need more.",
        )
        return None, form
    product = Product.objects.create(
        organisation=organisation,
        experience_type=program.key,
        created_by=actor,
        **program.product_values(form.cleaned_data),
    )
    application = create_application(
        application_type=definition.key,
        product=product,
        user=actor,
    )
    use = application.form_uses.get(form_key=definition.forms[0].key)
    item = ReviewItem.objects.create(
        kind=ReviewItem.Kind.PRODUCT,
        organisation=organisation,
        product=product,
        application=application,
        form=use.form,
    )
    save_review_form(item, actor, data=data, submit=True)
    program.on_product_created(product, actor)
    # Recording the registration stamped registered_at on the row.
    product.refresh_from_db()
    return product, form


@transaction.atomic
def withdraw(item, actor):
    item = _lock_review(item.pk)
    require_integrator(actor, item.organisation)
    if not item.pending:
        msg = "Only a request under review can be opened for editing."
        raise ValidationError(msg)
    dependants = pending_dependants(item)
    if dependants:
        # Latest first, the order they can be taken back in.
        names = readable_list(review.title for review in reversed(dependants))
        builds = "It builds" if len(dependants) == 1 else "They build"
        msg = f"Edit {names} first. {builds} on this request."
        raise ValidationError(msg)
    item.status = ReviewItem.Status.DRAFT
    item.save(update_fields=["status"])
    _set_application_status(item, "draft")
    item.definition.on_withdraw(item, actor)
    audit(actor=actor, action=REQUEST_OPENED_FOR_EDITING, item=item)
    _notice(item, "withdrawn")


@transaction.atomic
def reuse_evidence(item, actor):
    item = _lock_review(item.pk)
    require_integrator(actor, item.organisation)
    if (
        not item.definition.allow_reuse
        or not item.editable
        or milestone_unavailable(item)
    ):
        msg = "Evidence cannot be reused in this state."
        raise ValidationError(msg)
    source = (
        item.form.submissions.filter(
            status="completed",
            schema_version=item.definition.form_class.schema_version,
        )
        .exclude(pk=item.selected_submission_id)
        .order_by("-submitted_at")
        .first()
    )
    if not source:
        msg = "No completed evidence is available for this product yet."
        raise ValidationError(
            msg,
        )
    item.selected_submission = source
    item.save(update_fields=["selected_submission"])
    ApplicationFormUse.objects.filter(
        application=item.application,
        form=item.form,
    ).update(selected_submission=source, updated_at=timezone.now())
    audit(
        actor=actor,
        action="Reused product evidence",
        item=item,
        detail={"submission_id": source.pk},
    )


@transaction.atomic
def assign_review(item, actor, assignee):
    if not can_assign(actor, item):
        msg = "Assigning a reviewer needs approve access to this request."
        raise PermissionDenied(msg)
    item = _lock_review(item.pk)
    if assignee and not eligible_reviewer(assignee, item):
        msg = "Choose an active reviewer with write or approve access to this category."
        raise ValidationError(msg)
    before = item.assignee_id
    item.assignee = assignee
    item.save(update_fields=["assignee"])
    audit(
        actor=actor,
        action=REVIEWER_ASSIGNED if assignee else REVIEWER_UNASSIGNED,
        item=item,
        detail={"before": before, "after": getattr(assignee, "pk", None)},
    )
    if assignee:
        _notice(item, "assigned")


def _approve_subject(item, actor):
    for outcome in item.definition.on_approve(item, actor):
        issue_outcome(application=item.application, actor=actor, outcome=outcome)


def _require_settled_queries(item):
    """A query on this submission holds its decision, either way, until resolved."""
    if (
        item.queries.filter(submission=item.selected_submission)
        .exclude(status="resolved")
        .exists()
    ):
        msg = "Resolve all queries on this submission before deciding."
        raise ValidationError(msg)


def _validate_approval(item, *, settling_reviews=()):
    reason = item.definition.approval_block_reason(
        item,
        settling_reviews=settling_reviews,
    )
    if reason:
        raise ValidationError(reason)
    _require_settled_queries(item)


def _auto_approve(item, actor, *, defer_notifications=False):
    """Submitting is the decision. Nobody is asked, but the record still lands
    in the queue so a reviewer can read it."""
    _validate_approval(item)
    item.status = ReviewItem.Status.APPROVED
    item.decided_at = timezone.now()
    item.decided_by = None
    item.decision_note = ""
    item.decision_reason = ""
    _set_application_status(item, "approved")
    _approve_subject(item, actor)
    _notice(item, "recorded", after_commit=defer_notifications)


def _record_released(organisation, *, defer_notifications=False):
    """Record the waiting requests that no longer wait on anything.

    A request nobody decides can still have prerequisites, as UHI waits on M1 and
    on its organisation's verification. Any approval in the organisation may be
    the last one it needed, so each approval checks them all again. Call this
    once the approval is saved: recording is itself an approval, and must not
    find its own request still pending.
    """
    recorded = True
    while recorded:
        recorded = False
        waiting = ReviewItem.objects.filter(
            organisation=organisation,
            status__in=PENDING_STATUSES,
        ).select_related("selected_submission", "form", "product", "application")
        for item in waiting:
            if item.definition.auto_approve and not pending_prerequisites(item):
                _auto_approve(item, None, defer_notifications=defer_notifications)
                item.save()
                audit(actor=None, action="Recorded", item=item)
                recorded = True


def _require_decidable(item, action, *, settling_reviews=()):
    if not item.pending:
        msg = "This item is not awaiting a decision."
        raise ValidationError(msg)
    if item.definition.auto_approve:
        if action != "approve":
            msg = "This request is recorded once its prerequisites are approved."
            raise ValidationError(msg)
        # Approving overrides the milestone dependencies alone; anything the
        # form itself still requires, such as organisation verification,
        # keeps blocking it.
        blockers = [
            blocker
            for blocker in override_blockers(item)
            if not blocker.review or blocker.review.pk not in settling_reviews
        ]
        if blockers:
            msg = withdrawn_hold(item, blockers) or (
                f"Approve this request once {prerequisite_names(blockers)} approved."
            )
            raise ValidationError(msg)
        return
    if action not in {"approve", "reject", "query"}:
        msg = "Choose a valid review action."
        raise ValidationError(msg)
    # A query can be raised at any time; the decision waits for what came first.
    prerequisites = pending_prerequisites(item) if action != "query" else []
    prerequisites = [
        prerequisite
        for prerequisite in prerequisites
        if not prerequisite.review or prerequisite.review.pk not in settling_reviews
    ]
    if prerequisites:
        msg = withdrawn_hold(item, prerequisites) or (
            "Approve or reject this request once "
            f"{prerequisite_names(prerequisites)} approved."
        )
        raise ValidationError(msg)


def reject_reasons(definition):
    """What this form offers, with Other last, or nothing when it lists none."""
    reasons = definition.reject_reasons
    return (*reasons, OTHER_REASON) if reasons else ()


def _decision_reason(item, action, reason):
    """The reason a rejection is given, when the form offers a list to choose from."""
    offered = reject_reasons(item.definition)
    if action != "reject" or not offered:
        return ""
    reason = reason.strip()
    if not reason:
        msg = "Choose a reason for rejecting this request."
        raise ValidationError(msg)
    if reason not in offered:
        msg = "Choose a reason from the list."
        raise ValidationError(msg)
    return reason


@transaction.atomic
def decide(  # noqa: PLR0913
    item,
    actor,
    *,
    action,
    note="",
    reason="",
    field_key="form",
    expected_revision=None,
):
    item = _lock_review(item.pk)
    _require_decision_revision(item, expected_revision)
    return _decide(
        item,
        actor,
        action=action,
        note=note,
        reason=reason,
        field_key=field_key,
    )


def _require_decision_revision(item, expected_revision):
    if expected_revision is not None and str(item.selected_submission_id or "") != str(
        expected_revision,
    ):
        msg = "A submission changed. Reload the product page before deciding."
        raise ValidationError(msg)


@transaction.atomic
def raise_queries(item, actor, questions, *, expected_revision=None):
    """Ask the integrator about several fields at once.

    `questions` pairs a field key, or "form" for the whole form, with the
    question asked about it.
    """
    item = _lock_review(item.pk)
    _require_decision_revision(item, expected_revision)
    require_decider(actor, item, "write")
    _require_decidable(item, "query")
    return _raise_queries(item, actor, questions)


#: What a reviewer can query besides the submitted form's own fields.
QUERY_TARGETS = {"form": "Whole form", "submitter_email": "Submitter's email"}


def _raise_queries(item, actor, questions, *, defer_notifications=False):
    """Record each question and send them to the integrator in one notice."""
    labels = {
        **QUERY_TARGETS,
        **{
            field["key"]: field["label"]
            for field in item.selected_submission.field_schema
        },
    }
    asked = []
    for field_key, text in questions:
        if field_key not in labels:
            msg = "Choose a field from the submitted form."
            raise ValidationError(msg)
        question = text.strip()
        if len(question) < MIN_REVIEW_TEXT:
            msg = (
                f"Use at least {MIN_REVIEW_TEXT} characters for the query "
                f"about {labels[field_key]}."
            )
            raise ValidationError(msg)
        if len(question) > MAX_REVIEW_TEXT:
            msg = "Use no more than 10,000 characters."
            raise ValidationError(msg)
        asked.append((field_key, question))
    if not asked:
        msg = "Write a query before sending."
        raise ValidationError(msg)
    for field_key, question in asked:
        query = ReviewQuery.objects.create(
            item=item,
            submission=item.selected_submission,
            field_key=field_key,
            question=question,
            raised_by=actor,
        )
        audit(
            actor=actor,
            action="Query raised",
            item=item,
            detail={"query_id": query.pk, "field": field_key, "question": question},
        )
    item.status = ReviewItem.Status.QUERY
    _set_application_status(item, "query_raised")
    item.save()
    _notice(
        item,
        "query_raised",
        questions=[(labels[field_key], question) for field_key, question in asked],
        after_commit=defer_notifications,
    )
    return item


def _decide(  # noqa: PLR0913
    item,
    actor,
    *,
    action,
    note="",
    reason="",
    field_key="form",
    defer_notifications=False,
    settling_reviews=(),
):
    """Apply a decision to a review protected by its organisation's lock.

    `settling_reviews` are the requests decided with it: a rejection may return
    the prerequisites among them, and an approval may rely on their evidence.
    """
    require_decider(actor, item, "write" if action == "query" else "approve")
    _require_decidable(
        item,
        action,
        settling_reviews=settling_reviews if action == "reject" else (),
    )
    # What holds the decision is said before what is wrong with the note, so a
    # reviewer is never asked to write one for a decision they cannot record.
    if action == "approve":
        _validate_approval(item, settling_reviews=settling_reviews)
    elif action == "reject":
        _require_settled_queries(item)
    overridden = overridden_prerequisites(item) if action == "approve" else []
    overriding = bool(overridden)
    note = note.strip()
    reason = _decision_reason(item, action, reason)
    # Every decision owes the integrator the reviewer's own words. The one
    # exception is a rejection a listed reason already explains; Other, and a
    # form with no list to choose from, leave the note carrying the reason.
    needs_note = action != "reject" or not reason or reason == OTHER_REASON
    if not note and reason == OTHER_REASON:
        msg = "Write the reason when you choose Other."
        raise ValidationError(msg)
    if not note and needs_note:
        msg = (
            "Enter the decision note before continuing."
            if action == "approve"
            else "Enter a reason or question before continuing."
        )
        raise ValidationError(msg)
    if needs_note and len(note) < MIN_REVIEW_TEXT:
        raise ValidationError(SHORT_NOTE)
    if len(note) > MAX_REVIEW_TEXT:
        msg = "Use no more than 10,000 characters."
        raise ValidationError(msg)
    if action == "query":
        return _raise_queries(
            item,
            actor,
            [(field_key, note)],
            defer_notifications=defer_notifications,
        )
    item.status = (
        ReviewItem.Status.APPROVED
        if action == "approve"
        else ReviewItem.Status.REJECTED
    )
    item.decided_at, item.decided_by, item.decision_note = (
        timezone.now(),
        actor,
        note,
    )
    item.decision_reason = reason
    _set_application_status(item, "approved" if action == "approve" else "draft")
    if action == "approve":
        _approve_subject(item, actor)
    else:
        item.definition.on_reject(item, actor)
    audit(
        actor=actor,
        action=(
            "Approved (prerequisites overridden)"
            if overriding
            else "Approved"
            if action == "approve"
            else "Rejected"
        ),
        item=item,
        detail={
            "note": note,
            "submission_id": item.selected_submission_id,
            **({"reason": reason} if reason else {}),
            **(
                {
                    "overridden_prerequisites": [
                        prerequisite.name for prerequisite in overridden
                    ],
                }
                if overriding
                else {}
            ),
        },
    )
    item.save()
    if action == "approve":
        _record_released(item.organisation, defer_notifications=defer_notifications)
    _announce(item, action, note, reason, after_commit=defer_notifications)
    return item


def _bulk_review_selection(product, actor, expected_revisions):
    """Lock and check precisely the submitted evidence shown on the page."""
    try:
        revisions = {
            int(pk): str(revision) for pk, revision in expected_revisions.items()
        }
    except (AttributeError, TypeError, ValueError) as error:
        msg = "Reload the product page before reviewing these submissions."
        raise ValidationError(msg) from error
    if not revisions or len(revisions) != len(expected_revisions):
        msg = "Choose at least one submitted request to review."
        raise ValidationError(msg)
    items = list(
        ReviewItem.objects.select_for_update(of=("self",))
        .filter(
            Q(product=product)
            | Q(
                organisation_id=product.organisation_id,
                kind=ReviewItem.Kind.ORGANISATION,
                product__isnull=True,
                application__isnull=True,
            ),
            pk__in=revisions,
        )
        .select_related(
            "selected_submission",
            "form",
            "organisation",
            "product",
            "application",
        )
        .order_by("pk"),
    )
    if len(items) != len(revisions):
        msg = (
            "Every request must belong to this product or its organisation "
            "verification. Reload the product page."
        )
        raise ValidationError(msg)
    for item in items:
        require_decider(actor, item)
        if (
            not item.pending
            or not item.selected_submission_id
            or not item.submitted_at
            or str(item.selected_submission_id) != revisions[item.pk]
        ):
            msg = "A submission changed. Reload the product page before deciding."
            raise ValidationError(msg)
        if item.definition.auto_approve:
            msg = "Automatically recorded requests do not need a review decision."
            raise ValidationError(msg)
    return items


def product_decision_blockers(items, actor, *, action):
    """Explain bulk-action availability; the write path checks again under lock."""
    items = list(items)
    if not items:
        return ["There are no submitted requests to review."]
    selected = {item.pk for item in items}
    blockers = []
    for item in items:
        if not item.selected_submission_id or not item.submitted_at:
            blockers.append(f"{item.title}: Submit this request before reviewing it.")
            continue
        try:
            require_decider(actor, item)
            _require_decidable(item, action, settling_reviews=selected)
            if action == "approve":
                _validate_approval(item, settling_reviews=selected)
            else:
                _require_settled_queries(item)
        except (PermissionDenied, ValidationError) as error:
            reason = (
                "; ".join(error.messages)
                if isinstance(error, ValidationError)
                else str(error)
            )
            blockers.append(f"{item.title}: {reason}")
    return blockers


@transaction.atomic
def decide_product(  # noqa: PLR0913
    product,
    actor,
    *,
    action,
    expected_revisions,
    note="",
    reasons=None,
):
    """Decide selected product and organisation submissions or change nothing.

    Approval walks the dependency order, from organisation verification through
    the product's milestones. Organisation verification is shared by all its
    products. Rejection can return a complete submitted chain for changes, but
    never bypasses a prerequisite outside the selected batch.

    One note is saved to every request in the batch, so both decisions ask for
    it: a reviewer approving several requests at once owes the integrator the
    same reasoning a rejection does. A rejection also takes a reason from each
    form's own list, since a batch can mix forms: `reasons` maps form keys to
    the reason chosen for them.
    """
    if action not in {"approve", "reject"}:
        msg = "Choose accept all or reject all."
        raise ValidationError(msg)
    organisation = Organisation.objects.select_for_update().get(
        pk=product.organisation_id,
    )
    items = _bulk_review_selection(product, actor, expected_revisions)
    # After the selection, which is where a reviewer who may not decide these
    # requests is turned away: what they typed never explains a refusal.
    note = note.strip()
    if not note:
        msg = "Enter the review before continuing."
        raise ValidationError(msg)
    if len(note) < MIN_REVIEW_TEXT:
        raise ValidationError(SHORT_NOTE)
    # Prerequisite checks must see an organisation decision made earlier in the
    # same batch, rather than separate select_related copies of its old state.
    for item in items:
        item.organisation = organisation
    settling_reviews = {item.pk for item in items}
    if action == "reject":
        # Validate the complete set before any rejection changes prerequisites.
        for item in items:
            _require_decidable(item, action, settling_reviews=settling_reviews)
        # Return downstream submissions before the evidence they depend on.
        items.sort(key=lambda item: len(pending_prerequisites(item)), reverse=True)
    reasons = reasons or {}
    decided = []
    while items:
        ready = (
            items[0]
            if action == "reject"
            else next((item for item in items if not pending_prerequisites(item)), None)
        )
        if ready is None:
            # Use the normal, actionable prerequisite error. Any earlier
            # decisions and their queued notifications roll back with it.
            _require_decidable(items[0], action)
        decided.append(
            _decide(
                ready,
                actor,
                action=action,
                note=note,
                reason=reasons.get(ready.form.form_key, ""),
                defer_notifications=True,
                settling_reviews=settling_reviews,
            ),
        )
        items.remove(ready)
        if ready.kind == ReviewItem.Kind.ORGANISATION:
            organisation.refresh_from_db()
    return decided


def _resume_review(item):
    """With no question left unanswered, the request is the reviewer's again."""
    if not item.queries.filter(
        submission=item.selected_submission,
        status="open",
    ).exists():
        item.status = ReviewItem.Status.IN_REVIEW
        item.save(update_fields=["status"])
        _set_application_status(item, "under_review")


@transaction.atomic
def reply_query(query, actor, body):
    item = _lock_review(query.item_id)
    query = ReviewQuery.objects.get(pk=query.pk)
    require_integrator(actor, item.organisation)
    if (
        not item.pending
        or query.submission_id != item.selected_submission_id
        or query.status != "open"
    ):
        msg = "This query no longer accepts replies."
        raise ValidationError(msg)
    if not body.strip() or len(body) > MAX_REVIEW_TEXT:
        msg = "Enter a reply of up to 10,000 characters."
        raise ValidationError(msg)
    query.reply, query.replied_by, query.replied_at, query.status = (
        body.strip(),
        actor,
        timezone.now(),
        "answered",
    )
    query.save()
    _resume_review(item)
    audit(
        actor=actor,
        action="Query answered",
        item=item,
        detail={"query_id": query.pk, "reply": body.strip()},
    )
    _notice(item, "query_answered", note=body.strip())


@transaction.atomic
def resolve_query(query, actor):
    item = _lock_review(query.item_id)
    query = ReviewQuery.objects.get(pk=query.pk)
    require_decider(actor, item, "write")
    if (
        query.status != "answered"
        or not item.pending
        or query.submission_id != item.selected_submission_id
    ):
        msg = "Only an answered query on the current review can be resolved."
        raise ValidationError(
            msg,
        )
    query.status, query.resolved_at = "resolved", timezone.now()
    query.save(update_fields=["status", "resolved_at"])
    audit(
        actor=actor,
        action="Query resolved",
        item=item,
        detail={"query_id": query.pk},
    )


@transaction.atomic
def close_query(query, actor):
    """Take back a query nobody answered, so it stops holding the decision.

    A query holds rejection as well as approval, so without this a mistaken or
    abandoned one could only be released by the integrator.
    """
    item = _lock_review(query.item_id)
    query = ReviewQuery.objects.get(pk=query.pk)
    require_decider(actor, item, "write")
    if (
        query.status != "open"
        or not item.pending
        or query.submission_id != item.selected_submission_id
    ):
        msg = "Only an unanswered query on the current review can be closed."
        raise ValidationError(msg)
    query.status, query.resolved_at = "resolved", timezone.now()
    query.save(update_fields=["status", "resolved_at"])
    _resume_review(item)
    audit(
        actor=actor,
        action="Query closed",
        item=item,
        detail={"query_id": query.pk},
    )
