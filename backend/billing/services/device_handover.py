"""
The same phone, back with a new address.

Android and iOS give a phone a private, random WiFi address, and many phones
change it -- when the network is forgotten and rejoined, on a timer, or (on
some Tecno and Infinix builds) on every connection. To the router, and to
everything here that counts devices by address, the phone that comes back is a
second device. On a one-device bundle that second device is refused:

    "This code is connected on another device right now."

about the customer's own code, on the phone it was bought on. Watched on
skylink3 from 2026-11-26 to 28: 792 such refusals in three days, 125 code and
address pairs retrying about six times each, 730 of them from random
addresses. The buyer-phone protection made it worst -- the old address is "the
phone it was bought on", seen within the last day, so nothing could take its
place, the same phone included, for up to 24 hours.

Telling the same phone from another one
---------------------------------------

Two things give it away, and this needs both:

  * The old address has gone silent. A phone has one address on a network at
    a time; the moment it rotates, the old one stops sending anything. Two
    people sharing a code are two addresses busy at once. So a held place is
    only handed over when its address has had no traffic for
    HANDOVER_SILENCE_SECONDS, or no session at all.

  * The phone calls itself the same thing. Every DHCP request carries the
    name the phone gives itself ("TECNO-SPARK-40", "Galaxy-A07"), and that
    survives the address changing. It is a model name, not a serial number --
    17 Redmi 15Cs on skylink3 on 2026-11-29 -- so on its own it proves
    nothing. What it does prove is the negative: a different name is a
    different phone, always refused. And a stranger who happens to own the
    same model still has to wait until the buyer's phone is silent.

Where a name is missing or generic ("android-3f2a...", empty), nothing is
handed over and the ordinary rules decide, exactly as before.

A handover moves the place, it does not add one: the device row takes the new
address and the old one is taken off the router, so a one-device bundle stays
one device. `Voucher.bound_mac` is left alone, so if this ever was somebody
else after all, the buyer's phone still reclaims its place by presenting the
code -- `reclaiming` in the redeem path -- exactly as it can today.
"""

import logging
import re

from django.utils import timezone

from billing.utils import normalize_mac

logger = logging.getLogger(__name__)

# How long the old address must have been silent before its place can go to a
# new address with the same name. Long enough that a phone in use -- which
# sends something every few seconds -- is never mistaken for a departed one;
# short enough that the customer is not left standing at the portal.
HANDOVER_SILENCE_SECONDS = 60

# Names that say nothing about which phone this is. Android's randomised
# "android-<hex>" changes with the address, so it cannot match across a
# rotation, and matching two empty names would match everyone.
_GENERIC = re.compile(
    r"^(|android-[0-9a-f]+|android|localhost|unknown|iphone|ipad|"
    r"(desktop|laptop)-[0-9a-z]+)$",
    re.IGNORECASE,
)


def distinctive(name):
    """Whether a DHCP host name is worth comparing at all."""
    name = (name or "").strip()
    return bool(name) and not _GENERIC.match(name)


def same_name(a, b):
    return distinctive(a) and distinctive(b) and (
        a.strip().lower() == b.strip().lower())


def read_router(router, macs):
    """
    The DHCP names and session idle times for `macs` on one router.

    Returns ({mac: host_name}, {mac: idle_seconds}) for whatever the router
    reports, or None when it cannot be asked. A MAC with no session is simply
    absent from the second map -- which is "silent", not "unknown".
    """
    from librouteros.query import Key

    from billing.router_service import ros_duration_seconds, safe_connect_router

    wanted = {normalize_mac(m) for m in macs if m}
    api = safe_connect_router(router)
    if api is None:
        return None
    try:
        names = {}
        for lease in api.path("ip", "dhcp-server", "lease").select(
                Key("mac-address"), Key("host-name")):
            mac = normalize_mac(lease.get("mac-address"))
            if mac in wanted and lease.get("host-name"):
                names[mac] = str(lease.get("host-name")).strip()

        idle = {}
        for session in api.path("ip", "hotspot", "active").select(
                Key("mac-address"), Key("user"), Key("idle-time")):
            seconds = ros_duration_seconds(session.get("idle-time"))
            for key in ("mac-address", "user"):
                mac = normalize_mac(session.get(key))
                if mac in wanted:
                    # Several sessions for one address: the busiest decides.
                    current = idle.get(mac)
                    value = seconds if seconds is not None else 0
                    idle[mac] = value if current is None else min(current, value)
        return names, idle
    except Exception as exc:
        logger.warning("[handover] could not read %s: %s", router, exc)
        return None


def find_same_phone(devices, mac_address, routers):
    """
    The device among `devices` that is `mac_address`'s own phone under an
    address it has since left, or None.

    Returns (device, host_name): the name is returned even when nothing
    matched, so the caller can store it on the binding it makes instead.
    """
    mac_address = normalize_mac(mac_address)
    candidates = [d for d in devices
                  if not d.blocked and normalize_mac(d.mac_address) != mac_address]
    macs = [mac_address] + [d.mac_address for d in candidates]

    view = None
    for router in routers:
        view = read_router(router, macs)
        if view is not None:
            break
    if view is None:
        # Not one router answered. Handing a place over on no evidence would
        # let anybody take anybody's bundle during an outage.
        return None, ""

    names, idle = view
    new_name = names.get(mac_address, "")
    if not distinctive(new_name):
        return None, new_name

    # Most recently seen first: if a phone has rotated more than once, the
    # place it was last on is the one to move.
    for device in sorted(candidates,
                         key=lambda d: d.last_seen or d.first_seen,
                         reverse=True):
        held = normalize_mac(device.mac_address)
        held_name = names.get(held) or device.host_name
        if not same_name(new_name, held_name):
            continue
        quiet_for = idle.get(held)
        if quiet_for is not None and quiet_for < HANDOVER_SILENCE_SECONDS:
            # Same model, but that address is busy right now: two phones.
            logger.info(
                "[handover] %s and %s are both called %r but %s is still in "
                "use (idle %ss) -- not the same phone",
                mac_address, held, new_name, held, quiet_for)
            continue
        return device, new_name
    return None, new_name


# =====================================================
# PROOF FROM THE PHONE'S OWN BROWSER
# =====================================================
#
# A DHCP name is missing exactly where it is needed most. Android sends no
# host name at all while it is on a private address on many builds -- 54 of
# the 395 private-address leases on skylink3 on 2026-11-30 had none -- and
# those phones can never be recognised by name.
#
# What they do carry is the portal's device token. Each time a code is
# redeemed, the portal stores HMAC(address) in the browser's localStorage
# under that address (config.js, saveDeviceToken). It cannot be computed
# without the server's secret, and it lives only in the browser that redeemed
# -- so a browser that presents the token for the address holding a place IS
# the phone that held it. That is stronger evidence than a name: a code passed
# to a friend does not carry it, and it does not need the old address to be
# silent first, which a phone on two networks (one private address per
# network name) never reliably is.
#
# Customer 561, 2026-11-29..30: one Android 13 phone with no host name,
# switching between 1E:3B:D5:B7:E3:8C and FA:DD:75:9C:17:D0 every few hours,
# both with live DHCP leases, refused 47 times on its own two-week bundle.

# How many stored tokens a request may present. A phone collects one per
# address it has redeemed on; more than this is not a phone.
MAX_PROOFS = 16

_MAC = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")


def parse_proofs(raw):
    """
    The device tokens a portal sent, as {mac: token}, keeping only well-formed
    entries. Accepts a list of {"mac": ..., "dt": ...} or a {mac: token} map.
    """
    if isinstance(raw, dict):
        items = list(raw.items())
    elif isinstance(raw, list):
        items = [(p.get("mac"), p.get("dt")) for p in raw if isinstance(p, dict)]
    else:
        return {}
    proofs = {}
    for mac, token in items[:MAX_PROOFS]:
        mac = normalize_mac(mac)
        if (mac and _MAC.match(mac) and isinstance(token, str)
                and 0 < len(token) <= 128):
            proofs[mac] = token
    return proofs


def proven_macs(proofs):
    """The addresses whose token in `proofs` is genuine."""
    from billing.security import device_token_matches

    return {mac for mac, token in (proofs or {}).items()
            if device_token_matches(mac, token)}


def proven_same_phone(devices, mac_address, proofs):
    """
    The device among `devices` whose address this browser has proved it held,
    or None. Most recently seen first, as in find_same_phone.
    """
    mac_address = normalize_mac(mac_address)
    proven = proven_macs(proofs) - {mac_address}
    if not proven:
        return None
    held = [d for d in devices
            if not d.blocked and normalize_mac(d.mac_address) in proven]
    if not held:
        return None
    return sorted(held, key=lambda d: d.last_seen or d.first_seen,
                  reverse=True)[0]


# =====================================================
# THE SWEEP: remember names, and give back places nobody is using
# =====================================================

def refresh_names_and_trim(*, now=None, apply=True):
    """
    Two jobs that both need one read of each router's leases and sessions.

    1. Store each bound device's DHCP name while its lease still says it, so
       find_same_phone has it after the lease is gone.

    2. Trim subscriptions holding more device rows than their package sells.
       Several paths bind a device without counting (the purchase's own
       auto-bind, the legacy heal, a row moved from an older package), and on
       2026-11-29 eleven live bundles held two or three rows against a limit
       of one. Each extra row is a place the customer's real phone is
       queueing behind. The most recently seen rows are kept, and a row whose
       address is online right now is never removed -- this frees places, it
       does not cut anybody off.

    Returns (names_updated, rows_trimmed).
    """
    from billing.models import (
        AccessAuditLog, CustomerDevice, HotspotUsageState, RouterDevice,
        Subscription,
    )
    from billing.router_service import disable_hotspot, safe_connect_router

    now = now or timezone.now()
    named = trimmed = 0

    for router in RouterDevice.objects.all_tenants().filter(is_active=True):
        devices = list(CustomerDevice.objects.all_tenants().filter(
            tenant_id=router.tenant_id, customer__router=router))
        if not devices:
            continue
        view = read_router(router, [d.mac_address for d in devices])
        if view is None:
            logger.info("[handover] %s unreachable -- skipped", router)
            continue
        names, idle = view

        for device in devices:
            name = names.get(normalize_mac(device.mac_address), "")[:64]
            if distinctive(name) and name != device.host_name:
                if apply:
                    # update(), not save(): last_seen is auto_now, and a name
                    # refresh is not a sighting of the device.
                    CustomerDevice.objects.all_tenants().filter(
                        pk=device.pk).update(host_name=name)
                named += 1

        by_sub = {}
        for device in devices:
            if device.subscription_id and not device.blocked:
                by_sub.setdefault(device.subscription_id, []).append(device)

        live = {s.pk: s for s in Subscription.objects.all_tenants().filter(
            pk__in=[k for k, v in by_sub.items() if len(v) > 1],
            status="active", expiry_date__gt=now).select_related("package")}

        api = None
        for sub_id, rows in by_sub.items():
            sub = live.get(sub_id)
            if sub is None:
                continue
            allowed = max(1, getattr(sub.package, "max_devices", 1) or 1)
            if len(rows) <= allowed:
                continue

            def seen(d):
                state = (HotspotUsageState.objects.all_tenants()
                         .filter(customer_id=d.customer_id,
                                 mac_address__iexact=normalize_mac(d.mac_address))
                         .order_by("-last_seen_at")
                         .values_list("last_seen_at", flat=True).first())
                return state or d.last_seen or d.first_seen

            ordered = sorted(rows, key=seen, reverse=True)
            for extra in ordered[allowed:]:
                mac = normalize_mac(extra.mac_address)
                if mac in idle:
                    # Has a session at all: leave it. Removing a row under a
                    # live session is cutting somebody off to tidy a table.
                    continue
                if apply:
                    if api is None:
                        api = safe_connect_router(router)
                    if api is not None:
                        try:
                            disable_hotspot(api, mac)
                        except Exception as exc:
                            logger.warning(
                                "[handover] could not clear %s from %s: %s",
                                mac, router, exc)
                    extra.delete()
                    try:
                        AccessAuditLog.objects.create(
                            tenant_id=extra.tenant_id,
                            customer_id=extra.customer_id,
                            subscription_id=sub_id,
                            action="deactivate",
                            reason=(f"Device {mac} released: subscription held "
                                    f"{len(rows)} devices against a limit of "
                                    f"{allowed}, and this one was the least "
                                    f"recently seen with no live session"),
                        )
                    except Exception:
                        logger.exception(
                            "[handover] could not record trimming %s", mac)
                trimmed += 1
                logger.info(
                    "[handover] trimmed %s from subscription %s (%s rows, "
                    "limit %s)", mac, sub_id, len(rows), allowed)

    return named, trimmed
