"""
A bundle "expired" before its buyer ever used it.

Customer 1121, 2026-11-27: paid for three hours at 10:21:21. At 10:22:47 the
redemption bound AA:66:4D -- the handset on the customer row from an earlier
purchase, which had never seen the new code -- into the package's only place,
and one second later refused the phone that had just paid: "connected on
another device". The code was never used. He paid again fifteen minutes later.

The legacy heal exists for subscribers bound before the device table, whose
one handset sat on the customer row with no device row to count. It was
applied to every package, so on each new purchase it counted a phone that had
nothing to do with it -- ahead of the one presenting the code.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import (
    Customer, CustomerDevice, Invoice, Package, RouterDevice, Subscription,
    Tenant, Voucher,
)
from billing.tenancy import tenant_context

OLD_PHONE = "AA:66:4D:29:AE:46"
PAYING_PHONE = "4E:66:B5:2D:7F:A2"


class LegacyMacTakesNoPlaceTests(TestCase):

    VALIDATE = "/api/hotspot/validate/"

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.tenant = Tenant.objects.get(slug="skylink")
        with tenant_context(self.tenant):
            router = RouterDevice.objects.create(
                tenant=self.tenant, name="r", ip_address="10.9.0.1",
                username="a", password="p")
            package = Package.objects.create(
                tenant=self.tenant, name="3hrs", download_speed=5,
                upload_speed=2, price=Decimal("10.00"), duration_value=3,
                duration_unit="hours", data_cap_mb=0, is_hotspot=True,
                max_devices=1)
            # The customer row still names the handset from an older purchase.
            self.customer = Customer.objects.create(
                tenant=self.tenant, full_name="Hotspot 6881",
                phone="254796796881", connection_type="hotspot",
                router=router, hotspot_username=OLD_PHONE)
            self.sub = Subscription.objects.create(
                tenant=self.tenant, customer=self.customer, package=package,
                status="active",
                expiry_date=timezone.now() + timedelta(hours=3))
            Invoice.objects.filter(subscription=self.sub).update(
                payment_status="paid")
            self.voucher = Voucher.objects.create(
                tenant=self.tenant, code="QOQPO8", subscription=self.sub,
                expires_at=self.sub.expiry_date)

    def _redeem(self, code, mac, *, online):
        with patch("billing.views.enable_customer_access"), \
             patch("billing.router_service.active_hotspot_macs",
                   return_value=online), \
             patch("billing.router_service.safe_connect_router",
                   return_value=None):
            return self.client.post(
                f"{self.VALIDATE}?t={self.tenant.public_token}",
                {"code": code, "mac_address": mac}, format="json")

    def test_the_paying_phone_gets_its_own_new_bundle(self):
        """The old handset is still online somewhere -- it never redeemed this
        code, so it holds no place in it."""
        resp = self._redeem("QOQPO8", PAYING_PHONE, online={OLD_PHONE})

        self.assertEqual(resp.status_code, 200, resp.data)
        with tenant_context(self.tenant):
            places = set(CustomerDevice.objects.filter(subscription=self.sub)
                         .values_list("mac_address", flat=True))
        self.assertEqual(places, {PAYING_PHONE})

    def test_a_legacy_handset_that_did_redeem_this_package_still_counts(self):
        """The heal's original job survives: a handset that redeemed the code
        and is online keeps its place, so the code cannot be handed round."""
        Voucher.objects.all_tenants().filter(pk=self.voucher.pk).update(
            bound_mac=OLD_PHONE, first_used_at=timezone.now())
        Subscription.objects.all_tenants().filter(pk=self.sub.pk).update(
            start_date=timezone.now() - timedelta(hours=1))

        resp = self._redeem("QOQPO8", PAYING_PHONE, online={OLD_PHONE})

        self.assertEqual(resp.status_code, 409, resp.data)
