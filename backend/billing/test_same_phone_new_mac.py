"""
The same phone, back with a new private WiFi address, keeps its own bundle.

On skylink3, 2026-11-26 to 28: 792 "connected on another device" refusals in
three days, 730 of them from random addresses -- mostly customers' own phones
whose address had rotated, refused because the old address still held the
bundle's only place (for up to a day, when it was the phone the bundle was
bought on). These hold the fix and its limits:

  * a new address is handed the old one's place when the phone calls itself
    the same thing in DHCP and the old address has gone silent;
  * a different name, a busy old address, no name, or no router answering
    all fall through to the ordinary rules, so a code passed to another
    phone is still refused;
  * the place moves rather than a second one being added, and the original
    phone can still take it back;
  * a purchase with no device yet goes to the phone most recently seen
    online, and bundles holding more places than they sell are trimmed
    without cutting off anyone who is connected.
"""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from billing.models import (
    AccessAuditLog, ConnectionAttempt, Customer, CustomerDevice,
    HotspotUsageState, Invoice, Package, RouterDevice, Subscription, Tenant,
    Voucher,
)
from billing.services import device_handover
from billing.tenancy import tenant_context

OLD = "2E:EF:2C:81:BE:C5"        # the phone's address before it rotated
NEW = "6A:10:93:4C:D2:7F"        # the same phone's new private address
STRANGER = "AE:18:83:6D:EA:2B"   # somebody else's phone
NAME = "TECNO-SPARK-40"


class _Base(TestCase):

    VALIDATE = "/api/hotspot/validate/"

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.tenant = Tenant.objects.get(slug="skylink")
        now = timezone.now()
        with tenant_context(self.tenant):
            self.router = RouterDevice.objects.create(
                tenant=self.tenant, name="r", ip_address="10.9.0.1",
                username="a", password="p")
            self.package = Package.objects.create(
                tenant=self.tenant, name="24hrs - 40GB", download_speed=5,
                upload_speed=2, price=Decimal("40.00"), duration_value=24,
                duration_unit="hours", data_cap_mb=0, is_hotspot=True,
                max_devices=1)
            self.customer = Customer.objects.create(
                tenant=self.tenant, full_name="Buyer", phone="254713335781",
                connection_type="hotspot", router=self.router,
                hotspot_username=OLD)
            # Bought five hours ago: past the setup window, so the phone it
            # was bought on is protected.
            self.sub = Subscription.objects.create(
                tenant=self.tenant, customer=self.customer,
                package=self.package, status="active",
                start_date=now - timedelta(hours=5),
                expiry_date=now + timedelta(hours=19))
            Invoice.objects.filter(subscription=self.sub).update(
                payment_status="paid")
            self.voucher = Voucher.objects.create(
                tenant=self.tenant, code="K7PQ2Z", subscription=self.sub,
                bound_mac=OLD, first_used_at=now - timedelta(hours=5),
                expires_at=self.sub.expiry_date)
            self.device = CustomerDevice.objects.create(
                tenant=self.tenant, customer=self.customer,
                subscription=self.sub, mac_address=OLD)
            # Seen online four minutes ago, then the address rotated.
            HotspotUsageState.objects.create(
                tenant=self.tenant, customer=self.customer,
                router=self.router, mac_address=OLD,
                last_seen_at=now - timedelta(minutes=4))

    def redeem(self, mac, *, names, idle, online=frozenset()):
        """Present the code from `mac`, with the router reporting `names`
        (DHCP host names) and `idle` (session idle seconds)."""
        self.kicked = []
        with patch("billing.views.enable_customer_access"), \
             patch("billing.views._kick_device",
                   side_effect=lambda c, m, **k: self.kicked.append(m)), \
             patch("billing.services.device_handover.read_router",
                   return_value=(names, idle)), \
             patch("billing.router_service.active_hotspot_macs",
                   return_value=set(online)), \
             patch("billing.router_service.safe_connect_router",
                   return_value=None):
            return self.client.post(
                f"{self.VALIDATE}?t={self.tenant.public_token}",
                {"code": "K7PQ2Z", "mac_address": mac}, format="json")

    def places(self):
        with tenant_context(self.tenant):
            return set(CustomerDevice.objects.filter(subscription=self.sub)
                       .values_list("mac_address", flat=True))


class SamePhoneIsRecognised(_Base):

    def test_the_rotated_phone_gets_its_own_bundle(self):
        """Same name, old address silent: the place moves to the new one."""
        resp = self.redeem(NEW, names={NEW: NAME, OLD: NAME}, idle={})

        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {NEW})
        self.assertEqual(self.kicked, [OLD])

    def test_the_place_moves_rather_than_a_second_being_added(self):
        self.redeem(NEW, names={NEW: NAME, OLD: NAME}, idle={})
        with tenant_context(self.tenant):
            self.assertEqual(
                CustomerDevice.objects.filter(subscription=self.sub).count(), 1)
            row = CustomerDevice.objects.get(subscription=self.sub)
            self.assertEqual(row.pk, self.device.pk)
            self.assertEqual(row.host_name, NAME)
            self.customer.refresh_from_db()
            self.assertEqual(self.customer.hotspot_username, NEW)
            self.assertTrue(AccessAuditLog.objects.filter(
                customer=self.customer, reason__contains="handed over").exists())

    def test_an_old_session_that_has_gone_quiet_counts_as_silent(self):
        resp = self.redeem(NEW, names={NEW: NAME, OLD: NAME}, idle={OLD: 300})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {NEW})

    def test_the_name_is_remembered_after_the_lease_is_gone(self):
        """The router forgot the old address's lease; the stored name stands in."""
        with tenant_context(self.tenant):
            CustomerDevice.objects.filter(pk=self.device.pk).update(
                host_name=NAME)
        resp = self.redeem(NEW, names={NEW: NAME}, idle={})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {NEW})

    def test_names_compare_without_case(self):
        resp = self.redeem(NEW, names={NEW: "tecno-spark-40", OLD: NAME},
                           idle={})
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_the_original_phone_can_still_take_its_place_back(self):
        """If it was never the same phone after all, the phone the bundle was
        bought on reclaims it -- bound_mac is untouched by a handover."""
        self.redeem(NEW, names={NEW: NAME, OLD: NAME}, idle={})
        resp = self.redeem(OLD, names={OLD: NAME}, idle={NEW: 0},
                           online={NEW})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {OLD})


class AnotherPhoneIsStillRefused(_Base):

    def test_a_different_name_is_a_different_phone(self):
        resp = self.redeem(STRANGER, names={STRANGER: "Galaxy-A07", OLD: NAME},
                           idle={})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertTrue(resp.data.get("held_by_buyer"))
        self.assertEqual(self.places(), {OLD})
        self.assertEqual(self.kicked, [])

    def test_the_same_model_is_refused_while_the_old_address_is_busy(self):
        """Two Tecno Spark 40s, both in use: two phones, not one."""
        resp = self.redeem(STRANGER, names={STRANGER: NAME, OLD: NAME},
                           idle={OLD: 5}, online={OLD})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_no_name_means_no_handover(self):
        resp = self.redeem(NEW, names={OLD: NAME}, idle={})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_a_generic_name_means_no_handover(self):
        resp = self.redeem(NEW, names={NEW: "android-3f2a9c", OLD: "android-3f2a9c"},
                           idle={})
        self.assertEqual(resp.status_code, 409, resp.data)

    def test_no_router_answering_hands_nothing_over(self):
        with patch("billing.views.enable_customer_access"), \
             patch("billing.views._kick_device"), \
             patch("billing.services.device_handover.read_router",
                   return_value=None), \
             patch("billing.router_service.active_hotspot_macs",
                   return_value=None), \
             patch("billing.router_service.safe_connect_router",
                   return_value=None):
            resp = self.client.post(
                f"{self.VALIDATE}?t={self.tenant.public_token}",
                {"code": "K7PQ2Z", "mac_address": NEW}, format="json")
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_the_refusal_says_which_rule_refused(self):
        self.redeem(STRANGER, names={STRANGER: "Galaxy-A07", OLD: NAME},
                    idle={})
        with tenant_context(self.tenant):
            attempt = ConnectionAttempt.objects.latest("created_at")
        self.assertEqual(attempt.outcome, ConnectionAttempt.DEVICE_LIMIT)
        self.assertEqual(attempt.detail, "buyer_protected")

    def test_a_private_address_is_told_how_to_stop_it(self):
        """Not the buyer's phone (no protection), old address online: the
        ordinary refusal, plus the setting that stops the address changing."""
        with tenant_context(self.tenant):
            Voucher.objects.filter(pk=self.voucher.pk).update(bound_mac="")
        resp = self.redeem(STRANGER, names={STRANGER: "Galaxy-A07", OLD: NAME},
                           idle={OLD: 3}, online={OLD})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertIn("Use phone MAC", resp.data["detail"])
        with tenant_context(self.tenant):
            self.assertEqual(
                ConnectionAttempt.objects.latest("created_at").detail,
                "devices_online")


class FindSamePhone(TestCase):
    """The decision on its own, without the redeem path around it."""

    def setUp(self):
        self.tenant = Tenant.objects.get(slug="skylink")
        with tenant_context(self.tenant):
            self.customer = Customer.objects.create(
                tenant=self.tenant, full_name="x", phone="254700000001",
                connection_type="hotspot")
            self.device = CustomerDevice.objects.create(
                tenant=self.tenant, customer=self.customer, mac_address=OLD)

    def find(self, names, idle):
        with patch.object(device_handover, "read_router",
                          return_value=(names, idle)):
            return device_handover.find_same_phone(
                [self.device], NEW, routers=["r"])

    def test_match(self):
        device, name = self.find({NEW: NAME, OLD: NAME}, {})
        self.assertEqual(device, self.device)
        self.assertEqual(name, NAME)

    def test_silence_threshold(self):
        quiet = device_handover.HANDOVER_SILENCE_SECONDS
        self.assertIsNone(self.find({NEW: NAME, OLD: NAME}, {OLD: quiet - 1})[0])
        self.assertIsNotNone(self.find({NEW: NAME, OLD: NAME}, {OLD: quiet})[0])

    def test_blocked_device_is_never_handed_over(self):
        with tenant_context(self.tenant):
            CustomerDevice.objects.filter(pk=self.device.pk).update(blocked=True)
            self.device.refresh_from_db()
        self.assertIsNone(self.find({NEW: NAME, OLD: NAME}, {})[0])

    def test_unreachable_router(self):
        with patch.object(device_handover, "read_router", return_value=None):
            self.assertEqual(
                device_handover.find_same_phone([self.device], NEW, ["r"]),
                (None, ""))


class GrantGoesToTheRecentPhone(TestCase):
    """A purchase with no device of its own yet goes to the phone most recently
    seen online -- customer 2130, 2026-11-28."""

    def test_most_recently_seen_wins(self):
        from billing.router_service import macs_to_grant

        tenant = Tenant.objects.get(slug="skylink")
        now = timezone.now()
        with tenant_context(tenant):
            router = RouterDevice.objects.create(
                tenant=tenant, name="r", ip_address="10.9.0.2",
                username="a", password="p")
            package = Package.objects.create(
                tenant=tenant, name="3hrs", download_speed=5, upload_speed=2,
                price=Decimal("10.00"), duration_value=3, duration_unit="hours",
                data_cap_mb=0, is_hotspot=True, max_devices=1)
            customer = Customer.objects.create(
                tenant=tenant, full_name="x", phone="254700000002",
                connection_type="hotspot", router=router)
            older = Subscription.objects.create(
                tenant=tenant, customer=customer, package=package,
                status="expired", start_date=now - timedelta(hours=12),
                expiry_date=now - timedelta(hours=9))
            new = Subscription.objects.create(
                tenant=tenant, customer=customer, package=package,
                status="active", expiry_date=now + timedelta(hours=3))
            CustomerDevice.objects.create(
                tenant=tenant, customer=customer, subscription=older,
                mac_address=OLD)
            CustomerDevice.objects.create(
                tenant=tenant, customer=customer, subscription=older,
                mac_address=NEW)
            HotspotUsageState.objects.create(
                tenant=tenant, customer=customer, router=router,
                mac_address=OLD, last_seen_at=now - timedelta(hours=9))
            HotspotUsageState.objects.create(
                tenant=tenant, customer=customer, router=router,
                mac_address=NEW, last_seen_at=now - timedelta(hours=3))

            self.assertEqual(macs_to_grant(customer, new), [NEW])


class TrimExtraPlaces(TestCase):

    def setUp(self):
        self.tenant = Tenant.objects.get(slug="skylink")
        now = timezone.now()
        with tenant_context(self.tenant):
            self.router = RouterDevice.objects.create(
                tenant=self.tenant, name="r", ip_address="10.9.0.3",
                username="a", password="p", is_active=True)
            package = Package.objects.create(
                tenant=self.tenant, name="1 week", download_speed=5,
                upload_speed=2, price=Decimal("100.00"), duration_value=1,
                duration_unit="weeks", data_cap_mb=0, is_hotspot=True,
                max_devices=1)
            self.customer = Customer.objects.create(
                tenant=self.tenant, full_name="x", phone="254700000003",
                connection_type="hotspot", router=self.router)
            self.sub = Subscription.objects.create(
                tenant=self.tenant, customer=self.customer, package=package,
                status="active", expiry_date=now + timedelta(days=5))
            for mac, hours in ((OLD, 30), (NEW, 1), (STRANGER, 50)):
                CustomerDevice.objects.create(
                    tenant=self.tenant, customer=self.customer,
                    subscription=self.sub, mac_address=mac)
                HotspotUsageState.objects.create(
                    tenant=self.tenant, customer=self.customer,
                    router=self.router, mac_address=mac,
                    last_seen_at=now - timedelta(hours=hours))

    def run_sweep(self, names, idle):
        cleared = []
        with patch.object(device_handover, "read_router",
                          return_value=(names, idle)), \
             patch("billing.router_service.safe_connect_router",
                   return_value=object()), \
             patch("billing.router_service.disable_hotspot",
                   side_effect=lambda api, mac: cleared.append(mac)):
            result = device_handover.refresh_names_and_trim()
        return result, cleared

    def test_keeps_the_most_recent_and_frees_the_rest(self):
        (named, trimmed), cleared = self.run_sweep({}, {})
        self.assertEqual(trimmed, 2)
        self.assertEqual(sorted(cleared), sorted([OLD, STRANGER]))
        with tenant_context(self.tenant):
            self.assertEqual(
                set(CustomerDevice.objects.filter(subscription=self.sub)
                    .values_list("mac_address", flat=True)), {NEW})

    def test_never_removes_a_device_with_a_session(self):
        (_, trimmed), cleared = self.run_sweep({}, {STRANGER: 900})
        self.assertEqual(trimmed, 1)
        self.assertEqual(cleared, [OLD])
        with tenant_context(self.tenant):
            self.assertEqual(
                set(CustomerDevice.objects.filter(subscription=self.sub)
                    .values_list("mac_address", flat=True)), {NEW, STRANGER})

    def test_stores_names_while_the_lease_has_them(self):
        (named, _), _ = self.run_sweep(
            {OLD: NAME, NEW: "android-77aa", STRANGER: "Galaxy-A07"},
            {OLD: 0, NEW: 0, STRANGER: 0})
        self.assertEqual(named, 2)  # the generic name is not stored
        with tenant_context(self.tenant):
            self.assertEqual(
                CustomerDevice.objects.get(mac_address=OLD).host_name, NAME)
            self.assertEqual(
                CustomerDevice.objects.get(mac_address=NEW).host_name, "")

    def test_dry_run_changes_nothing(self):
        with patch.object(device_handover, "read_router",
                          return_value=({OLD: NAME}, {})), \
             patch("billing.router_service.disable_hotspot") as clear:
            named, trimmed = device_handover.refresh_names_and_trim(apply=False)
        self.assertEqual((named, trimmed), (1, 2))
        clear.assert_not_called()
        with tenant_context(self.tenant):
            self.assertEqual(
                CustomerDevice.objects.filter(subscription=self.sub).count(), 3)
