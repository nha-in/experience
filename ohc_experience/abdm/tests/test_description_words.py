import pytest

from ohc_experience.abdm.demo import organisation_data
from ohc_experience.abdm.forms import OrganisationForm

pytestmark = pytest.mark.django_db

IMPORTED = {**organisation_data(), "description": "Hospital software company."}


def form(description, initial=None, **kwargs):
    return OrganisationForm(
        {**organisation_data(), "description": description},
        initial=initial or {},
        **kwargs,
    )


def test_a_new_description_needs_fifty_words(lgd_lookup):
    assert form("Hospital software company.").errors["description"] == [
        "Write at least 50 words. This has 3.",
    ]
    assert "description" not in form(organisation_data()["description"]).errors


def test_an_imported_description_left_as_it_was_still_saves(lgd_lookup):
    assert "description" not in form("Hospital  software\r\ncompany.", IMPORTED).errors
    assert "description" in form("Hospital software firm.", IMPORTED).errors


@pytest.mark.parametrize("kwargs", [{"draft": True}, {"correcting": True}])
def test_drafts_and_staff_corrections_skip_the_minimum(lgd_lookup, kwargs):
    errors = form("Hospital software firm.", IMPORTED, **kwargs).errors
    assert "description" not in errors
