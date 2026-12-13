from django.urls import path

from . import views

app_name = "control_panel"

urlpatterns = [
    path("admin-panel/", views.admin_dashboard, name="dashboard"),
    path("admin-panel/payouts/disputes/<int:dispute_id>/", views.review_fulfillment_dispute, name="review_fulfillment_dispute"),
    path("admin-panel/payouts/disputes/<int:dispute_id>/buyer-refund/", views.create_buyer_refund, name="create_buyer_refund"),
    path(
        "admin-panel/buyer-refunds/<int:refund_id>/recover/",
        views.recover_buyer_refund_view,
        name="recover_buyer_refund",
    ),
    path(
        "admin-panel/buyer-refunds/<int:refund_id>/process/",
        views.process_buyer_refund_view,
        name="process_buyer_refund",
    ),
    path(
        "admin-panel/buyer-refunds/",
        views.buyer_refunds_dashboard,
        name="buyer_refunds_dashboard",
    ),
    path("admin-panel/payouts/", views.seller_payouts, name="seller_payouts"),
    path("admin-panel/payouts/sellers/<int:seller_id>/preview/", views.preview_seller_payout, name="preview_seller_payout"),
    path("admin-panel/payouts/<int:payout_id>/confirm/", views.confirm_seller_payout, name="confirm_seller_payout"),
    # path("admin-panel/payouts/<int:payout_id>/refresh/", views.refresh_seller_payout_status, name="refresh_seller_payout_status"),
    path("admin-panel/sellers/<int:seller_id>/verify/", views.verify_seller, name="verify_seller"),
    path("admin-panel/sellers/<int:seller_id>/unverify/", views.unverify_seller, name="unverify_seller"),
    path("admin-panel/sellers/<int:seller_id>/reject/", views.reject_seller, name="reject_seller"),
    path("admin-panel/orders/<int:order_id>/status/", views.update_order_status, name="update_order_status"),
    path("admin-panel/users/<int:user_id>/contact/", views.contact_user, name="contact_user"),
    path("orders/fulfillment/<int:fulfillment_id>/ship/", views.mark_order_shipped, name="mark_order_shipped"),
    path("azampay/disbursement/callback/", views.azampay_disbursement_callback, name="azampay_disbursement_callback"),
    path("seller-payouts/<int:payout_id>/reconcile/", views.reconcile_payout_view, name="reconcile_payout"),
    path("seller-payouts/<int:payout_id>/investigate/", views.investigate_seller_payout, name="investigate_seller_payout"),
    path("seller-payouts/<int:payout_id>/request-resolution/", views.request_seller_payout_resolution, name="request_seller_payout_resolution"),
    path("seller-payout-resolutions/<int:resolution_id>/review/", views.review_payout_resolution, name="review_payout_resolution"),
    path("seller-payout-resolutions/<int:resolution_id>/finalize/", views.finalize_payout_resolution_view, name="finalize_payout_resolution"),

    path(
        "seller-payouts/<int:payout_id>/request-resend/",
        views.request_seller_payout_resend,
        name="request_seller_payout_resend",
    ),
    path(
        "seller-payout-attempts/<int:attempt_id>/decide-resend/",
        views.decide_seller_payout_resend,
        name="decide_seller_payout_resend",
    ),
    path(
        "seller-payout-attempts/<int:attempt_id>/execute-resend/",
        views.execute_seller_payout_resend,
        name="execute_seller_payout_resend",
    ),

    path(
        "azampay/buyer-refund/callback/",
        views.azampay_buyer_refund_callback,
        name="azampay_buyer_refund_callback",
    ),
]
