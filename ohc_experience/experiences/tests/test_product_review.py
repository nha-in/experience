# ruff: noqa: F811
import re
from http import HTTPStatus

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from ohc_experience.abdm.demo import evidence_data
from ohc_experience.abdm.demo import product_data
from ohc_experience.abdm.tests.test_workflow import approve
from ohc_experience.abdm.tests.test_workflow import clear_callback_url
from ohc_experience.abdm.tests.test_workflow import environment  # noqa: F401
from ohc_experience.abdm.tests.test_workflow import milestone
from ohc_experience.abdm.tests.test_workflow import nhcx_product
from ohc_experience.abdm.tests.test_workflow import reverify
from ohc_experience.abdm.tests.test_workflow import submit
from ohc_experience.abdm.tests.test_workflow import submit_claims
from ohc_experience.abdm.tests.test_workflow import submit_together
from ohc_experience.experiences import workflows
from ohc_experience.experiences.models import AccessGrant
from ohc_experience.experiences.templatetags.experience_ui import open_queries
from ohc_experience.organisations.models import Membership
from ohc_experience.organisations.models import Organisation
from ohc_experience.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


def product_url(environment):
    return reverse(
        "experiences:product-detail",
        args=[environment["product"].reference],
    )


def batch_data(items, action="approve", note="Reviewed against the evidence."):
    return {
        "intent": "bulk_decision",
        "action": action,
        "reviews": [f"{item.pk}:{item.selected_submission_id}" for item in items],
        "note": note,
        "reason_sandbox_exit_evidence": "Incomplete documentation",
        "reason_sandbox_organisation": "Wrong website address",
    }


def last_flash(response):
    """The newest message; the test client follows no redirect, so older ones
    are still queued."""
    return [str(message) for message in get_messages(response.wsgi_request)][-1]


def test_product_review_combines_submissions_without_exposing_drafts(
    environment,
    client,
):
    m1, m2 = submit_together(environment, "m1", "m2")
    m3, form, saved = workflows.save_review_form(
        milestone(environment, "m3"),
        environment["applicant"],
        data=evidence_data(),
    )
    assert saved, form.errors
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    assert response.status_code == HTTPStatus.OK
    sections = {row["item"].pk: row for row in response.context["review_sections"]}
    assert sections[m1.pk]["snapshot"] == m1.selected_submission
    assert sections[m2.pk]["snapshot"] == m2.selected_submission
    assert m3.pk not in sections
    assert {item.pk for item in response.context["bulk_items"]} == {m1.pk, m2.pk}
    assert response.context["bulk_approve_blockers"] == []
    assert response.context["bulk_reject_blockers"] == []
    for item in (m1, m2):
        assert f'id="review-{item.pk}"'.encode() in response.content
    assert f'id="review-{m3.pk}"'.encode() not in response.content
    assert b"Not submitted" not in response.content
    assert all(
        tile["item"].pk != m3.pk
        for track in response.context["tracks"]
        for tile in track["tiles"]
    )
    assert b"Accept all" in response.content
    assert b"Reject all" in response.content
    assert f'value="{m3.pk}:{m3.selected_submission_id}"'.encode() not in (
        response.content
    )


@pytest.mark.parametrize(
    ("action", "status"),
    [("approve", "approved"), ("reject", "rejected")],
)
def test_bulk_decision_handles_submitted_siblings_and_leaves_m3_pending(
    environment,
    client,
    action,
    status,
):
    m1, m2 = submit_together(environment, "m1", "m2")
    m3 = milestone(environment, "m3")
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        batch_data([m2, m1], action, "Review of both submitted milestones."),
    )

    assert response.status_code == HTTPStatus.FOUND
    assert response.url == product_url(environment) + "#decisions"
    for item in (m1, m2):
        item.refresh_from_db()
        assert item.status == status
        assert item.decision_note == "Review of both submitted milestones."
    m3.refresh_from_db()
    assert m3.status == "draft"


@pytest.mark.parametrize("action", ["approve", "reject"])
@pytest.mark.parametrize(
    ("note", "message"),
    [
        ("  ", b"Enter the review before continuing."),
        ("Too short", b"at least 10 characters"),
    ],
)
def test_a_bulk_decision_requires_the_shared_note_without_changing_any_review(
    environment,
    client,
    action,
    note,
    message,
):
    items = submit_together(environment, "m1", "m2")
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        batch_data(items, action, note),
    )

    assert response.status_code == HTTPStatus.OK
    assert message in response.content
    # The browser is asked for the same floor, so the note is caught before it
    # costs a round trip.
    assert b'minlength="10"' in response.content
    for item in items:
        item.refresh_from_db()
        assert item.pending


def test_the_bulk_review_box_is_named_review_and_starts_at_one_line(
    environment,
    client,
):
    submit(environment)
    client.force_login(environment["reviewer"])

    content = " ".join(client.get(product_url(environment)).content.decode().split())

    assert '<label class="ui-label" for="bulk-decision-note">Review <span' in content
    assert 'id="bulk-decision-note" name="note" rows="1"' in content
    assert "Shared decision note" not in content


def test_unsent_corrections_after_rejection_are_not_shown_to_reviewers(
    environment,
    client,
):
    item = submit(environment)
    workflows.decide(
        item,
        environment["reviewer"],
        action="reject",
        reason="Incorrect document",
        note="Please correct the evidence.",
    )
    item, form, saved = workflows.save_review_form(
        item,
        environment["applicant"],
        data=evidence_data(),
    )
    assert saved, form.errors
    assert item.status == "rejected"
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    section = next(
        row for row in response.context["review_sections"] if row["item"].pk == item.pk
    )
    assert section["snapshot"] is None
    assert response.context["bulk_items"] == []


def test_product_review_lists_open_requests_first_and_folds_approved_ones(
    environment,
    client,
):
    m1 = approve(environment)
    m2, m4 = submit_together(environment, "m2", "m4")
    workflows.decide(
        m4,
        environment["reviewer"],
        action="reject",
        reason="Incorrect document",
        note="Please correct the evidence.",
    )
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    groups = response.context["review_groups"]
    assert groups["outside_tracks"] == []
    assert [section["item"] for section in groups["pending"]] == [m2]
    assert [section["item"] for section in groups["rejected"]] == [m4]
    assert [section["item"].kind for section in groups["approved"]] == [
        "organisation_verification",
        "application",
    ]
    assert groups["approved"][1]["item"] == m1
    content = " ".join(response.content.decode().split())
    assert "These are not included in Accept all or Reject all." in content
    assert "Approved · 2</h3>" in content
    assert "Organisation verification, M1" in content
    assert (
        content.index(f'id="review-{m2.pk}"')
        < content.index("Rejected · 1")
        < content.index("data-approved-reviews")
        < content.index(f'id="review-{m1.pk}"')
    )

    verification = reverify(environment)
    response = client.get(product_url(environment))
    groups = response.context["review_groups"]
    assert [section["item"] for section in groups["outside_tracks"]] == [
        verification,
    ]


def test_read_only_reviewer_has_no_decisions_or_queries(environment, client):
    item = submit(environment)
    reader = UserFactory(is_nha_team=True)
    AccessGrant.objects.create(
        user=reader,
        program="abdm",
        area="review",
        category="HIE-CM",
        can_read=True,
    )
    client.force_login(reader)
    response = client.get(product_url(environment))
    assert response.context["bulk_items"] == []
    assert not any(
        row["can_decide"] or row["can_query"]
        for row in response.context["review_sections"]
    )
    assert client.post(product_url(environment), batch_data([item])).status_code == (
        HTTPStatus.FORBIDDEN
    )


def test_a_query_on_a_stale_submission_is_refused_and_keeps_its_text(
    environment,
    client,
):
    item = submit(environment)
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": item.pk,
            "revision": "0",
            "action": "query",
            "question_form": "Please explain the testing scope.",
        },
    )

    assert response.status_code == HTTPStatus.OK
    item.refresh_from_db()
    assert item.pending
    assert not item.queries.exists()
    assert b"Please explain the testing scope." in response.content
    compact = " ".join(response.content.decode().split())
    assert f'id="review-{item.pk}" data-product-review-panel open>' in compact


def test_the_assigned_reviewer_stays_out_of_view(environment, client):
    item = submit(environment)
    client.force_login(environment["admin"])
    assert b"Unassigned" not in client.get(product_url(environment)).content

    reviewer = UserFactory(is_nha_team=True, name="Priya Assignee")
    AccessGrant.objects.create(
        user=reviewer,
        program="abdm",
        area="review",
        category="HIE-CM",
        can_read=True,
        can_write=True,
    )
    workflows.assign_review(item, environment["admin"], reviewer)
    content = client.get(product_url(environment)).content.decode()

    assert 'name="assignee"' not in content
    assert "Assigned reviewer" not in content
    assert "Unassigned" not in content
    assert reviewer.display_name not in content

    # Nothing offers assignment now, so a hand-made form changes nothing.
    response = client.post(
        product_url(environment),
        {"intent": "assign", "review_id": item.pk, "assignee": ""},
    )
    assert response.status_code == HTTPStatus.OK
    assert b"Choose a review action." in response.content
    item.refresh_from_db()
    assert item.assignee == reviewer


def test_activity_feeds_leave_out_reviewer_assignment(environment, client):
    item = submit(environment)
    workflows.assign_review(item, environment["admin"], environment["reviewer"])
    workflows.assign_review(item, environment["admin"], None)
    assert item.history.filter(action="Reviewer assigned").exists()
    reference = environment["product"].reference

    def assert_left_out(*urls):
        for url in urls:
            content = client.get(url).content
            assert b"Reviewer assigned" not in content
            assert b"Reviewer unassigned" not in content

    client.force_login(environment["admin"])
    assert_left_out(
        reverse("experiences:product-detail", args=[reference]),
        reverse("experiences:product-overview", args=[reference]),
    )
    client.force_login(environment["applicant"])
    assert_left_out(
        reverse("experiences:overview", args=[reference]),
        reverse("experiences:track", args=[reference, "HIE-CM"]) + "?milestone=m1",
    )


def test_recent_activity_folds_away_on_the_product_page(environment, client):
    submit(environment)
    client.force_login(environment["reviewer"])

    content = client.get(product_url(environment)).content.decode()

    panel = content[: content.index('id="activity-title"')]
    panel = panel[panel.rindex("<details") :]
    assert "<summary" in panel
    assert " open" not in panel[: panel.index(">")]


def test_product_actions_cannot_target_another_product(environment, client):
    other, form = workflows.register_product(
        environment["org"],
        environment["applicant"],
        data={**product_data(), "name": "Other product"},
    )
    assert other, form.errors
    item = other.milestones.get(key="m1").application.review_item
    client.force_login(environment["admin"])

    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "revision": "0",
            "action": "approve",
            "review_id": item.pk,
        },
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_organisation_verification_is_reviewed_in_the_product(environment, client):
    m1, m2 = submit_together(environment, "m1", "m2")
    verification = reverify(environment)
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    section = response.context["review_sections"][0]
    assert section["item"] == verification
    assert section["snapshot"] == verification.selected_submission
    # Decided on its own; until then it holds Accept all and Reject all.
    assert {item.pk for item in response.context["bulk_items"]} == {m1.pk, m2.pk}
    hold = "Approve or reject this request once organisation verification is approved."
    expected = [f"{item.title}: {hold}" for item in (m1, m2)]
    assert response.context["bulk_approve_blockers"] == expected
    assert response.context["bulk_reject_blockers"] == expected

    # It takes the top panel in place of Accept all, its details open below.
    assert response.context["verification_decision"] is section
    assert section["opened"]
    assert b"Accept all</button>" not in response.content
    assert f'id="decision-form-{verification.pk}"'.encode() in response.content
    for item in (m1, m2):
        assert f'id="decision-form-{item.pk}"'.encode() not in response.content


@pytest.mark.parametrize(
    ("action", "status", "verified"),
    [("approve", "approved", True), ("reject", "rejected", False)],
)
def test_organisation_verification_is_decided_on_its_own(
    environment,
    client,
    action,
    status,
    verified,
):
    m1, m2 = submit_together(environment, "m1", "m2")
    verification = reverify(environment)
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": verification.pk,
            "revision": verification.selected_submission_id,
            "action": action,
            "note": "Organisation identity checked.",
            "reason": "Wrong website address",
        },
    )

    assert response.status_code == HTTPStatus.FOUND
    assert response.url.endswith("#decisions")
    assert last_flash(response) == f"Organisation verification {status}."
    verification.refresh_from_db()
    assert verification.status == status
    environment["org"].refresh_from_db()
    assert environment["org"].is_verified is verified
    for item in (m1, m2):
        item.refresh_from_db()
        assert item.pending

    # The panel goes back to Accept all, open only once verification is approved.
    page = client.get(product_url(environment))
    assert page.context["verification_decision"] is None
    assert b"Accept all</button>" in page.content
    assert (not page.context["bulk_approve_blockers"]) is verified


def test_organisation_decision_waits_on_open_queries(environment, client):
    verification = reverify(environment)
    workflows.raise_queries(
        verification,
        environment["reviewer"],
        [("form", "Which registration number is current?")],
    )
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": verification.pk,
            "revision": verification.selected_submission_id,
            "action": "approve",
            "note": "Organisation identity checked.",
        },
    )

    assert response.status_code == HTTPStatus.OK
    assert b"Resolve all queries on this submission before deciding." in (
        response.content
    )
    verification.refresh_from_db()
    assert verification.pending


@pytest.mark.parametrize(
    ("action", "status"),
    [("approve", "approved"), ("reject", "rejected")],
)
def test_product_bulk_decisions_include_organisation_verification(
    environment,
    client,
    action,
    status,
):
    items = [*submit_together(environment, "m1", "m2"), reverify(environment)]
    client.force_login(environment["reviewer"])

    response = client.post(
        product_url(environment),
        batch_data(items, action, "Review the organisation and product together."),
    )

    assert response.status_code == HTTPStatus.FOUND
    for item in items:
        item.refresh_from_db()
        assert item.status == status


def test_product_actions_cannot_target_another_organisation(environment, client):
    other = Organisation.objects.create(name="Other organisation")
    Membership.objects.create(
        organisation=other,
        user=environment["applicant"],
        role="owner",
    )
    verification = workflows.organisation_review(other, environment["applicant"])
    client.force_login(environment["admin"])

    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": verification.pk,
            "revision": "1",
            "action": "approve",
        },
    )

    assert response.status_code == HTTPStatus.NOT_FOUND


def test_organisation_queries_return_to_the_product(environment, client):
    verification = reverify(environment)
    client.force_login(environment["reviewer"])
    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": verification.pk,
            "revision": verification.selected_submission_id,
            "action": "query",
            "question_form": "Please explain the organisation document.",
        },
    )
    assert response.url == product_url(environment) + f"#review-{verification.pk}"
    query = verification.queries.get()
    workflows.reply_query(query, environment["applicant"], "It is our certificate.")
    response = client.get(product_url(environment))
    assert (
        f'name="return_to_product" value="{environment["product"].reference}"'
        in " ".join(response.content.decode().split())
    )
    response = client.post(
        reverse("experiences:query-action", args=[query.pk]),
        {
            "intent": "resolve",
            "return_to_product": environment["product"].reference,
        },
    )
    assert response.url == product_url(environment) + f"#review-{verification.pk}"
    query.refresh_from_db()
    assert query.status == "resolved"


WITHDRAWN_HOLD = (
    "Organisation verification is being edited by the integrator. Approve or "
    "reject this request once it is resubmitted and approved."
)


def test_withdrawn_organisation_verification_waits_on_the_integrator(
    environment,
    client,
):
    items = submit_together(environment, "m1", "m2")
    verification = reverify(environment)
    workflows.withdraw(verification, environment["applicant"])
    environment["org"].refresh_from_db()
    assert environment["org"].verification_status == "withdrawn"
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    section = response.context["review_sections"][0]
    assert section["item"] == verification
    assert section["snapshot"] is None
    assert section["withdrawn_at"]
    assert verification not in response.context["bulk_items"]
    assert response.context["bulk_approve_blockers"] == [
        f"{item.title}: {WITHDRAWN_HOLD}" for item in items
    ]
    content = " ".join(response.content.decode().split())
    assert "Being edited" in content
    assert "Sandbox pending" not in content
    assert WITHDRAWN_HOLD in content

    response = client.get(items[0].get_absolute_url())
    assert WITHDRAWN_HOLD in " ".join(response.content.decode().split())

    response = client.get(reverse("experiences:queue") + "?scope=all")
    assert ("organisation verification", "being edited") in {
        waiting
        for entry in response.context["page"]
        for review in entry.reviews
        for waiting in review.waiting_on
    }

    response = client.get(
        reverse("experiences:organization-detail", args=[environment["org"].slug]),
    )
    assert response.context["withdrawn_verification"] == verification
    assert verification.get_absolute_url() in response.content.decode()

    reverify(environment)
    environment["org"].refresh_from_db()
    assert environment["org"].verification_status == "pending"


def test_queries_can_be_raised_and_resolved_from_the_product(environment, client):
    item = submit(environment)
    client.force_login(environment["reviewer"])
    response = client.post(
        product_url(environment),
        {
            "intent": "decision",
            "review_id": item.pk,
            "revision": item.selected_submission_id,
            "action": "query",
            "question_form": "Please explain the testing scope.",
        },
    )
    assert response.url == product_url(environment) + f"#review-{item.pk}"
    assert last_flash(response) == f"Query raised on {item.title}."
    query = item.queries.get()
    workflows.reply_query(query, environment["applicant"], "All required APIs.")

    # An answer is not enough: the reviewer still has to resolve it.
    response = client.get(product_url(environment))
    assert response.context["bulk_approve_blockers"]
    assert response.context["bulk_reject_blockers"]
    response = client.post(
        reverse("experiences:query-action", args=[query.pk]),
        {"intent": "resolve", "return_to_product": "1"},
    )
    assert response.url == product_url(environment) + f"#review-{item.pk}"
    assert last_flash(response) == "Query resolved."
    query.refresh_from_db()
    assert query.status == "resolved"
    response = client.get(product_url(environment))
    assert not response.context["bulk_approve_blockers"]
    assert not response.context["bulk_reject_blockers"]


@pytest.mark.parametrize("reviews", [[], ["bad"], ["1:2", "1:2"], ["1:2:3"]])
def test_malformed_bulk_selection_is_rejected(environment, client, reviews):
    client.force_login(environment["admin"])
    response = client.post(
        product_url(environment),
        {"intent": "bulk_decision", "action": "approve", "reviews": reviews},
    )
    assert response.status_code == HTTPStatus.OK


def test_integrators_cannot_post_product_review_decisions(environment, client):
    item = submit(environment)
    client.force_login(environment["applicant"])
    response = client.post(product_url(environment), batch_data([item]))
    assert response.status_code == HTTPStatus.FORBIDDEN


def test_the_review_page_shows_its_product_to_staff(environment, client):
    """Staff pages get no `product` from _context, so the page names its own."""
    submit_together(environment, "m1", "m2")
    clear_callback_url(environment)
    product = environment["product"]
    assert product.callback_codes
    client.force_login(environment["reviewer"])

    response = client.get(
        reverse("experiences:product-detail", args=[product.reference]),
    )
    html = " ".join(response.content.decode().split())
    assert re.search(rf"<h1[^>]*>\s*{re.escape(product.name)}\s*</h1>", html)
    assert product.get_solution_type_display() in html
    registered = f"{timezone.localtime(product.registered_at):%d/%m/%Y}"
    assert re.search(rf"Registered (<a[^>]*>)?{registered}", html)
    bulk_form = html.split("data-product-bulk-form", 1)[1].split("</form>", 1)[0]
    assert "No callback URL saved" in bulk_form


def test_the_review_page_sits_under_the_review_queue(environment, client):
    client.force_login(environment["reviewer"])
    reference = environment["product"].reference
    url = reverse("experiences:product-detail", args=[reference])
    assert url == f"/review/{reference}/"

    response = client.get(url)
    assert response.context["nav"] == "queue"


def test_a_review_row_names_only_the_tracks_the_product_applied_for(
    environment,
    client,
):
    """NHCX builds on M2 and M3, but this product never applied for NHCX."""
    submit_together(environment, "m1", "m2", "m3")
    client.force_login(environment["reviewer"])

    response = client.get(product_url(environment))

    html = " ".join(response.content.decode().split())
    assert "HIE-CM · UHI · M1" in html
    assert "HIE-CM · UHI · M2" in html
    assert "HIE-CM · M3" in html


@pytest.mark.parametrize(
    ("role", "m2_tracks", "m3_tracks"),
    [
        ("nhcx_payer", ["HIE-CM"], ["HIE-CM", "NHCX"]),
        ("nhcx_provider", ["HIE-CM", "NHCX"], ["HIE-CM"]),
    ],
)
def test_a_review_row_names_nhcx_only_for_what_the_role_builds_on(
    environment,
    role,
    m2_tracks,
    m3_tracks,
):
    product = nhcx_product(environment)
    product.applied_milestones = [
        "HIE-CM:m1",
        "HIE-CM:m2",
        "HIE-CM:m3",
        "HIE-CM:m4",
        f"NHCX:{role}",
    ]

    def tracks(key):
        return product.milestones.get(key=key).track_codes

    assert tracks("m1") == ["HIE-CM", "NHCX"]
    assert tracks("m2") == m2_tracks
    assert tracks("m3") == m3_tracks
    assert tracks("m4") == ["HIE-CM"]


def test_the_tracks_strip_counts_requests_not_yet_submitted(environment, client):
    """The Payer role is still a draft, so NHCX's two approved prerequisites are
    2 of 3, not a finished 2 of 2."""
    product = nhcx_product(environment)
    for key in ("m1", "m3"):
        item = submit_claims(environment, key)
        workflows.assign_review(item, environment["admin"], environment["reviewer"])
        workflows.decide(
            item,
            environment["reviewer"],
            action="approve",
            note="Approved with gateway handoff.",
        )
    client.force_login(environment["reviewer"])

    response = client.get(
        reverse("experiences:product-detail", args=[product.reference]),
    )

    strip = response.content.decode().split('aria-label="Compliance tracks"')[1]
    strip = " ".join(re.sub(r"<[^>]+>", " ", strip.split("</nav>")[0]).split())
    assert "HIE-CM 2/4" in strip
    assert "NHCX 2/3" in strip


def test_a_reviewer_queries_the_submitters_email(environment, client):
    item = submit(environment)
    client.force_login(environment["reviewer"])
    url = product_url(environment)
    assert 'data-query-field="submitter_email"' in client.get(url).content.decode()

    response = client.post(
        url,
        {
            "intent": "decision",
            "review_id": item.pk,
            "revision": item.selected_submission_id,
            "action": "query",
            "question_submitter_email": "Please sign in with your company email.",
        },
    )

    assert response.status_code == HTTPStatus.FOUND
    assert item.queries.get().field_key == "submitter_email"
    item.refresh_from_db()
    assert [query.field_label for query in open_queries(item)] == [
        "Submitter's email",
    ]
