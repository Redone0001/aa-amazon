from django.urls import path

from . import views

app_name = "aamazon"
urlpatterns = [
    path("", views.market, name="market"),
    path("switch-view/", views.switch_view, name="switch_view"),
    path("cart/", views.shopping_cart, name="cart"),
    path("cart/add/<int:pk>/", views.add_to_cart, name="add_to_cart"),
    path("listings/", views.market, {"manage": True}, name="listings"),
    path("listings/new/", views.edit_listing, name="new"),
    path("listings/<int:pk>/edit/", views.edit_listing, name="edit"),
    path("listings/<int:pk>/toggle/", views.toggle_listing, name="toggle"),
    path("listings/<int:pk>/delete/", views.delete_listing, name="delete"),
    path("listings/<int:pk>/watch/", views.watch_stock, name="watch_stock"),
    path("listings/<int:pk>/order/", views.checkout, name="checkout"),
    path("teams/<int:team_pk>/", views.team_queue, name="team"),
    path("teams/<int:team_pk>/claim/", views.bulk_claim, name="bulk_claim"),
    path("teams/<int:team_pk>/contracts/", views.deliveries, name="deliveries"),
    path("teams/<int:team_pk>/contracts/prepare/", views.prepare_contract, name="prepare_contract"),
    path("teams/<int:team_pk>/listings/", views.market, {"manage": True}, name="team_listings"),
    path("teams/<int:team_pk>/new/", views.edit_listing, name="team_new"),
    path("teams/<int:team_pk>/summary/", views.summary, name="team_summary"),
    path("teams/<int:team_pk>/claim/<int:pk>/", views.claim_order, name="claim"),
    path("orders/", views.order_list, name="orders"),
    path("summary/", views.summary, name="summary"),
    path("notifications/", views.notifications, name="notifications"),
    path("orders/<int:pk>/", views.order_detail, name="order"),
    path("orders/<int:pk>/update/", views.update_order, name="update"),
    path("imports/new/", views.checkout, name="import"),
    path("imports/registration/", views.importer_registration, name="importer_registration"),
    path("imports/<int:pk>/", views.review_request, name="review_request"),
    path("imports/", views.order_list, {"desk": True}, name="desk"),
    path("contracts/", views.sources, name="sources"),
    path("contracts/character/", views.add_character, name="add_character"),
    path("contracts/corporation/", views.add_corporation, name="add_corporation"),
    path("contracts/<int:pk>/", views.manage_source, name="source"),
]
