from django.db.models import Q
from django.utils import timezone

from ohc_experience.experiences import corrections
from ohc_experience.experiences import legacy
from ohc_experience.experiences.definitions import ApplicationDefinition
from ohc_experience.experiences.definitions import ApplicationFormDefinition
from ohc_experience.experiences.definitions import ApplicationSet
from ohc_experience.experiences.definitions import OutcomeDefinition
from ohc_experience.experiences.definitions import Prerequisite
from ohc_experience.experiences.definitions import ProgramDefinition
from ohc_experience.experiences.definitions import readable_list
from ohc_experience.experiences.models import FormReuseScope
from ohc_experience.experiences.models import Product
from ohc_experience.experiences.models import ReviewItem
from ohc_experience.experiences.permissions import reviewer
from ohc_experience.experiences.workflows import PENDING_STATUSES
from ohc_experience.experiences.workflows import callback_missing
from ohc_experience.experiences.workflows import edit_blocked_reason
from ohc_experience.experiences.workflows import project_product
from ohc_experience.experiences.workflows import registration_rejected
from ohc_experience.integrations.selectors import awaiting_provisioning
from ohc_experience.integrations.services import start_provisioning
from ohc_experience.organisations.models import Organisation

from .catalog import EXCLUSIVE_TRACKS
from .catalog import MILESTONES
from .catalog import NHCX_ROLE_TRACKS
from .catalog import OPTIONAL_MILESTONES
from .catalog import SUPPORT_CATEGORIES
from .catalog import TRACK_MAP
from .catalog import TRACKS
from .catalog import canonical_keys
from .catalog import fixed_selections
from .catalog import milestone_predecessors
from .dhis import DHISHandoff
from .docs import docs_page
from .forms import ExitEvidenceForm
from .forms import OrganisationForm
from .forms import ProductRegistrationForm
from .forms import UhiParticipationForm
from .forms import WasaReviewForm
from .gateway import ABDMProductionCredentials
from .gateway import ABDMSandboxCredentials
from .reference import ABDMReferenceEnvironment
from .reject_reasons import EXIT_REJECT_REASONS
from .reject_reasons import ORGANISATION_REJECT_REASONS
from .skills import ABDMAgentSkills
from .wasa import exit_wasa_block_reason
from .wasa import expiry_warnings
from .wasa import preferred_wasa_submission
from .wasa import wasa_approval_block_reason
from .wasa import wasa_approval_outcomes
from .wasa import wasa_context
from .wasa import wasa_renewals
from .wasa import with_current_wasa
from .wasa_extraction import WASA_CERTIFICATE_FIELD
from .wasa_extraction import extract_certificate


def read_wasa_certificate(field_key, upload, *, refresh=False):
    """Offer the audit fields printed on the certificate the user just chose."""
    if field_key != WASA_CERTIFICATE_FIELD:
        return {}
    return extract_certificate(upload, refresh=refresh)


def answered_gaps(product, solution_note):
    """The import's gaps this product has answered for itself since.

    Saving the registration is the integrator reading the picker, so a role they
    leave selected is their own answer, not the one the import read into it. A
    product that really is Other answers by describing itself in the Other box,
    over the note the import put there.
    """
    answered = []
    picked = [key for key in product.solution_type if key != "other"]
    note = (solution_note or "").strip()
    if picked or (note and note not in legacy.IMPORTED_SOLUTION_NOTES):
        answered.append(legacy.SOLUTION_TYPE)
    tracks = {value.split(":", 1)[0] for value in product.applied_milestones}
    if len(tracks & set(EXCLUSIVE_TRACKS)) < len(EXCLUSIVE_TRACKS):
        answered.append(legacy.TRACKS)
    answered.append(legacy.NHCX_ROLE)
    return answered


def nhcx_selections(selections):
    return {value for value in selections if value.startswith("NHCX:")}


def organisation_prerequisite(item):
    """A request filed before the organisation went back to pending is decided
    once verification is done; new ones wait for it, by `verification_wait_reason`.
    """
    if item.organisation.is_verified:
        return ()
    return (
        Prerequisite(
            f"{item.organisation.noun} verification",
            ReviewItem.objects.filter(
                organisation=item.organisation,
                kind=ReviewItem.Kind.ORGANISATION,
            ).first(),
        ),
    )


#: The reviews `organisation_prerequisite` holds, as a filter.
UNVERIFIED_ORGANISATION = ~Q(
    organisation__verification_status=Organisation.VerificationStatus.VERIFIED,
)


def gap_block_reason(item):
    """Milestones wait until the integrator confirms what the import could not read.

    A rejected registration cannot be edited, so it is support who answers its
    gaps, and the button says so rather than asking the integrator.
    """
    if not item.product_id or not legacy.gaps(item.product):
        return ""
    registration = item.product.registration
    blocked = edit_blocked_reason(registration) if registration else ""
    return blocked or "Confirm your product details before submitting."


def callback_block_reason(item):
    if not callback_missing(item):
        return ""
    return f"Add a callback URL to submit {item.application.milestone.definition.code}."


def verification_wait_reason(item):
    """Nothing on a product is sent for review before its organisation is verified.

    Verification is what starts a product's credentials, and the product review
    decides what is open on a product together, so a request sent early would
    hold verification with it.
    """
    organisation = item.organisation
    if organisation.is_verified:
        return ""
    return f"Submit this once your {organisation.noun} is verified."


def open_exit_wait_reason(item):
    """One exit is open for a product at a time.

    Only a first submission waits. A request sent before can always come back,
    or a milestone open on a rejected one could never be decided. Exit requests
    for one product share a form record.
    """
    if item.submitted_at:
        return ""
    codes = [
        review.application.milestone.definition.code
        for review in item.form.review_items.filter(
            status__in=PENDING_STATUSES,
        ).select_related("application__milestone__product")
    ]
    if not codes:
        return ""
    names = readable_list(codes)
    if len(codes) == 1:
        return (
            f"{names} is under review. Edit it to send this milestone with "
            "it, or submit this once it is decided."
        )
    return (
        f"{names} are under review. Edit them to send this milestone with "
        "them, or submit this once they are decided."
    )


class OrganisationVerification(ApplicationFormDefinition):
    key = "sandbox_organisation"
    name = "Organisation verification"
    reuse_scope = FormReuseScope.ORGANISATION
    form_class = OrganisationForm
    correction_kwargs = {"correcting": True}
    allow_approved_updates = True
    reject_reasons = ORGANISATION_REJECT_REASONS

    @classmethod
    def initial_data(cls, item):
        return {
            "name": item.organisation.name,
            "website": item.organisation.website,
            "entity_type": item.organisation.entity_type or "private_company",
        }

    @classmethod
    def form_kwargs(cls, item):
        # The type was settled at sign-up; the form shows it and will not take
        # another. An organisation without one still picks it here.
        return {"entity_type": item.organisation.entity_type}

    @classmethod
    def on_submit(cls, item, data, actor):
        org = item.organisation
        org.name = org.legal_name = data["name"]
        org.entity_type = data["entity_type"]
        org.website, org.state, org.city = (
            data["website"],
            data["state"],
            data["district"],
        )
        org.onboarded_at = org.onboarded_at or timezone.now()
        if not reviewer(actor):
            org.verification_status = "pending"
            org.verified_at = None
        org.save()

    @classmethod
    def on_approve(cls, item, actor):
        item.organisation.set_verification("verified")
        for product in item.organisation.products.filter(
            experience_type=ABDM.key,
        ):
            if awaiting_provisioning(product) and not registration_rejected(product):
                start_provisioning(product, started_by=actor)
        return ()

    @classmethod
    def on_reject(cls, item, actor):
        item.organisation.set_verification("rejected")

    @classmethod
    def on_withdraw(cls, item, actor):
        # Pending would tell reviewers the next move is theirs. It is the integrator's.
        item.organisation.set_verification("withdrawn")


class ExitEvidence(ApplicationFormDefinition):
    key = "sandbox_exit_evidence"
    name = "Sandbox exit evidence"
    form_class = ExitEvidenceForm
    allow_reuse = True
    request_label = "exit request"
    submit_label = "Request for exit"
    submitted_message = "Exit requested."
    resubmitted_message = "Exit request resubmitted."
    reject_reasons = EXIT_REJECT_REASONS
    approval_notice = (
        "The NHA gateway team issues production credentials. Your production "
        "client ID appears on the Credentials page once it is issued."
    )

    @classmethod
    def form_kwargs(cls, item):
        return {
            "product": item.product,
            "wasa_source_submission": preferred_wasa_submission(item),
            "prefer_product_wasa": (
                not item.selected_submission
                or item.selected_submission.origin_application_id != item.application_id
            ),
        }

    @classmethod
    def snapshot_valid_until(cls, form):
        return form.cleaned_data.get("wasa_valid_until")

    @classmethod
    def answer_warnings(cls, data):
        return expiry_warnings(data)

    @classmethod
    def read_document(cls, field_key, upload, *, refresh=False):
        return read_wasa_certificate(field_key, upload, refresh=refresh)

    @classmethod
    def submission_wait_reason(cls, item):
        return verification_wait_reason(item) or open_exit_wait_reason(item)

    @classmethod
    def submission_block_reason(cls, item):
        return (
            cls.submission_wait_reason(item)
            or gap_block_reason(item)
            or callback_block_reason(item)
        )

    @classmethod
    def approval_block_reason(cls, item, settling_reviews=()):
        return exit_wasa_block_reason(item, settling_reviews)

    @classmethod
    def pending_prerequisites(cls, item):
        return organisation_prerequisite(item)

    @classmethod
    def prerequisites_due(cls):
        return UNVERIFIED_ORGANISATION

    @classmethod
    def on_approve(cls, item, actor):
        return (
            OutcomeDefinition(
                key="milestone_approval",
                name=f"{item.application.title} approved",
                field_schema=[
                    {"key": "decision_note", "label": "Decision"},
                    {"key": "production_handoff", "label": "Production credentials"},
                ],
                data={
                    "milestone": item.application.milestone.key,
                    "approved_on": item.decided_at.isoformat(),
                    "decision_note": item.decision_note,
                    "production_handoff": (
                        "Issued by the NHA gateway team. The production client ID "
                        "appears on the Credentials page once it is issued."
                    ),
                },
            ),
            *wasa_approval_outcomes(item),
        )


class WasaReview(ApplicationFormDefinition):
    key = "abdm_wasa"
    name = "WASA certification"
    form_class = WasaReviewForm
    reuse_scope = FormReuseScope.PRODUCT
    request_label = "WASA review"
    submit_label = "Submit WASA for review"
    submitted_message = "WASA submitted for review."
    resubmitted_message = "WASA resubmitted for review."
    approval_notice = (
        "Approval makes this certificate available for the product's milestones "
        "until its stated expiry date."
    )

    @classmethod
    def form_kwargs(cls, item):
        return {"product": item.product}

    @classmethod
    def snapshot_valid_until(cls, form):
        return form.cleaned_data.get("wasa_valid_until")

    @classmethod
    def answer_warnings(cls, data):
        return expiry_warnings(data)

    @classmethod
    def read_document(cls, field_key, upload, *, refresh=False):
        return read_wasa_certificate(field_key, upload, refresh=refresh)

    @classmethod
    def submission_wait_reason(cls, item):
        return verification_wait_reason(item)

    @classmethod
    def approval_block_reason(cls, item, settling_reviews=()):
        return wasa_approval_block_reason(item)

    @classmethod
    def on_approve(cls, item, actor):
        return wasa_approval_outcomes(item)


class ProductRegistration(ApplicationFormDefinition):
    """Registering or editing a product applies at once; nobody approves it."""

    key = "sandbox_product_registration"
    name = "Product registration"
    form_class = ProductRegistrationForm
    allow_approved_updates = True
    correction_kwargs = {"correcting": True}
    # Editing applies at once, so a rejected registration would approve itself.
    allow_rejected_updates = False
    auto_approve = True

    @classmethod
    def form_kwargs(cls, item):
        # M4 opens without M1 for a government body, so the picker needs the org.
        # The product locks its solution type and keeps its held milestones.
        return {"organisation": item.organisation, "product": item.product}

    @classmethod
    def on_submit(cls, item, data, actor):
        product = item.product
        staff = reviewer(actor)
        same_type = not corrections.type_change(item, data) if staff else False
        same_roles = nhcx_selections(product.applied_milestones) == nhcx_selections(
            data["applied_milestones"],
        )
        if staff and corrections.keeps_milestones(item, data):
            # Imports can lack a prerequisite, which `project_product` refuses.
            product.name = data["name"]
            product.description = data["description"]
            product.solution_type = data["solution_type"]
            product.save(
                update_fields=["name", "description", "solution_type", "updated_at"],
            )
        else:
            project_product(
                item,
                actor,
                product_values=ABDM.product_values(data),
                solution_type=data["solution_type"],
                selections=data["applied_milestones"],
            )
        answered = set(answered_gaps(product, data["solution_type_other"]))
        # Staff answer only the gaps their own change touched.
        if staff and same_type:
            answered.discard(legacy.SOLUTION_TYPE)
        if staff and same_roles:
            answered.discard(legacy.NHCX_ROLE)
        legacy.forget_gaps(product, answered)

    @classmethod
    def on_approve(cls, item, actor):
        Product.objects.filter(
            pk=item.product_id,
            registered_at__isnull=True,
        ).update(registered_at=item.decided_at, updated_at=timezone.now())
        return ()


class UhiParticipation(ApplicationFormDefinition):
    key = "sandbox_uhi_participation"
    name = "UHI participation"
    form_class = UhiParticipationForm
    auto_approve = True
    allow_approved_updates = True
    request_label = "UHI application"
    submit_label = "Submit UHI application"
    submitted_message = "UHI application recorded."
    approval_notice = (
        "UHI participation is recorded rather than assessed. NHA contacts you "
        "directly about onboarding."
    )

    @classmethod
    def submission_wait_reason(cls, item):
        return verification_wait_reason(item)

    @classmethod
    def submission_block_reason(cls, item):
        return (
            cls.submission_wait_reason(item)
            or gap_block_reason(item)
            or callback_block_reason(item)
        )

    @classmethod
    def pending_prerequisites(cls, item):
        return organisation_prerequisite(item)

    @classmethod
    def prerequisites_due(cls):
        return UNVERIFIED_ORGANISATION


class UhiApplication(ApplicationDefinition):
    key = "abdm_uhi_participation"
    name = "UHI participation"
    reference_prefix = "UHI"
    forms = (UhiParticipation,)


class SandboxExit(ApplicationDefinition):
    key = "abdm_sandbox_exit"
    name = "ABDM sandbox milestone exit"
    reference_prefix = "EXIT"
    forms = (ExitEvidence,)


class SandboxProduct(ApplicationDefinition):
    key = "abdm_sandbox_product"
    name = "ABDM product registration"
    reference_prefix = "REG"
    forms = (ProductRegistration,)


class WasaCertification(ApplicationDefinition):
    key = "abdm_wasa_review"
    name = "WASA certification review"
    filter_name = "WASA certification"
    first_filter_name = "New WASA"
    renewal_filter_name = "WASA renewal"
    reference_prefix = "WASA"
    forms = (WasaReview,)


class ABDM(ProgramDefinition):
    key = "abdm"
    name = "ABDM Developer Sandbox"
    description = "Build, certify and support your integrations with ABDM in one place."
    short_name = "ABDM"
    brand_line_1 = "Developer"
    brand_line_2 = "Sandbox"
    header_name = "ABDM Sandbox"
    reviewer_name = "NHA reviewer"
    environment_name = "Sandbox environment"
    footer_note = "Synthetic data only"
    docs_site = docs_page()
    docs_url = docs_page("/docs/hiecm/v3")
    milestones_docs_url = docs_page("/docs/hiecm/v3/milestones")
    logo = "images/abdm-logo.png"
    authority_logo = "images/nha-logo.png"
    authority_name = "National Health Authority"
    product_reference_prefix = "APP"
    solution_types = dict(ProductRegistrationForm.base_fields["solution_type"].choices)
    organisation_form = OrganisationVerification
    applications = ApplicationSet(
        product=SandboxProduct,
        milestone=SandboxExit,
        certification=WasaCertification,
        overrides={"uhi1": UhiApplication},
    )
    milestones = MILESTONES
    tracks = TRACKS
    support_categories = SUPPORT_CATEGORIES
    sandbox_credentials = ABDMSandboxCredentials
    production_credentials = ABDMProductionCredentials
    handoffs = {"dhis": DHISHandoff}
    reference_environment = ABDMReferenceEnvironment
    agent_skills = ABDMAgentSkills
    signup_organisation_choices = tuple(
        OrganisationForm.base_fields["entity_type"].choices,
    )

    @classmethod
    def milestone_predecessors(cls, key, organisation=None):
        return milestone_predecessors(key, organisation)

    @classmethod
    def unneeded_milestones(cls, solution_types):
        fixed = fixed_selections(solution_types)
        if fixed is None:
            return set()
        keys = {key for code in EXCLUSIVE_TRACKS for key in TRACK_MAP[code].keys}
        return keys - canonical_keys(fixed) - set(OPTIONAL_MILESTONES)

    @classmethod
    def evidence_keys(cls, key):
        """An NHCX role also shares the evidence of the track it builds on, as
        legacy took NHCX on the same exit form as M1."""
        keys = super().evidence_keys(key)
        if key in NHCX_ROLE_TRACKS:
            keys |= set(TRACK_MAP[NHCX_ROLE_TRACKS[key]].keys)
        for role, track in NHCX_ROLE_TRACKS.items():
            if key in TRACK_MAP[track].keys:
                keys.add(role)
        return keys

    @classmethod
    def product_form_kwargs(cls, organisation):
        return {"organisation": organisation}

    @classmethod
    def certification_context(cls, product):
        return wasa_context(product)

    @classmethod
    def with_certificate(cls, products):
        return with_current_wasa(products)

    @classmethod
    def certificate_renewals(cls):
        return wasa_renewals()

    @classmethod
    def on_product_created(cls, product, actor):
        """Unverified organisations wait; their verification starts the chain."""
        if product.organisation.is_verified:
            start_provisioning(product, started_by=actor)

    @classmethod
    def seed_demo(cls, **options):
        from .demo import DemoBuilder  # noqa: PLC0415

        DemoBuilder(options.pop("stdout"), options.pop("style")).handle(**options)
