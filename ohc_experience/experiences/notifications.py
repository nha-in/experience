"""
Kept out of the general notification outbox because an approval or rejection is
addressed to the applicant who submitted, not to the whole organisation.
"""

from __future__ import annotations

from django.conf import settings
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from ohc_experience.core.mail import GLOBAL_EMAIL_BACKEND
from ohc_experience.core.mail import apply_gateway_template
from ohc_experience.core.mail import get_delivery_backend

from .models import ReviewItem

# One approved template covers the whole review thread, the approval included,
# so both mails resolve the same key: an unmapped key has no fallback, and a
# second key is only a second chance to leave one out.
TEMPLATE_KEY = "review"

EVENT_LABELS = {
    "received": _("Submitted for review"),
    "withdrawn": _("Opened for editing by the integrator"),
    "assigned": _("Assigned to you"),
    "recorded": _("Recorded without a decision"),
    "query_raised": _("Query raised"),
    "query_answered": _("Query answered"),
    "rejected": _("Rejected, changes needed"),
    "corrected": _("Solution type or milestones changed by the NHA team"),
}

KIND_LABELS = {
    ReviewItem.Kind.ORGANISATION: _("Organisation Review"),
    ReviewItem.Kind.PRODUCT: _("Product Registration"),
    ReviewItem.Kind.APPLICATION: _("Application Review"),
}


def _portal_url(item: ReviewItem) -> str:
    """The redirect view sends the NHA team and the integrator to different pages."""
    path = reverse("experiences:review-open", args=[item.pk])
    return f"{settings.SITE_BASE_URL.rstrip('/')}{path}"


def _is_registration(item: ReviewItem, event: str) -> bool:
    """A new product's record opens its thread, so it introduces the product."""
    return (
        event == "recorded"
        and item.kind == ReviewItem.Kind.PRODUCT
        and not item.resubmission_count
    )


def thread_anchor_id(item: ReviewItem) -> str:
    """One mail thread per product per review subject, so replies group together."""
    product = item.product if item.product_id else None
    scope = product.reference if product else item.organisation_id
    return f"<{scope}.{item.reference}@{settings.SUPPORT_EMAIL_DOMAIN}>"


def _applicant(item: ReviewItem):
    """Whoever submitted, while they are still on the organisation's team."""
    submission = item.selected_submission
    applicant = submission.submitted_by if submission else None
    if (
        applicant
        and applicant.is_active
        and item.organisation.memberships.filter(
            user=applicant,
        ).exists()
    ):
        return applicant
    return None


def _copies(*people) -> list[str]:
    return sorted({person.email for person in people if person and person.email})


def _send(item: ReviewItem, subject: str, body: str, cc: list[str], key: str) -> None:
    email = EmailMessage(
        subject=subject,
        body=body,
        to=[settings.SUPPORT_INBOX_EMAIL],
        cc=cc or None,
    )
    if get_delivery_backend() == GLOBAL_EMAIL_BACKEND:
        apply_gateway_template(email, key)
    else:
        anchor = thread_anchor_id(item)
        email.extra_headers = {
            "X-ABDM-Review": item.reference,
            "In-Reply-To": anchor,
            "References": anchor,
        }
    email.send(fail_silently=False)


def notify_review(
    item: ReviewItem,
    event: str,
    *,
    note: str = "",
    reason: str = "",
    questions=(),
) -> None:
    """One running thread per review: stable subject, the body reports the change.

    A query notice carries each question under the field it asks about.

    Support is the recipient; the applicant and the assigned decision maker are
    copied so a status update reaches them without a new subject. An assignment
    is internal, so it reaches the decision maker only.
    """
    context = {
        "item": item,
        "label": EVENT_LABELS[event],
        "kind": KIND_LABELS[item.kind],
        "applicant": _applicant(item),
        "registered": _is_registration(item, event),
        "reason": reason,
        "note": note.strip(),
        "questions": questions,
        "url": _portal_url(item),
    }
    applicant = None if event == "assigned" else context["applicant"]
    people = [applicant, item.assignee]
    if event == "corrected" and not applicant:
        # Nobody else would hear of it, so the whole team does.
        people += [
            membership.user
            for membership in item.organisation.memberships.filter(
                user__is_active=True,
            ).select_related("user")
        ]
    subject = render_to_string(
        "experiences/email/review_notice_subject.txt",
        context,
    ).strip()
    _send(
        item,
        subject,
        render_to_string("experiences/email/review_notice_body.txt", context),
        _copies(*people),
        TEMPLATE_KEY,
    )


def notify_decision(item: ReviewItem, note: str = "") -> None:
    """The decision leaves the thread: its own mail to support, applicant, reviewer."""
    context = {
        "item": item,
        "note": note.strip(),
        "applicant": _applicant(item),
        "ticket_url": _portal_url(item),
    }
    _send(
        item,
        render_to_string("experiences/email/decision_subject.txt", context).strip(),
        render_to_string("experiences/email/decision_body.txt", context),
        _copies(_applicant(item), item.assignee, item.decided_by),
        TEMPLATE_KEY,
    )
