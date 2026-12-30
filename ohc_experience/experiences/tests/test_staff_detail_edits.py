# ruff: noqa: F811
from http import HTTPStatus

import pytest
from django.core.exceptions import PermissionDenied
from django.urls import reverse

from ohc_experience.abdm.demo import organisation_data
from ohc_experience.abdm.demo import product_data
from ohc_experience.abdm.tests.test_workflow import approve
from ohc_experience.abdm.tests.test_workflow import environment  # noqa: F401
from ohc_experience.abdm.tests.test_workflow import milestone
from ohc_experience.abdm.tests.test_workflow import pdf
from ohc_experience.abdm.tests.test_workflow import submit
from ohc_experience.experiences import corrections
from ohc_experience.experiences import legacy
from ohc_experience.experiences import workflows as services
from ohc_experience.experiences.models import AuditEvent
from ohc_experience.experiences.models import Product
from ohc_experience.experiences.models import ReviewItem
from ohc_experience.experiences.tests.test_staff_product_page import staff
from ohc_experience.organisations.models import Membership
from ohc_experience.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db


def org_edit_url(environment):
    return reverse("experiences:organization-edit", args=[environment["org"].slug])


def product_edit_url(environment):
    return reverse("experiences:product-edit", args=[environment["product"].reference])


def review_url(environment):
    return reverse(
        "experiences:product-detail",
        args=[environment["product"].reference],
    )


def verification(environment):
    return ReviewItem.objects.get(
        organisation=environment["org"],
        kind=ReviewItem.Kind.ORGANISATION,
    )


def test_staff_correct_an_organisation_without_reopening_its_verification(
    environment,
    client,
    mailoutbox,
):
    item = verification(environment)
    mailoutbox.clear()
    client.force_login(staff("", can_write=True))

    response = client.post(
        org_edit_url(environment),
        organisation_data(name="Corrected Health Systems")
        | {"revision": item.selected_submission_id},
    )

    assert response.status_code == HTTPStatus.FOUND
    item.refresh_from_db()
    environment["org"].refresh_from_db()
    assert environment["org"].name == "Corrected Health Systems"
    assert environment["org"].is_verified
    assert item.status == ReviewItem.Status.APPROVED
    assert not mailoutbox
    event = AuditEvent.objects.get(item=item, action="Details corrected")
    assert event.detail["note"] == "Changed: Name of the entity."


def test_staff_correct_a_product_and_its_registration_stays_recorded(
    environment,
    client,
):
    registration = environment["product"].registration
    client.force_login(environment["admin"])

    response = client.post(
        product_edit_url(environment),
        product_data(name="Corrected HMIS")
        | {"revision": registration.selected_submission_id},
    )

    assert response.status_code == HTTPStatus.FOUND
    environment["product"].refresh_from_db()
    registration.refresh_from_db()
    assert environment["product"].name == "Corrected HMIS"
    assert registration.status == ReviewItem.Status.APPROVED


def test_staff_pages_offer_edit_only_with_review_write_access(environment, client):
    overview = reverse(
        "experiences:product-overview",
        args=[environment["product"].reference],
    )
    detail = reverse("experiences:organization-detail", args=[environment["org"].slug])
    review = review_url(environment)
    for user, offered in [
        (environment["admin"], True),
        (staff("", can_write=True), True),
        (staff(""), False),
        (staff("HIE-CM", can_write=True), False),
    ]:
        client.force_login(user)
        for page, edit in [
            (overview, product_edit_url(environment)),
            (detail, org_edit_url(environment)),
            (detail, product_edit_url(environment)),
            (review, org_edit_url(environment)),
            (review, product_edit_url(environment)),
        ]:
            assert (edit.encode() in client.get(page).content) is offered
        if not offered:
            assert client.get(org_edit_url(environment)).status_code == 403  # noqa: PLR2004
            assert client.get(product_edit_url(environment)).status_code == 403  # noqa: PLR2004


def test_the_review_page_blocks_the_organisation_edit_until_it_is_decided(
    environment,
    client,
):
    ReviewItem.objects.filter(pk=verification(environment).pk).update(
        status=ReviewItem.Status.IN_REVIEW,
    )
    client.force_login(environment["admin"])

    page = client.get(review_url(environment)).content.decode()

    assert org_edit_url(environment) not in page
    assert "once the verification is decided" in page


def test_an_edit_opened_from_the_review_page_returns_there(environment, client):
    client.force_login(environment["admin"])
    review = review_url(environment)
    opened = f"?review={environment['product'].reference}"
    for url, item, data in [
        (
            org_edit_url(environment),
            verification(environment),
            organisation_data(name="Corrected Health Systems"),
        ),
        (
            product_edit_url(environment),
            environment["product"].registration,
            product_data(name="Corrected HMIS"),
        ),
    ]:
        assert f'href="{review}"' in client.get(url + opened).content.decode()
        response = client.post(
            url + opened,
            data | {"revision": item.selected_submission_id},
        )
        assert response.url == review
        assert client.get(f"{url}?review=APP-0000-0").status_code == 404  # noqa: PLR2004


def test_staff_still_cannot_change_a_milestone_form(environment):
    submit(environment, "m1")
    item = milestone(environment, "m1")

    with pytest.raises(PermissionDenied):
        services.save_review_form(item, environment["admin"], data={}, submit=True)


REASON = "NHA confirmed the product type with the organisation."


def save_product(client, environment, *, go_ahead=None, **changes):
    """Post the edit form as staff, with the answers it holds but for `changes`."""
    product = Product.objects.get(pk=environment["product"].pk)
    data = {
        "name": product.name,
        "description": product.description,
        "solution_type": product.solution_type,
        "applied_milestones": product.applied_milestones,
        "revision": product.registration.selected_submission_id,
    }
    return client.post(product_edit_url(environment), data | changes | (go_ahead or {}))


def confirm(client, environment, **changes):
    """Read the warning, then go ahead with it."""
    planned = save_product(client, environment, **changes).context["planned_changes"]
    go_ahead = {"reason": REASON, "understood": "on", "confirmed": planned["token"]}
    return planned, save_product(client, environment, go_ahead=go_ahead, **changes)


def enabled(environment):
    return set(
        environment["product"]
        .milestones.filter(enabled=True)
        .values_list("key", flat=True),
    )


def set_product(environment, **values):
    """Shape the product as an import would have left it."""
    Product.objects.filter(pk=environment["product"].pk).update(**values)


def test_a_type_change_is_only_saved_once_its_effects_are_confirmed(
    environment,
    client,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    submit(environment, "m1")
    mailoutbox.clear()
    client.force_login(environment["admin"])
    change = {
        "solution_type": ["insurance"],
        "applied_milestones": ["HIE-CM:m1", "UHI:uhi1"],
    }

    warned = save_product(client, environment, **change)

    planned = warned.context["planned_changes"]
    assert planned["types"] == ("Clinic HMIS", "Insurance")
    assert [row["title"][:2] for row in planned["removed"]] == ["M2", "M4"]
    assert enabled(environment) == {"m1", "m2", "m3", "m4", "uhi1"}
    assert b"Nothing is saved yet" in warned.content

    for incomplete in (
        {"reason": "", "understood": "on", "confirmed": planned["token"]},
        {"reason": REASON, "confirmed": planned["token"]},
        {"reason": REASON, "understood": "on", "confirmed": "Another list"},
    ):
        response = save_product(client, environment, go_ahead=incomplete, **change)
        assert response.status_code == HTTPStatus.OK
        assert enabled(environment) == {"m1", "m2", "m3", "m4", "uhi1"}

    with django_capture_on_commit_callbacks(execute=True):
        _planned, saved = confirm(client, environment, **change)

    assert saved.status_code == HTTPStatus.FOUND
    assert enabled(environment) == {"m1", "m3", "uhi1"}
    assert milestone(environment, "m1").status == ReviewItem.Status.IN_REVIEW
    [email] = mailoutbox
    assert environment["applicant"].email in email.cc
    assert REASON in email.body
    assert "Solution type changed from Clinic HMIS to Insurance." in email.body


def test_go_back_keeps_the_answers_and_saves_nothing(environment, client):
    client.force_login(environment["admin"])

    response = save_product(
        client,
        environment,
        go_ahead={"edit_again": "1", "confirmed": "x"},
        name="Half finished",
        solution_type=["lmis"],
    )

    assert response.context["planned_changes"] is None
    assert response.context["form"]["name"].value() == "Half finished"
    environment["product"].refresh_from_db()
    assert environment["product"].solution_type == ["clinical_hmis"]


def test_staff_add_a_milestone_the_product_never_had(environment, client):
    client.force_login(staff("", can_write=True))
    selections = [*environment["product"].applied_milestones, "NHCX:nhcx_provider"]

    planned, saved = confirm(client, environment, applied_milestones=selections)

    assert len(planned["added"]) == 1
    assert saved.status_code == HTTPStatus.FOUND
    assert "nhcx_provider" in enabled(environment)


def test_moving_track_does_not_leave_uhi_locked_behind_m1(environment, client):
    client.force_login(environment["admin"])

    _planned, saved = confirm(
        client,
        environment,
        solution_type=["phr"],
        applied_milestones=["UHI:uhi1"],
    )

    assert saved.status_code == HTTPStatus.FOUND
    assert enabled(environment) == {"p1", "p2", "p3", "uhi1"}
    uhi = environment["product"].milestones.get(key="uhi1").application
    assert [d.milestone.key for d in uhi.dependencies.all()] == ["p1"]


def test_staff_cannot_move_track_while_work_is_under_review(environment, client):
    submit(environment, "m1")
    client.force_login(environment["admin"])

    response = save_product(
        client,
        environment,
        solution_type=["phr"],
        applied_milestones=["HIE-CM:m1"],
    )

    [error] = response.context["form"].errors["applied_milestones"]
    assert "has to stay on HIE-CM because M1 is approved or under review" in error


@pytest.mark.parametrize(
    ("types", "posted"),
    [(["hmis"], ["hmis"]), (["hmis", "lmis"], []), (["healthtech", "other"], [])],
)
def test_correcting_a_name_leaves_an_imported_product_as_it_was(
    environment,
    client,
    types,
    posted,
):
    """Imports hold several types, or lack milestones their type fixes."""
    environment["product"].milestones.exclude(key="m1").update(enabled=False)
    set_product(
        environment,
        solution_type=types,
        applied_milestones=["HIE-CM:m1"],
        metadata={"legacy_gaps": ["nhcx_role"]},
    )
    client.force_login(environment["admin"])
    shown = client.get(product_edit_url(environment)).context["form"]
    assert shown["applied_milestones"].value() == ["HIE-CM:m1"]

    response = save_product(
        client,
        environment,
        name="Fixed typo",
        solution_type=posted,
        applied_milestones=["HIE-CM:m1"],
    )

    assert response.status_code == HTTPStatus.FOUND
    environment["product"].refresh_from_db()
    assert environment["product"].name == "Fixed typo"
    assert environment["product"].solution_type == types
    assert environment["product"].applied_milestones == ["HIE-CM:m1"]
    assert environment["product"].metadata == {"legacy_gaps": ["nhcx_role"]}
    assert enabled(environment) == {"m1"}
    assert not corrections.unseen(environment["product"])


def test_the_integrator_sees_the_change_until_the_team_acknowledges_it(
    environment,
    client,
):
    client.force_login(environment["admin"])
    confirm(client, environment, solution_type=["lmis"])
    product = environment["product"]
    pages = [
        reverse("experiences:overview", args=[product.reference]),
        reverse("experiences:track", args=[product.reference, "HIE-CM"]),
    ]
    acknowledge = reverse(
        "experiences:product-changes-acknowledge",
        args=[product.reference],
    )
    [change] = corrections.unseen(product)
    assert client.post(acknowledge, {"change": change.pk}).status_code == 403  # noqa: PLR2004

    client.force_login(environment["applicant"])
    for page in pages:
        content = client.get(page).content.decode()
        assert "The NHA team changed this product" in content
        assert REASON in content
        assert "Recommended next step" not in content
    client.post(acknowledge, {"change": change.pk})

    for page in pages:
        content = client.get(page).content.decode()
        assert "The NHA team changed this product" not in content
    assert AuditEvent.objects.filter(
        action="NHA changes acknowledged",
        actor=environment["applicant"],
    ).exists()


def test_a_staff_edit_leaves_the_applicant_as_the_contact(environment, client):
    client.force_login(environment["admin"])

    save_product(client, environment, name="Corrected HMIS")

    submission = environment["product"].registration.selected_submission
    assert submission.submitted_by == environment["applicant"]
    assert submission.metadata["corrected_by"] == environment["admin"].display_name


def test_integrators_still_cannot_change_their_solution_type(environment, client):
    client.force_login(environment["applicant"])

    save_product(client, environment, solution_type=["phr"])

    environment["product"].refresh_from_db()
    assert environment["product"].solution_type == ["clinical_hmis"]


@pytest.mark.parametrize(
    ("types", "note", "applied"),
    [
        (["hmis"], "", ["HIE-CM:m2"]),
        (["other"], legacy.UNRECORDED_SOLUTION_TYPE, ["HIE-CM:m1"]),
        (["other"], legacy.UNRECORDED_SOLUTION_TYPE, []),
    ],
)
def test_a_name_can_be_fixed_on_an_import_the_form_would_refuse(
    environment,
    client,
    types,
    note,
    applied,
):
    """It lacks a prerequisite, owes its solution type or has no milestones."""
    product = environment["product"]
    keys = [value.split(":")[1] for value in applied]
    product.milestones.exclude(key__in=keys).update(enabled=False)
    metadata = {"legacy_gaps": ["solution_type"]}
    set_product(
        environment,
        solution_type=types,
        applied_milestones=applied,
        metadata=metadata,
    )
    submission = product.registration.selected_submission
    submission.data |= {"solution_type": types, "solution_type_other": note}
    submission.save()
    client.force_login(environment["admin"])

    response = save_product(
        client,
        environment,
        name="Fixed typo",
        solution_type_other="",
    )

    assert response.status_code == HTTPStatus.FOUND
    product.refresh_from_db()
    assert (product.name, product.applied_milestones) == ("Fixed typo", applied)
    assert product.metadata == metadata
    saved = product.registration.selected_submission.data
    assert saved["solution_type_other"] == note


def test_going_back_does_not_overwrite_a_newer_save(environment, client):
    product = environment["product"]
    client.force_login(environment["admin"])
    opened = product.registration.selected_submission_id
    services.save_review_form(
        product.registration,
        environment["applicant"],
        data=product_data(name="The integrator's new name"),
        submit=True,
    )

    back = save_product(
        client,
        environment,
        go_ahead={"edit_again": "1", "confirmed": "x"},
        name="Old name",
        revision=opened,
    )
    assert back.context["revision"] == str(opened)
    save_product(client, environment, name="Old name", revision=opened)

    product.refresh_from_db()
    assert product.name == "The integrator's new name"


def test_uhi_waits_on_m1_again_once_m1_is_added_back(environment, client):
    set_product(environment, solution_type=["other"])
    client.force_login(environment["applicant"])
    for selections in (["UHI:uhi1"], ["HIE-CM:m1", "UHI:uhi1"]):
        response = save_product(
            client,
            environment,
            solution_type_other="Teleconsultation app",
            applied_milestones=selections,
        )
        assert response.status_code == HTTPStatus.FOUND

    uhi = environment["product"].milestones.get(key="uhi1").application
    assert [d.milestone.key for d in uhi.dependencies.all()] == ["m1"]


def test_removing_a_rejected_m1_records_the_uhi_request_behind_it(environment, client):
    submit(environment, "m1")
    submit(environment, "uhi1")
    m1 = milestone(environment, "m1")
    services.assign_review(m1, environment["admin"], environment["reviewer"])
    services.decide(
        m1,
        environment["reviewer"],
        action="reject",
        note="The report does not cover M1.",
        reason="Other",
    )
    client.force_login(environment["admin"])

    confirm(
        client,
        environment,
        solution_type=["other"],
        solution_type_other="Teleconsultation app",
        applied_milestones=["UHI:uhi1"],
    )

    assert milestone(environment, "uhi1").status == ReviewItem.Status.APPROVED


def test_a_correction_keeps_the_queries_on_an_organisation_taken_back(
    environment,
    client,
):
    services.save_review_form(
        verification(environment),
        environment["applicant"],
        data=organisation_data(),
        files={"supporting_document": pdf()},
        submit=True,
    )
    services.assign_review(
        verification(environment),
        environment["admin"],
        environment["reviewer"],
    )
    services.decide(
        verification(environment),
        environment["reviewer"],
        action="query",
        field_key="name",
        note="Is this the right legal name?",
    )
    services.withdraw(verification(environment), environment["applicant"])
    client.force_login(environment["admin"])

    client.post(
        org_edit_url(environment),
        organisation_data(name="Corrected Health Systems")
        | {"revision": verification(environment).selected_submission_id},
    )

    environment["org"].refresh_from_db()
    assert environment["org"].name == "Corrected Health Systems"
    assert len(services.earlier_queries(verification(environment))) == 1


def test_staff_can_look_up_a_pin_code(environment, client, monkeypatch):
    monkeypatch.setattr(
        "ohc_experience.organisations.views.lookup_pincode",
        lambda pincode: [{"state": "Kerala", "district": "Ernakulam"}],
    )
    url = reverse("organisations:pincode-lookup")
    for user, status in [
        (environment["admin"], HTTPStatus.OK),
        (UserFactory(), HTTPStatus.FORBIDDEN),
    ]:
        client.force_login(user)
        assert client.get(url, {"pincode": "682001"}).status_code == status


def test_the_team_is_emailed_when_the_applicant_has_left(
    environment,
    client,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    colleague = UserFactory()
    Membership.objects.create(
        organisation=environment["org"],
        user=colleague,
        role="owner",
    )
    Membership.objects.filter(user=environment["applicant"]).delete()
    mailoutbox.clear()
    client.force_login(environment["admin"])

    with django_capture_on_commit_callbacks(execute=True):
        confirm(client, environment, solution_type=["lmis"])

    [email] = mailoutbox
    assert colleague.email in email.cc


def test_adding_m4_does_not_answer_the_nhcx_role(environment, client):
    applied = ["HIE-CM:m1", "HIE-CM:m2", "HIE-CM:m3", "NHCX:nhcx_provider"]
    client.force_login(environment["admin"])
    confirm(client, environment, applied_milestones=applied)
    metadata = {"legacy_gaps": ["nhcx_role"]}
    set_product(environment, metadata=metadata)

    planned, _saved = confirm(
        client,
        environment,
        applied_milestones=[*applied, "HIE-CM:m4"],
    )

    assert len(planned["added"]) == 1
    environment["product"].refresh_from_db()
    assert environment["product"].metadata == metadata


def test_describing_other_differently_is_a_type_change(environment, client):
    client.force_login(environment["admin"])
    other = {"solution_type": ["other"]}
    confirm(client, environment, **other, solution_type_other="Blood bank app")

    response = save_product(
        client,
        environment,
        **other,
        solution_type_other="Pharmacy app",
    )

    assert response.context["planned_changes"]["types"] == (
        "Other (Blood bank app)",
        "Other (Pharmacy app)",
    )


def test_a_type_only_change_says_the_work_stays_the_same(environment, client):
    client.force_login(environment["admin"])

    response = save_product(
        client,
        environment,
        solution_type=["lmis"],
        name="New name",
    )

    content = response.content.decode()
    assert "Its milestones stay the same." in content
    assert "I have checked that the new solution type is right." in content
    assert "New product name: New name" in content
    assert "New name" in response.context["planned_changes"]["summary"]


def test_saving_without_a_change_leaves_no_history(environment, client):
    client.force_login(environment["admin"])
    before = AuditEvent.objects.count()
    item = verification(environment)
    shown = client.get(org_edit_url(environment)).context["form"]
    unchanged = {name: value for name, value in shown.initial.items() if value}

    responses = [
        save_product(client, environment),
        client.post(
            org_edit_url(environment),
            unchanged | {"revision": item.selected_submission_id},
            follow=True,
        ),
    ]

    assert responses[0].status_code == HTTPStatus.FOUND
    assert "Nothing was changed." in responses[1].content.decode()
    assert AuditEvent.objects.count() == before


def test_the_integrator_is_shown_a_removed_track_and_work_that_needs_them(
    environment,
    client,
):
    product = environment["product"]
    client.force_login(environment["admin"])
    confirm(
        client,
        environment,
        solution_type=["phr"],
        applied_milestones=["UHI:uhi1"],
    )
    client.force_login(environment["applicant"])

    track = client.get(
        reverse("experiences:track", args=[product.reference, "HIE-CM"]),
    ).content.decode()
    assert "The NHA team changed this product" in track
    assert "no longer part of this product" in track
    assert "Add this track to the product" not in track
    dashboard = client.get(reverse("experiences:products")).content.decode()
    assert "Changed by NHA" in dashboard

    set_product(environment, metadata={"legacy_gaps": ["nhcx_role"]})
    overview = client.get(
        reverse("experiences:overview", args=[product.reference]),
    ).content.decode()
    assert "The NHA team changed this product" in overview
    assert "Confirm your product details" in overview


def why(client, environment, **change):
    """The explanations the warning page shows, by milestone code."""
    response = save_product(client, environment, **change)
    planned = response.context["planned_changes"]
    rows = planned["removed"] + planned["added"] + planned["kept"]
    reasons = {r["title"].split(" - ")[0]: r["why"] for r in rows if r["why"]}
    assert all(reason in response.content.decode() for reason in reasons.values())
    return reasons


def test_the_warning_says_why_a_milestone_the_type_leaves_out_stays(
    environment,
    client,
):
    approve(environment, "m1")
    submit(environment, "m2")
    client.force_login(environment["admin"])

    assert why(
        client,
        environment,
        solution_type=["insurance"],
        applied_milestones=["HIE-CM:m1", "HIE-CM:m2"],
    ) == {"M2": "Insurance does not need it. It stays because it is under review."}


def test_the_warning_says_why_an_nhcx_role_goes_and_that_uhi_is_only_recorded(
    environment,
    client,
):
    client.force_login(environment["admin"])
    applied = ["HIE-CM:m1", "HIE-CM:m2", "HIE-CM:m3", "NHCX:nhcx_payer"]
    confirm(client, environment, applied_milestones=applied)

    assert why(
        client,
        environment,
        solution_type=["phr"],
        applied_milestones=["UHI:uhi1"],
    ) == {
        "Payer": "Removed because it needs M1 and M3.",
        "UHI": "NHA records this one. It is not reviewed.",
    }
