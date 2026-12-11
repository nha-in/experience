"""Product WASA projections backed by immutable, reviewed form submissions."""

from datetime import date
from datetime import timedelta

from django.db.models import CharField
from django.db.models import Exists
from django.db.models import F
from django.db.models import OuterRef
from django.db.models import Q
from django.db.models import Subquery
from django.db.models import Value
from django.db.models.fields.json import KT
from django.db.models.functions import NullIf
from django.utils import timezone

from ohc_experience.experiences.definitions import AnswerWarning
from ohc_experience.experiences.definitions import OutcomeDefinition
from ohc_experience.experiences.models import OUTCOME_EXPIRING_DAYS
from ohc_experience.experiences.models import FormSubmission
from ohc_experience.experiences.models import ProductOutcome
from ohc_experience.experiences.models import ProductOutcomeStatus
from ohc_experience.experiences.models import ReviewItem

WASA_OUTCOME = "wasa_approval"
WASA_APPLICATION = "abdm_wasa_review"
WASA_FIELDS = ("wasa_agency", "wasa_date", "wasa_valid_until")
# Agencies issue WASA certificates for a year from the audit, which the expiry
# field offers as a default; the date printed on the certificate still wins.
# `valid_until` is inclusive, so that year ends the day before the anniversary.
WASA_VALIDITY_YEARS = 1
NOT_ONE_YEAR = "Not one year"
ONE_YEAR_RUNS_TO = "A year from the audit date would run to {date}."


def as_date(value):
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(value) if value else None
    except TypeError, ValueError:
        return None


def one_year_expiry(audit_date, years=WASA_VALIDITY_YEARS):
    """The expiry of a certificate that runs a year from this audit.

    The audit day is the year's first, so the year ends the day before the
    anniversary, as project.js derives it for the form.
    """
    try:
        return audit_date.replace(year=audit_date.year + years) - timedelta(days=1)
    except ValueError:
        # A 29 February audit has no anniversary in a common year.
        return audit_date.replace(year=audit_date.year + years, day=28)


def expiry_warnings(data):
    """Note an expiry that is not a year from the audit, beside the answer.

    A certificate may state another period, so the form accepts one; whoever
    reads the saved answers is told rather than the integrator being refused.
    """
    audit = as_date(data.get("wasa_date"))
    expiry = as_date(data.get("wasa_valid_until"))
    if not audit or not expiry:
        return {}
    year_end = one_year_expiry(audit)
    if expiry == year_end:
        return {}
    return {
        "wasa_valid_until": AnswerWarning(
            NOT_ONE_YEAR,
            ONE_YEAR_RUNS_TO.format(date=f"{year_end:%d/%m/%Y}"),
        ),
    }


def approved_wasa_outcomes(product):
    """Latest audit wins even when an older certificate is approved later."""
    outcomes = product.outcomes.filter(outcome_type=WASA_OUTCOME)
    return sorted(
        outcomes.select_related("source_application"),
        key=lambda outcome: (
            as_date(outcome.data.get("wasa_date")) or date.min,
            outcome.issued_at,
            outcome.pk,
        ),
        reverse=True,
    )


def current_wasa(product):
    return next(iter(approved_wasa_outcomes(product)), None)


def with_current_wasa(products):
    """Products with the expiry and status of the WASA `current_wasa` picks.

    ISO dates sort as text, so the latest audit still comes first.
    """
    current = (
        ProductOutcome.objects.filter(product=OuterRef("pk"), outcome_type=WASA_OUTCOME)
        .annotate(
            audit=NullIf(KT("data__wasa_date"), Value(""), output_field=CharField()),
        )
        .order_by(F("audit").desc(nulls_last=True), "-issued_at", "-pk")
    )
    return products.annotate(
        certificate_valid_until=Subquery(current.values("valid_until")[:1]),
        certificate_status=Subquery(current.values("status")[:1]),
        certificate_issued_on=Subquery(
            current.values("audit")[:1],
            output_field=CharField(),
        ),
        certificate_agency=Subquery(
            current.annotate(agency=KT("data__wasa_agency")).values("agency")[:1],
            output_field=CharField(),
        ),
    )


def wasa_renewals():
    """WASA reviews begun while their product held an approved certificate,
    current or lapsed: those renew it, the rest are a product's first."""
    held = ProductOutcome.objects.filter(
        product=OuterRef("product"),
        outcome_type=WASA_OUTCOME,
        issued_at__lt=OuterRef("created_at"),
    )
    return Q(application__application_type=WASA_APPLICATION) & Q(Exists(held))


def approved_wasa_submission(product, submission_id, *, require_valid=True):
    """Resolve a posted pin through approvals for this product, never raw IDs."""
    if not product or not submission_id:
        return None
    try:
        submission_id = int(submission_id)
    except TypeError, ValueError:
        return None
    approval = next(
        (
            outcome
            for outcome in approved_wasa_outcomes(product)
            if outcome.data.get("submission_id") == submission_id
        ),
        None,
    )
    if not approval or (
        require_valid
        and (
            approval.status != ProductOutcomeStatus.ACTIVE
            or not approval.valid_until
            or approval.is_expired
        )
    ):
        return None
    submission = FormSubmission.objects.filter(
        pk=submission_id,
        form__product=product,
        origin_application=approval.source_application,
        status="completed",
    ).first()
    if not submission:
        return None
    expiry = as_date(submission.data.get("wasa_valid_until"))
    if require_valid and (
        not expiry
        or expiry != approval.valid_until
        or expiry < timezone.localdate()
        or not submission.attachments.filter(
            field_key="wasa_certificate",
            is_current=True,
        ).exists()
    ):
        return None
    return submission


def preferred_wasa_submission(item):
    saved = item.selected_submission
    if (
        saved
        and saved.origin_application_id == item.application_id
        and saved.data.get("use_product_wasa")
    ):
        # Retain the exact reviewed source selected by this milestone, including
        # when a newer product certificate is approved while the draft is open.
        return approved_wasa_submission(
            item.product,
            saved.data.get("wasa_source_submission"),
            require_valid=False,
        )
    current = current_wasa(item.product)
    return approved_wasa_submission(
        item.product,
        current.data.get("submission_id") if current else None,
    )


def certificate_context(submission, *, valid_until=None):
    data = submission.data if submission else {}
    return {
        "source_submission": submission,
        "agency": data.get("wasa_agency", ""),
        "audit_date": as_date(data.get("wasa_date")),
        "valid_until": valid_until or as_date(data.get("wasa_valid_until")),
        "certificate": (
            submission.attachments.filter(
                field_key="wasa_certificate",
                is_current=True,
            ).first()
            if submission
            else None
        ),
    }


def _legacy_approved_submission(product):
    """Show historical evidence without inventing certification validity."""
    item = (
        product.review_items.filter(
            form__form_key="sandbox_exit_evidence",
            status=ReviewItem.Status.APPROVED,
            selected_submission__isnull=False,
        )
        .select_related("selected_submission")
        .order_by("-decided_at", "-pk")
        .first()
    )
    return item.selected_submission if item else None


def wasa_context(product):
    history = approved_wasa_outcomes(product)
    current = history[0] if history else None
    source = (
        approved_wasa_submission(
            product,
            current.data.get("submission_id"),
            require_valid=False,
        )
        if current
        else _legacy_approved_submission(product)
    )
    context = certificate_context(
        source,
        valid_until=current.valid_until if current else None,
    )
    expiry = context["valid_until"]
    if not current and not source:
        status, label, tone = "missing", "Not submitted", "neutral"
    elif current and current.status == ProductOutcomeStatus.REVOKED:
        status, label, tone = "revoked", "Revoked", "warning"
    elif not current or not expiry or not source:
        status, label, tone = (
            "needs_verification",
            "Expiry needs verification",
            "warning",
        )
    elif current.is_expired or current.status == ProductOutcomeStatus.EXPIRED:
        status, label, tone = "expired", "Expired", "warning"
    elif (expiry - timezone.localdate()).days <= OUTCOME_EXPIRING_DAYS:
        status, label, tone = "expiring", "Expiring soon", "warning"
    else:
        status, label, tone = "valid", "Valid", "success"
    review = (
        product.review_items.filter(application__application_type=WASA_APPLICATION)
        .exclude(status=ReviewItem.Status.APPROVED)
        .select_related("application", "selected_submission")
        .order_by("-created_at", "-pk")
        .first()
    )
    if status == "missing" and review:
        label = "No approved certificate"
    return context | {
        "status": status,
        "status_label": label,
        "tone": tone,
        "current": current,
        "review": review,
        "pending_review": review if review and review.pending else None,
        "history": history,
        "can_start": review is None,
        "action_label": "Renew WASA" if source else "Submit WASA",
    }


def wasa_approval_block_reason(item):
    submission = item.selected_submission
    if not submission:
        return "Submit a WASA certificate before approval."
    expiry = as_date(submission.data.get("wasa_valid_until"))
    if not expiry:
        return "The WASA expiry date needs verification before approval."
    if expiry < timezone.localdate():
        return "The WASA certificate has expired. Request a renewed certificate."
    if submission.data.get("use_product_wasa") and not approved_wasa_submission(
        item.product,
        submission.data.get("wasa_source_submission"),
    ):
        return (
            "The selected product WASA is no longer valid. "
            "Request a renewed certificate."
        )
    return ""


UNDATED_EXIT_WASA = (
    "This exit form's WASA has no expiry date, and the product has no valid "
    "WASA to use instead. Reject it so the integrator can enter the date."
)


def holds_dated_wasa(product, settling_reviews=()):
    """Whether the product holds a valid WASA with an expiry date, or a WASA
    review decided with `settling_reviews` brings one."""
    current = current_wasa(product)
    if (
        current
        and current.status == ProductOutcomeStatus.ACTIVE
        and current.valid_until
        and not current.is_expired
    ):
        return True
    reviews = ReviewItem.objects.filter(
        pk__in=settling_reviews,
        product=product,
        application__application_type=WASA_APPLICATION,
        selected_submission__isnull=False,
    ).select_related("selected_submission")
    for review in reviews:
        expiry = as_date(review.selected_submission.data.get("wasa_valid_until"))
        if expiry and expiry >= timezone.localdate():
            return True
    return False


def exit_wasa_block_reason(item, settling_reviews=()):
    """An exit form's WASA, which the product's own stands in for when it has
    no expiry date, as forms migrated from the legacy portal can lack."""
    submission = item.selected_submission
    if submission and not as_date(submission.data.get("wasa_valid_until")):
        if holds_dated_wasa(item.product, settling_reviews):
            return ""
        return UNDATED_EXIT_WASA
    return wasa_approval_block_reason(item)


def wasa_approval_outcomes(item):
    submission = item.selected_submission
    # A reused certificate is the product's already, and an exit form whose
    # WASA has no expiry date was approved on the product's dated one.
    if submission.data.get("use_product_wasa") or not as_date(
        submission.data.get("wasa_valid_until"),
    ):
        return ()
    return (
        OutcomeDefinition(
            key=WASA_OUTCOME,
            name="WASA certification approved",
            valid_until=as_date(submission.data.get("wasa_valid_until")),
            field_schema=[
                {"key": "wasa_agency", "label": "WASA audit agency"},
                {"key": "wasa_date", "label": "WASA audit date"},
                {"key": "wasa_valid_until", "label": "Valid until"},
            ],
            data={
                "submission_id": submission.pk,
                **{key: submission.data.get(key) for key in WASA_FIELDS},
            },
        ),
    )
