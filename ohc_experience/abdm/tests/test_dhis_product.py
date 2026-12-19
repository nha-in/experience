"""DHIS handoffs use product identity, its registration and approved evidence."""

# ruff: noqa: F811
from datetime import timedelta
from unittest.mock import Mock

import pytest
from django.core.exceptions import PermissionDenied
from django.core.exceptions import ValidationError
from django.utils import timezone

from ohc_experience.abdm import dhis
from ohc_experience.abdm.demo import organisation_data
from ohc_experience.abdm.demo import product_data
from ohc_experience.abdm.tests.test_wasa_lifecycle import certificate_data
from ohc_experience.abdm.tests.test_wasa_lifecycle import decide
from ohc_experience.abdm.tests.test_wasa_lifecycle import request_milestone
from ohc_experience.abdm.tests.test_wasa_lifecycle import request_renewal
from ohc_experience.abdm.tests.test_workflow import environment  # noqa: F401
from ohc_experience.abdm.tests.test_workflow import pdf
from ohc_experience.abdm.tests.test_workflow import product_for
from ohc_experience.abdm.wasa import current_wasa
from ohc_experience.experiences import workflows
from ohc_experience.experiences.models import ProductCredential
from ohc_experience.organisations.models import Membership
from ohc_experience.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

HANDOFF_URL = "https://dhis.abdm.gov.in/DHIS/?value=synthetic"


@pytest.fixture
def encoder(monkeypatch):
    encode = Mock(return_value=HANDOFF_URL)
    monkeypatch.setattr(dhis, "create_handoff_url", encode)
    return encode


def approve_milestones(environment, keys):
    source = None
    for key in keys:
        item = decide(
            environment,
            request_milestone(environment, key, source=source),
        )
        if source is None:
            source = item.selected_submission
    return source


def workspace_of(environment, keys):
    """The product these milestones sit on: HIE-CM and PHR never share one."""
    return product_for(environment, keys[0])


def change_solutions(environment, solution_types, *, product=None):
    """Record other solutions on the registration DHIS reads.

    The edit form keeps the solution type a product was registered with, so
    this writes the recorded answers directly.
    """
    product = product or environment["product"]
    item = product.review_items.get(kind="product_registration")
    submission = item.selected_submission
    submission.data = {**submission.data, "solution_type": solution_types}
    submission.save(update_fields=["data"])
    product.solution_type = solution_types
    product.save(update_fields=["solution_type"])
    return item


def handoff(environment, solution_type="hmis", *, product=None, actor=None):
    return dhis.create_product_handoff_url(
        (product or environment["product"]),
        solution_type=solution_type,
        actor=actor or environment["applicant"],
    )


@pytest.fixture
def eligible_hmis(environment):
    approve_milestones(environment, ("m1", "m2", "m3"))
    return environment


@pytest.mark.parametrize(
    ("solution_type", "keys", "intent", "terminal"),
    [
        ("hmis", ("m1", "m2", "m3"), "HMIS", "M3"),
        ("lmis", ("m1", "m2"), "LMIS", "M2"),
        ("telemedicine", ("m1", "m2", "m3"), "Telemedicine", "M3"),
        (
            "health_locker",
            ("p1", "p2", "p3", "p4"),
            "HealthLocker",
            "Healthlocker",
        ),
        ("pharmacy", ("m1", "m2"), "Pharmacy", "M2"),
    ],
)
def test_solution_handoff_uses_sandbox_client_id_and_approved_wasa(  # noqa: PLR0913, PLR0917
    environment,
    encoder,
    solution_type,
    keys,
    intent,
    terminal,
):
    product = workspace_of(environment, keys)
    change_solutions(environment, [solution_type], product=product)
    source = approve_milestones(environment, keys)

    assert handoff(environment, solution_type, product=product) == HANDOFF_URL

    payload = encoder.call_args.args[0]
    assert payload["client_id"] == product.credential.client_id
    assert payload["intent_request"] == intent
    assert payload["integration_level"] == terminal
    assert payload["wasa_valid_upto_date"] == [
        {
            "milestone": terminal,
            "issueDate": f"{source.data['wasa_date']} 00:00:00",
            "expiryDate": f"{source.data['wasa_valid_until']} 23:59:59",
            "status": "active",
        },
    ]


@pytest.mark.parametrize(
    ("solution_type", "approved_keys"),
    [
        ("hmis", ("m1", "m2")),
        ("lmis", ("m1",)),
        ("telemedicine", ("m1", "m2")),
        ("health_locker", ("p1", "p2", "p3")),
        ("health_locker", ("p1", "p2")),
        ("pharmacy", ("m1",)),
    ],
)
def test_incomplete_milestones_do_not_generate_a_handoff(
    environment,
    encoder,
    solution_type,
    approved_keys,
):
    product = workspace_of(environment, approved_keys)
    change_solutions(environment, [solution_type], product=product)
    approve_milestones(environment, approved_keys)

    with pytest.raises(ValidationError):
        handoff(environment, solution_type, product=product)

    encoder.assert_not_called()


@pytest.mark.parametrize("actor_key", ["outsider", "reviewer", "admin"])
def test_only_product_organisation_integrators_can_initiate(
    eligible_hmis,
    encoder,
    actor_key,
):
    with pytest.raises(PermissionDenied):
        handoff(eligible_hmis, actor=eligible_hmis[actor_key])

    encoder.assert_not_called()


def test_other_integrator_still_sends_product_creator_identity(
    eligible_hmis,
    encoder,
):
    creator = eligible_hmis["applicant"]
    creator.phone_number = "+919876543210"
    creator.save(update_fields=["phone_number"])
    teammate = UserFactory(name="Different teammate", phone_number="+919123456789")
    Membership.objects.create(
        organisation=eligible_hmis["org"],
        user=teammate,
        role="developer",
    )

    assert handoff(eligible_hmis, actor=teammate) == HANDOFF_URL

    payload = encoder.call_args.args[0]
    assert payload["name"] == creator.name
    assert payload["email"] == creator.email
    assert payload["mobile"] == "9876543210"
    assert teammate.name not in payload.values()
    assert teammate.email not in payload.values()
    assert "9123456789" not in payload.values()


def test_a_creator_without_a_name_sends_the_entity_name(eligible_hmis, encoder):
    creator = eligible_hmis["applicant"]
    creator.name = ""
    creator.save(update_fields=["name"])

    assert handoff(eligible_hmis) == HANDOFF_URL

    payload = encoder.call_args.args[0]
    assert payload["name"] == payload["entity"]
    assert payload["entity"]


@pytest.mark.parametrize(
    ("entity_type", "ownership"),
    [
        ("private_company", "Private"),
        ("trust", "Private"),
        ("government", "Government"),
        ("sole_proprietor", "NA"),
    ],
)
def test_ownership_is_sent_as_legacy_sent_it(
    eligible_hmis,
    encoder,
    entity_type,
    ownership,
):
    item = eligible_hmis["org"].review_items.get(kind="organisation_verification")
    approved = item.selected_submission
    approved.data = {**approved.data, "entity_type": entity_type}
    approved.save(update_fields=["data"])

    assert handoff(eligible_hmis) == HANDOFF_URL

    payload = encoder.call_args.args[0]
    assert payload["entity_type"] == payload["ownership"] == ownership


def test_a_product_without_sandbox_credentials_is_refused(eligible_hmis, encoder):
    ProductCredential.objects.filter(product=eligible_hmis["product"]).delete()

    with pytest.raises(ValidationError, match="needs its sandbox credentials"):
        handoff(eligible_hmis)

    encoder.assert_not_called()


def test_a_solution_change_applies_to_the_next_handoff(eligible_hmis, encoder):
    """Product registration is recorded when saved, with no approval to wait on."""
    change_solutions(eligible_hmis, ["lmis"])

    assert handoff(eligible_hmis, "lmis") == HANDOFF_URL
    with pytest.raises(ValidationError):
        handoff(eligible_hmis)

    encoder.assert_called_once()


def test_a_solution_draft_cannot_replace_the_recorded_selections(
    eligible_hmis,
    encoder,
):
    product = eligible_hmis["product"]
    with pytest.raises(ValidationError, match="Submit your updated answers"):
        workflows.save_review_form(
            product.review_items.get(kind="product_registration"),
            eligible_hmis["applicant"],
            data={**product_data(product.name), "solution_type": ["lmis"]},
            submit=False,
        )

    assert handoff(eligible_hmis) == HANDOFF_URL
    with pytest.raises(ValidationError):
        handoff(eligible_hmis, "lmis")

    encoder.assert_called_once()


def test_multiple_solutions_share_one_product_identity(eligible_hmis, encoder):
    change_solutions(eligible_hmis, ["hmis", "lmis"])

    assert handoff(eligible_hmis, "hmis") == HANDOFF_URL
    assert handoff(eligible_hmis, "lmis") == HANDOFF_URL

    payloads = [call.args[0] for call in encoder.call_args_list]
    assert {payload["intent_request"] for payload in payloads} == {"HMIS", "LMIS"}
    assert {payload["client_id"] for payload in payloads} == {
        eligible_hmis["product"].credential.client_id,
    }


@pytest.mark.parametrize("solution_type", ["lmis", "pharmacy", "phr"])
def test_hmis_approval_does_not_grant_other_solution_types(
    eligible_hmis,
    encoder,
    solution_type,
):
    with pytest.raises(ValidationError):
        handoff(eligible_hmis, solution_type)

    encoder.assert_not_called()


def test_organisation_draft_uses_last_approved_identity(
    eligible_hmis,
    encoder,
):
    item = eligible_hmis["org"].review_items.get(kind="organisation_verification")
    original_name = item.selected_submission.data["name"]
    item, form, saved = workflows.save_review_form(
        item,
        eligible_hmis["applicant"],
        data=organisation_data("Unapproved replacement name"),
        files={"supporting_document": pdf()},
        submit=False,
    )
    assert saved, form.errors

    assert handoff(eligible_hmis) == HANDOFF_URL

    payload = encoder.call_args.args[0]
    assert payload["entity"] == original_name
    assert "Unapproved replacement name" not in payload.values()


def test_pending_renewal_preserves_current_certificate(eligible_hmis, encoder):
    original = current_wasa(eligible_hmis["product"])
    request_renewal(
        eligible_hmis,
        certificate=certificate_data(expires_in=90, audited_ago=1),
    )

    assert handoff(eligible_hmis) == HANDOFF_URL

    rows = encoder.call_args.args[0]["wasa_valid_upto_date"]
    assert len(rows) == 1
    assert rows[0]["expiryDate"] == f"{original.valid_until} 23:59:59"


def test_approved_renewal_sends_current_then_previous(eligible_hmis, encoder):
    assert handoff(eligible_hmis) == HANDOFF_URL
    [original] = encoder.call_args.args[0]["wasa_valid_upto_date"]
    renewal = decide(
        eligible_hmis,
        request_renewal(
            eligible_hmis,
            certificate=certificate_data(expires_in=90, audited_ago=1),
        ),
    )

    assert handoff(eligible_hmis) == HANDOFF_URL

    renewed = renewal.selected_submission.data
    assert encoder.call_args.args[0]["wasa_valid_upto_date"] == [
        {
            "milestone": "M3",
            "issueDate": f"{renewed['wasa_date']} 00:00:00",
            "expiryDate": f"{renewed['wasa_valid_until']} 23:59:59",
            "status": "active",
        },
        original,
    ]


def test_previous_certificate_keeps_its_real_status(eligible_hmis, encoder):
    previous = current_wasa(eligible_hmis["product"])
    decide(
        eligible_hmis,
        request_renewal(
            eligible_hmis,
            certificate=certificate_data(expires_in=90, audited_ago=1),
        ),
    )
    previous.refresh_from_db()
    previous.status = "expired"
    previous.save(update_fields=["status"])

    assert handoff(eligible_hmis) == HANDOFF_URL

    rows = encoder.call_args.args[0]["wasa_valid_upto_date"]
    assert [row["status"] for row in rows] == ["active", "expired"]


def test_undated_certificate_sends_no_issue_date(eligible_hmis, encoder):
    latest = current_wasa(eligible_hmis["product"])
    del latest.data["wasa_date"]
    latest.save(update_fields=["data"])

    assert handoff(eligible_hmis) == HANDOFF_URL

    [row] = encoder.call_args.args[0]["wasa_valid_upto_date"]
    assert "issueDate" not in row
    assert row["expiryDate"] == f"{latest.valid_until} 23:59:59"


@pytest.mark.parametrize("status", ["revoked", "expired"])
def test_invalid_latest_certificate_does_not_fall_back_to_old_approval(
    eligible_hmis,
    encoder,
    status,
):
    product = eligible_hmis["product"]
    decide(
        eligible_hmis,
        request_renewal(
            eligible_hmis,
            certificate=certificate_data(expires_in=90, audited_ago=1),
        ),
    )
    latest = current_wasa(product)
    latest.status = status
    latest.save(update_fields=["status"])

    with pytest.raises(ValidationError, match="WASA"):
        handoff(eligible_hmis)

    encoder.assert_not_called()


def test_certificate_expiry_is_checked_at_handoff_time(eligible_hmis, encoder):
    latest = current_wasa(eligible_hmis["product"])
    latest.valid_until = timezone.localdate() - timedelta(days=1)
    latest.save(update_fields=["valid_until"])

    with pytest.raises(ValidationError, match="WASA"):
        handoff(eligible_hmis)

    encoder.assert_not_called()


def test_missing_approved_certificate_blocks_handoff(environment, encoder):
    request_renewal(environment)

    with pytest.raises(ValidationError, match="WASA"):
        handoff(environment)

    encoder.assert_not_called()


def test_revoked_milestone_approval_blocks_handoff(eligible_hmis, encoder):
    approval = eligible_hmis["product"].outcomes.get(
        outcome_type="milestone_approval",
        source_application__milestone__key="m2",
    )
    approval.status = "revoked"
    approval.save(update_fields=["status"])

    with pytest.raises(ValidationError):
        handoff(eligible_hmis)

    encoder.assert_not_called()
