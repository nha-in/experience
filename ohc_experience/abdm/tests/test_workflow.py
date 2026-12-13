# ruff: noqa: PLR2004
import re
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import DatabaseError
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.datastructures import MultiValueDict

from ohc_experience.abdm.catalog import MILESTONES
from ohc_experience.abdm.catalog import TRACK_MAP
from ohc_experience.abdm.definitions import answered_gaps
from ohc_experience.abdm.demo import evidence_data
from ohc_experience.abdm.demo import organisation_data
from ohc_experience.abdm.demo import product_data
from ohc_experience.abdm.demo import uhi_data
from ohc_experience.abdm.forms import ExitEvidenceForm
from ohc_experience.abdm.forms import OrganisationForm
from ohc_experience.abdm.forms import ProductRegistrationForm
from ohc_experience.experiences import credentials
from ohc_experience.experiences import legacy
from ohc_experience.experiences import notifications
from ohc_experience.experiences import uploads
from ohc_experience.experiences import workflows as services
from ohc_experience.experiences.definitions import TrackDefinition
from ohc_experience.experiences.models import AccessGrant
from ohc_experience.experiences.models import AuditEvent
from ohc_experience.experiences.models import Product
from ohc_experience.experiences.models import ProductCredential
from ohc_experience.experiences.models import ReviewItem
from ohc_experience.experiences.registry import get_program
from ohc_experience.integrations.local import fail_next
from ohc_experience.integrations.models import ProvisionedResource
from ohc_experience.integrations.models import ProvisionedResourceState
from ohc_experience.integrations.models import ProvisioningRun
from ohc_experience.integrations.ports import ExternalSystem
from ohc_experience.integrations.selectors import awaiting_provisioning
from ohc_experience.integrations.selectors import provisioning_can_be_retried
from ohc_experience.integrations.services import provision_inline
from ohc_experience.organisations.models import Membership
from ohc_experience.organisations.models import Organisation
from ohc_experience.users.tests.factories import ReviewerFactory
from ohc_experience.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


def pdf(name="test.pdf"):
    return SimpleUploadedFile(name, b"%PDF-1.4\n%%EOF", content_type="application/pdf")


def xlsx(name="report.xlsx"):
    return SimpleUploadedFile(
        name,
        b"PK\x03\x04workbook",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def stored_secret(product):
    credential = ProductCredential.objects.get(product=product)
    return credentials.cipher().decrypt(credential.encrypted_secret.encode()).decode()


def files():
    return MultiValueDict(
        {
            "wasa_certificate": [pdf("wasa.pdf")],
            "functional_certificate": [pdf("certificate.pdf")],
            "functional_report": [xlsx("report.xlsx")],
            "undertaking_form": [pdf("undertaking-form.pdf")],
        },
    )


#: The milestones that belong to the PHR & Health Locker track.
PHR_KEYS = ("p1", "p2", "p3", "p4")


@pytest.fixture
def environment(settings, tmp_path, lgd_lookup):
    settings.STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
        },
    }
    settings.MEDIA_ROOT = tmp_path
    cache.clear()
    applicant = UserFactory()
    admin = UserFactory(is_superuser=True, is_staff=True, is_nha_team=True)
    reviewer = ReviewerFactory(is_nha_team=True, is_staff=True)
    outsider = UserFactory()
    org = Organisation.objects.create(name="Test health systems")
    Membership.objects.create(organisation=org, user=applicant, role="owner")
    item = services.organisation_review(org, applicant)
    item, form, saved = services.save_review_form(
        item,
        applicant,
        data=organisation_data(),
        files={"supporting_document": pdf()},
        submit=True,
    )
    assert saved, form.errors
    services.assign_review(item, admin, reviewer)
    services.decide(item, reviewer, action="approve", note="Identity verified.")
    org.refresh_from_db()
    product, form = services.register_product(org, applicant, data=product_data())
    assert product, form.errors
    ready(product)
    return {
        "applicant": applicant,
        "admin": admin,
        "reviewer": reviewer,
        "outsider": outsider,
        "org": org,
        "product": product,
    }


def pending_exits(client, *tracks):
    """Each programme's pending milestone requests, from its dashboard view."""
    url = reverse("experiences:assess-dashboard")
    return {
        track: client.get(url, {"track": track}).context["exit"]["pending"]["count"]
        for track in tracks
    }


def exits(track):
    """The queue narrowed to one programme's exit forms, as its dashboard links."""
    return {"item": "milestones", "track": track}


def ready(product):
    """Provisioned and holding a callback URL, as the milestones expect."""
    provision_inline(product)
    ProductCredential.objects.filter(product=product).update(
        callback_url="https://integrator.example/callback",
    )
    product.refresh_from_db()


#: A solution type of Other leaves the HIE-CM and PHR milestones to the
#: integrator; every other type fixes them.
OTHER_TYPE = {"solution_type": ["other"], "solution_type_other": "Test fixture"}


def registered_as_other(product):
    """Re-register the product as Other, so an edit may change HIE-CM and PHR."""
    Product.objects.filter(pk=product.pk).update(solution_type=["other"])
    product.refresh_from_db()


def phr_product(environment):
    """The PHR product, registered the first time a test asks for a PHR phase.

    HIE-CM and PHR cannot be applied for together, so the two tracks need two
    products. Tests that never touch a PHR phase never pay for this one.
    """
    if "phr_product" not in environment:
        product, form = services.register_product(
            environment["org"],
            environment["applicant"],
            data={
                **product_data("Test PHR application"),
                "solution_type": ["health_locker"],
                "applied_milestones": [f"PHR:{key}" for key in PHR_KEYS],
            },
        )
        assert product, form.errors
        ready(product)
        environment["phr_product"] = product
    return environment["phr_product"]


def nhcx_product(environment):
    """A product on HIE-CM and NHCX, the two tracks that share one evidence form.

    Registered the first time a test needs two tracks on a single product, as
    HIE-CM and PHR no longer can be.
    """
    if "nhcx_product" not in environment:
        product, form = services.register_product(
            environment["org"],
            environment["applicant"],
            data={
                **product_data("Test claims application"),
                "solution_type": ["hmis"],
                "applied_milestones": [
                    "HIE-CM:m1",
                    "HIE-CM:m2",
                    "HIE-CM:m3",
                    "HIE-CM:m4",
                    "NHCX:nhcx_payer",
                ],
            },
        )
        assert product, form.errors
        ready(product)
        environment["nhcx_product"] = product
    return environment["nhcx_product"]


def product_for(environment, key):
    if key in PHR_KEYS:
        return phr_product(environment)
    return environment["product"]


def milestone(environment, key="m1"):
    product = product_for(environment, key)
    return product.milestones.get(key=key).application.review_item


def clear_callback_url(environment, key="m1"):
    ProductCredential.objects.filter(
        product=product_for(environment, key),
    ).update(callback_url="")


def submit(environment, key="m1"):
    """UHI participation answers a different form and needs no attachments."""
    uhi = key == "uhi1"
    item, form, saved = services.save_review_form(
        milestone(environment, key),
        environment["applicant"],
        data=uhi_data() if uhi else evidence_data(),
        files=None if uhi else files(),
        submit=True,
    )
    assert saved, form.errors
    return item


def submit_together(environment, key, *others):
    """One exit covering several milestones, as the track page sends it."""
    lead = milestone(environment, key)
    joining = [milestone(environment, other) for other in others]
    data = evidence_data()
    for item in joining:
        data[f"milestone_{item.pk}_start_date"] = data["start_date"]
        data[f"milestone_{item.pk}_end_date"] = data["end_date"]
    _item, form, saved = services.save_review_forms(
        lead,
        environment["applicant"],
        data=data,
        files=files(),
        expected_revision=lead.selected_submission_id,
        additional_revisions={item.pk: item.selected_submission_id for item in joining},
        page_keys=[key, *others],
    )
    assert saved, form.errors
    return [milestone(environment, each) for each in (key, *others)]


def approve(environment, key="m1"):
    submit(environment, key)
    return approve_submitted(environment, key)


def approve_submitted(environment, key="m1"):
    item = milestone(environment, key)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    return services.decide(
        item,
        environment["reviewer"],
        action="approve",
        note="Approved with gateway handoff.",
    )


def review_page(environment, key="m1"):
    """The staff product page where a request is reviewed."""
    return reverse(
        "experiences:product-detail",
        args=[product_for(environment, key).reference],
    )


def review_section(html, item):
    """One request's card on the staff product page, nested details and all."""
    start = html.index(f'id="review-{item.pk}"')
    depth = 1
    for tag in re.finditer(r"<(/?)details\b", html[start:]):
        depth += -1 if tag.group(1) else 1
        if not depth:
            return html[start : start + tag.end()]
    msg = f"Request {item.pk}'s card is not closed."
    raise AssertionError(msg)


def waiting_on(environment, key):
    item = milestone(environment, key)
    return [prerequisite.name for prerequisite in services.pending_prerequisites(item)]


def reverify(environment):
    """Organisation details resubmitted, so verification is pending again."""
    item = environment["org"].review_items.get(kind="organisation_verification")
    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data=organisation_data(),
        files={"supporting_document": pdf()},
        submit=True,
    )
    assert saved, form.errors
    environment["org"].refresh_from_db()
    assert not environment["org"].is_verified
    return item


def test_each_track_runs_in_order_from_its_own_identity_milestone(environment):
    product = environment["product"]
    assert product.milestones.filter(key="m1").count() == 1
    assert TRACK_MAP["PHR"].keys == ("p1", "p2", "p3", "p4")
    assert TRACK_MAP["PHR"].name == "PHR & Health Locker"
    assert "HealthLocker" not in TRACK_MAP
    assert TRACK_MAP["NHCX"].keys == ("nhcx_payer", "nhcx_provider", "nhcx_patient_app")
    assert get_program().track_milestones(TRACK_MAP["PHR"]) == (
        "p1",
        "p2",
        "p3",
        "p4",
    )
    # UHI opens on whichever identity milestone the product carries; an NHCX
    # payer needs M1 and M3, a provider M1 and M2, a patient app P1.
    assert MILESTONES["nhcx_payer"].predecessor == ("m1", "m3")
    assert MILESTONES["nhcx_provider"].predecessor == ("m1", "m2")
    assert MILESTONES["nhcx_patient_app"].predecessor == "p1"
    assert MILESTONES["uhi1"].predecessor == ("m1", "p1")
    for key in ("m2", "m3", "m4"):
        assert waiting_on(environment, key) == ["M1 - ABHA Creation and Verification"]
    assert waiting_on(environment, "uhi1") == ["M1 - ABHA Creation and Verification"]
    assert waiting_on(environment, "p1") == []
    for key in ("p2", "p3"):
        assert waiting_on(environment, key) == ["P1 - Registration and login"]
    assert waiting_on(environment, "p4") == [
        "P1 - Registration and login",
        "P2 - Consents Management",
        "P3 - Subscription",
    ]
    approve(environment)
    for key in ("m2", "m3", "p1"):
        assert waiting_on(environment, key) == []
    assert waiting_on(environment, "uhi1") == []
    assert product.outcomes.filter(outcome_type="milestone_approval").exists()


def test_a_review_waits_on_every_earlier_milestone_and_the_organisation(environment):
    """Earliest first, so a reviewer can see where the chain is held up."""
    reverify(environment)

    for key in ("m3", "m4"):
        assert waiting_on(environment, key) == [
            "organisation verification",
            "M1 - ABHA Creation and Verification",
        ]
    assert waiting_on(environment, "p1") == ["organisation verification"]


def test_uhi_shows_m1_and_m2_as_prerequisites_it_does_not_offer(environment):
    """M1 is one shared record, so approving it completes it on UHI too."""
    assert TRACK_MAP["UHI"].keys == ("uhi1",)
    assert get_program().track_milestones(TRACK_MAP["UHI"]) == (
        "m1",
        "p1",
        "m2",
        "uhi1",
    )
    product = environment["product"]
    assert product.milestones.filter(key="m1").count() == 1

    approve(environment)

    assert product.milestones.get(key="m1").application.status == "approved"


def test_a_shared_milestone_names_the_other_tracks_not_an_owner(environment):
    """M1 is offered by HIE-CM; every track that depends on it names the rest."""
    program = get_program()

    assert set(program.shared_with("m1", "HIE-CM")) == {"UHI", "NHCX"}
    assert program.shared_with("m3", "HIE-CM") == ("NHCX",)
    assert program.shared_with("p1", "PHR") == ("UHI", "NHCX")
    assert program.shared_with("p4", "PHR") == ()
    assert MILESTONES["p4"].code == "P4"


def test_a_tracks_description_names_its_shared_milestones():
    """Each track names the identity milestone the others reach it through."""
    program = get_program()
    assert program.shared_note("PHR") == "P1 is shared with UHI and NHCX."
    assert program.shared_note("HIE-CM") == (
        "M1 is shared with UHI and NHCX. M2 is shared with UHI and NHCX. "
        "M3 is shared with NHCX."
    )
    assert program.shared_note("UHI") == (
        "M1 is shared with HIE-CM and NHCX. P1 is shared with PHR and NHCX. "
        "M2 is shared with HIE-CM and NHCX."
    )


def test_a_predecessor_no_track_offers_can_never_unlock():
    class Stranded(get_program()):
        key = "stranded"
        tracks = (TrackDefinition("UHI", "UHI", "", ("uhi1",)),)

    with pytest.raises(ImproperlyConfigured, match="can never unlock"):
        Stranded.validate()


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("UHI", "Shared with HIE-CM"),
        ("HIE-CM", "Shared with UHI"),
    ],
)
def test_the_shared_m1_note_follows_the_catalogue_not_a_hardcoded_track(
    environment,
    client,
    code,
    expected,
):
    """The tile names only the tracks this product applied for. NHCX shares M1 in
    the catalogue, so the track description names it, but no tile does."""
    client.force_login(environment["applicant"])

    html = client.get(
        reverse("experiences:track", args=[environment["product"].reference, code]),
    ).content.decode()

    assert f'<span class="ui-milestone-tile-alias">{expected}</span>' in html


def test_uhi_participation_is_recorded_rather_than_decided(environment):
    """Legacy never reviewed UHI, so submitting is the whole process."""
    approve(environment)
    approve(environment, "m2")

    item = submit(environment, "uhi1")

    assert item.status == ReviewItem.Status.APPROVED
    assert item.decided_at is not None
    assert item.decided_by is None
    assert item.application.status == "approved"
    assert item.selected_submission.data["uhi_role"] == ["eua"]


def test_a_recorded_uhi_application_still_reaches_the_queue(environment, client):
    approve(environment)
    approve(environment, "m2")
    item = submit(environment, "uhi1")
    client.force_login(environment["admin"])

    page = client.get(
        reverse("experiences:queue"),
        {"scope": "decided"},
        HTTP_HX_REQUEST="true",
    )

    assert item in [
        review for entry in page.context["page"] for review in entry.matching_reviews
    ]


def test_nobody_decides_a_uhi_application_twice(environment):
    approve(environment)
    approve(environment, "m2")
    item = submit(environment, "uhi1")
    services.assign_review(item, environment["admin"], environment["reviewer"])

    with pytest.raises(ValidationError, match="not awaiting a decision"):
        services.decide(item, environment["reviewer"], action="approve")


def test_uhi_answers_can_be_corrected_after_recording(environment):
    approve(environment)
    approve(environment, "m2")
    item = submit(environment, "uhi1")

    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data={**uhi_data(), "uhi_role": ["hspa"]},
        submit=True,
    )

    assert saved, form.errors
    assert item.selected_submission.data["uhi_role"] == ["hspa"]
    assert item.status == ReviewItem.Status.APPROVED
    assert item.history.filter(action="Record updated").exists()


def test_uhi_opens_and_submits_with_m1_alone_even_without_m2(environment, client):
    """UHI only needs M1: a product can apply for it without ever choosing M2."""
    product, form = services.register_product(
        environment["org"],
        environment["applicant"],
        data={
            **product_data("M1 and UHI only"),
            **OTHER_TYPE,
            "applied_milestones": ["HIE-CM:m1", "UHI:uhi1"],
        },
    )
    assert product, form.errors
    provision_inline(product)
    ProductCredential.objects.filter(product=product).update(
        callback_url="https://integrator.example/callback",
    )
    product.refresh_from_db()
    m1 = product.milestones.get(key="m1").application.review_item
    uhi = product.milestones.get(key="uhi1").application.review_item
    assert not product.milestones.filter(key="m2").exists()
    assert [review.pk for review in services.unsubmitted_prerequisites(uhi)] == [m1.pk]

    client.force_login(environment["applicant"])
    url = reverse("experiences:track", args=[product.reference, "UHI"])
    locked_html = client.get(url, {"milestone": "uhi1"}).content.decode()
    assert "Milestone locked" in locked_html
    assert "opens once" in locked_html
    assert ">M1 - ABHA Creation and Verification</a> is su" in locked_html

    item, form, saved = services.save_review_form(
        m1,
        environment["applicant"],
        data=evidence_data(),
        files=files(),
        submit=True,
    )
    assert saved, form.errors

    assert services.unsubmitted_prerequisites(uhi) == []
    open_html = client.get(url, {"milestone": "uhi1"}).content.decode()
    assert "Milestone locked" not in open_html
    assert "data-request-submit" in open_html

    item, form, saved = services.save_review_form(
        uhi,
        environment["applicant"],
        data=uhi_data(),
        submit=True,
    )
    assert saved, form.errors
    assert item.status == ReviewItem.Status.IN_REVIEW


def test_uhi_submitted_before_m1_is_approved_is_recorded_when_it_is(
    environment,
):
    submit_together(environment, "m1", "m2")
    uhi = submit(environment, "uhi1")
    assert uhi.status == ReviewItem.Status.IN_REVIEW
    assert uhi.application.status == "under_review"
    services.assign_review(uhi, environment["admin"], environment["reviewer"])
    for action in ("reject", "query"):
        with pytest.raises(ValidationError, match="recorded once its prerequisites"):
            services.decide(uhi, environment["reviewer"], action=action, note="Hold.")

    approve_submitted(environment)

    uhi.refresh_from_db()
    assert services.overridden_prerequisites(uhi) == []
    assert uhi.status == ReviewItem.Status.APPROVED
    assert uhi.decided_by is None
    assert ReviewItem.objects.get(pk=uhi.pk).application.status == "approved"
    assert uhi.history.filter(action="Recorded", actor=None).exists()


def test_an_approval_carries_the_reviewer_s_note(environment):
    """An approval says why, in the reviewer's own words, as a rejection does."""
    item = submit(environment)
    reviewer = environment["reviewer"]
    services.assign_review(item, environment["admin"], reviewer)

    with pytest.raises(ValidationError, match="Enter the decision note"):
        services.decide(item, reviewer, action="approve")
    with pytest.raises(ValidationError, match="Use at least 10 characters"):
        services.decide(item, reviewer, action="approve", note="Fine.")

    item = services.decide(item, reviewer, action="approve", note="Evidence checked.")

    assert (item.status, item.decision_note) == ("approved", "Evidence checked.")


def test_a_reviewer_can_override_uhi_s_unmet_prerequisite(environment):
    """An admin can approve UHI early instead of waiting for M1 to be approved."""
    submit(environment)
    uhi = submit(environment, "uhi1")
    reviewer = environment["reviewer"]
    services.assign_review(uhi, environment["admin"], reviewer)

    assert [
        prerequisite.name for prerequisite in services.pending_prerequisites(uhi)
    ] == ["M1 - ABHA Creation and Verification"]
    assert services.override_blockers(uhi) == []

    with pytest.raises(ValidationError, match="Use at least 10 characters"):
        services.decide(uhi, reviewer, action="approve", note="Short")

    services.decide(
        uhi,
        reviewer,
        action="approve",
        note="Approving ahead of M1 for a pilot integration.",
    )

    uhi.refresh_from_db()
    assert uhi.status == ReviewItem.Status.APPROVED
    assert uhi.decided_by == reviewer
    assert uhi.decision_note == "Approving ahead of M1 for a pilot integration."
    assert uhi.application.status == "approved"
    event = uhi.history.get(action="Approved (prerequisites overridden)")
    assert event.actor == reviewer
    assert event.detail["overridden_prerequisites"] == [
        "M1 - ABHA Creation and Verification",
    ]


def test_an_override_still_needs_organisation_verification(environment):
    """Overriding the milestone chain never bypasses organisation verification."""
    submit(environment)
    submit(environment, "uhi1")
    reverify(environment)
    uhi = milestone(environment, "uhi1")
    services.assign_review(
        uhi,
        environment["admin"],
        environment["reviewer"],
    )

    assert services.overridden_prerequisites(uhi) == []
    with pytest.raises(ValidationError, match="organisation verification"):
        services.decide(
            uhi,
            environment["reviewer"],
            action="approve",
            note="Trying to override anyway.",
        )


def test_a_waiting_uhi_application_is_recorded_once_verification_is_approved(
    environment,
):
    """Verification is no milestone's dependency, but approving it still counts.

    Nothing waits this way today, so this is a request filed before that rule.
    """
    approve(environment)
    approve(environment, "m2")
    verification = reverify(environment)
    with patch(
        "ohc_experience.abdm.definitions.verification_wait_reason",
        return_value="",
    ):
        uhi = submit(environment, "uhi1")
    assert uhi.status == ReviewItem.Status.IN_REVIEW
    services.assign_review(verification, environment["admin"], environment["reviewer"])

    services.decide(
        verification,
        environment["reviewer"],
        action="approve",
        note="Organisation identity verified.",
    )

    uhi.refresh_from_db()
    assert uhi.status == ReviewItem.Status.APPROVED


def test_milestones_are_submitted_in_order_and_decided_in_order(environment):
    """Submitting M1 opens M2, but M2 is decided only once M1 is approved."""
    with pytest.raises(
        ValidationError,
        match="once M1 - ABHA Creation and Verification is submitted",
    ):
        submit(environment, "m2")
    _m1, m2 = submit_together(environment, "m1", "m2")
    assert m2.status == ReviewItem.Status.IN_REVIEW
    services.assign_review(m2, environment["admin"], environment["reviewer"])
    for action in ("approve", "reject"):
        with pytest.raises(
            ValidationError,
            match="once M1 - ABHA Creation and Verification is approved",
        ):
            services.decide(m2, environment["reviewer"], action=action, note="Not yet.")
    services.decide(
        m2,
        environment["reviewer"],
        action="query",
        note="Which cases cover consent expiry?",
        field_key="functional_report",
    )

    approve_submitted(environment)
    query = m2.queries.get()
    services.reply_query(query, environment["applicant"], "Cases 3 and 4.")
    services.resolve_query(query, environment["reviewer"])
    services.decide(
        m2,
        environment["reviewer"],
        action="approve",
        note="Cases 3 and 4 confirmed.",
    )

    m2.refresh_from_db()
    assert m2.status == ReviewItem.Status.APPROVED


def test_a_request_left_open_by_a_new_verification_waits_for_it(environment):
    item = submit(environment)
    reverify(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])

    with pytest.raises(ValidationError) as error:
        services.decide(item, environment["reviewer"], action="approve")

    assert error.value.messages == [
        "Approve or reject this request once organisation verification is approved.",
    ]


def test_reviewers_with_grants_decide_whoever_is_assigned(environment):
    item = submit(environment)
    for actor in [environment["applicant"], environment["outsider"]]:
        with pytest.raises(PermissionDenied):
            services.decide(item, actor, action="approve")
    writer = UserFactory(is_nha_team=True)
    AccessGrant.objects.create(
        user=writer,
        program="abdm",
        area=AccessGrant.Area.REVIEW,
        category="HIE-CM",
        can_read=True,
        can_write=True,
    )
    # Raising queries does not include choosing the reviewer; approving does.
    with pytest.raises(PermissionDenied):
        services.assign_review(item, writer, writer)
    services.assign_review(item, environment["reviewer"], writer)
    item.refresh_from_db()
    assert item.assignee == writer
    with pytest.raises(ValidationError):
        services.assign_review(item, environment["admin"], environment["applicant"])
    # Assigned to someone else, the reviewer's grant still lets them decide.
    services.assign_review(item, environment["admin"], environment["admin"])
    services.decide(
        item,
        environment["reviewer"],
        action="approve",
        note="Evidence accepted.",
    )
    item.refresh_from_db()
    assert item.assignee == environment["admin"]
    with pytest.raises(ValidationError):
        services.decide(
            item,
            environment["reviewer"],
            action="reject",
            note="Late change",
        )


def test_queries_pause_until_all_answered_and_resolved(environment):
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    for field in ["wasa_agency", "functional_report"]:
        services.decide(
            item,
            environment["reviewer"],
            action="query",
            note="Please clarify this field.",
            field_key=field,
        )
    first, second = item.queries.all()
    services.reply_query(first, environment["applicant"], "Confirmed the scope.")
    item.refresh_from_db()
    assert item.status == "query_raised"
    with pytest.raises(ValidationError, match="Use Edit on this request"):
        services.save_review_form(item, environment["applicant"], data=evidence_data())
    services.reply_query(second, environment["applicant"], "See case 14.")
    item.refresh_from_db()
    assert item.status == "in_review"
    with pytest.raises(ValidationError, match="Resolve"):
        services.decide(item, environment["reviewer"], action="approve")
    services.resolve_query(first, environment["reviewer"])
    services.resolve_query(second, environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="approve",
        note="Both queries resolved.",
    )
    assert item.history.filter(action="Query answered").count() == 2
    answered = [m for m in mail.outbox if "Query answered" in m.body]
    assert len(answered) == 2


def test_an_assignment_is_mailed_to_the_reviewer_not_the_integrator(environment):
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])

    assigned = mail.outbox[-1]
    assert "Assigned to you" in assigned.body
    assert assigned.cc == [environment["reviewer"].email]


def test_query_mail_keeps_typed_punctuation_as_written(environment):
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="query",
        note='Isn\'t the R&D report "final"?',
        field_key="functional_report",
    )
    services.reply_query(item.queries.get(), environment["applicant"], "It's final.")

    raised, answered = mail.outbox[-2:]
    assert 'Isn\'t the R&D report "final"?' in raised.body
    assert "It's final." in answered.body


def test_a_product_edit_applies_at_once_without_a_review(environment):
    product = environment["product"]
    registered_at = product.registered_at
    registration = product.review_items.get(kind="product_registration")
    assert registration.status == ReviewItem.Status.APPROVED

    item, form, saved = services.save_review_form(
        registration,
        environment["applicant"],
        data={
            **product_data(),
            "applied_milestones": [*product.applied_milestones, "NHCX:nhcx_provider"],
        },
        submit=True,
    )

    assert saved, form.errors
    assert item.status == ReviewItem.Status.APPROVED
    assert item.decided_by is None
    assert item.history.filter(action="Record updated").exists()
    product.refresh_from_db()
    assert "NHCX:nhcx_provider" in product.applied_milestones
    assert product.milestones.get(key="nhcx_provider").enabled
    assert product.registered_at == registered_at
    with pytest.raises(
        ValidationError,
        match="Only a request under review can be opened for editing",
    ):
        services.withdraw(item, environment["applicant"])


def test_an_nhcx_role_added_by_an_edit_waits_on_both_its_milestones(environment):
    product = environment["product"]
    registration = product.review_items.get(kind="product_registration")

    _item, form, saved = services.save_review_form(
        registration,
        environment["applicant"],
        data={
            **product_data(),
            "applied_milestones": [*product.applied_milestones, "NHCX:nhcx_payer"],
        },
        submit=True,
    )

    assert saved, form.errors
    payer = product.milestones.get(key="nhcx_payer").application
    assert sorted(payer.dependencies.values_list("milestone__key", flat=True)) == [
        "m1",
        "m3",
    ]


def test_a_milestone_under_review_is_named_when_an_edit_removes_it(environment):
    product = phr_product(environment)
    registered_as_other(product)
    submit(environment, "p1")
    registration = product.review_items.get(kind="product_registration")

    # UHI stands alone, so it is a valid selection that drops every PHR phase.
    with pytest.raises(ValidationError, match="P1 is under review"):
        services.save_review_form(
            registration,
            environment["applicant"],
            data={**product_data(), **OTHER_TYPE, "applied_milestones": ["UHI:uhi1"]},
            submit=True,
        )


def test_the_product_form_saves_changes_rather_than_requesting_review(
    environment,
    client,
):
    product = environment["product"]
    client.force_login(environment["applicant"])

    html = client.get(
        reverse("experiences:product-edit", args=[product.reference]),
    ).content.decode()

    assert re.search(r">\s*Save changes\s*<", html)
    assert "for review" not in html
    assert 'Edit<span class="sr-only"> this request</span>' not in html


def test_a_later_milestone_opens_for_evidence_before_the_earlier_is_approved(
    environment,
    client,
):
    submit_together(environment, "m1", "m2")
    client.force_login(environment["applicant"])
    url = reverse(
        "experiences:track",
        args=[environment["product"].reference, "HIE-CM"],
    )

    m3 = client.get(url, {"milestone": "m3"}).content.decode()
    m2 = client.get(url, {"milestone": "m2"}).content.decode()

    assert "data-request-submit" in m3
    assert "Milestone locked" not in m3
    assert (
        "It can be approved once M1 - ABHA Creation and Verification is approved." in m2
    )


def test_registering_a_product_records_it_without_a_review(environment):
    product, form = services.register_product(
        environment["org"],
        environment["applicant"],
        data=product_data("Second product"),
    )
    assert product, form.errors
    item = product.review_items.get(kind="product_registration")

    assert item.status == ReviewItem.Status.APPROVED
    assert item.application.status == "approved"
    assert product.registered_at == item.decided_at
    assert item.history.filter(action="Recorded").exists()
    assert not item.history.filter(action="Requested review").exists()
    notice = mail.outbox[-1]
    assert "Product Registration" in notice.subject
    assert "has registered a new product, Second product" in notice.body
    assert "Solution type: Clinic HMIS\n" in notice.body


def test_a_product_reference_is_app_the_year_and_its_number(environment):
    product = environment["product"]
    year = timezone.localdate().year

    assert product.reference == f"APP-{year}-{product.pk:05d}"


def test_withdraw_and_resubmit_preserves_original_fields_and_files(environment):
    item = submit(environment)
    original = item.selected_submission
    original_data = dict(original.data)
    services.withdraw(item, environment["applicant"])
    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data={**evidence_data(), "wasa_agency": "M/s A3S Tech & Company"},
        submit=True,
    )
    assert saved, form.errors
    original.refresh_from_db()
    assert original.data == original_data
    assert item.selected_submission.pk != original.pk
    assert item.selected_submission.revision == 2
    assert item.selected_submission.attachments.count() == original.attachments.count()
    assert item.resubmission_count == 1
    assert item.history.filter(action="Opened for editing").exists()


def test_reuse_pins_revision_without_mutating_approved_application(environment):
    first = approve(environment)
    pin = first.selected_submission_id
    second = milestone(environment, "m2")
    services.reuse_evidence(second, environment["applicant"])
    second.refresh_from_db()
    assert second.selected_submission_id == pin
    second, form, saved = services.save_review_form(
        second,
        environment["applicant"],
        data={**evidence_data(), "wasa_agency": "M/s ANB Solutions Private Limited"},
        submit=True,
    )
    assert saved, form.errors
    first.refresh_from_db()
    assert first.selected_submission_id == pin
    assert second.selected_submission.submission_number == 2
    assert second.selected_submission.revision == 1
    assert second.form_id == first.form_id


def test_multiple_evidence_append_remove_keeps_history(environment):
    uploads = files()
    uploads.setlist("supporting_evidence", [pdf("one.pdf"), pdf("two.pdf")])
    item, form, saved = services.save_review_form(
        milestone(environment),
        environment["applicant"],
        data=evidence_data(),
        files=uploads,
        submit=False,
    )
    assert saved, form.errors
    before = item.selected_submission
    removed = before.attachments.get(original_name="one.pdf")
    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data={
            **evidence_data(),
            "remove_files__supporting_evidence": [str(removed.pk)],
        },
        files=MultiValueDict(
            {"supporting_evidence": [pdf("three.pdf"), pdf("four.pdf")]},
        ),
        submit=True,
    )
    assert saved, form.errors
    assert set(
        item.selected_submission.attachments.filter(
            field_key="supporting_evidence",
        ).values_list("original_name", flat=True),
    ) == {"two.pdf", "three.pdf", "four.pdf"}
    assert set(
        before.attachments.filter(field_key="supporting_evidence").values_list(
            "original_name",
            flat=True,
        ),
    ) == {"one.pdf", "two.pdf"}


def test_stale_form_cannot_overwrite_teammate(environment):
    item = milestone(environment)
    services.save_review_form(
        item,
        environment["applicant"],
        data={"wasa_agency": evidence_data()["wasa_agency"]},
    )
    with pytest.raises(ValidationError, match="teammate"):
        services.save_review_form(
            item,
            environment["applicant"],
            data=evidence_data(),
            expected_revision="",
        )


def test_approved_track_selection_cannot_be_removed(environment):
    approve(environment)
    registered_as_other(environment["product"])
    registration = environment["product"].review_items.get(
        kind="product_registration",
    )
    with pytest.raises(ValidationError, match="Approved milestones"):
        services.save_review_form(
            registration,
            environment["applicant"],
            data={**product_data(), **OTHER_TYPE, "applied_milestones": ["UHI:uhi1"]},
            submit=True,
        )


def test_date_and_pdf_validation_and_required_documents():
    form = ExitEvidenceForm(data=evidence_data())
    assert not form.is_valid()
    assert "functional_report" in form.errors
    fake = SimpleUploadedFile(
        "fake.pdf",
        b"<html>not a pdf</html>",
        content_type="application/pdf",
    )
    form = ExitEvidenceForm(
        data=evidence_data(),
        files={"functional_certificate": fake, "functional_report": xlsx()},
    )
    assert not form.is_valid()
    assert "Upload a PDF" in str(form.errors)
    data = evidence_data()
    form = ExitEvidenceForm(data={**data, "end_date": "2000-01-01"}, files=files())
    assert not form.is_valid()
    assert "end_date" in form.errors
    assert ExitEvidenceForm(
        data={"wasa_agency": evidence_data()["wasa_agency"]},
        draft=True,
    ).is_valid()


def test_hiecm_and_phr_are_alternatives_and_the_locker_closes_phr():
    def form(*selections):
        return ProductRegistrationForm(
            data={
                **product_data(),
                **OTHER_TYPE,
                "applied_milestones": list(selections),
            },
        )

    # P1 is the PHR track's own identity milestone; it no longer needs M1.
    assert form("PHR:p1").is_valid()
    assert form("HIE-CM:m1").is_valid()
    assert not form("HIE-CM:m1", "PHR:p1").is_valid()
    # The locker is the last PHR phase, so it arrives after P1 to P3.
    assert form("PHR:p1", "PHR:p2", "PHR:p3", "PHR:p4").is_valid()
    assert not form("PHR:p4").is_valid()


def test_credentials_encrypted_audited_rate_limited_and_not_in_outcomes(
    environment,
    client,
):
    product = environment["product"]
    credential = ProductCredential.objects.get(product=product)
    plain = credentials.cipher().decrypt(credential.encrypted_secret.encode()).decode()
    outcome = product.outcomes.get(outcome_type="sandbox_credentials")
    assert plain not in str(outcome.data)
    assert plain not in credential.encrypted_secret
    url = reverse("experiences:credentials", args=[environment["product"].reference])
    client.force_login(environment["applicant"])
    response = client.get(url)
    assert response.status_code == 200
    assert plain not in response.content.decode()
    response = client.post(url, {"intent": "reveal"}, HTTP_HX_REQUEST="true")
    assert response.status_code == 200
    assert plain in response.content.decode()
    assert "no-store" in response["Cache-Control"]
    assert AuditEvent.objects.filter(action="Client secret revealed").count() == 1
    for _ in range(4):
        credentials.reveal(credential, environment["applicant"])
    with pytest.raises(ValidationError, match="Too many"):
        credentials.reveal(credential, environment["applicant"])
    client.force_login(environment["reviewer"])
    assert client.get(url).status_code == 403
    assert client.post(url, {"intent": "reveal"}).status_code == 403


def test_rotation_replaces_the_stored_secret(environment):
    product = environment["product"]
    credential = ProductCredential.objects.get(product=product)
    first = credentials.reveal(credential, environment["applicant"])

    credentials.rotate(credential, environment["applicant"])

    credential.refresh_from_db()
    assert credentials.reveal(credential, environment["applicant"]) != first


def test_revoke_switches_every_system_off_and_closes_the_panel(
    environment,
    django_capture_on_commit_callbacks,
):
    product = environment["product"]
    credential = ProductCredential.objects.get(product=product)

    with django_capture_on_commit_callbacks(execute=True):
        credentials.revoke(credential, environment["admin"])

    credential.refresh_from_db()
    assert credential.status == "revoked"
    assert credential.encrypted_secret == ""
    assert set(
        ProvisionedResource.objects.filter(product=product).values_list(
            "state",
            flat=True,
        ),
    ) == {ProvisionedResourceState.DISABLED}
    with pytest.raises(ValidationError, match="no longer active"):
        credentials.reveal(credential, environment["applicant"])


def test_permission_boundaries_and_all_portal_pages_render(environment, client):
    product = environment["product"]
    approve(environment)
    item = submit(environment, "m2")
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="query",
        note="Explain evidence.",
    )
    client.force_login(environment["applicant"])
    paths = [
        reverse("experiences:products"),
        product.get_absolute_url(),
        reverse("experiences:organisation"),
        reverse("experiences:product-edit", args=[product.reference]),
        reverse("experiences:pending-queries"),
        reverse("experiences:events"),
        reverse("experiences:support"),
        reverse("experiences:submission", args=[item.pk, item.selected_submission_id]),
    ]
    paths += [
        reverse("experiences:track", args=[product.reference, code])
        for code in TRACK_MAP
    ]
    for path in paths:
        response = client.get(path, HTTP_HX_REQUEST="true")
        assert response.status_code == 200, path
        assert b'id="portal"' in response.content, path
    assert client.get(reverse("experiences:queue")).status_code == 403
    client.force_login(environment["outsider"])
    assert client.get(product.get_absolute_url()).status_code == 404
    file = item.selected_submission.attachments.first()
    assert (
        client.get(reverse("experiences:attachment", args=[file.pk])).status_code == 404
    )
    client.force_login(environment["reviewer"])
    for path in [
        reverse("experiences:assess-dashboard"),
        reverse("experiences:queue"),
        item.get_absolute_url(),
        item.get_absolute_url() + "?action=query&field=wasa_agency",
    ]:
        response = client.get(path)
        assert response.status_code == 200, path
    assert (
        client.get(reverse("experiences:attachment", args=[file.pk])).status_code == 200
    )


def test_historical_schema_is_rendered_after_form_definition_changes(
    environment,
    client,
):
    item = submit(environment)
    snapshot = item.selected_submission
    snapshot.field_schema = [
        {
            "key": "retired_field",
            "label": "Retired audit reference",
            "type": "CharField",
            "choices": [],
        },
    ]
    snapshot.data = {"retired_field": "audit-2025-001"}
    snapshot.save()
    client.force_login(environment["applicant"])
    response = client.get(
        reverse("experiences:submission", args=[item.pk, snapshot.pk]),
    )
    assert b"Retired audit reference" in response.content
    assert b"audit-2025-001" in response.content


def test_audit_events_cannot_be_changed_or_deleted(environment):
    event = AuditEvent.objects.first()
    for operation in [
        lambda: AuditEvent.objects.filter(pk=event.pk).update(action="Changed"),
        lambda: AuditEvent.objects.filter(pk=event.pk).delete(),
        event.save,
        event.delete,
    ]:
        with pytest.raises(ValidationError, match="append-only"):
            operation()


def test_rejected_draft_retains_reason_and_decision_history(environment, client):
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="reject",
        reason="Incomplete documentation",
        note="Revise scope.",
    )
    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data={"wasa_agency": "M/s A3S Tech & Company"},
    )
    assert saved, form.errors
    assert item.status == "rejected"
    assert item.decision_note == "Revise scope."
    assert item.decision_reason == "Incomplete documentation"
    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data=evidence_data(),
        submit=True,
    )
    assert saved, form.errors
    assert item.status == "in_review"
    client.force_login(environment["reviewer"])
    assert pending_exits(client, "HIE-CM") == {"HIE-CM": 1}


def test_track_filter_keeps_shared_m1_on_its_own_track(environment, client):
    item = submit(environment)
    product = environment["product"]
    product.applied_milestones = ["HIE-CM:m1"]
    product.save()
    client.force_login(environment["reviewer"])
    url = reverse("experiences:queue")
    assert item in client.get(url, exits("HIE-CM")).context["page"][0].matching_reviews
    assert not client.get(url, exits("UHI")).context["page"]
    product.applied_milestones.append("UHI:uhi1")
    product.save()
    assert not client.get(url, exits("UHI")).context["page"]


def submit_claims(environment, key):
    product = nhcx_product(environment)
    item, form, saved = services.save_review_form(
        product.milestones.get(key=key).application.review_item,
        environment["applicant"],
        data=evidence_data(),
        files=files(),
        submit=True,
    )
    assert saved, form.errors
    return item


def claims_exit(environment, *keys):
    """One exit on the claims product, covering these milestones."""
    claims = {**environment, "product": nhcx_product(environment)}
    return submit_together(claims, *keys)


def nhcx_reviewer(client):
    staff = UserFactory(is_nha_team=True, is_staff=True)
    AccessGrant.objects.create(
        user=staff,
        program="abdm",
        area="review",
        category="NHCX",
        can_read=True,
        can_write=True,
        can_approve=True,
    )
    client.force_login(staff)
    return staff


def test_track_filter_leaves_out_another_tracks_prerequisite(environment, client):
    m1, _m3, nhcx_payer = claims_exit(environment, "m1", "m3", "nhcx_payer")
    client.force_login(environment["reviewer"])

    def listed(track):
        return [
            review
            for entry in client.get(
                reverse("experiences:queue"),
                {**exits(track), "scope": "all"},
            ).context["page"]
            for review in entry.matching_reviews
        ]

    assert listed("NHCX") == [nhcx_payer]
    assert m1 in listed("HIE-CM")
    assert nhcx_payer not in listed("HIE-CM")
    # NHCX waits on M1 and M3, which this reviewer decides with it.
    assert pending_exits(client, "HIE-CM", "NHCX") == {"HIE-CM": 1, "NHCX": 1}


def test_track_reviewer_sees_the_prerequisite_wait_but_not_the_prerequisite(
    environment,
    client,
):
    m1, _m3, nhcx_payer = claims_exit(environment, "m1", "m3", "nhcx_payer")
    staff = nhcx_reviewer(client)

    queue = client.get(reverse("experiences:queue"), {"scope": "all"})
    rows = [review for entry in queue.context["page"] for review in entry.reviews]
    assert m1 not in rows
    [row] = [review for review in rows if review == nhcx_payer]
    assert [name for name, _status in row.waiting_on] == ["M1", "M3"]
    assert row.queue_state == "blocked"
    assert pending_exits(client, "NHCX") == {"NHCX": 0}

    html = client.get(
        reverse("experiences:product-detail", args=[nhcx_payer.product.reference]),
    ).content.decode()
    assert f'id="review-{m1.pk}"' not in html
    section = review_section(html, nhcx_payer)
    assert "Waiting on prerequisites" in section
    assert "M1 - ABHA Creation and Verification" in section
    assert "M3 - Health Information User Services" in section
    with pytest.raises(ValidationError):
        services.assign_review(m1, environment["admin"], staff)


def test_the_queue_sorts_by_matching_submission_dates(environment, client):
    # Both have to be ready to decide, so M1 is approved before they open.
    approve(environment, "m1")
    older, newer = submit_together(environment, "m2", "m3")
    ReviewItem.objects.filter(pk=older.pk).update(
        submitted_at=timezone.now() - timedelta(days=2),
    )
    older.refresh_from_db()
    client.force_login(environment["reviewer"])

    def listed(**params):
        return client.get(reverse("experiences:queue"), params).context["page"]

    # Requests for one product stay together in either sort direction.
    assert len(listed()) == len(listed(sort="oldest")) == 1
    assert listed()[0].submitted_at == newer.submitted_at
    assert listed(sort="oldest")[0].submitted_at == older.submitted_at
    assert set(listed()[0].matching_reviews) == {older, newer}


def test_organisation_verification_has_a_list_of_its_own(environment, client):
    """The Type filter once found verifications among products; its link now
    leads to the Organisations list, which holds nothing else."""
    milestone_item = submit(environment)
    client.force_login(environment["reviewer"])
    url = reverse("experiences:queue")

    products = client.get(url, {"item": "milestones", "scope": "all"}).context["page"]
    assert milestone_item in [
        review for entry in products for review in entry.matching_reviews
    ]
    response = client.get(url, {"item": "organisation_verification", "scope": "all"})
    assert response.status_code == 302
    assert response["Location"] == f"{url}?scope=all&kind=organisations"
    organisations = client.get(response["Location"]).context["page"]
    assert [entry.review for entry in organisations] == [
        environment["org"].review_items.get(kind=ReviewItem.Kind.ORGANISATION),
    ]


def test_product_registrations_are_records_not_queue_requests(environment, client):
    registration = environment["product"].review_items.get(
        kind="product_registration",
    )
    client.force_login(environment["reviewer"])

    queue = client.get(reverse("experiences:queue")).context["page"]
    organisation = [
        item
        for product in client.get(
            reverse("experiences:organization-detail", args=[environment["org"].slug]),
        ).context["products"]
        for group in product.requests.values()
        for item in group
    ]
    record = client.get(registration.get_absolute_url())

    assert all(registration not in entry.reviews for entry in queue)
    assert registration not in organisation
    assert record.status_code == 200
    assert "data-query-send-form" not in record.content.decode()


def test_the_type_filter_gathers_the_milestones_of_every_track(environment, client):
    abdm = submit(environment)
    locker = submit(environment, "p1")
    organisation = environment["org"].review_items.get(
        kind=ReviewItem.Kind.ORGANISATION,
    )
    client.force_login(environment["reviewer"])

    def listed(track):
        return [
            review
            for entry in client.get(
                reverse("experiences:queue"),
                {**exits(track), "scope": "all"},
            ).context["page"]
            for review in entry.matching_reviews
        ]

    milestones = listed("milestones")
    assert abdm in milestones
    assert locker in milestones
    assert organisation not in milestones
    assert locker not in listed("HIE-CM")


def test_the_product_page_holds_decisions_until_prerequisites_are_approved(
    environment,
    client,
):
    _m1, m2 = submit_together(environment, "m1", "m2")
    client.force_login(environment["reviewer"])

    section = review_section(client.get(review_page(environment)).content.decode(), m2)

    assert "Waiting on prerequisites" in section
    assert "M1 - ABHA Creation and Verification" in section
    # A query can still be raised, and its own form holds no other decision.
    assert "data-query-send-form" in section
    assert 'value="approve"' not in section

    approve_submitted(environment)
    section = review_section(client.get(review_page(environment)).content.decode(), m2)

    assert f'id="decision-hold-{m2.pk}"' not in section


def test_a_waiting_recorded_request_offers_a_reviewer_an_override(
    environment,
    client,
):
    submit_together(environment, "m1", "m2")
    uhi = submit(environment, "uhi1")
    client.force_login(environment["reviewer"])

    section = review_section(
        client.get(review_page(environment)).content.decode(),
        uhi,
    )

    assert f'id="decision-hold-{uhi.pk}"' in section
    assert (
        "recorded automatically once its prerequisites are approved, "
        "or you can approve it now and override that wait."
    ) in section
    assert "data-query-send-form" not in section
    assert "Approve and override prerequisites" in section


def test_the_product_page_records_an_override(environment, client):
    submit(environment)
    uhi = submit(environment, "uhi1")
    url = reverse(
        "experiences:product-detail",
        args=[environment["product"].reference],
    )
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()

    assert "M1 - ABHA Creation and Verification is not yet approved" in html
    assert "Approve and override prerequisites" in html

    response = client.post(
        url,
        {
            "intent": "decision",
            "review_id": str(uhi.pk),
            "revision": str(uhi.selected_submission_id),
            "action": "approve",
            "note": "Approving ahead of M1 for a pilot integration.",
        },
    )

    assert response.status_code == 302
    uhi.refresh_from_db()
    assert uhi.status == ReviewItem.Status.APPROVED
    assert uhi.decided_by == environment["reviewer"]
    assert uhi.history.filter(action="Approved (prerequisites overridden)").exists()


def test_pending_queries_follow_the_selected_product(environment, client):
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="query",
        note="Explain evidence.",
    )
    other, form = services.register_product(
        environment["org"],
        environment["applicant"],
        data=product_data("Second product"),
    )
    assert other, form.errors
    client.force_login(environment["applicant"])

    def queries(product):
        return client.get(
            reverse("experiences:product-queries", args=[product.reference]),
        )

    here = queries(environment["product"])
    assert item in here.context["items"]
    assert here.context["query_count"] == 1

    elsewhere = queries(other)
    assert item not in elsewhere.context["items"]
    assert elsewhere.context["query_count"] == 0


def test_removed_organisation_urls_cannot_bypass_review(environment, client):
    org = environment["org"]
    client.force_login(environment["applicant"])
    for url in ["/settings/organisation/", "/onboarding/"]:
        assert client.post(url, {"name": "Bypassed review"}).status_code == 404
    client.force_login(environment["reviewer"])
    response = client.post(
        f"/ohc/organisations/{org.slug}/verification/",
        {"verification_status": "rejected"},
    )
    assert response.status_code == 404
    org.refresh_from_db()
    assert org.is_verified
    assert org.name != "Bypassed review"


def test_support_members_cannot_reply_or_withdraw(environment, client):
    supporter = UserFactory()
    Membership.objects.create(
        user=supporter,
        organisation=environment["org"],
        role="support",
    )
    item = submit(environment)
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="query",
        note="Clarify scope.",
    )
    client.force_login(supporter)
    response = client.get(
        reverse(
            "experiences:track",
            args=[environment["product"].reference, "HIE-CM"],
        ),
    )
    assert response.status_code == 200
    assert b'Edit<span class="sr-only"> this request</span>' not in response.content
    assert b"Send reply</button>" not in response.content
    with pytest.raises(PermissionDenied):
        services.withdraw(item, supporter)
    with pytest.raises(PermissionDenied):
        services.reply_query(item.queries.get(), supporter, "Reply")


def test_review_mutation_requires_csrf(environment):
    item = submit(environment)
    client = Client(enforce_csrf_checks=True)
    client.force_login(environment["applicant"])
    assert (
        client.post(reverse("experiences:withdraw", args=[item.pk])).status_code == 403
    )
    item.refresh_from_db()
    assert item.pending


def _pending_organisation(environment):
    """An organisation back in verification, with a product registered anyway."""
    org = environment["org"]
    Organisation.objects.filter(pk=org.pk).update(verification_status="pending")
    org.refresh_from_db()
    product, form = services.register_product(
        org,
        environment["applicant"],
        data=product_data("Second product"),
    )
    assert product, form.errors
    return org, product


def _second_product(environment):
    """Another product from the verified organisation."""
    product, form = services.register_product(
        environment["org"],
        environment["applicant"],
        data=product_data("Second product"),
    )
    assert product, form.errors
    return product


def _approve_verification(environment, org):
    item = org.review_items.get(kind="organisation_verification")
    services.save_review_form(
        item,
        environment["applicant"],
        data=organisation_data(),
        files={"supporting_document": pdf()},
        submit=True,
    )
    services.assign_review(item, environment["admin"], environment["reviewer"])
    services.decide(
        item,
        environment["reviewer"],
        action="approve",
        note="Evidence verified.",
    )


def test_registering_waits_for_organisation_verification(environment):
    org, product = _pending_organisation(environment)

    assert not org.is_verified
    assert awaiting_provisioning(product)
    assert not ProductCredential.objects.filter(product=product).exists()


def test_a_verified_organisation_provisions_another_product_at_once(environment):
    product = _second_product(environment)

    assert not awaiting_provisioning(product)
    provision_inline(product)
    assert ProductCredential.objects.get(product=product).status == "active"


def test_verification_starts_the_products_that_waited_for_it(environment):
    first = environment["product"]
    org, second = _pending_organisation(environment)
    first_runs = first.provisioning_runs.count()

    _approve_verification(environment, org)

    assert second.provisioning_runs.filter(started_by=environment["reviewer"]).exists()
    assert first.provisioning_runs.count() == first_runs


def test_reverifying_leaves_running_products_alone(environment):
    """Re-approval must not open a second chain for a product that has one."""
    second = _second_product(environment)
    provision_inline(second)
    org = environment["org"]
    Organisation.objects.filter(pk=org.pk).update(verification_status="pending")
    org.refresh_from_db()
    runs_before = second.provisioning_runs.count()

    _approve_verification(environment, org)

    assert second.provisioning_runs.count() == runs_before


def test_a_reviewer_cannot_start_a_product_before_verification(environment, client):
    _org, product = _pending_organisation(environment)
    url = reverse("experiences:product-detail", args=[product.reference])
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()
    response = client.post(url, {"intent": "retry_provisioning"})

    assert "retry_provisioning" not in html
    assert response.status_code == 403
    assert awaiting_provisioning(product)


def test_an_integrator_cannot_restart_a_chain(environment, client):
    fail_next(ExternalSystem.KEYCLOAK, "create_client", retryable=False)
    product = _second_product(environment)
    provision_inline(product)
    client.force_login(environment["applicant"])

    response = client.post(
        reverse("experiences:product-detail", args=[product.reference]),
        {"intent": "retry_provisioning"},
    )

    assert response.status_code == 403


def test_a_read_only_reviewer_cannot_restart_a_failed_chain(environment, client):
    fail_next(ExternalSystem.WSO2, "create_application", retryable=False)
    product = _second_product(environment)
    provision_inline(product)
    reader = UserFactory(is_nha_team=True, is_staff=True)
    AccessGrant.objects.create(
        user=reader,
        program="abdm",
        area="review",
        category="*",
        can_read=True,
    )
    client.force_login(reader)

    response = client.post(
        reverse("experiences:product-detail", args=[product.reference]),
        {"intent": "retry_provisioning"},
    )

    assert response.status_code == 403


def test_a_reviewer_can_restart_a_failed_chain(environment, client):
    fail_next(ExternalSystem.WSO2, "create_application", retryable=False)
    product = _second_product(environment)
    provision_inline(product)
    assert provisioning_can_be_retried(product)
    url = reverse("experiences:product-detail", args=[product.reference])
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()
    response = client.post(url, {"intent": "retry_provisioning"}, follow=True)

    assert "Retry provisioning</button>" in html
    assert ">Not set up</span>" in html
    assert "Provisioning restarted." in response.content.decode()
    assert product.provisioning_runs.filter(started_by=environment["reviewer"]).exists()


def test_a_reviewer_can_start_a_product_that_was_never_provisioned(
    environment,
    client,
):
    product = _second_product(environment)
    ProvisioningRun.objects.filter(product=product).delete()
    url = reverse("experiences:product-detail", args=[product.reference])
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()
    response = client.post(url, {"intent": "retry_provisioning"}, follow=True)

    assert "Start provisioning</button>" in html
    assert "Provisioning started." in response.content.decode()
    assert product.provisioning_runs.filter(started_by=environment["reviewer"]).exists()


def _reject_registration(product):
    product.review_items.filter(kind="product_registration").update(
        status=ReviewItem.Status.REJECTED,
    )


def test_a_rejected_registration_cannot_be_provisioned(environment, client):
    product = _second_product(environment)
    ProvisioningRun.objects.filter(product=product).delete()
    _reject_registration(product)
    url = reverse("experiences:product-detail", args=[product.reference])
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()
    response = client.post(url, {"intent": "retry_provisioning"})

    assert "registration was rejected, so it cannot be provisioned" in html
    assert re.search(r'value="retry_provisioning"\s+disabled', html)
    assert response.status_code == 403
    assert awaiting_provisioning(product)


def test_verification_skips_a_product_whose_registration_was_rejected(environment):
    org, second = _pending_organisation(environment)
    _reject_registration(second)

    _approve_verification(environment, org)

    assert awaiting_provisioning(second)


def test_a_reviewer_cannot_force_a_retry_the_ledger_does_not_want(
    environment,
    client,
):
    """The button is hidden on a healthy product; posting the intent anyway fails."""
    product = environment["product"]
    url = reverse("experiences:product-detail", args=[product.reference])
    client.force_login(environment["reviewer"])

    html = client.get(url).content.decode()
    response = client.post(url, {"intent": "retry_provisioning"})

    assert "retry_provisioning" not in html
    assert response.status_code == 403


def test_a_rotation_that_cannot_be_stored_says_so(environment):
    credential = ProductCredential.objects.get(product=environment["product"])
    before = stored_secret(environment["product"])

    with (
        patch.object(
            ProductCredential,
            "save",
            side_effect=DatabaseError("connection lost"),
        ),
        pytest.raises(ValidationError, match="Rotate again"),
    ):
        credentials.rotate(credential, environment["applicant"])

    credential.refresh_from_db()
    assert stored_secret(environment["product"]) == before


def test_pdf_validation_keeps_upload_readable_without_network_access():
    document = pdf()
    with patch("socket.create_connection") as connect:
        uploads.validate_pdf(document)
        connect.assert_not_called()
    assert document.tell() == 0
    assert document.read() == b"%PDF-1.4\n%%EOF"


def test_logo_is_an_optional_link():
    field = OrganisationForm().fields["logo"]
    assert field.clean("") == ""
    assert field.clean("https://example.org/logo.png") == "https://example.org/logo.png"
    with pytest.raises(ValidationError, match="valid URL"):
        field.clean("not a link")


def test_the_website_takes_a_bare_domain():
    form = OrganisationForm()
    widget = form.fields["website"].widget

    # A type="url" box makes the browser refuse "example.org" before the form
    # is ever sent, so the address is asked for as text and completed here.
    assert widget.input_type == "text"
    assert widget.attrs["placeholder"] == "https://example.com"
    assert form.fields["website"].clean("example.org") == "https://example.org"
    assert form.fields["website"].clean("http://example.org") == "http://example.org"


def test_an_uploaded_logo_stays_with_its_revision(environment):
    item = environment["org"].review_items.get(kind="organisation_verification")
    uploaded = item.selected_submission
    logo = uploaded.attachments.create(
        field_key="logo",
        file="experience-attachments/logo.png",
        original_name="logo.png",
        size=1,
        uploaded_by=environment["applicant"],
    )
    uploaded.data["logo"] = {"attachment_id": logo.pk, "name": "logo.png", "size": 1}
    uploaded.save(update_fields=["data"])

    assert services.build_form(item)["logo"].value() is None

    item, form, saved = services.save_review_form(
        item,
        environment["applicant"],
        data={**organisation_data(), "logo": "https://example.org/logo.png"},
        submit=True,
    )
    assert saved, form.errors
    assert item.selected_submission.data["logo"] == "https://example.org/logo.png"
    assert not item.selected_submission.attachments.filter(field_key="logo").exists()
    assert uploaded.attachments.get(field_key="logo", is_current=True) == logo


def test_oversized_document_is_rejected():
    document = pdf()
    document.size = uploads.MAX_UPLOAD_BYTES + 1
    with pytest.raises(ValidationError, match="10 MB"):
        uploads.validate_pdf(document)


def test_the_registration_forgets_the_gaps_its_own_answers_fill():
    product = Product(
        solution_type=["other"],
        applied_milestones=["HIE-CM:m1", "PHR:p1", "NHCX:nhcx_provider"],
        metadata={
            legacy.LEGACY_GAPS: [
                legacy.NHCX_ROLE,
                legacy.SOLUTION_TYPE,
                legacy.TRACKS,
            ],
        },
    )

    # The role it holds is the integrator's own once they save the picker.
    note = legacy.UNRECORDED_SOLUTION_TYPE
    assert answered_gaps(product, note) == [legacy.NHCX_ROLE]

    product.solution_type = ["hmis"]
    product.applied_milestones = ["HIE-CM:m1", "HIE-CM:m2", "HIE-CM:m3"]

    assert answered_gaps(product, "") == [
        legacy.SOLUTION_TYPE,
        legacy.TRACKS,
        legacy.NHCX_ROLE,
    ]


def test_a_product_that_really_is_other_answers_in_the_other_box():
    product = Product(solution_type=["other"], applied_milestones=["HIE-CM:m1"])

    assert legacy.SOLUTION_TYPE not in answered_gaps(
        product,
        legacy.EVERY_OPTION_SOLUTION_TYPE,
    )
    assert legacy.SOLUTION_TYPE in answered_gaps(product, "Front desk queue system")


@pytest.mark.django_db
def test_an_organisation_cannot_register_past_its_product_limit(environment, settings):
    settings.EXPERIENCE_MAX_PRODUCTS_PER_ORGANISATION = 1

    product, form = services.register_product(
        environment["org"],
        environment["applicant"],
        data=product_data(name="Second product"),
    )

    assert product is None
    assert "register up to 1 products" in form.non_field_errors()[0]
    assert environment["org"].products.count() == 1


@pytest.mark.django_db
def test_a_decision_is_not_copied_to_an_applicant_who_left_the_team(environment):
    applicant = environment["applicant"]
    item = environment["product"].review_items.get(kind="product_registration")

    notifications.notify_decision(item)
    assert applicant.email in mail.outbox[-1].cc

    Membership.objects.filter(user=applicant).delete()
    notifications.notify_decision(item)
    assert applicant.email not in mail.outbox[-1].cc
