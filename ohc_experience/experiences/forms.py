import ipaddress
import re
from typing import NamedTuple
from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MinLengthValidator
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from ohc_experience.support.models import Environment

from .fields import MultipleFileField
from .production import validate_client_id
from .production import validate_issued_on
from .registry import get_program
from .uploads import TICKET_ATTACHMENT_SIGNATURES
from .uploads import validate_ticket_attachment


class ExperienceForm(forms.Form):
    """A form that retains, removes and appends previously uploaded files."""

    def __init__(
        self,
        *args,
        existing_files=None,
        **kwargs,
    ) -> None:
        self.existing_files = existing_files or {}
        super().__init__(*args, **kwargs)
        self.removed_file_ids = {
            field_name: self._posted_removals(field_name)
            for field_name, field in self.fields.items()
            if isinstance(field, forms.FileField)
        }

    def _posted_removals(self, field_name: str) -> set[int]:
        key = f"remove_files__{field_name}"
        values = (
            self.data.getlist(key)
            if hasattr(self.data, "getlist")
            else self.data.get(key, [])
        )
        if not isinstance(values, (list, tuple)):
            values = [values]
        result = set()
        for value in values:
            try:
                result.add(int(value))
            except TypeError, ValueError:
                continue
        return result

    def retained_existing_files(self, field_name: str):
        removed_ids = self.removed_file_ids.get(field_name, set())
        return [
            attachment
            for attachment in self.existing_files.get(field_name, [])
            if attachment.pk not in removed_ids
        ]

    def clean(self):
        cleaned = super().clean()
        for field_name, field in self.fields.items():
            if not isinstance(field, MultipleFileField) or field_name in self.errors:
                continue
            existing_count = len(self.retained_existing_files(field_name))
            upload_count = len(cleaned.get(field_name) or [])
            final_count = existing_count + upload_count
            if final_count < field.min_files:
                self.add_error(
                    field_name,
                    ValidationError(
                        field.error_messages["too_few_files"],
                        code="too_few_files",
                        params={"minimum": field.min_files},
                    ),
                )
            elif field.max_files is not None and final_count > field.max_files:
                self.add_error(
                    field_name,
                    ValidationError(
                        field.error_messages["too_many_files"],
                        code="too_many_files",
                        params={"maximum": field.max_files},
                    ),
                )
        return cleaned

    def require_upload(self, field_name: str, label: str) -> None:
        has_upload = self.cleaned_data.get(field_name)
        has_upload = has_upload or self.retained_existing_files(field_name)
        if not has_upload and not self.has_error(field_name):
            self.add_error(
                field_name,
                _("Upload %(label)s before completing this form.") % {"label": label},
            )


class ReviewForm(ExperienceForm):
    required_uploads = ()
    schema_version = 1

    def __init__(self, *args, draft=False, **kwargs):
        self.draft = draft
        super().__init__(*args, **kwargs)
        if draft:
            for field in self.fields.values():
                field.required = False

    def clean(self):
        cleaned = super().clean()
        if not self.draft:
            for key in self.required_uploads:
                self.require_upload(key, self.fields[key].label or key)
        return cleaned


class CorrectionConfirmForm(forms.Form):
    """Staff's go-ahead for a change to a product's solution type or milestones."""

    reason = forms.CharField(
        label="Why are you making this change?",
        help_text="The integrator will read this, in the portal and by email.",
        max_length=500,
        validators=[MinLengthValidator(10, "Use at least 10 characters.")],
        widget=forms.Textarea(attrs={"rows": 3}),
        error_messages={"required": "Write the reason. The integrator will read it."},
    )
    understood = forms.BooleanField(
        label="Confirmation",
        error_messages={"required": "Tick this box to go ahead."},
        widget=forms.CheckboxInput(attrs={"class": "ui-checkbox mt-1 shrink-0"}),
    )
    confirmed = forms.CharField(widget=forms.HiddenInput)


class ProductionAccessForm(forms.Form):
    client_id = forms.CharField(
        label=_("Production client ID"),
        max_length=255,
        help_text=_("As issued by the gateway team. No secret is stored here."),
    )
    issued_on = forms.DateField(
        label=_("Production issue date"),
        help_text=_("The day the gateway team issued the production credentials."),
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    #: The ID the form was opened with, so a concurrent change is not overwritten.
    expected = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["issued_on"].widget.attrs["max"] = timezone.localdate().isoformat()

    def clean_client_id(self):
        return validate_client_id(self.cleaned_data["client_id"])

    def clean_issued_on(self):
        return validate_issued_on(self.cleaned_data["issued_on"])


def _public_host_name(host):
    """HIE-CM calls this host from inside NHA's network and checks nothing.

    shortcut: the name is not resolved, so one pointed at a private address
    still passes; only a check where HIE-CM makes the call can close that.
    """
    host = host.rstrip(".").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        internal = (".internal", ".local", ".localhost")
        return "." in host and not host.endswith(internal)
    return False


class CallbackRule(NamedTuple):
    """One line of the gateway's rule, read by the card and by the form alike."""

    label: str
    #: "url", or the part after the host name.
    scope: str
    pattern: str


#: What the gateway accepts, a line at a time. The card lists these, the browser
#: ticks them as the integrator types, and `clean_callback_url` is the ruling.
CALLBACK_RULES = (
    CallbackRule("Starts with https://", "url", r"^https://"),
    CallbackRule("No port number", "url", r"^(?:[a-z]+://)?[^/:]*(?:/|$)"),
    CallbackRule(
        "Only lower-case letters, digits and hyphens after the host name",
        "path",
        r"^(/[a-z0-9-]+)*$",
    ),
)


class CallbackURLForm(forms.Form):
    rules = CALLBACK_RULES
    callback_url = forms.URLField(required=False)

    def clean_callback_url(self):
        url = self.cleaned_data["callback_url"]
        if url and not url.lower().startswith("https://"):
            msg = "Use an HTTPS URL."
            raise ValidationError(msg)
        if url and not _public_host_name(urlsplit(url).hostname or ""):
            msg = "Use a public host name, not an IP address or an internal name."
            raise ValidationError(msg)
        if not url:
            return url
        # The gateway answers only "Invalid URL.", minutes later, through a bridge
        # that never registered, so each rule has to be refused here by name.
        url = url.rstrip("/")
        # Everything after the host name, query and fragment included, read the
        # same way `callback-url-rules.js` reads it.
        after_host = re.sub(r"^https?://[^/]*", "", url)
        for rule in CALLBACK_RULES:
            if not re.match(rule.pattern, url if rule.scope == "url" else after_host):
                raise ValidationError(rule.label)
        return url


#: Resolving a ticket takes a reply that says how it was resolved.
RESOLVE_COMMENT_MIN_LENGTH = 10
#: The failing call, asked only by a category with ``api_details``.
API_DETAIL_FIELDS = ("api_url", "api_request_id", "api_request", "api_response")


class IssueTypeSelect(forms.Select):
    """Each option carries the code of the category it belongs to, so the sub-menu
    can narrow to the chosen category.

    Tagging the option rather than grouping under a category heading keeps the
    link explicit, keeps the dropdown free of a redundant category name once it
    is narrowed, and keeps working if two programs ever label a category the
    same way.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.categories = {}

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        option["attrs"]["data-category"] = self.categories.get(str(value), "")
        return option


class SupportForm(forms.Form):
    #: What only the opening form asks. A reply drops these and keeps the rest.
    filing_fields = (
        "subject",
        "category",
        "issue_type",
        "priority",
        "environment",
        *API_DETAIL_FIELDS,
    )

    # Room for the reference the notification subject puts in front of it.
    subject = forms.CharField(max_length=200)
    category = forms.ChoiceField(
        error_messages={"required": "Choose the category this ticket is about."},
    )
    issue_type = forms.ChoiceField(
        widget=IssueTypeSelect,
        error_messages={"required": "Choose the issue type this ticket is about."},
    )
    priority = forms.ChoiceField(
        choices=[("low", "Low"), ("medium", "Medium"), ("high", "High")],
        initial="medium",
    )
    # Nothing is chosen: a sandbox default would send a production problem to
    # the wrong logs.
    environment = forms.ChoiceField(
        choices=[("", "Select an environment"), *Environment.choices],
        error_messages={"required": "Choose the environment this ticket is about."},
    )
    api_url = forms.CharField(label="API URL", max_length=500, required=False)
    api_request_id = forms.CharField(
        label="Request / transaction ID",
        max_length=200,
        required=False,
    )
    api_request = forms.CharField(
        label="cURL (request body + header)",
        required=False,
        widget=forms.Textarea(attrs={"rows": 4, "spellcheck": "false"}),
    )
    api_response = forms.CharField(
        label="Request response",
        required=False,
        widget=forms.Textarea(attrs={"rows": 4, "spellcheck": "false"}),
    )
    body = forms.CharField(label="Message", widget=forms.Textarea(attrs={"rows": 5}))
    attachments = MultipleFileField(
        required=False,
        help_text="PDF, Word, Excel, CSV, text, PNG or JPG, up to 5 files, 10 MB each.",
        max_files=5,
        validators=[validate_ticket_attachment],
        accept=",".join(TICKET_ATTACHMENT_SIGNATURES),
    )

    def __init__(self, *args, program=None, product=None, resolving=False, **kwargs):
        super().__init__(*args, **kwargs)
        if resolving:
            body = self.fields["body"]
            body.validators.append(MinLengthValidator(RESOLVE_COMMENT_MIN_LENGTH))
            body.error_messages["required"] = body.error_messages["min_length"] = (
                f"Add a comment of at least {RESOLVE_COMMENT_MIN_LENGTH} characters "
                "to resolve this ticket."
            )
        program = program or (product.definition if product else get_program())
        applied = (
            {value.split(":", 1)[0] for value in product.applied_milestones}
            if product
            else None
        )
        # A category for a track this product never applied for is not offered.
        # The catch-all belongs to no track, so it is always there to file under.
        self.categories = [
            category
            for category in program.support_category_map().values()
            if applied is None or not category.track or category.track in applied
        ]
        self.category_map = {category.code: category for category in self.categories}
        # Nothing is chosen for the integrator: a ticket left on a default would
        # land in whichever category that was, not the one it is about.
        self.fields["category"].choices = [
            ("", "Select a category"),
            *((category.code, category.name) for category in self.categories),
        ]
        issue_type = self.fields["issue_type"]
        issue_type.choices = [
            ("", "Select an issue type"),
            *(
                (entry, entry)
                for category in self.categories
                for entry in category.issue_types
            ),
        ]
        issue_type.widget.categories = {
            entry: category.code
            for category in self.categories
            for entry in category.issue_types
        }
        issue_type.required = self._asks_for_issue_type()
        # The page shows the API details only once one of these is chosen.
        self.api_detail_categories = [
            category.code for category in self.categories if category.api_details
        ]

    def _asks_for_issue_type(self) -> bool:
        """Whether the ticket has to name an issue type, read before any cleaning.

        Only a category with a sub-menu asks for one, and support-issue-type.js
        shows the field only once such a category is chosen, so wherever the field
        shows it is required. A posted category decides for itself. Reading it
        here rather than in `clean` keeps "(optional)" off the label, on the form
        that comes back with an error too.
        """
        if self.is_bound:
            posted = self.data.get(self.add_prefix("category"))
            chosen = self.category_map.get(posted)
            if chosen is not None:
                return bool(chosen.issue_types)
        return any(category.issue_types for category in self.categories)

    @property
    def api_details_entered(self) -> bool:
        """Whether the form came back with any API detail typed.

        The page folds the API details away, since they are optional and long,
        and opens them again here rather than hiding what was typed or refused.
        """
        return any(self[name].value() for name in API_DETAIL_FIELDS)

    def clean(self):
        cleaned = super().clean()
        # The reply form drops the filing fields; only the opening form files.
        if "category" not in self.fields:
            return cleaned
        category = self.category_map.get(cleaned.get("category"))
        if category is None:
            return cleaned
        if not category.api_details:
            # Hidden fields still post, so details typed under another category
            # are dropped here rather than filed against a question with no call.
            for name in API_DETAIL_FIELDS:
                cleaned[name] = ""
        if not category.issue_types:
            cleaned["issue_type"] = ""
        # A missing one has already been reported as required.
        elif (
            not self.has_error("issue_type")
            and cleaned["issue_type"] not in category.issue_types
        ):
            self.add_error(
                "issue_type",
                f"Choose the issue type this {category.name} ticket is about.",
            )
        return cleaned
