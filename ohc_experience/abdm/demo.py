# ruff: noqa: E501
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch
from zipfile import ZIP_DEFLATED
from zipfile import ZipFile

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.management.color import no_style
from django.db import connection
from django.db import transaction
from django.utils import timezone
from django.utils.datastructures import MultiValueDict
from PIL import Image
from PIL import ImageDraw

from ohc_experience.abdm import forms
from ohc_experience.events_and_activities.models import Event
from ohc_experience.experiences import production
from ohc_experience.experiences import workflows as services
from ohc_experience.experiences.credentials import save_callback_url
from ohc_experience.experiences.models import AccessGrant
from ohc_experience.experiences.models import CertificationAgency
from ohc_experience.experiences.models import FormAttachment
from ohc_experience.experiences.models import Product
from ohc_experience.experiences.models import TicketAttachment
from ohc_experience.integrations.services import provision_inline
from ohc_experience.organisations.lgd import LGDLookupError
from ohc_experience.organisations.lgd import lookup_pincode
from ohc_experience.organisations.models import Membership
from ohc_experience.organisations.models import Organisation
from ohc_experience.support.models import Ticket
from ohc_experience.support.models import post_reply

DEMO_PASSWORD = "experience-demo-2026"  # noqa: S105


def demo_pdf(name="functional-testing.pdf", title="Functional testing certificate"):
    page = Image.new("RGB", (1240, 1754), "white")
    drawing = ImageDraw.Draw(page)
    drawing.text((90, 100), "ABDM DEVELOPER SANDBOX", fill="#096447", font_size=38)
    drawing.text((90, 190), title, fill="#222724", font_size=28)
    drawing.text(
        (90, 265),
        "Synthetic demonstration document. Not a real certification.",
        fill="#646d68",
        font_size=20,
    )
    drawing.text(
        (90, 335),
        "Product: Medibase HMIS\nScope: identity and health information exchange\nEnvironment: sandbox\nResult: demonstration evidence only",
        fill="#222724",
        font_size=23,
        spacing=18,
    )
    output = BytesIO()
    page.save(output, format="PDF", resolution=150)
    return SimpleUploadedFile(name, output.getvalue(), content_type="application/pdf")


def demo_workbook(name="functional-report.xlsx", title="Functional testing report"):
    """A minimal but genuine .xlsx: the parts Excel needs, zipped."""
    rows = [
        ("Scenario", "Result"),
        ("Care context linking", "Pass"),
        ("Consent expiry and revocation", "Pass"),
        ("Health record retrieval", "Pass"),
    ]
    cells = "".join(
        f'<row r="{index}">'
        + "".join(
            f'<c r="{chr(65 + column)}{index}" t="inlineStr">'
            f"<is><t>{value}</t></is></c>"
            for column, value in enumerate(row)
        )
        + "</row>"
        for index, row in enumerate([(title, ""), *rows], start=1)
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>"
        ),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
            ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Results" sheetId="1" r:id="rId1"/></sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>"
        ),
        "xl/worksheets/sheet1.xml": (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{cells}</sheetData></worksheet>"
        ),
    }
    output = BytesIO()
    with ZipFile(output, "w", ZIP_DEFLATED) as archive:
        for path, body in parts.items():
            archive.writestr(path, body)
    return SimpleUploadedFile(
        name,
        output.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def organisation_data(name="Medibase Technologies Private Limited"):
    return {
        "name": name,
        "description": (
            "Digital health systems for connected care. We build hospital "
            "information software used by clinics and district hospitals across "
            "Karnataka, covering registration, outpatient queues, laboratory "
            "orders, pharmacy stock and discharge summaries. Our team of forty "
            "engineers and clinicians supports each site directly, and we want to "
            "link patient records with ABHA so people can carry them between "
            "providers."
        ),
        "entity_type": "private_company",
        "category": "india",
        "website": "https://example.org",
        "registered_address": "42 Technology Park, Bengaluru",
        "pincode": "560001",
        "state": "Karnataka",
        "district": "Bengaluru Urban",
        "verification_document_type": "CIN",
        "verification_document_number": "L12345KA2020PLC123456",
    }


def product_data(name="Medibase HMIS 4.2"):
    return {
        "name": name,
        "description": "Hospital information management, patient records and connected health services.",
        "solution_type": ["clinical_hmis"],
        "applied_milestones": [
            "HIE-CM:m1",
            "HIE-CM:m2",
            "HIE-CM:m3",
            "HIE-CM:m4",
            "UHI:uhi1",
        ],
    }


def uhi_data():
    return {
        "uhi_role": ["eua"],
        "uhi_services": ["teleconsultation", "physical_consultation"],
        "uhi_tell_us_about": "Discovery and teleconsultation for our clinic network.",
        "uhi_extra_details": "",
    }


def evidence_data():
    today = timezone.localdate()
    return {
        "start_date": (today - timedelta(days=45)).isoformat(),
        "end_date": (today - timedelta(days=5)).isoformat(),
        "tentative_demo_date": (today + timedelta(days=10)).isoformat(),
        "wasa_agency": _demo_agency(),
        "wasa_date": (today - timedelta(days=12)).isoformat(),
        "wasa_valid_until": (today + timedelta(days=180)).isoformat(),
    }


def _demo_agency():
    agency = (
        CertificationAgency.objects.filter(program="abdm", is_active=True)
        .order_by("sort_order", "name", "pk")
        .values_list("name", flat=True)
        .first()
    )
    if agency is None:
        msg = (
            "No active ABDM certification agency is available. Add or activate an "
            "agency in Django admin before seeding the demo. No data has been changed."
        )
        raise CommandError(msg)
    return agency


@transaction.atomic
def _reset_demo_database():
    agencies = list(CertificationAgency.objects.values())
    call_command("flush", interactive=False)
    CertificationAgency.objects.bulk_create(
        [CertificationAgency(**agency) for agency in agencies],
    )
    # Insertion updates automatic timestamps; restore the administrator's originals.
    CertificationAgency.objects.bulk_update(
        [CertificationAgency(**agency) for agency in agencies],
        ["created_at", "updated_at"],
    )
    with connection.cursor() as cursor:
        for sql in connection.ops.sequence_reset_sql(no_style(), [CertificationAgency]):
            cursor.execute(sql)


def evidence_files():
    return MultiValueDict(
        {
            "wasa_certificate": [
                demo_pdf("wasa-certificate.pdf", "WASA certificate"),
            ],
            "functional_certificate": [demo_pdf()],
            "functional_report": [
                demo_workbook("functional-report.xlsx", "Functional testing report"),
            ],
            "undertaking_form": [
                demo_pdf("undertaking-form.pdf", "Undertaking form"),
            ],
            "supporting_evidence": [
                demo_pdf("audit-annexure.pdf", "Audit annexure"),
                demo_pdf("test-cases.pdf", "Test cases"),
            ],
        },
    )


def _verify_demo_location():
    try:
        demo_locations = lookup_pincode("560001")
    except LGDLookupError as exc:
        msg = (
            "LGD lookup is unavailable. Configure LGD_API_KEY and verify API "
            "access before seeding the demo. No data has been changed."
        )
        raise CommandError(msg) from exc
    if not demo_locations:
        msg = (
            "LGD returned no location for the demo PIN code. No data has been changed."
        )
        raise CommandError(msg)


def _demo_lookup_pincode(pincode):
    """LGD's answer for the demo PIN code, for seeding without LGD access."""
    if pincode != "560001":
        return []
    return [
        {
            "state": "KARNATAKA",
            "state_code": "29",
            "district": "BENGALURU URBAN",
            "district_code": "525",
        },
    ]


class DemoBuilder:
    def __init__(self, stdout, style):
        self.stdout = stdout
        self.style = style

    def handle(self, *args, **options):
        if not settings.DEBUG:
            msg = "Demo seeding is only available with DEBUG enabled."
            raise CommandError(msg)
        if options.get("permissions_only"):
            self.permission_accounts(options["password"])
            return
        if options.get("skip_lgd"):
            # The organisation form looks the PIN code up as well.
            with patch.object(forms, "lookup_pincode", _demo_lookup_pincode):
                self.seed(options)
        else:
            _verify_demo_location()
            self.seed(options)

    def seed(self, options):  # noqa: PLR0915
        _demo_agency()
        if options["reset"]:
            files = set(FormAttachment.objects.values_list("file", flat=True)) | set(
                TicketAttachment.objects.values_list("file", flat=True),
            )
            _reset_demo_database()
            for name in files:
                if name:
                    default_storage.delete(name)
        elif Product.objects.exists():
            msg = "Sandbox data already exists. Pass --reset for a fresh local demo."
            raise CommandError(msg)
        password = options["password"]
        applicant = self.user("applicant@abdm-demo.in", "Dr Kavya Rao", password)
        contributor = self.user("contributor@abdm-demo.in", "Arjun Menon", password)
        reviewer = self.user(
            "reviewer@abdm-demo.in",
            "Priya Sharma",
            password,
            reviewer=True,
        )
        for area in AccessGrant.Area.values:
            AccessGrant.objects.update_or_create(
                user=reviewer,
                program="abdm",
                area=area,
                category="*",
                defaults={"can_read": True, "can_write": True, "can_approve": True},
            )
        admin = self.user(
            "admin@abdm-demo.in",
            "NHA Administrator",
            password,
            admin=True,
        )
        self.user(
            "decision-maker@ohc.network",
            "NHA Demo Administrator",
            password,
            admin=True,
        )
        org = Organisation.objects.create(name="Medibase Technologies Private Limited")
        Membership.objects.create(organisation=org, user=applicant, role="owner")
        Membership.objects.create(organisation=org, user=contributor, role="developer")
        org_review = services.organisation_review(org, applicant)
        org_review, form, saved = services.save_review_form(
            org_review,
            applicant,
            data=organisation_data(),
            files={
                "supporting_document": demo_pdf(
                    "organisation-verification.pdf",
                    "Organisation verification",
                ),
            },
            submit=True,
        )
        if not saved:
            raise CommandError(str(form.errors))
        services.assign_review(org_review, admin, reviewer)
        services.decide(
            org_review,
            reviewer,
            action="approve",
            note="Organisation identity verified for sandbox participation.",
        )
        org.refresh_from_db()
        product, form = self.register_product(org, applicant, data=product_data())
        if not product:
            raise CommandError(str(form.errors))
        save_callback_url(
            product.credential,
            applicant,
            "https://hmis.medibase.example/abdm/callback",
        )
        self.exit(
            product,
            "m1",
            applicant,
            admin,
            reviewer,
            "approved",
            note="M1 approved. M2, M3 and M4 are open for submission.",
        )
        # A visibly fake ID: the demo never reaches the NHA production gateway.
        production.record(
            product,
            reviewer,
            client_id=f"DEMO_PROD_{product.reference.replace('-', '_')}",
            issued_on=timezone.localdate() - timedelta(days=9),
            expected="",
        )
        # One exit covering three milestones. The query on M2 holds the decision.
        m2, *_rest = self.exit_together(
            product,
            ("m2", "m3", "m4"),
            applicant,
            admin,
            reviewer,
        )
        services.decide(
            m2,
            reviewer,
            action="query",
            field_key="functional_report",
            note="Please identify the test cases covering consent expiry and revocation in the functional report.",
        )
        uhi = product.milestones.get(key="uhi1").application.review_item
        services.save_review_form(uhi, applicant, data=uhi_data(), submit=True)
        self.locker_product(org, applicant, admin, reviewer)
        # UHI with M1 alone, and M1 still undecided: the one product where a
        # reviewer is offered the override instead of waiting for the record.
        waiting, form = self.register_product(
            org,
            applicant,
            data={
                **product_data("Medibase Teleconsult"),
                "description": "Teleconsultation and appointment booking over UHI.",
                "solution_type": ["other"],
                "solution_type_other": "UHI teleconsultation app",
                "applied_milestones": ["HIE-CM:m1", "UHI:uhi1"],
            },
        )
        if not waiting:
            raise CommandError(str(form.errors))
        save_callback_url(
            waiting.credential,
            applicant,
            "https://teleconsult.medibase.example/uhi/callback",
        )
        self.exit(waiting, "m1", applicant, admin, reviewer, "review")
        waiting_uhi = waiting.milestones.get(key="uhi1").application.review_item
        services.save_review_form(waiting_uhi, applicant, data=uhi_data(), submit=True)
        # Verification pending with no product: off the queue until one exists.
        self.pending_organisation(
            "new-integrator@abdm-demo.in",
            "Nisha Patel",
            "HealthBridge Digital",
            password,
        )
        # Verification pending with a product, whose milestones wait for it.
        submitter, submitting_org = self.pending_organisation(
            "pending-org-submitted@abdm-demo.in",
            "Meera Krishnan",
            "Arogya Cloud Solutions",
            password,
        )
        arogya, form = services.register_product(
            submitting_org,
            submitter,
            data=product_data("Arogya HMIS 3.1"),
        )
        if not arogya:
            raise CommandError(str(form.errors))
        self.events(admin)
        ticket = Ticket.objects.create(
            organisation=org,
            product=product,
            category="abdm-m2",
            issue_type="Bridge Service",
            environment="sandbox",
            subject="Clarification on consent callback acknowledgement",
            priority="medium",
            created_by=applicant,
            assignee=reviewer,
        )
        post_reply(
            ticket,
            applicant,
            "Should our M2 callback acknowledge receipt before processing the encrypted payload?",
            from_nha_team=False,
        )
        post_reply(
            ticket,
            reviewer,
            "Please share the synthetic callback trace and correlate it with your test case reference. Do not include real patient data.",
            from_nha_team=True,
        )
        self.stdout.write(self.style.SUCCESS("Fresh ABDM sandbox demo ready."))
        self.stdout.write(
            f"Product: http://localhost:8000{product.get_absolute_url()}",
        )
        self.stdout.write(
            "Applicant: applicant@abdm-demo.in\nReviewer: reviewer@abdm-demo.in\nAdministrator: admin@abdm-demo.in",
        )
        self.stdout.write(f"Password: {password}")
        self.permission_accounts(password)

    def permission_accounts(self, password):
        accounts = [
            ("reviewer", "Priya Sharma", "*", AccessGrant.Area.values),
            ("nhcx-reviewer", "NHCX Reviewer", "NHCX", ["review"]),
            ("uhi-reviewer", "UHI Reviewer", "UHI", ["review"]),
            ("abdm-reviewer", "HIE-CM Reviewer", "HIE-CM", ["review"]),
            # Support is granted by support category, which is finer than the
            # track the same program is reviewed by.
            ("nhcx-support", "NHCX Payload Support", "nhcx-data", ["support"]),
            ("m1-support", "ABDM M1 Support", "abdm-m1", ["support"]),
            ("uhi-events", "UHI Event Manager", "UHI", ["events"]),
        ]
        for username, name, category, areas in accounts:
            user = self.user(f"{username}@abdm-demo.in", name, password, reviewer=True)
            for area in areas:
                AccessGrant.objects.get_or_create(
                    user=user,
                    program="abdm",
                    area=area,
                    category=category,
                    defaults={"can_read": True, "can_write": True, "can_approve": True},
                )
            self.stdout.write(f"{user.email}: {category}, {', '.join(areas)}")
        self.stdout.write(
            self.style.SUCCESS(
                "Demo permission accounts ready; application data unchanged.",
            ),
        )

    def register_product(self, org, applicant, *, data):
        """Registers, then runs the chain inline — a seed waits for no worker."""
        product, form = services.register_product(org, applicant, data=data)
        if product:
            provision_inline(product)
        return product, form

    def pending_organisation(self, email, name, org_name, password):
        """An integrator whose organisation verification awaits review."""
        user = self.user(email, name, password)
        org = Organisation.objects.create(name=org_name)
        Membership.objects.create(organisation=org, user=user, role="owner")
        _item, form, saved = services.save_review_form(
            services.organisation_review(org, user),
            user,
            data=organisation_data(org_name),
            files={
                "supporting_document": demo_pdf(
                    "identity-document.pdf",
                    "Entity identity document",
                ),
            },
            submit=True,
        )
        if not saved:
            raise CommandError(str(form.errors))
        return user, org

    def user(self, email, name, password, *, reviewer=False, admin=False):
        user, _ = get_user_model().objects.get_or_create(email=email)
        user.name, user.is_active = name, True
        user.is_staff, user.is_superuser, user.is_nha_team = (
            reviewer or admin,
            admin,
            reviewer or admin,
        )
        user.set_password(password)
        user.save()
        EmailAddress.objects.update_or_create(
            user=user,
            email=email,
            defaults={"primary": True, "verified": True},
        )
        return user

    def exit(self, product, key, applicant, admin, reviewer, state, *, note=""):  # noqa: PLR0913, PLR0917
        item = product.milestones.get(key=key).application.review_item
        _item, form, saved = services.save_review_form(
            item,
            applicant,
            data=evidence_data(),
            files=evidence_files(),
            submit=True,
        )
        if not saved:
            raise CommandError(str(form.errors))
        services.assign_review(item, admin, reviewer)
        if state == "approved":
            services.decide(
                item,
                reviewer,
                action="approve",
                note=note,
            )
        elif state == "rejected":
            services.decide(
                item,
                reviewer,
                action="reject",
                reason="Incomplete documentation",
                note="Include the data-retention and document-retrieval scenarios, then resubmit the functional report.",
            )

    def exit_together(self, product, keys, applicant, admin, reviewer):
        """One exit request covering several milestones, as a track page sends it."""
        items = [
            product.milestones.get(key=key).application.review_item for key in keys
        ]
        lead, *others = items
        data = evidence_data()
        for item in others:
            data[f"milestone_{item.pk}_start_date"] = data["start_date"]
            data[f"milestone_{item.pk}_end_date"] = data["end_date"]
        _item, form, saved = services.save_review_forms(
            lead,
            applicant,
            data=data,
            files=evidence_files(),
            expected_revision=lead.selected_submission_id,
            additional_revisions={
                item.pk: item.selected_submission_id for item in others
            },
            page_keys=keys,
        )
        if not saved:
            raise CommandError(str(form.errors))
        for item in items:
            services.assign_review(item, admin, reviewer)
        return items

    def locker_product(self, org, applicant, admin, reviewer):
        """A PHR product on its own track, walking P1 to P4.

        The locker closes the PHR sequence, so this product carries the phases
        the HMIS no longer can: HIE-CM and PHR cannot be applied for together.
        P1 is approved because P2 and P3 build on it; P4 waits on all three.
        """
        locker, form = self.register_product(
            org,
            applicant,
            data={
                **product_data("Medibase Health Locker"),
                "solution_type": ["health_locker"],
                "applied_milestones": ["PHR:p1", "PHR:p2", "PHR:p3", "PHR:p4"],
            },
        )
        if not locker:
            raise CommandError(str(form.errors))
        save_callback_url(
            locker.credential,
            applicant,
            "https://locker.medibase.example/phr/callback",
        )
        self.exit(
            locker,
            "p1",
            applicant,
            admin,
            reviewer,
            "approved",
            note="P1 approved. P2 and P3 are open for submission.",
        )
        self.exit_together(locker, ("p2", "p3", "p4"), applicant, admin, reviewer)

    def events(self, admin):
        for index, (title, kind, days) in enumerate(
            [
                ("HIE-CM integration office hours", "event", 3),
                ("PHR application flows: developer workshop", "workshop", 7),
                ("UHI participant integration clinic", "webinar", 14),
                ("ABHA identity integration walkthrough", "webinar", -7),
            ],
        ):
            starts = timezone.now() + timedelta(days=days)
            Event.objects.create(
                title=title,
                slug=f"sandbox-event-{index}",
                kind=kind,
                summary="A working session with the ABDM integration team.",
                description="Bring your sandbox questions and synthetic test evidence.\nReference material: https://nha-in.github.io/docs/",
                starts_at=starts,
                ends_at=starts + timedelta(hours=1),
                published_at=timezone.now(),
                created_by=admin,
            )
