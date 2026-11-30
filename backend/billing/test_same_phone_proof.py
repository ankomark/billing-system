"""
A phone that sends no DHCP name is recognised by the portal token its own
browser kept for the address it used to have.

Customer 561 on skylink3, 2026-11-29..30: one Android 13 phone with no host
name switched between two private addresses (one per network name), both with
live DHCP leases, and was refused 47 times on its own two-week bundle as
"connected on another device". The name-based handover could not help: there
was no name. These hold the fix and its limits:

  * a genuine token for the address holding the place moves it to the new
    address, on the code path and on the automatic reconnect, even while the
    old address is still busy and even for the phone the bundle was bought on;
  * a forged token, a token for some other address, or no token at all
    changes nothing -- a code passed to another phone is still refused;
  * the reconnect hands back a token for the new address, so the next change
    is recognised too.
"""

from unittest.mock import patch

from billing.models import CustomerDevice
from billing.security import device_token_for
from billing.services import device_handover
from billing.tenancy import tenant_context
from billing.test_same_phone_new_mac import NEW, OLD, STRANGER, _Base


def proof(mac):
    return [{"mac": mac, "dt": device_token_for(mac)}]


class CodePathWithProof(_Base):

    def redeem_with(self, mac, proofs, *, online=frozenset()):
        self.kicked = []
        with patch("billing.views.enable_customer_access"), \
             patch("billing.views._kick_device",
                   side_effect=lambda c, m, **k: self.kicked.append(m)), \
             patch("billing.services.device_handover.read_router",
                   return_value=({}, {OLD: 0})), \
             patch("billing.router_service.active_hotspot_macs",
                   return_value=set(online)), \
             patch("billing.router_service.safe_connect_router",
                   return_value=None):
            return self.client.post(
                f"{self.VALIDATE}?t={self.tenant.public_token}",
                {"code": "K7PQ2Z", "mac_address": mac, "proofs": proofs},
                format="json")

    def test_no_name_but_a_genuine_token_moves_the_place(self):
        """The buyer's phone, old address still busy, no DHCP name at all."""
        resp = self.redeem_with(NEW, proof(OLD), online={OLD})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {NEW})
        self.assertEqual(self.kicked, [OLD])
        with tenant_context(self.tenant):
            self.assertEqual(
                CustomerDevice.objects.get(subscription=self.sub).pk,
                self.device.pk)

    def test_a_forged_token_changes_nothing(self):
        resp = self.redeem_with(
            NEW, [{"mac": OLD, "dt": "0" * 64}], online={OLD})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})
        self.assertEqual(self.kicked, [])

    def test_a_token_for_another_address_proves_nothing(self):
        """The stranger's own token is genuine -- for the stranger's own old
        address, which holds nothing here."""
        resp = self.redeem_with(
            STRANGER, proof("CE:00:11:22:33:44"), online={OLD})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_no_token_is_the_old_behaviour(self):
        resp = self.redeem_with(NEW, [], online={OLD})
        self.assertEqual(resp.status_code, 409, resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_back_and_forth_between_two_networks(self):
        """One address per network name: the phone flips between them."""
        self.redeem_with(NEW, proof(OLD), online={OLD})
        self.assertEqual(self.places(), {NEW})
        resp = self.redeem_with(OLD, proof(NEW), online={NEW})
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(self.places(), {OLD})


class ReconnectWithProof(_Base):

    RECONNECT = "/api/hotspot/reconnect/"

    def reconnect(self, mac, proofs):
        self.kicked = []
        with patch("billing.views.enable_customer_access",
                   return_value=True), \
             patch("billing.views._kick_device",
                   side_effect=lambda c, m, **k: self.kicked.append(m)):
            return self.client.post(
                self.RECONNECT,
                {"mac": mac, "t": self.tenant.public_token, "proofs": proofs},
                format="json")

    def test_the_phone_is_let_straight_back_on(self):
        resp = self.reconnect(NEW, proof(OLD))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertEqual(resp.data["status"], "allowed")
        self.assertEqual(self.places(), {NEW})
        self.assertEqual(self.kicked, [OLD])
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.hotspot_username, NEW)

    def test_it_is_given_a_token_for_the_new_address(self):
        resp = self.reconnect(NEW, proof(OLD))
        self.assertEqual(resp.data["device_token"], device_token_for(NEW))

    def test_without_proof_an_unknown_address_is_not_registered(self):
        resp = self.reconnect(NEW, [])
        self.assertEqual(resp.status_code, 403)
        self.assertNotIn("device_token", resp.data)
        self.assertEqual(self.places(), {OLD})

    def test_a_forged_token_is_not_registered(self):
        resp = self.reconnect(NEW, [{"mac": OLD, "dt": "f" * 64}])
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.places(), {OLD})

    def test_a_blocked_device_is_not_handed_over(self):
        with tenant_context(self.tenant):
            CustomerDevice.objects.filter(pk=self.device.pk).update(blocked=True)
        resp = self.reconnect(NEW, proof(OLD))
        self.assertEqual(resp.status_code, 403)

    def test_an_unpaid_bundle_is_not_handed_over(self):
        from billing.models import Invoice
        with tenant_context(self.tenant):
            Invoice.objects.filter(subscription=self.sub).update(
                payment_status="pending")
        resp = self.reconnect(NEW, proof(OLD))
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(self.places(), {OLD})

    def test_an_address_already_registered_takes_the_ordinary_path(self):
        """A known address never needs proof, and nothing is moved."""
        resp = self.reconnect(OLD, proof(NEW))
        self.assertEqual(resp.status_code, 200, resp.data)
        self.assertNotIn("device_token", resp.data)
        self.assertEqual(self.places(), {OLD})


class ParseProofs(_Base):

    def test_shapes(self):
        token = device_token_for(OLD)
        self.assertEqual(device_handover.parse_proofs(
            [{"mac": OLD.lower(), "dt": token}]), {OLD: token})
        self.assertEqual(device_handover.parse_proofs({OLD: token}),
                         {OLD: token})
        self.assertEqual(device_handover.parse_proofs("junk"), {})
        self.assertEqual(device_handover.parse_proofs(
            [{"mac": "nonsense", "dt": token}, {"mac": OLD, "dt": 5}]), {})

    def test_at_most_sixteen(self):
        many = [{"mac": f"02:00:00:00:00:{i:02X}", "dt": "x"} for i in range(40)]
        self.assertEqual(len(device_handover.parse_proofs(many)),
                         device_handover.MAX_PROOFS)
