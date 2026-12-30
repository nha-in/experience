from django.urls import path
from django.urls import re_path
from django.views.generic import RedirectView

from . import event_views
from . import production_views
from . import staff_views
from . import views

app_name = "experiences"
urlpatterns = [
    path("portal/", views.dashboard, name="home"),
    path("portal/staff/", staff_views.staff_list, name="staff-list"),
    path("portal/staff/new/", staff_views.staff_edit, name="staff-create"),
    path("portal/staff/<int:pk>/", staff_views.staff_edit, name="staff-edit"),
    path(
        "portal/staff/<int:pk>/archive/",
        staff_views.staff_archive,
        name="staff-archive",
    ),
    path("portal/products/", views.products, name="products"),
    path(
        "portal/products/<str:reference>/",
        views.product_overview,
        name="product-overview",
    ),
    path("portal/search/", views.search_open, name="search"),
    path("portal/organizations/", views.organizations, name="organizations"),
    path(
        "portal/organizations/<slug:slug>/",
        views.organization_detail,
        name="organization-detail",
    ),
    path(
        "portal/organizations/<slug:slug>/edit/",
        views.organization_edit,
        name="organization-edit",
    ),
    path("onboarding/organisation/", views.organisation, name="organisation"),
    path("onboarding/product/", views.product_create, name="product-create"),
    path("portal/queries/", views.pending_queries, name="pending-queries"),
    path(
        "products/<str:reference>/",
        views.overview,
        name="overview",
    ),
    path(
        "products/<str:reference>/edit/",
        views.product_edit,
        name="product-edit",
    ),
    path(
        "products/<str:reference>/changes/acknowledge/",
        views.acknowledge_corrections,
        name="product-changes-acknowledge",
    ),
    path(
        "products/<str:reference>/credentials/",
        views.credentials,
        name="credentials",
    ),
    path(
        "products/<str:reference>/reference-environment/",
        views.reference_environment,
        name="reference-environment",
    ),
    path(
        "products/<str:reference>/agent-skills/",
        views.agent_skills,
        name="agent-skills",
    ),
    path(
        "products/<str:reference>/queries/",
        views.pending_queries,
        name="product-queries",
    ),
    path(
        "products/<str:reference>/support/",
        views.support,
        name="product-support",
    ),
    path(
        "products/<str:reference>/sessions-and-activities/",
        views.events,
        name="product-events",
    ),
    path(
        "products/<str:reference>/sessions-and-activities/<int:pk>/",
        event_views.event_detail,
        name="product-event",
    ),
    path(
        "products/<str:reference>/handoffs/<slug:handoff_key>/",
        views.product_handoff,
        name="product-handoff",
    ),
    path(
        "products/<str:reference>/certification/",
        views.product_certification,
        name="product-certification",
    ),
    path(
        "products/<str:reference>/tracks/<str:track_code>/",
        views.track,
        name="track",
    ),
    path("portal/reviews/<int:pk>/withdraw/", views.withdraw, name="withdraw"),
    path("portal/queries/<int:pk>/", views.query_action, name="query-action"),
    path("portal/attachments/<int:pk>/", views.attachment, name="attachment"),
    path(
        "portal/attachments/<int:pk>/preview/<path:filename>",
        views.attachment,
        name="attachment-preview",
    ),
    path(
        "portal/reviews/<int:pk>/submissions/<int:submission_id>/",
        views.submission,
        name="submission",
    ),
    path("review/dashboard/", views.assess_dashboard, name="assess-dashboard"),
    path("review/queue/", views.queue, name="queue"),
    path(
        "review/production/",
        production_views.production_list,
        name="production-list",
    ),
    # Before the detail pattern, which would otherwise take "export" as a reference.
    path(
        "review/production/export/",
        production_views.production_export,
        name="production-export",
    ),
    path(
        "review/production/<str:reference>/",
        production_views.production_detail,
        name="production-detail",
    ),
    path(
        "review/<str:reference>/",
        views.product_detail,
        name="product-detail",
    ),
    path("portal/reviews/<int:pk>/open/", views.open_record, name="review-open"),
    path("portal/sessions-and-activities/", views.events, name="events"),
    path(
        "portal/sessions-and-activities/new/",
        event_views.event_edit,
        name="event-create",
    ),
    path(
        "portal/sessions-and-activities/<int:pk>/edit/",
        event_views.event_edit,
        name="event-edit",
    ),
    path(
        "portal/sessions-and-activities/<int:pk>/",
        event_views.event_detail,
        name="event-detail",
    ),
    path(
        "portal/sessions-and-activities/<int:pk>/publication/",
        event_views.event_publication,
        name="event-publication",
    ),
    path(
        "portal/sessions-and-activities/<int:pk>/delete/",
        event_views.event_delete,
        name="event-delete",
    ),
    # The module lived under portal/events/ until it was renamed, and links to
    # it, such as those in sent emails, still arrive there.
    re_path(
        r"^portal/events/(?P<rest>.*)$",
        RedirectView.as_view(
            url="/portal/sessions-and-activities/%(rest)s",
            query_string=True,
        ),
    ),
    path("portal/support/", views.support, name="support"),
    path("portal/support/<str:reference>/", views.ticket, name="ticket"),
    path(
        "portal/support-files/<int:pk>/",
        views.ticket_attachment,
        name="ticket-attachment",
    ),
    path(
        "portal/support-files/<int:pk>/preview/<path:filename>",
        views.ticket_attachment,
        name="ticket-attachment-preview",
    ),
]
