"""
Money that left a customer's M-Pesa and never became a voucher.

Two holes, both seen in production:

1. The callback never arrives. 0704207416, 2026-11-27 20:59: push sent,
   CheckoutRequestID recorded, no callback ever posted, invoice left pending
   with nothing to say whether he paid. The sweep asks Safaricom instead.

2. The callback arrives and matches nothing -- paid from another number,
   after the lost-push window, a different amount. The receipt is stored and
   the customer gets nothing; pasting the SMS at the portal said "Invalid".
   It now claims the package the money paid for.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from billing.models import (
    Customer, Invoice, MpesaTransaction, Package, Payment, RouterDevice,
    Subscription, Tenant, Voucher,
)
from billing.services import mpesa_recovery
from billing.services.mpesa_recovery import (
    ClaimRefused, claim_unmatched_receipt, invoices_awaiting_a_result,
    recover_unanswered_pushes,
)
from billing.tenancy import tenant_context

SAFARICOM = "196.201.214.200"
PHONE = "254704207416"


def paid_reply(checkout):
    return {"ResponseCode": "0", "MerchantRequestID": "m-1",
            "CheckoutRequestID": checkout, "ResultCode": "0",
            "ResultDesc": "The service request is processed successfully."}


def cancelled_reply(checkout):
    return {"ResponseCode": "0", "MerchantRequestID": "m-1",
            "CheckoutRequestID": checkout, "ResultCode": "1032",
            "ResultDesc": "Request cancelled by user"}


STILL_PROCESSING = {"requestId": "x", "errorCode": "500.001.1001",
                    "errorMessage": "The transaction is being processed"}


def callback(checkout, receipt="UKR0LATE01", amount=10.0, phone=PHONE,
             result=0):
    body = {"MerchantRequestID": "m-1", "CheckoutRequestID": checkout,
            "ResultCode": result, "ResultDesc": "ok"}
    if result == 0:
        body["CallbackMetadata"] = {"Item": [
            {"Name": "Amount", "Value": amount},
            {"Name": "MpesaReceiptNumber", "Value": receipt},
            {"Name": "PhoneNumber", "Value": int(phone)},
        ]}
    return {"Body": {"stkCallback": body}}


# Payment.save() hands provisioning and the SMS to Celery after commit; none
# of that is under test here and none of it may reach a real router.
@override_settings(MPESA_TRUSTED_IPS=[SAFARICOM], MPESA_ALLOW_LOCAL_CALLBACK=False)
class RecoveryTestBase(TestCase):

    def setUp(self):
        # A customer created by a claim has no router yet, and Payment.save
        # would go and probe real ones to pick one.
        picker = patch("billing.router_service.pick_best_router_for_new_customer",
                       return_value=(None, None))
        picker.start()
        self.addCleanup(picker.stop)
        provision = patch(
            "billing.tasks.provisioning.ensure_customer_access_task.delay")
        provision.start()
        self.addCleanup(provision.stop)

        self.tenant = Tenant.objects.get(slug="skylink")
        with tenant_context(self.tenant):
            self.router = RouterDevice.objects.create(
                tenant=self.tenant, name="r", ip_address="10.0.0.1",
                username="a", password="p")
            self.package = Package.objects.create(
                tenant=self.tenant, name="3hrs", download_speed=5,
                upload_speed=2, price=Decimal("10.00"), duration_value=3,
                duration_unit="hours", data_cap_mb=0, is_hotspot=True)
            self.customer = Customer.objects.create(
                tenant=self.tenant, full_name="Hotspot 7416", phone=PHONE,
                connection_type="hotspot", router=self.router)

    def pending_invoice(self, checkout="ws_CO_1", age=timedelta(minutes=5),
                        customer=None):
        with tenant_context(self.tenant):
            sub = Subscription.objects.create(
                tenant=self.tenant, customer=customer or self.customer,
                package=self.package)
        invoice = Invoice.objects.all_tenants().get(subscription=sub)
        Invoice.objects.all_tenants().filter(pk=invoice.pk).update(
            payment_status="pending", mpesa_checkout_request_id=checkout,
            created_at=timezone.now() - age)
        invoice.refresh_from_db()
        return invoice

    def post_callback(self, payload):
        return self.client.post(
            f"/api/mpesa/callback/{self.tenant.public_token}/", payload,
            content_type="application/json", REMOTE_ADDR=SAFARICOM)


class UnansweredPushTests(RecoveryTestBase):

    def test_a_paid_push_with_no_callback_is_credited(self):
        invoice = self.pending_invoice("ws_CO_PAID")

        summary = recover_unanswered_pushes(query=lambda cid, tenant: paid_reply(cid))

        invoice.refresh_from_db()
        self.assertEqual(invoice.payment_status, "paid")
        self.assertEqual(summary["credited"], 1)
        payment = Payment.objects.all_tenants().get(subscription=invoice.subscription)
        self.assertEqual(payment.amount, Decimal("10.00"))
        self.assertEqual(payment.method, "mpesa")
        self.assertTrue(
            Voucher.objects.all_tenants().filter(
                subscription=invoice.subscription).exists(),
            "the whole point: the customer gets a voucher")

    def test_a_cancelled_push_is_recorded_and_not_asked_again(self):
        invoice = self.pending_invoice("ws_CO_CANCEL")
        asked = []

        def query(cid, tenant):
            asked.append(cid)
            return cancelled_reply(cid)

        recover_unanswered_pushes(query=query)
        recover_unanswered_pushes(query=query)

        self.assertEqual(asked, ["ws_CO_CANCEL"])
        invoice.refresh_from_db()
        self.assertNotEqual(invoice.payment_status, "paid")
        self.assertFalse(Payment.objects.all_tenants().filter(
            subscription=invoice.subscription).exists())

    def test_still_processing_is_asked_again_next_run(self):
        self.pending_invoice("ws_CO_SLOW")
        replies = [STILL_PROCESSING, paid_reply("ws_CO_SLOW")]

        first = recover_unanswered_pushes(query=lambda cid, tenant: replies.pop(0))
        second = recover_unanswered_pushes(query=lambda cid, tenant: replies.pop(0))

        self.assertEqual(first["pending"], 1)
        self.assertEqual(second["credited"], 1)

    def test_a_query_error_is_not_fatal(self):
        self.pending_invoice("ws_CO_ERR")

        def boom(cid, tenant):
            raise ConnectionError("daraja down")

        summary = recover_unanswered_pushes(query=boom)
        self.assertEqual(summary["errors"], 1)

    def test_too_young_and_too_old_are_left_alone(self):
        self.pending_invoice("ws_CO_YOUNG", age=timedelta(seconds=30))
        self.pending_invoice("ws_CO_OLD", age=timedelta(hours=1))
        self.assertEqual(list(invoices_awaiting_a_result()), [])

    def test_a_push_that_got_its_failed_callback_is_not_asked_about(self):
        """Linking the failed callback to its push is what keeps the sweep
        from querying Safaricom about every cancelled prompt."""
        invoice = self.pending_invoice("ws_CO_GOTCB")
        self.post_callback(callback("ws_CO_GOTCB", result=1032))
        self.assertNotIn(invoice, list(invoices_awaiting_a_result()))

    def test_a_push_with_no_checkout_id_cannot_be_queried(self):
        self.pending_invoice(checkout="")
        self.assertEqual(list(invoices_awaiting_a_result()), [])

    def test_a_late_callback_after_a_query_credit_is_not_a_second_payment(self):
        invoice = self.pending_invoice("ws_CO_LATE")
        recover_unanswered_pushes(query=lambda cid, tenant: paid_reply(cid))

        self.post_callback(callback("ws_CO_LATE", receipt="UKR0LATE01"))

        payments = Payment.objects.all_tenants().filter(
            subscription=invoice.subscription)
        self.assertEqual(payments.count(), 1)
        self.assertEqual(
            payments.get().reference, "UKR0LATE01",
            "the real receipt replaces the CheckoutRequestID, so the "
            "customer's M-Pesa SMS works at the portal")
        self.assertEqual(Voucher.objects.all_tenants().filter(
            subscription=invoice.subscription).count(), 1)

    def test_the_sweep_is_scheduled(self):
        tasks = {e["task"] for e in settings.CELERY_BEAT_SCHEDULE.values()}
        self.assertIn(
            "billing.tasks.mpesa_tasks.recover_unanswered_pushes_task", tasks)


class UnclaimedReceiptTests(RecoveryTestBase):

    def orphan_receipt(self, receipt="UKX0RPHAN1", amount="10.00", phone=PHONE,
                       error="Invoice not found", invoice=None):
        return MpesaTransaction.objects.all_tenants().create(
            tenant=self.tenant, mpesa_receipt=receipt, amount=Decimal(amount),
            phone_number=phone, raw_payload={}, status="failed",
            processed=True, error_message=error, invoice=invoice)

    def test_an_orphan_receipt_settles_the_payers_pending_invoice(self):
        invoice = self.pending_invoice("ws_CO_X", age=timedelta(hours=3))
        tx = self.orphan_receipt()

        sub = claim_unmatched_receipt("UKX0RPHAN1", self.tenant)

        self.assertEqual(sub.pk, invoice.subscription_id)
        invoice.refresh_from_db()
        self.assertEqual(invoice.payment_status, "paid")
        tx.refresh_from_db()
        self.assertIsNotNone(tx.payment_id)
        self.assertEqual(tx.status, "success")

    def test_with_no_invoice_it_buys_the_package_at_that_price(self):
        """Paid from a number we have never seen -- a friend's M-Pesa."""
        self.orphan_receipt(phone="254711000999")

        sub = claim_unmatched_receipt("ukx0rphan1", self.tenant)

        self.assertEqual(sub.package, self.package)
        self.assertEqual(sub.customer.phone, "254711000999")
        self.assertTrue(Voucher.objects.all_tenants().filter(subscription=sub).exists())

    def test_a_receipt_can_only_be_claimed_once(self):
        self.orphan_receipt(phone="254711000999")
        first = claim_unmatched_receipt("UKX0RPHAN1", self.tenant)
        second = claim_unmatched_receipt("UKX0RPHAN1", self.tenant)

        self.assertIsNone(second, "already claimed is no longer unclaimed")
        self.assertEqual(Payment.objects.all_tenants().filter(
            reference="UKX0RPHAN1").count(), 1)
        self.assertIsNotNone(first)

    def test_an_ambiguous_price_needs_a_person(self):
        with tenant_context(self.tenant):
            Package.objects.create(
                tenant=self.tenant, name="other 10", download_speed=5,
                upload_speed=2, price=Decimal("10.00"), duration_value=1,
                duration_unit="hours", data_cap_mb=0, is_hotspot=True)
        self.orphan_receipt(phone="254711000999")

        with self.assertRaises(ClaimRefused):
            claim_unmatched_receipt("UKX0RPHAN1", self.tenant)
        self.assertFalse(Payment.objects.all_tenants().filter(
            reference="UKX0RPHAN1").exists())

    def test_another_operators_receipt_is_not_claimable(self):
        self.orphan_receipt()
        other = Tenant.objects.exclude(pk=self.tenant.pk).first()
        if other is None:
            self.skipTest("only one operator in the test database")
        self.assertIsNone(claim_unmatched_receipt("UKX0RPHAN1", other))

    def test_a_receipt_that_already_bought_something_is_not_claimable(self):
        invoice = self.pending_invoice("ws_CO_DONE")
        self.post_callback(callback("ws_CO_DONE", receipt="UKD0NE0001"))
        invoice.refresh_from_db()
        self.assertEqual(invoice.payment_status, "paid")
        self.assertIsNone(claim_unmatched_receipt("UKD0NE0001", self.tenant))

    def test_pasting_the_sms_at_the_portal_claims_and_connects(self):
        self.orphan_receipt(phone="254711000999")
        sms = ("UKX0RPHAN1 Confirmed. Ksh10.00 paid to SKYLINK. on 27/11/26 "
               "at 9:01 PM. New M-PESA balance is Ksh0.00.")

        with patch("billing.views._public_tenant", return_value=self.tenant), \
             patch("billing.views.enable_customer_access", return_value=True):
            resp = self.client.post(
                "/api/hotspot/validate/",
                {"code": sms, "mac_address": "AA:BB:CC:DD:EE:01"},
                content_type="application/json")

        self.assertTrue(Payment.objects.all_tenants().filter(
            reference="UKX0RPHAN1").exists(),
            f"receipt was not claimed; portal said {resp.status_code} {resp.content[:300]!r}")
        self.assertNotEqual(resp.status_code, 400, resp.content[:300])
