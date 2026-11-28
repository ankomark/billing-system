from librouteros import connect
from librouteros.query import Key
from django.utils import timezone
from django.db.models import Q
import re
import os
import socket
from .router_profiles import ensure_pppoe_profile, ensure_hotspot_profile
from .utils import normalize_mac
from .services.entitlement import is_entitled, entitlement_reason
from django.db import transaction
import logging
logger = logging.getLogger(__name__)
# How long one API connection may take before the slot it holds is worth more
# than the answer.
#
# librouteros defaults to ten seconds, and this ran with that. A worker has
# four slots; a task blocking ten seconds on a router that is not going to
# answer is a quarter of the pool held for ten seconds, and the health sweep
# carries expires=90 -- so enough of those in a row and the probes are
# discarded without a word, is_online goes stale, and everything reading it
# believes a working estate is down. That happened on 2026-09-07: 152
# provisioning retries and 14 kick retries against a router dead since 19
# August emptied the pool, the sweep stopped, and the dashboard reported both
# live routers offline.
#
# Five, not three: skylink3 reaches the internet over 5G measured at 600ms
# round trip and 33% loss, and an API login is several round trips. Three
# would fail a router that was about to answer, which is the opposite mistake
# and the more expensive one -- it costs a paying customer their provisioning.
ROUTER_API_TIMEOUT = int(os.getenv("ROUTER_API_TIMEOUT", "5"))


def connect_router(router):
    """Connect to MikroTik Router."""
    return connect(
        host=router.ip_address,
        username=router.username,
        password=router.password,
        port=router.api_port,
        timeout=ROUTER_API_TIMEOUT,
    )
def create_pppoe_secret(api, router, customer, package, expiry_date=None):
    """
    Put this subscriber's PPPoE account on the router.

    Returns True when the account is there afterwards, False when it is not.

    It used to return None either way and say nothing, so a customer with no
    generated credentials — the one case this refuses — was indistinguishable
    from one provisioned correctly. enable_customer_access reported success on
    both, which is the failure its own docstring exists to prevent: paid,
    activated, told their account was ready, and nothing on the hardware.
    """
    if not customer.pppoe_username or not customer.pppoe_password:
        logger.warning(
            "[pppoe] customer %s has no PPPoE credentials, so there is "
            "nothing to put on %s", customer.pk, router,
        )
        return False

    profile = ensure_pppoe_profile(router, package)
    secrets = api.path("ppp", "secret")

    for s in list(secrets):
        if s.get("name") == customer.pppoe_username:
            # Removed and rebuilt, not updated in place — the same thing
            # enable_hotspot does to a hotspot user, for the same reason.
            #
            # `limit-uptime` is compared against the secret's *cumulative*
            # uptime, which nothing resets. Writing a fresh limit onto an old
            # secret would have a renewing customer measured against time they
            # used last month, so a monthly subscriber would be cut off the
            # moment they reconnected. Removing the row resets the counter.
            #
            # It also picks up a regenerated password and a changed package
            # for free, which is what this used to get wrong by returning
            # early on a name match.
            #
            # Positional, like every other removal here: librouteros' remove
            # takes ids as *args, and a `.id` keyword raises TypeError — a
            # Python error, not a router one, so nothing guarding against an
            # unreachable router would catch it.
            secrets.remove(s[".id"])

    fields = {
        "name": customer.pppoe_username,
        "password": customer.pppoe_password,
        "service": "pppoe",
        "profile": profile,
        "comment": "AUTO | WIFI BILLING SYSTEM",
    }

    # `expiry_date` is accepted and deliberately not sent.
    #
    # This used to write `limit-uptime`, reasoning that a hotspot user has
    # carried one since the same problem was found there. A hotspot user can:
    # /ip/hotspot/user has that field. **/ppp/secret does not.** RouterOS
    # answers `unknown parameter limit-uptime` and refuses the whole add, so
    # no secret is written at all and the subscriber cannot authenticate.
    #
    # It was not a degraded guarantee, it was total. Every PPPoE provisioning
    # attempt raised, `enable_customer_access` never reached its return, and
    # the retry queue backed off 60s/240s/960s against an error no amount of
    # retrying could fix. It went unseen from 2026-08-25 to 2026-09-01 for the
    # simple reason that this operator had no PPPoE subscribers; the first one
    # ever created hit it immediately, and his Huawei sat repeating
    # `user enock authentication failed` every thirty seconds.
    #
    # The test that was supposed to cover this asserted the field *was* sent,
    # and passed — against a fake whose `add` accepts any keyword. A fake that
    # cannot refuse cannot tell you the router would.
    #
    # Expiry is enforced by disable_customer_access, which disables the secret
    # and then disconnects the live session. That is the real mechanism and its
    # own comment already said so: "PPP has no `limit-uptime` set on it the way
    # a hotspot user does" — written in one file while this one set it.

    secrets.add(**fields)
    return True
def enable_pppoe(api, router, username, package):
    """
    Let this account log in, on the profile its package calls for.

    Returns True when a secret was found and enabled, False when there was
    none to enable. The false case is not hypothetical: this only ever updates
    an existing secret, so if create_pppoe_secret refused — no credentials —
    this quietly does nothing, and used to say so to nobody.
    """
    if not username:
        return False

    profile = ensure_pppoe_profile(router, package)
    secrets = api.path("ppp", "secret")

    for s in secrets:
        if s.get("name") == username:
            secrets.update(**{".id": s[".id"], "disabled": "no", "profile": profile})
            return True

    logger.warning(
        "[pppoe] no secret named %s on %s, so nothing was enabled",
        username, router,
    )
    return False
def disable_pppoe(api, username):
    """
    Stop this account logging in again. Does NOT end a session it already has.

    See disable_customer_access, which is where the two halves belong
    together: disabling a secret is future tense, and a PPPoE session that is
    already up stays up until something ends it.
    """
    if not username:
        return False

    secrets = api.path("ppp", "secret")
    for s in secrets:
        if s.get("name") == username:
            secrets.update(**{".id": s[".id"], "disabled": "yes"})
            return True
    return False
def enable_hotspot(api, router, mac_address, package, expiry_date,
                   limit_bytes=None):
    """
    Put one device onto the hotspot.

    `limit_bytes` is what is left of the subscriber's data allowance, and None
    means uncapped. It is written onto the user as `limit-bytes-total`, which
    is the only enforcement in this system that happens at line rate.

    Everything else that enforces a cap is a poll: the collectors read the
    routers every five minutes, and between two reads a subscriber on a decent
    link can pull several gigabytes. That is tolerable against a 50 GB monthly
    package and absurd against a 300 MB bundle, which can be spent many times
    over inside one collection interval — the poll would be reporting a cap
    breach long after the entire bundle had been served.

    RouterOS counts the bytes itself and drops the session the moment the
    total is reached, with no round trip to us at all. The polled check stays
    as the reconciler — it is what notices a user re-added by hand, a router
    that lost its configuration, and PPPoE, which has no equivalent knob
    without RADIUS — but on hotspot the hardware is now the thing that bites.
    """
    if not mac_address:
        return
    profile = ensure_hotspot_profile(router, package)
    users = api.path("ip", "hotspot", "user")

    remaining_seconds = max(int((expiry_date - timezone.now()).total_seconds()), 60)

    # Compared canonically, like every other address comparison against a
    # router. active_hotspot_macs says in its own docstring that RouterOS is
    # inconsistent about the case it reports addresses in, and this loop is
    # what stops a second user being added under the same name: a miss here
    # leaves the stale one behind and the add below either duplicates it or is
    # refused, and a refusal is a customer who has paid and is not provisioned.
    wanted = normalize_mac(mac_address)

    # Two fields, not the whole row.
    #
    # This walked every hotspot user with all eleven of its attributes to find
    # at most one of them by name. A busy router carries several hundred --
    # 433 on skylink when this was written -- and the rest of each row is
    # profile, comment, byte counters and uptime limits that nothing here
    # reads. Measured against the live router: 0.84s for the full list against
    # 0.28s for these two fields, the same 433 rows.
    #
    # It matters because of where it sits. Provisioning runs this on the path a
    # customer waits on after paying, and ROUTER_API_TIMEOUT bounds the socket
    # for reads as well as connects -- so on 2026-09-07 this read timed out
    # part-way through the list on skylink3, whose 5G uplink measures 600ms
    # round trip and 33% loss, and customers who had paid were left with no
    # account on the hardware.
    #
    # Still compared canonically in Python rather than filtered by the router.
    # RouterOS is inconsistent about the case and separators it reports an
    # address in, so an exact server-side match on `name` would silently miss a
    # row spelled differently -- and a miss here leaves the stale user behind,
    # which makes the add below either duplicate it or fail. A refusal there is
    # a customer who has paid and is not provisioned, which is the whole reason
    # the comparison is canonical.
    for u in users.select(Key(".id"), Key("name")):
        if normalize_mac(u.get("name")) == wanted:
            # Positional. librouteros' Path.remove takes ids as *args, so a
            # `.id` keyword raises TypeError — a Python error, not a router
            # error, so nothing that guards against a router being unreachable
            # catches it.
            #
            # Every removal in this codebase was written the other way, and the
            # damage was not limited to re-issuing a voucher. disable_hotspot
            # removes the user and ends the session through the same call, so
            # nobody was ever disconnected when their time ran out: expiry
            # updated the database, reported success, and left the customer
            # online indefinitely.
            users.remove(u[".id"])
    attrs = {
        "name": mac_address,
        "password": "",
        "profile": profile,
        # Hyphenated, like every RouterOS attribute. As limit_uptime this was
        # sent as a word the router does not know, so no hotspot session ever
        # expired on the router — the only thing ending them was our own
        # nightly sweep, and only if it ran.
        "limit-uptime": f"{remaining_seconds}s",
        "comment": "AUTO | WIFI BILLING SYSTEM",
    }

    # Only when there is a ceiling. Sending limit-bytes-total=0 does not mean
    # unlimited to RouterOS on every version — omitting the attribute does,
    # unambiguously, and an uncapped package must never be one release note
    # away from cutting everybody off at zero bytes.
    #
    # Floored rather than 0. This is called on re-provisioning too — failover
    # moves a subscriber mid-bundle — and a subscriber who has already spent
    # their allowance would otherwise be handed a limit of 0, which RouterOS
    # reads as no limit at all.
    #
    # The floor stops an exhausted allowance being written as unlimited; what
    # it cannot do is make a megabyte that is not there into one the
    # subscriber may spend. Reaching the floor at all used to mean exactly
    # that — see MIN_BYTE_CEILING for the day it cost. _grant_hotspot now
    # refuses before this is called, and check_cap suspends them before that,
    # so this is the third lock rather than the only one, and it stays here
    # for the callers that arrive with a limit of their own.
    if limit_bytes is not None:
        from .services.usage import MIN_BYTE_CEILING

        attrs["limit-bytes-total"] = str(max(int(limit_bytes), MIN_BYTE_CEILING))

    try:
        users.add(**attrs)
    except (TrapError, MultiTrapError) as exc:
        # `already have user with this name for this server`.
        #
        # Both classes, because they are siblings rather than parent and child:
        # MultiTrapError descends from ProtocolError, not from TrapError, so
        # catching the obvious one alone would let a multi-sentence refusal
        # past. The view's guard would still keep it off the customer's screen,
        # but the recovery below is what actually gets them online, and it
        # would have been skipped.
        #
        # The loop above is what is supposed to make this impossible, and it
        # does its job against anything already on the router when the scan
        # ran. What it cannot see is a user added *after* it: two grants for
        # the same handset overlapping — the portal's inline call and the
        # provisioning task retrying, or a customer tapping Connect twice —
        # both find nothing to remove and both add.
        #
        # Whichever add loses that race, the wanted state is the one already on
        # the router. Rescan, take the collision out, and add once more so this
        # grant's own profile and limit-uptime are the ones that stick; a stale
        # account left in place is a customer on yesterday's package. If the
        # second attempt still collides, something other than a race is going
        # on and it must not be swallowed.
        if "already have" not in str(exc).lower():
            raise

        logger.warning(
            "[hotspot] %s was added while this grant was running — "
            "replacing it", mac_address,
        )
        for u in list(api.path("ip", "hotspot", "user")
                      .select(Key(".id"), Key("name"))):
            if normalize_mac(u.get("name")) == wanted:
                users.remove(u[".id"])
        users.add(**attrs)
def disable_hotspot(api, mac_address):
    """
    Take a device off the hotspot.

    Removing the user is not enough on its own. RouterOS keeps an established
    session running until it times out of its own accord, so an expired
    customer stayed online — sometimes for hours — while the system recorded
    them as expired and the operator saw them as cut off. The session has to be
    ended as well, which is what ip/hotspot/active is for.

    This paragraph used to end "PPPoE has always done this; hotspot never
    did." That was wrong, and it read as reassurance for long enough to be
    worth saying so: PPPoE disabled the secret at expiry and never touched
    ip/ppp/active, so a PPPoE subscriber whose time ran out stayed connected
    until they rebooted their own router. Both halves now happen in
    disable_customer_access, for both connection types.

    Returns True when the session pass completed, False when it did not.

    That return value is the difference between "we reached a router" and "the
    device is off it". The session removal below has always been wrapped in its
    own try/except so that losing it cannot stop the account being removed —
    correct, but it meant the one failure that leaves a handset online was the
    one failure no caller could see. A block would report success on a router
    where the session was still up, which is exactly the case the paragraph
    above says this function exists to prevent.

    Callers that only want the account gone can keep ignoring it.
    """
    if not mac_address:
        return True

    # Canonical on both sides. These were exact string comparisons against
    # whatever RouterOS happened to report, and a miss here does not fail
    # loudly — it silently does nothing:
    #
    #   * the session survives, so an expired customer stays online, and an
    #     evicted device keeps a live session. That last one compounds: it then
    #     shows in active_hotspot_macs forever, so it never reads as idle, is
    #     never evictable again, and its owner's other phone is refused with
    #     "this code is connected on another device" permanently.
    #   * the user survives, so the account is never actually removed.
    wanted = normalize_mac(mac_address)

    # The live session first, so there is no window where the user is gone but
    # the session survives to be re-established.
    session_ended = False
    try:
        actives = api.path("ip", "hotspot", "active")
        # Three fields rather than the whole session row, for the reason
        # enable_hotspot gives: this runs on expiry and on every eviction, and
        # a session row carries counters and timers nothing here reads.
        # Materialised before removing, because mutating the path while
        # iterating a live response is not safe.
        sessions = list(actives.select(
            Key(".id"), Key("user"), Key("mac-address")))
        for session in sessions:
            if wanted in (normalize_mac(session.get("user")),
                          normalize_mac(session.get("mac-address"))):
                actives.remove(session[".id"])
        # Nothing matching is the same answer as one removed: either way this
        # address holds no session here.
        session_ended = True
    except Exception:
        # An unreachable router is handled by the caller; losing the session
        # kick must not stop the account being removed.
        logger.warning("[hotspot] could not end the live session for %s", mac_address)

    users = api.path("ip", "hotspot", "user")
    for u in list(users.select(Key(".id"), Key("name"))):
        if normalize_mac(u.get("name")) == wanted:
            users.remove(u[".id"])
            break
    return session_ended
def enable_customer_access(customer, subscription=None):
    """
    Put a paying customer onto working hardware.

    Returns True when access was actually granted, False when it was not.

    The return value matters. This used to return None either way, so a caller
    could not tell the difference between "provisioned" and "no router was
    reachable, nothing happened" — and the caller that mattered was the one
    right after a payment. A customer could pay, have their invoice marked paid
    and their subscription activated, receive an SMS saying their account was
    ready, and have no access at all, with nothing retrying and nobody told.

    `subscription` is the package a caller has in hand — the code just
    redeemed, the invoice just paid — and when given it is the one granted.
    Left out, this grants the customer's longest paid package, which is right
    for somebody holding one package and wrong for somebody holding two: on
    2026-09-15 customer 32 bought three hours for a new phone while a
    three-week package sat on another, every redemption granted the three
    weeks to the other phone, and the phone that paid was refused at the
    router. Passing it does not loosen anything; it must still be this
    customer's, paid, active and unexpired.

    Hotspot only. A PPPoE subscriber has one account however many packages
    they hold, and it should carry the longest of them; granting a shorter one
    just bought would cut that account down to it.
    """
    if subscription is not None and customer.connection_type == "hotspot":
        from billing.services.entitlement import is_entitled

        if subscription.customer_id != customer.pk or not is_entitled(
                subscription):
            logger.warning(
                "[enable] subscription %s does not entitle customer %s — "
                "nothing granted", subscription.pk, customer.pk)
            return False
        return _provision(customer, subscription)

    # Paid, not merely active.
    #
    # Every subscription is born `active` with an unpaid invoice — the status
    # default says active and Subscription.save() creates the invoice as
    # unpaid — so "active" says nothing at all about whether money arrived.
    # Payment.save() sets the same status it already had.
    #
    # This picked the longest-running active subscription, which meant an
    # abandoned purchase outranked a real one whenever it was for a bigger
    # package. Found live on 2026-08-25: 25 unpaid subscriptions still inside
    # their window, 9 subscribers provisioned on one, including somebody who
    # paid 10/- for three hours and held an unpaid 100/- weekly package, and
    # somebody who paid 40/- for a day and held an unpaid 75/- two-day one.
    # The rest had paid nothing whatsoever — abandon the M-Pesa prompt, come
    # back through /hotspot/reconnect/, and the subscription was active enough
    # to provision.
    subscription = (
        customer.subscriptions.filter(
            status="active", invoice__payment_status="paid")
        .order_by("-expiry_date")
        .first()
    )
    if not subscription:
        return False

    return _provision(customer, subscription)


def _provision(customer, subscription):
    """enable_customer_access, once it knows which package it is granting."""
    router, api = pick_working_router(customer)
    if not router or not api:
        logger.warning(f"No router online for {customer.full_name}")
        return False

    # A move, so record it. This wrote only a log line, which meant a customer
    # could be re-homed onto different hardware and Failover Logs — the page an
    # operator opens to ask exactly that — would show nothing.
    # migrate_customer_router has always recorded its moves; this path is the
    # one that happens on its own, so it needed the record more.
    if customer.router_id != router.id:
        from .models import RouterFailoverLog

        previous_id = customer.router_id
        customer.router = router
        customer.save(update_fields=["router"])
        logger.info(f"{customer.full_name} moved to router {router.name}")

        try:
            RouterFailoverLog.objects.create(
                # Explicit, not left to the ambient tenant. This runs from
                # Celery tasks where no middleware has set a context, and the
                # model default would have nothing to resolve — the row would
                # fail and the failure be swallowed by the guard below.
                tenant_id=customer.tenant_id,
                customer=customer,
                from_router_id=previous_id,
                to_router=router,
                reason="auto_recovery",
            )
        except Exception:
            # Losing the record must not cost the customer their connection,
            # which is the whole point of this function.
            logger.exception(
                "[router] could not record the move of %s to %s",
                customer, router,
            )

    package = subscription.package

    if customer.connection_type == "pppoe":
        # Reported, not assumed. Both of these decline silently when there is
        # nothing to work with — no generated credentials, or no secret to
        # enable — and this returned True regardless, so the retry that exists
        # to catch a failed provision never fired for a PPPoE subscriber.
        created = create_pppoe_secret(
            api, router, customer, package, subscription.expiry_date)
        enabled = enable_pppoe(api, router, customer.pppoe_username, package)
        if not (created and enabled):
            logger.warning(
                "[pppoe] customer %s was not provisioned on %s "
                "(secret=%s, enabled=%s)",
                customer.pk, router, created, enabled,
            )
            return False

    elif customer.connection_type == "hotspot":
        # Reported, not raised onward. _grant_hotspot refuses a subscription
        # whose data allowance is spent, and this function's contract is a
        # boolean — every caller from the payment path to the captive portal
        # reads it as "did they get on", and an exception here would reach a
        # subscriber as a 500 rather than an answer. The refusal is loud in
        # the log and False to the caller, which is what "not provisioned" has
        # always meant here.
        try:
            _grant_hotspot(api, router, customer, package,
                           subscription.expiry_date, subscription=subscription)
        except NotEntitled as exc:
            logger.warning("[hotspot] %s", exc)
            return False

    return True


# RouterOS writes durations as "1d2h3m4s", dropping any unit that is zero.
_ROS_DURATION_RE = re.compile(
    r"(?:(\d+)w)?(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")
_ROS_DURATION_UNITS = (604800, 86400, 3600, 60, 1)


def ros_duration_seconds(value):
    """
    A RouterOS duration as a number of seconds, or None if it is not one.

    None rather than 0 for anything unparseable, because the caller treats
    "idle for this long" as evidence and no evidence must not read as an idle
    time of zero — that would be the safe answer inverted.
    """
    raw = (value or "").strip().lower()
    if not raw:
        return None

    # Some builds report a plain integer of seconds, and some report h:mm:ss.
    if raw.isdigit():
        return int(raw)
    if ":" in raw:
        parts = raw.split(":")
        if not all(p.isdigit() for p in parts) or len(parts) > 3:
            return None
        total = 0
        for part in parts:
            total = total * 60 + int(part)
        return total

    match = _ROS_DURATION_RE.fullmatch(raw)
    if not match or not any(match.groups()):
        return None
    return sum(
        int(group) * unit
        for group, unit in zip(match.groups(), _ROS_DURATION_UNITS)
        if group
    )


def active_hotspot_macs(router, max_idle_seconds=None):
    """
    Which addresses have a live hotspot session on this router right now.

    Returns None when the router could not be asked — deliberately not an
    empty set. "Nobody is online" and "I could not find out" lead to opposite
    decisions: the first frees a device slot, the second must not, or an
    unreachable router would silently hand every customer unlimited devices.

    Upper-cased, because RouterOS is inconsistent about the case it reports
    addresses in and a comparison that misses is a slot freed by mistake.

    `max_idle_seconds` drops sessions that have been idle at least that long.
    A hotspot session is not ended by the phone walking away — RouterOS keeps
    it until its own idle-timeout fires, and plenty of operators have that
    turned off — so "has a session" and "is using the connection" are not the
    same question. Counting the first as the second is how a customer who did
    disconnect is told to disconnect: their own dead session holds the only
    place their package allows, and it holds it until the package expires.

    Left None, every session counts, which is what the callers that ask "is
    this device reachable at all" want.
    """
    api = safe_connect_router(router)
    if api is None:
        return None

    macs = set()
    try:
        for session in api.path("ip", "hotspot", "active"):
            if max_idle_seconds is not None:
                idle = ros_duration_seconds(session.get("idle-time"))
                # An unreadable idle time keeps the session — see
                # ros_duration_seconds. Only a number we trust frees a place.
                if idle is not None and idle >= max_idle_seconds:
                    continue
            # Hotspot users here are named for the MAC, but the session also
            # carries the address it was seen from; take either.
            for key in ("user", "mac-address"):
                value = (session.get(key) or "").strip().upper()
                if value:
                    macs.add(value)
    except Exception as exc:
        logger.warning("[hotspot] could not list active sessions on %s: %s",
                       router, exc)
        return None
    return macs


def hotspot_macs_for(customer, *, include_blocked=True):
    """
    Every device address belonging to this customer.

    `customer.hotspot_username` holds the *first* device only. Once packages
    grew a `max_devices`, the rest went into CustomerDevice rows, and this one
    field stopped describing a customer's access — it describes one phone out
    of however many they bought.

    `include_blocked` is the difference between the two callers. Granting
    access must skip a blocked device, or blocking it would achieve nothing.
    Removing access must not: blocking is refused at redemption and never
    reaches the router, so a device blocked while already connected keeps its
    session until the uptime limit fires unless something takes it off.
    """
    from .models import CustomerDevice

    devices = (
        CustomerDevice.objects.all_tenants()
        .filter(tenant_id=customer.tenant_id, customer=customer)
    )

    # Addresses this customer is blocked on, kept whatever the filter above
    # does to the rows.
    #
    # The filter alone was not enough, because `customer.hotspot_username` is
    # appended below without passing through it. Whenever that field named a
    # blocked handset, `include_blocked=False` still returned it and the grant
    # put it back on the router — the one thing this argument exists to stop.
    #
    # The block endpoint clears the field for exactly this reason, which held
    # the line at that one call site and nowhere else. A guarantee this
    # function states in its own docstring belongs in this function, not in
    # the remembering of every caller that writes the field.
    blocked_keys = set()
    if not include_blocked:
        blocked_keys = {
            normalize_mac(m)
            for m in devices.filter(blocked=True).values_list(
                "mac_address", flat=True)
        }
        blocked_keys.discard("")
        devices = devices.filter(blocked=False)

    macs = []
    seen = set()
    for mac in [
        *devices.values_list("mac_address", flat=True),
        # Last, and only if not already accounted for: subscribers bound before
        # the device table existed have this and no device row.
        (customer.hotspot_username or "").strip(),
    ]:
        mac = (mac or "").strip()
        # Keyed canonically so one phone written two ways is provisioned once.
        key = normalize_mac(mac)
        if mac and key not in seen and key not in blocked_keys:
            seen.add(key)
            macs.append(mac)
    return macs


def macs_to_grant(customer, subscription, *, include_blocked=False):
    """
    The devices a paid subscription should actually put on the router.

    Not every address the customer has ever used, which is what
    hotspot_macs_for returns and what this path used to grant.

    Places are sold against a subscription -- CustomerDevice.subscription
    exists to say so, and its own docstring explains why: "Counting places
    against the subscription that granted them is what makes a second payment
    worth something." Granting by customer instead broke that promise twice
    over. A subscriber who had bought four times had all four old handsets put
    back on the router by the fifth purchase, on a package sold for two. And
    _remaining_data_bytes divides the allowance by however many devices are
    granted, so the same history quietly shrank what they got: on 2026-09-11 a
    customer paid 250/- for a 5 GB three-week package and their television was
    given 1 GB, because four addresses from expired subscriptions were still
    counted alongside it.

    Falls back to every device when the subscription has none of its own. That
    case is a renewal whose first device has not been bound yet, and the
    alternative is granting nobody -- a customer who has just paid and gets
    nothing at all, which is the one outcome worse than granting too much.

    Never more places than the package sells, whichever branch supplied them.
    Binding to the subscription fixed the allowance being shared across old
    PURCHASES; it does nothing about several devices piling onto one of them,
    which is what a handset rotating its MAC does by itself. On 2026-09-13, 38
    subscribers were split more ways than they had bought: two of them held
    three devices against a one-device package and each was given 13333 MB of
    a 40 GB bundle, so the phone in their hand stopped at a third of what they
    paid for while the rest sat on addresses that were never coming back.

    Most recently seen first, because that is the device the subscriber is
    actually holding -- the rotated-away MACs are by definition the older ones.
    """
    from .models import CustomerDevice

    everything = hotspot_macs_for(customer, include_blocked=include_blocked)
    if subscription is None:
        return everything

    rows = (
        CustomerDevice.objects.all_tenants()
        .filter(tenant_id=customer.tenant_id, customer=customer,
                subscription=subscription)
    )
    if not include_blocked:
        rows = rows.filter(blocked=False)

    # Newest first, so the trim below drops the addresses a rotating handset
    # left behind rather than the one it is using now.
    order = [normalize_mac(m) for m in
             rows.order_by("-last_seen", "-id").values_list(
                 "mac_address", flat=True)]
    wanted = {m for m in order if m}

    if not wanted:
        # Except a device another package is still serving for longer. A
        # three-hour purchase paid before its code was typed on the new phone
        # would otherwise be granted onto the phone holding a three-week
        # package, rewriting that account's limits down to three hours and
        # 3 GB. A device on a package that ends sooner is still taken: that is
        # a top-up, and the new package is what it should be running on.
        from .services.entitlement import is_entitled

        outlasting = {
            normalize_mac(d.mac_address)
            for d in (
                CustomerDevice.objects.all_tenants()
                .filter(tenant_id=customer.tenant_id, customer=customer,
                        subscription__isnull=False)
                .exclude(subscription=subscription)
                .select_related("subscription__invoice")
            )
            if subscription.expiry_date and is_entitled(d.subscription)
            and d.subscription.expiry_date > subscription.expiry_date
        }
        granted = [m for m in everything
                   if normalize_mac(m) not in outlasting]
        # Most recently seen first here too. This branch kept the order
        # hotspot_macs_for happened to return, so _trim_to_package_limit cut a
        # one-device grant down to whichever address came first -- on
        # 2026-11-28 customer 2130 paid at 21:20 and the bundle went to the
        # phone last online at 11:59, not the one online at 18:11. The phone
        # in the customer's hand is the one most recently seen online.
        granted.sort(key=lambda m: _last_seen_online(customer, m), reverse=True)
    else:
        granted = [m for m in everything if normalize_mac(m) in wanted]
        rank = {m: i for i, m in enumerate(order)}
        granted.sort(key=lambda m: rank.get(normalize_mac(m), len(rank)))

    return _trim_to_package_limit(granted, subscription)


def _last_seen_online(customer, mac_address):
    """
    When this address was last seen with a live session, for ordering.

    The usage collector's sighting is the real one; a device row's last_seen
    also moves on any save, so it is only the fallback. Never None, so it
    sorts.
    """
    from datetime import datetime, timezone as dt_timezone

    from .models import CustomerDevice, HotspotUsageState

    mac = normalize_mac(mac_address)
    floor = datetime.min.replace(tzinfo=dt_timezone.utc)
    sighting = (
        HotspotUsageState.objects.all_tenants()
        .filter(customer_id=customer.pk, mac_address__iexact=mac)
        .order_by("-last_seen_at")
        .values_list("last_seen_at", flat=True)
        .first()
    )
    if sighting:
        return sighting
    row = (
        CustomerDevice.objects.all_tenants()
        .filter(customer_id=customer.pk, mac_address__iexact=mac)
        .values_list("last_seen", flat=True)
        .first()
    )
    return row or floor


def _trim_to_package_limit(macs, subscription):
    """
    Cut a device list down to the number of places the package was sold with.

    Kept apart from macs_to_grant because _remaining_data_bytes divides by the
    length of that list and _grant_hotspot writes an account for each entry:
    the two have to be the same set or the arithmetic is wrong in one direction
    or the other, and one function is the only way to be sure of that.

    A missing or zero limit is read as one place, matching the field's own
    default. Reading it as unlimited would make a bad row hand out the whole
    allowance to every address a customer has ever used.

    This only narrows what is granted from here on. Accounts already on the
    router for the devices it drops are left where they are -- removing them
    would cut off somebody mid-session to correct an allowance, and the
    package profile's shared-users already stops them being used at once.
    """
    package = getattr(subscription, "package", None)
    limit = getattr(package, "max_devices", None) or 1
    if len(macs) <= limit:
        return macs

    logger.info(
        "[hotspot] customer %s has %s device(s) on subscription %s but %r "
        "sells %s; granting the %s most recently seen",
        getattr(subscription, "customer_id", "?"), len(macs),
        getattr(subscription, "pk", "?"),
        getattr(package, "name", "?"), limit, limit)
    return macs[:limit]


class RouterUnreachable(RuntimeError):
    """
    We could not reach the router, so whatever was asked for did not happen.

    Its own type because the caller has to tell it apart from "the router
    answered and refused". A refusal is worth recording against the router's
    health; being unable to open a socket is already the health sweep's job,
    and letting every task vote as well is what defeated the flap guard on
    2026-08-31 -- twenty-six callers failing at once crossed a threshold meant
    to take six minutes, and auto-failover emptied a router that was never
    down. So this is raised to be retried, not to be counted.
    """


def _routers_to_clear(customer):
    """
    Every router that might still be serving this customer, best first.

    Not `customer.router`. That field records where they were last provisioned,
    and an account on any other router of the same operator grants access just
    as well -- `login-by=mac` readmits from it the moment the handset sends a
    packet, whatever the database thinks. Customers move between routers
    routinely here: an OLT cable is repatched, auto-failover re-homes them, an
    operator moves them by hand. Each move writes an account in the new place
    and the old one is left behind.

    On 2026-09-12 there were 187 accounts on routers their customer was not
    homed to, and two of them were serving people whose package had ended --
    one whose subscription had expired 1.5 hours earlier, one suspended for
    spending their data allowance. Expiry had run correctly on the home router
    both times.

    Condemned routers are skipped, for the reason kick_device_task skips them:
    fiber1 has answered nothing since 19 August, and making every expiry block
    on a connect timeout against it would empty the worker pool and stop the
    health sweep -- which is how the dashboard came to report two live routers
    as offline on 2026-09-07. Skipping is safe here because a router nobody can
    reach is serving nobody; when it comes back,
    disable_orphan_hotspot_users is the sweep that finds what it kept.

    Condemned by evidence, not by the flag alone: is_online is False on a
    router nobody has probed yet, so reading it would skip a newly added box
    and every box for two minutes after a restart.
    """
    from django.conf import settings

    routers = list(_tenant_routers(customer.tenant_id))
    threshold = settings.ROUTER_OFFLINE_AFTER_FAILURES
    live, condemned = [], []
    for r in routers:
        if not r.is_online and r.consecutive_failures >= threshold:
            condemned.append(r)
        else:
            live.append(r)

    if condemned:
        logger.info(
            "[disable] skipping %s for customer %s — declared offline by the "
            "health sweep; disable_orphan_hotspot_users covers them",
            ", ".join(str(r) for r in condemned), customer.pk)

    # The home router first, so the common case is dealt with before any time
    # is spent elsewhere and a failure further down still leaves the most
    # likely place clean.
    if customer.router_id:
        live.sort(key=lambda r: r.id != customer.router_id)
    return live


def disable_customer_access(customer):
    """
    Take a customer off the network — every device, on every router.

    Two assumptions used to narrow this, and each one was worth free internet
    to somebody.

    It disabled `customer.hotspot_username` alone, which is the first device
    and nothing else — the mirror of enable_customer_access only granting to
    that one. Devices two and three were provisioned at redemption and never
    removed at expiry, which is not a stale row, it is unmetered internet.

    It then visited `customer.router` alone. See _routers_to_clear: an account
    on any of the operator's other routers keeps working, and 187 such accounts
    existed on 2026-09-12.

    Every device on every router is attempted even when one fails, and the
    failures are collected rather than thrown at the first one. A router that
    rejects a single removal must not leave the rest connected — that turns a
    partial failure into free access, silently.
    """
    routers = _routers_to_clear(customer)
    if not routers:
        return

    unreachable, failed = [], []

    for router in routers:
        api = safe_connect_router(router)
        if not api:
            unreachable.append(router)
            continue

        if customer.connection_type == "pppoe":
            # Both halves, in this order.
            #
            # Disabling the secret is future tense: it refuses the next
            # authentication and leaves an established session running. PPP has
            # no `limit-uptime` set on it the way a hotspot user does, and a
            # PPPoE session has no reason to end on its own — so an expired
            # subscriber stayed online until they happened to reboot their own
            # router. Days, in practice, with the dashboard saying expired the
            # whole time.
            #
            # Secret first, then the session: the other order leaves a window
            # where the session is gone and the credentials still work, and a
            # client that reconnects in under a second is the normal case.
            #
            # Both are no-ops on a router that does not hold this account, so
            # sweeping every router costs nothing where there is nothing.
            disable_pppoe(api, customer.pppoe_username)
            try:
                disconnect_pppoe_session(api, customer.pppoe_username)
            except Exception as exc:
                failed.append(f"{customer.pppoe_username}@{router} ({exc})")

        elif customer.connection_type == "hotspot":
            for mac in hotspot_macs_for(customer):
                try:
                    disable_hotspot(api, mac)
                except Exception as exc:
                    failed.append(f"{mac}@{router}")
                    logger.warning(
                        "[hotspot] could not disable %s for customer %s on "
                        "%s: %s", mac, customer.pk, router, exc)

    # Unreachable first. It is the more recoverable of the two -- a link that
    # came back leaves nothing to fix -- and it is the one the task must not
    # count against the router, so it needs its own exception type.
    if unreachable:
        raise RouterUnreachable(
            f"could not reach {', '.join(str(r) for r in unreachable)} to "
            f"disable customer {customer.pk}; they are still online"
        )

    if failed:
        # Raised so the caller's retry sees it. disable_customer_task marks the
        # router offline and re-raises, which is what gets this looked at
        # rather than left in a log nobody reads.
        raise RuntimeError(
            f"could not disable {len(failed)} device(s) for customer "
            f"{customer.pk}: {', '.join(failed)}"
        )


def _grant_hotspot(api, router, customer, package, expiry_date,
                   subscription=None):
    """
    Put every one of a customer's devices onto the router.

    enable_hotspot creates a user named for one MAC, and all three callers
    passed `customer.hotspot_username` — the first device. So a package sold as
    good for three phones provisioned exactly one: the other two got a
    CustomerDevice row, counted against the limit, were told they were
    accepted, and had no account on the hardware to log in with.

    Returns how many were granted, so a caller can tell "provisioned nothing"
    from "provisioned everything".
    """
    from .services.usage import MIN_BYTE_CEILING

    granted = 0
    limit = _remaining_data_bytes(customer, subscription)
    # allowance_spent() below is this same test, for callers that need the
    # answer before reaching the router. Change one, change both.

    # Nothing left worth writing. See MIN_BYTE_CEILING: below it the only
    # ceiling the hardware can be given is larger than the allowance actually
    # remaining, so granting here hands the subscriber a megabyte they have
    # not got, the router takes it back two minutes later, and whatever asked
    # for this grant asks again.
    #
    # check_cap now suspends them a megabyte early, which should mean no
    # caller ever reaches this with a spent allowance. That is exactly why it
    # is worth refusing here as well -- the byte ceiling is the one lock on
    # this door that does not depend on a sweep having run, and it was the one
    # that quietly granted anyway. Raising rather than returning a count,
    # because a caller that has already told a customer they are connected
    # must not be able to ignore this.
    if limit is not None and limit < MIN_BYTE_CEILING:
        raise NotEntitled(
            f"refusing to provision customer {customer.pk} on {router}: "
            f"{limit} bytes left on subscription "
            f"{getattr(subscription, 'pk', None)} is under the {MIN_BYTE_CEILING}"
            f"-byte floor — the allowance is spent")

    # The devices this subscription paid for, not every address the customer
    # has ever used. macs_to_grant explains what that was costing.
    landed = []
    for mac in macs_to_grant(customer, subscription, include_blocked=False):
        enable_hotspot(api, router, mac, package, expiry_date,
                       limit_bytes=limit)
        retry_mac_login(api, mac)
        landed.append(mac)
        granted += 1

    # Recorded per address, as each one is written, because a portal that has
    # stopped waiting for this call is sitting on the other end asking whether
    # it may log in yet. See services/provisioning_state.
    #
    # After the loop rather than inside it, and guarded: this is a convenience
    # for a page that is waiting, never a condition of the grant. A customer
    # is on the network because the account is on the router, not because we
    # managed to write down that it is.
    if landed:
        try:
            from .services.provisioning_state import mark_provisioned

            mark_provisioned(router.tenant_id, landed)
        except Exception:
            logger.warning(
                "[hotspot] granted %s device(s) for customer %s but could not "
                "record it for the portal", len(landed), customer.pk,
                exc_info=True)

    return granted


def retry_mac_login(api, mac_address):
    """
    Make the router try MAC authentication again for one device.

    Returns True if it was asked to, False if the device is already online or
    was not there to begin with.

    RouterOS attempts MAC authentication when a host entry is CREATED, not on
    every packet. That timing is the whole problem for a television: the set is
    already sitting on the network showing "no internet" -- which is exactly
    why somebody is buying for it -- so its host entry predates the voucher by
    minutes. The one attempt happens before there is an account to match, fails,
    and nothing retries for the life of that entry. The account then sits there
    enabled, correct, with bytes-in=0, while the set stays dark.

    Seen on 2026-09-11: a television with a valid three-week 5 GB account,
    unauthenticated for 39 minutes, online 50 seconds after its host entry was
    removed.

    Skipped for a device that is already authenticated, and that guard is the
    important half. _grant_hotspot runs on every renewal, and forgetting the
    host of somebody who is online would drop their session -- they would come
    back on the next packet, but a fix that interrupts every renewing customer
    to help the few who are not yet connected is not worth having.
    """
    mac = normalize_mac(mac_address)
    if not mac:
        return False

    try:
        for a in api.path("ip", "hotspot", "active"):
            if normalize_mac(a.get("mac-address")) == mac:
                return False  # already on; nothing to retry

        removed = False
        hosts = api.path("ip", "hotspot", "host")
        for h in list(hosts):
            if normalize_mac(h.get("mac-address")) == mac:
                # Positional, like every other removal here: librouteros'
                # remove takes ids as *args and a `.id` keyword raises
                # TypeError -- a Python error, not a router one, so nothing
                # guarding against an unreachable router would catch it.
                hosts.remove(h[".id"])
                removed = True
        return removed
    except Exception:
        # Never fatal. The grant itself has already happened and is what the
        # customer paid for; this only shortens the wait before the router
        # notices. A device that is not forgotten still authenticates the next
        # time it reconnects.
        logger.warning(
            "[hotspot] could not refresh the host entry for %s; it will "
            "authenticate on its next reconnect", mac, exc_info=True)
        return False


def _remaining_data_bytes(customer, subscription):
    """
    How much of a subscriber's allowance is left, or None if it is unlimited.

    Split per device, because limit-bytes-total is counted per hotspot user
    and a package good for three phones creates three of them. Handing each
    the whole remaining allowance would sell 300 MB and serve 900.

    Falls back to None — uncapped on the hardware — if the allowance cannot be
    read. The polled check still applies, so the failure mode is a cap that
    reverts to being enforced within one collection interval, rather than a
    paying subscriber refused service because a usage query went wrong.
    """
    if subscription is None:
        return None

    try:
        from .services.usage import (
            cap_applies_to, cap_bytes_for, usage_since, window_start,
        )

        cap = cap_bytes_for(customer, subscription)
        if not cap:
            return None  # 0 = unlimited

        # Sold before caps applied. Skipping this would be the quiet version
        # of the bug: no task of ours decides anything, the router simply
        # stops passing traffic once limit-bytes-total is reached.
        if not cap_applies_to(subscription):
            return None

        used = usage_since(customer, window_start(subscription))
        remaining = max(cap - used, 0)

        # Divided by exactly what _grant_hotspot is about to write, and by
        # nothing else. These two numbers have to be the same set or the
        # arithmetic is wrong in one direction or the other: divide by more
        # than is granted and the subscriber is short-changed, by fewer and
        # every device gets the whole allowance.
        devices = max(
            len(macs_to_grant(customer, subscription, include_blocked=False)), 1)
        return remaining // devices
    except Exception:
        logger.exception(
            "[hotspot] could not work out the data allowance left for "
            "customer %s; provisioning without a byte limit", customer.pk,
        )
        return None


def allowance_spent(customer, subscription):
    """
    Whether _grant_hotspot would refuse this subscription for want of data.

    The same number the grant reads, asked without a router. It exists because
    two places decided "is there data left" by different rules and a customer
    fell between them. check_cap marks a subscription suspended, but it only
    ever looks at the one _billable_subscription picks; a customer holding
    three stacked packages has the other two left looking active however much
    has been used. validate_voucher trusted that status, accepted the code,
    told the portal it was connecting -- and the grant, reading usage itself,
    refused. On 2026-09-21 customer 386 redeemed subscription 18562 with 0
    bytes left: 202 at the portal, then twenty-one minutes of retries against
    a refusal no retry could change, then an alert that no router was
    reachable.

    Fails open like _remaining_data_bytes: an allowance that cannot be read is
    not a reason to refuse somebody.
    """
    from .services.usage import MIN_BYTE_CEILING

    limit = _remaining_data_bytes(customer, subscription)
    return limit is not None and limit < MIN_BYTE_CEILING
def get_pppoe_live_usage(router, username):
    """
    Fetch live PPPoE session stats from MikroTik
    """
    if not router or not username:
        return None

    api = safe_connect_router(router)  # ← Use safe_connect_router instead of connect_router
    if not api:
        return None

    try:
        for session in api.path("ppp", "active"):
            if session.get("name") != username:
                continue
            # From the session's interface, because /ppp/active carries no
            # byte counters -- the third reader of the same thing to have
            # trusted it, and the third to have reported zero. See
            # get_pppoe_sessions for what RouterOS actually returns there.
            rx = tx = 0
            iface_name = session.get("interface")
            try:
                for iface in api.path("interface"):
                    if str(iface.get("name") or "").strip("<>") == f"pppoe-{username}":
                        rx = int(iface.get("rx-byte") or 0)
                        tx = int(iface.get("tx-byte") or 0)
                        iface_name = iface.get("name")
                        break
            except Exception:
                # A live session with no counters is still a live session.
                pass
            return {
                "connected": True,
                "ip_address": session.get("address"),
                "uptime": session.get("uptime"),
                # Router's rx is the subscriber's upload; see _sessions_by_user.
                "rx_bytes": rx,
                "tx_bytes": tx,
                "interface": iface_name,
            }
    except Exception:
        return None

    return {"connected": False}  
def disconnect_pppoe_session(api, username):
    if not username:
        return

    active = api.path("ppp", "active")
    for s in active:
        if s.get("name") == username:
            active.remove(s[".id"])
            return

def get_pppoe_usage(router, username):
    """
    Returns live PPPoE session info from MikroTik
    """
    if not router or not username:
        return None

    api = safe_connect_router(router)
    if not api:
        return None

    try:
        actives = api.path("ppp", "active")
        for a in actives:
            if a.get("name") == username:
                return {
                    "ip_address": a.get("address"),
                    "uptime": a.get("uptime"),
                    "caller_id": a.get("caller-id"),
                    "router": router.name,
                }
    except Exception:
        return None

    return None  # not connected
def disconnect_pppoe_user(customer):
    if not customer.router or not customer.pppoe_username:
        return
    api = safe_connect_router(customer.router)
    if not api:
        return
    disconnect_pppoe_session(api, customer.pppoe_username)


def reconnect_pppoe_user(customer):
    """
    Reconnect PPPoE (disconnect + allow reconnect)
    """
    if not customer.router or not customer.pppoe_username:
        return

    api = safe_connect_router(customer.router)
    if not api:
        return

    disconnect_pppoe_session(api, customer.pppoe_username)
    enable_customer_access(customer)
def get_all_pppoe_sessions(router):
    """
    Every active PPPoE session on one router, for the operator's session page.

    The byte counters come from each session's interface. /ppp/active has none
    -- see get_pppoe_sessions, which had the same fault and the same fix -- so
    this reported 0 up and 0 down against every subscriber on the page whose
    entire purpose is showing what they are using.

    Two readers of the same thing is why this survived one fix: the collector
    and this page ask different functions, and correcting the collector alone
    left the number an operator actually looks at still reading zero.
    """
    api = connect_router(router)

    # username -> (rx, tx). RouterOS names the interface after the session,
    # decorated: `marksilas` is `<pppoe-marksilas>`. Stripped rather than
    # formatted, because the brackets are its own and not always present.
    counters = {}
    try:
        for iface in api.path("interface"):
            name = str(iface.get("name") or "").strip("<>")
            if not name.startswith("pppoe-"):
                continue
            counters[name[len("pppoe-"):]] = (
                int(iface.get("rx-byte") or 0),
                int(iface.get("tx-byte") or 0),
            )
    except Exception as exc:
        logger.warning(
            "[pppoe] could not read session counters on %s: %s", router, exc)

    sessions = []
    for s in api.path("ppp", "active"):
        name = str(s.get("name") or "")
        rx, tx = counters.get(name, (0, 0))
        sessions.append({
            "username": s.get("name"),
            "ip_address": s.get("address"),
            "uptime": s.get("uptime"),
            # The router's rx is the subscriber's upload; see
            # _sessions_by_user, which spells out why reading these the
            # obvious way is a bug that hides.
            "rx_bytes": rx,
            "tx_bytes": tx,
            "interface": f"<pppoe-{name}>" if name in counters else s.get("interface"),
            "caller_id": s.get("caller-id"),
        })

    return sessions
from librouteros.exceptions import (
    LibRouterosError,
    TrapError,
    MultiTrapError,
    FatalError,
    ProtocolError,
)
def is_router_reachable(router, timeout=3) -> bool:
    try:
        sock = socket.create_connection((router.ip_address, router.api_port), timeout=timeout)
        sock.close()
        return True
    except OSError:
        return False
    
    
def safe_connect_router(router, *, count_failure=False):
    """
    Connect safely. Returns API object or None.

    A failure is only counted against the router's health when the caller is
    the health probe, which is what `count_failure` says.

    record_health already refuses to condemn a router on one missed probe, and
    its docstring explains the sum: three failures in a row is "about six
    minutes at the default — because the health sweep runs every two minutes".
    That arithmetic has one caller in it. This function has twenty-six —
    provisioning, usage and tethering sweeps, the portal's own validate path,
    PPPoE — and every one of them used to cast a vote on the router's health
    whenever it happened to fail. Since the sweeps were fanned out to run
    concurrently, a thirty-second link drop had a dozen callers failing at once
    and crossed the threshold in seconds rather than six minutes.

    So the guard that exists precisely to absorb a flap was being defeated by
    the number of things that call this, and auto-failover then moved every
    subscriber off a router that was never down. On 2026-08-31 that emptied
    `skylink` onto `skylink3` four separate times.

    Success is still recorded whoever sees it. Being slow to declare a router
    dead is prudence; being slow to notice it alive again would just be a
    second outage, and any caller that gets an answer is proof it is up.
    """
    from billing.models import RouterEvent

    def failed(error, cause):
        if count_failure:
            router.record_health(False, error=error, cause=cause)

    if not is_router_reachable(router):
        failed("TCP unreachable", RouterEvent.CAUSE_UNREACHABLE)
        return None

    try:
        api = connect(
            host=router.ip_address,
            username=router.username,
            password=router.password,
            port=router.api_port,
            timeout=5,
        )
        router.record_health(True)
        return api

    except (LibRouterosError, TrapError, MultiTrapError, FatalError, ProtocolError) as e:
        # The router answered and refused us, which is a different problem from
        # not being able to reach it — usually wrong credentials or a disabled
        # API service, neither of which a network fix will help.
        failed(e, RouterEvent.CAUSE_AUTH_FAILED)
        return None

    except Exception as e:
        failed(f"Unknown: {e}", RouterEvent.CAUSE_ERROR)
        return None


# Distinguishes "no station given" from "explicitly no station", which matter
# differently: the first means do not narrow, the second would mean narrow to
# routers with no station at all.
_UNSET = object()


def _tenant_routers(tenant_id, station_id=_UNSET):
    """
    Active routers belonging to one operator, best priority first.

    Always filters explicitly rather than relying on the ambient tenant
    context: these functions run from Celery tasks and management commands
    where no middleware has set it, and an unscoped result would provision a
    subscriber onto another operator's hardware.

    `station_id` narrows further to one site. Left unset it means "anywhere in
    this operator", which is the behaviour for every operator who has not
    divided their estate into sites.

    Passing a station id is not a preference — it is a hard filter. A router in
    Mtwapa cannot carry a subscriber in Kilifi; there is no physical path
    between them. Moving one there does not fail over, it takes the subscriber
    offline while reporting success, which is worse than doing nothing.

    `None` is a station, not the absence of one. It means "the routers with no
    site recorded", and it narrows exactly as hard as any other value — which
    is what _UNSET above has always said it should mean.

    Reading None as "do not narrow" is what took Skylink's hotspot down on
    2026-08-31. Their two Homabay sites are peers with no overlapping coverage,
    but only `skylink3` had been given a station; `skylink` had none. So a
    subscriber on `skylink` was treated as belonging to no site and every
    router in the operator became a candidate for them, while a subscriber on
    `skylink3` was correctly pinned. The asymmetry made the drift one-way: four
    tunnel flaps that afternoon moved 111 subscribers onto `skylink3`, their
    hotspot accounts were rebuilt on a box in another building, and nothing
    could ever select them back. They stood in front of `skylink` entering
    valid codes that the portal accepted and the router then refused.
    """
    from .models import RouterDevice

    qs = RouterDevice.objects.all_tenants().filter(is_active=True)
    if tenant_id is None:
        raise ValueError(
            "Router selection requires a tenant. Pass a customer or tenant_id — "
            "an unscoped selection can provision onto another operator's router."
        )
    qs = qs.filter(tenant_id=tenant_id)
    if station_id is not _UNSET:
        # station_id=None becomes IS NULL, which is the point: a station-less
        # router keeps company only with other station-less routers. An
        # operator who has never made a station has all of them in that group,
        # so nothing about the single-site case changes.
        qs = qs.filter(station_id=station_id)
    return qs.order_by("priority")


def _station_of(customer):
    """
    Which site a subscriber is served from — the site of the router they are on.

    Derived rather than stored. A second column would be a second source of
    truth that could disagree with the router the subscriber is actually
    provisioned on, and the router is the one that decides whether their
    connection works.

    Two different answers, which used to be the same one. A subscriber with no
    router tells us nothing about where they are, so nothing is narrowed and
    _UNSET says so. A subscriber whose router has no site is not unknown — they
    are demonstrably on that router, and the honest reading is "wherever that
    box is", which narrows to the routers sharing its lack of a site.

    Collapsing the two into None let a subscriber on a station-less router be
    failed over to any router in the operator, including one in another town.
    See _tenant_routers for what that cost.
    """
    router = getattr(customer, "router", None) if customer else None
    if router is None:
        return _UNSET
    return getattr(router, "station_id", None)


def pick_working_router(customer=None, tenant_id=None):
    tenant_id = tenant_id or getattr(customer, "tenant_id", None)
    # Stay at the subscriber's own site. Falls back to the whole operator only
    # when they have no site, which is the single-location case.
    routers = list(_tenant_routers(tenant_id, _station_of(customer)))
    # Try assigned router first
    if customer and getattr(customer, "router_id", None):
        assigned = next((r for r in routers if r.id == customer.router_id), None)
        if assigned:
            api = safe_connect_router(assigned)
            if api:
                return assigned, api

    # Fallback priority order
    for r in routers:
        api = safe_connect_router(r)
        if api:
            return r, api

    return None, None
def pick_failover_router(exclude_router_id=None, customer=None, tenant_id=None):

    tenant_id = tenant_id or getattr(customer, "tenant_id", None)
    qs = _tenant_routers(tenant_id, _station_of(customer))
    if exclude_router_id:
        qs = qs.exclude(id=exclude_router_id)

    for r in qs:
        api = safe_connect_router(r)
        if api:
            return r, api

    return None, None
class NotEntitled(RuntimeError):
    """A grant was attempted against a subscription that does not entitle."""


def provision_customer_on_router(api, router, customer, subscription):
    """
    Put a subscriber onto a specific router against a specific subscription.

    The last gate before the hardware, and deliberately a gate rather than a
    convenience. Everything above this decides *which* subscription to serve;
    this refuses to serve one that was never entitled to service in the first
    place, whatever the caller believed.

    It is here because the callers kept getting it wrong, and always the same
    way: they filtered on `status="active"` and ordered by expiry, which picks
    the longest abandoned checkout over the package somebody actually bought.
    Three call sites carried that bug -- the manual branch of
    AdminMigrateCustomerView, enforce_subscription_expiry's coverage check,
    and the device-claim check -- and each was found separately, months apart,
    after the damage. A rule that has to be remembered at every call site is a
    rule that will be forgotten at the next one.

    Raises rather than returning False. A refusal that can be ignored is how
    disable_customer_access came to report success while leaving subscribers
    online, and a silent no here would provision nothing while the caller told
    the customer they were connected.
    """
    if not is_entitled(subscription):
        raise NotEntitled(
            f"refusing to provision customer {customer.pk} on {router}: "
            f"subscription {getattr(subscription, 'pk', None)} is "
            f"{entitlement_reason(subscription)}")

    package = subscription.package

    if customer.connection_type == "pppoe":
        create_pppoe_secret(
            api, router, customer, package, subscription.expiry_date)
        enable_pppoe(api, router, customer.pppoe_username, package)

    elif customer.connection_type == "hotspot":
        _grant_hotspot(api, router, customer, package, subscription.expiry_date,
                       subscription=subscription)

    return True

def count_pppoe_sessions(api) -> int:
    """Count active PPPoE sessions on this router."""
    active = api.path("ppp", "active")
    return sum(1 for _ in active)

def pick_best_router_for_new_customer(customer=None, tenant_id=None, station_id=None):
    """
    Least-loaded router for a subscriber who does not have one yet.

    `station_id` steers a new subscriber onto the right site. An admin adding a
    customer in Mtwapa passes it; a walk-up at a captive portal usually cannot,
    because the portal request carries only the operator token — so absent a
    station this behaves exactly as it always has and considers the whole
    estate.

    When the customer already has a router, their existing site wins over the
    argument: re-homing an existing subscriber must not move them towns.
    """
    tenant_id = tenant_id or getattr(customer, "tenant_id", None)
    station = _station_of(customer)
    # Only when the subscriber has no router at all. A subscriber who is on a
    # station-less router has a site — the one that box stands in — and the
    # docstring's promise that their own site beats the argument covers them
    # too. Tested against None, this let the argument move exactly the people
    # it promises not to move.
    if station is _UNSET and station_id is not None:
        station = station_id
    routers = list(_tenant_routers(tenant_id, station))
    candidates = []

    for r in routers:
        api = safe_connect_router(r)
        if not api:
            continue

        # load metric (PPPoE sessions); you can extend for hotspot too
        pppoe_load = 0
        try:
            pppoe_load = count_pppoe_sessions(api)
        except Exception:
            # if we fail to read sessions, skip this router
            continue

        # capacity rule (optional)
        if r.max_pppoe_sessions and pppoe_load >= r.max_pppoe_sessions:
            continue

        candidates.append((pppoe_load, r.priority, r, api))

    if not candidates:
        return None, None

    candidates.sort(key=lambda x: (x[0], x[1]))
    _, _, router, api = candidates[0]
    return router, api


from .models import RouterFailoverLog

def migrate_customer_router(customer, reason="manual_migration",
                            target_router=None):
    # Automatic failover never moves a hotspot subscriber. The reasoning is in
    # recheck_offline_router_task, which filters them out before dispatching;
    # this is the same rule stated where every caller passes through, so the
    # router_failover management command cannot reintroduce it by calling
    # here directly.
    #
    # A deliberate move is still allowed. An operator looking at their estate
    # may have a reason to re-home somebody by hand, and can see what they are
    # doing; this is only about the automatic path, which cannot.
    if customer.connection_type == "hotspot" and reason == "auto_failover":
        return False, (
            "Hotspot subscribers are not migrated automatically — their router "
            "is whichever one they are associated to."
        )

    # --------------------------------------------------
    # 1️⃣ Validate active subscription
    # --------------------------------------------------
    # Paid, not merely active — the same rule enable_customer_access states at
    # length, and for the same reason. Every subscription is born `active` with
    # an unpaid invoice, so "active" says nothing about whether money arrived.
    #
    # Ordering by expiry without it inverts the intent: an abandoned M-Pesa
    # prompt for a 250/- three-week package outranks a paid 10/- three-hour
    # one, because it runs longer. Migration then rebuilds the subscriber on
    # the hardware against the purchase they walked away from, and hands them a
    # fresh limit-uptime measured from now — so the longer the unpaid package,
    # the more free service a re-home is worth.
    #
    # Found on 2026-09-09 re-homing subscribers after an OLT cable moved: 14 of
    # 90 were provisioned from a subscription nobody had paid for, 11 of whom
    # had no paid subscription at all.
    subscription = (
        customer.subscriptions
        .filter(status="active", invoice__payment_status="paid")
        .order_by("-expiry_date")
        .first()
    )
    if not subscription:
        return False, "No active subscription"

    old_router = customer.router

    # --------------------------------------------------
    # 2️⃣ Pick best router (load-balanced + online)
    # --------------------------------------------------
    # A named destination, or the least-loaded one at the subscriber's own
    # site.
    #
    # pick_best_router_for_new_customer only ever considers routers at the
    # station the subscriber is already on, because "re-homing an existing
    # subscriber must not move them towns" -- right for the automatic path and
    # for a routine move, and exactly wrong when a whole site has gone down and
    # its subscribers are being served from another one. A skylink customer
    # then has one candidate, skylink, which is the router that is unreachable,
    # and every migration reports "No router online" while a healthy router
    # sits beside it.
    #
    # So the caller may name where they are going. A destination is a decision
    # somebody made and can see; it is not reachable from the automatic path,
    # which passes no target and is refused for hotspot subscribers anyway.
    if target_router is not None:
        new_router = target_router
        new_api = safe_connect_router(target_router)
        if not new_api:
            return False, f"{target_router} is not reachable"
    else:
        new_router, new_api = pick_best_router_for_new_customer(customer)
        if not new_router or not new_api:
            return False, "No router online for migration"

    if old_router and new_router.id == old_router.id:
        return False, "Customer already on optimal router"

    package = subscription.package

    if customer.connection_type == "pppoe":
        create_pppoe_secret(
            new_api, new_router, customer, package, subscription.expiry_date)
        enable_pppoe(new_api, new_router, customer.pppoe_username, package)

    elif customer.connection_type == "hotspot":
        # A refusal, as a refusal. Every other way this function declines
        # returns a message rather than raising, and its callers — the admin
        # migrate button and the failover task — read the tuple. A subscriber
        # whose allowance is spent is not a migration that failed; it is one
        # that should not happen, and it says so the same way as the rest.
        try:
            _grant_hotspot(
                new_api, new_router, customer, package,
                subscription.expiry_date, subscription=subscription)
        except NotEntitled as exc:
            logger.warning("[migrate] %s", exc)
            return False, "Data allowance is spent — nothing left to grant"

    else:
        return False, "Unsupported connection type"

    if old_router and customer.connection_type == "pppoe":
        old_api = safe_connect_router(old_router)
        if old_api:
            try:
                disconnect_pppoe_session(old_api, customer.pppoe_username)
            except Exception:
                pass  # do not fail migration

    with transaction.atomic():
        customer.router = new_router
        customer.save(update_fields=["router"])

    # Explicit tenant, for the reason enable_customer_access states where it
    # writes the same row: this runs from Celery tasks and management commands
    # where no middleware has set a context, so the model default has nothing
    # to resolve and raises once a second operator exists.
    #
    # Unguarded here, unlike there, and the order is what made that expensive —
    # the hardware has been provisioned and customer.router already saved by
    # this point, so a raise reports failure for a move that has fully
    # happened. The caller then retries a migration that is already done.
    RouterFailoverLog.objects.create(
        tenant_id=customer.tenant_id,
        customer=customer,
        from_router=old_router,
        to_router=new_router,
        reason=reason,
    )

    return True, f"Migrated to {new_router.name}"


def get_pppoe_live_usage_any_router(customer):
    """
    Try assigned router first; if no session found, scan other online routers.
    """
    from .models import RouterDevice

    username = customer.pppoe_username
    if not username:
        return None, None

    # 1) assigned first
    if customer.router_id:
        router = customer.router
        api = safe_connect_router(router)
        if api:
            data = get_pppoe_live_usage(router, username)
            if data and data.get("connected"):
                return router, data
    # Scan only this operator's routers — never another's
    routers = _tenant_routers(customer.tenant_id)
    for r in routers:
        if customer.router_id and r.id == customer.router_id:
            continue
        api = safe_connect_router(r)  
        if not api:
            continue
        data = get_pppoe_live_usage(r, username)
        if data and data.get("connected"):
            return r, data
    return None, {"connected": False}
def get_hotspot_live_usage(router, username):
    api = safe_connect_router(router)
    if not api:
        return None
    actives = api.path("ip", "hotspot", "active")
    wanted = normalize_mac(username)
    for a in actives:
        # A hotspot user is named for the device address, so this is the same
        # comparison as everywhere else here. Missing it reported a connected
        # subscriber as offline, with no usage.
        if normalize_mac(a.get("user")) == wanted:
            return {
                "connected": True,
                "rx_bytes": int(a.get("bytes-in", 0)),
                "tx_bytes": int(a.get("bytes-out", 0)),
                "uptime": a.get("uptime"),
                "ip_address": a.get("address"),
            }

    return {"connected": False}
def _sessions_by_user(router, path, name_field, rx_field, tx_field):
    """
    Every live session on one router, keyed by the name it logged in with.

    **rx and tx here are the router's, not the subscriber's.** A router counts
    what it receives as rx (`bytes-in`) and what it sends as tx (`bytes-out`),
    so for the person holding the phone they are the other way round:

        rx_bytes  = the router received it  = the subscriber UPLOADED it
        tx_bytes  = the router sent it      = the subscriber DOWNLOADED it

    Said this loudly because reading it the obvious way is a bug that hides:
    the totals still add up, caps still enforce correctly, and the only symptom
    is two labels on a graph being the wrong way round. It went unnoticed from
    the first commit until migration 0064.

    The per-customer helpers below ask a router for one username, and the only
    way to answer is to read the whole session table and discard the rest. Done
    in a loop over subscribers that is one connection each — and, when the
    assigned router has no session, one connection to every other router the
    operator owns. At a few hundred subscribers that stops fitting in the five
    minutes between runs, and the task is dropped rather than finishing late:
    usage collection quietly stops, caps stop being enforced, and nothing
    reports an error.

    The table costs the same to read whether one name is wanted or a thousand,
    so read it once and match in memory.
    """
    api = safe_connect_router(router)
    if not api:
        return None

    sessions = {}
    try:
        for row in api.path(*path):
            name = row.get(name_field)
            if not name:
                continue
            sessions[name] = {
                "connected": True,
                "ip_address": row.get("address"),
                "uptime": row.get("uptime"),
                "rx_bytes": int(row.get(rx_field, 0) or 0),
                "tx_bytes": int(row.get(tx_field, 0) or 0),
                "interface": row.get("interface"),
            }
    except Exception:
        # An unreadable table is not an empty one. Returning {} would look like
        # every subscriber on this router had disconnected, and the callers
        # treat "not connected" as nothing to record — so a transient fault
        # would silently skip a collection round instead of retrying.
        return None

    return sessions


def get_pppoe_sessions(router):
    """
    Live PPPoE sessions on one router, keyed by username.

    The byte counters come from the session's own interface, not from
    /ppp/active, because /ppp/active does not have any. Asked for rx-bytes and
    tx-bytes there, RouterOS returns nothing and the reader defaulted both to
    zero -- so every PPPoE subscriber recorded 0.00MB of traffic on every
    five-minute collection since this was written. On 2026-09-08 a client with
    1.2GB through their session had nine consecutive usage rows of zero.

    That is not only a reporting gap. A data cap on PPPoE is poll-enforced --
    it has no limit-bytes-total to fall back on, as the cap work notes when it
    says PPPoE "stays poll-enforced" -- and a poll that always reads zero
    enforces nothing. A capped PPPoE package was effectively unlimited.

    RouterOS names the interface after the session: a subscriber `marksilas`
    appears as `<pppoe-marksilas>`, angle brackets and all. Matched by
    stripping those rather than by formatting a name, because the brackets are
    RouterOS's own decoration and it has not always used them.

    rx and tx stay the router's, not the subscriber's -- the same convention
    _sessions_by_user documents, and the interface counters follow it: what the
    router receives on a pppoe-in interface is what the subscriber uploaded.

    One connection for both reads. Opening a second would double this
    operator's connections to every router on a five-minute schedule to answer
    one question.
    """
    api = safe_connect_router(router)
    if api is None:
        return None

    try:
        rows = list(api.path("ppp", "active"))
    except Exception as exc:
        logger.warning("[usage] could not read PPPoE sessions on %s: %s", router, exc)
        return None

    # username -> (rx, tx), from the interface table.
    counters = {}
    try:
        for iface in api.path("interface"):
            name = str(iface.get("name") or "").strip("<>")
            if not name.startswith("pppoe-"):
                continue
            counters[name[len("pppoe-"):]] = (
                int(iface.get("rx-byte") or 0),
                int(iface.get("tx-byte") or 0),
            )
    except Exception as exc:
        # A session with no counters is left at zero rather than dropped: the
        # subscriber is still connected, and reporting them absent would have
        # the collector treat a live session as gone.
        logger.warning("[usage] could not read PPPoE counters on %s: %s", router, exc)

    sessions = {}
    for row in rows:
        name = row.get("name")
        if not name:
            continue
        rx, tx = counters.get(str(name), (0, 0))
        sessions[name] = {
            "connected": True,
            "ip_address": row.get("address"),
            "uptime": row.get("uptime"),
            "rx_bytes": rx,
            "tx_bytes": tx,
            "interface": f"<pppoe-{name}>" if str(name) in counters else None,
        }
    return sessions


def get_hotspot_sessions(router):
    """Live hotspot sessions on one router, keyed by login name."""
    return _sessions_by_user(
        router, ("ip", "hotspot", "active"), "user", "bytes-in", "bytes-out")


def get_hotspot_sessions_by_mac(router):
    """
    Live hotspot sessions on one router, keyed by the device's MAC.

    The login name is the wrong key for a hotspot. `mac-auth-mode` is
    mac-as-username, so a session is named after whichever handset opened it,
    while the collector looked sessions up by `customer.hotspot_username` --
    one MAC, fixed at the first device a subscriber ever used. Anybody online
    on a second phone, or on the address a rotating handset moved to, matched
    nothing and had their traffic recorded as zero: 85 of 347 entitled devices
    on 2026-09-13, with the data cap never firing for any of them from our
    side while the router's own limit cut them off regardless.

    Keying on the MAC removes the guess. Every device a subscriber owns is
    matched by the address it is actually using, and which subscriber that is
    comes from the device registry rather than from one field on the customer.

    Normalised, because a miss here does not fail loudly -- it silently
    attributes nothing, which is the fault this replaces.
    """
    sessions = _sessions_by_user(
        router, ("ip", "hotspot", "active"), "mac-address",
        "bytes-in", "bytes-out")
    if sessions is None:
        return None
    return {normalize_mac(name): data for name, data in sessions.items()
            if normalize_mac(name)}


def tenant_sessions(tenant_id, reader):
    """
    One operator's live sessions across all of their routers.

    Keyed by username, valued with the router the session was found on, which
    is what the usage records store. Scoped to the one operator: matching a
    subscriber against another operator's session table would attribute
    somebody else's traffic to them, and on a platform where two operators can
    both have a "john" that is not hypothetical.

    A router that cannot be read is skipped rather than treated as empty, so a
    subscriber on an unreachable router is left alone instead of being recorded
    as disconnected.
    """
    found = {}
    for router in _tenant_routers(tenant_id):
        sessions = reader(router)
        if sessions is None:
            continue
        for username, data in sessions.items():
            found.setdefault(username, (router, data))
    return found


def tenant_sessions_everywhere(tenant_id, reader):
    """
    Every live session for one operator's subscribers, keyed by username.

    tenant_sessions keeps the first router a username is found on and drops
    the rest. For PPPoE that loses nothing -- the session is exclusive. For a
    hotspot it loses a station: a subscriber has an account at each one, and
    the two sets of counters are both real traffic on the same bundle. Keeping
    only one meant somebody who used 1 GB at one station and 2 GB at another
    was measured at whichever was read first.

    Returns username -> [(router, data), ...], so the caller sums rather than
    choosing. Same per-operator scoping and same skip-on-unreadable rule as
    tenant_sessions, for the same reasons.
    """
    found = {}
    for router in _tenant_routers(tenant_id):
        sessions = reader(router)
        if sessions is None:
            continue
        for username, data in sessions.items():
            found.setdefault(username, []).append((router, data))
    return found


def get_hotspot_live_usage_any_router(customer):
    from .models import RouterDevice

    username = customer.hotspot_username
    if not username:
        return None, None
    # assigned router first
    if customer.router_id:
        r = customer.router
        data = get_hotspot_live_usage(r, username)
        if data and data.get("connected"):
            return r, data
    # fallback scan — this operator's routers only
    routers = _tenant_routers(customer.tenant_id)
    for r in routers:
        data = get_hotspot_live_usage(r, username)
        if data and data.get("connected"):
            return r, data

    return None, {"connected": False}
def unreachable_by_policy(host):
    """
    Why the platform must not dial this address, or "" if it may.

    Every other connection in this file goes to a router an administrator
    entered. The credential test does not: it dials whatever an operator typed,
    before anything is saved, which turns it into a way to ask the platform's
    own server to open connections on the caller's behalf. Most of what that
    could reach is uninteresting, but not all of it — 169.254.169.254 is the
    cloud metadata service, and loopback is every internal service the platform
    runs without authentication because it believed nothing outside could reach
    it.

    Private ranges stay allowed. Operators reach their hardware over a VPN or a
    management VLAN, and 192.168.88.1 is the address a MikroTik ships with —
    refusing those would refuse the normal case to prevent the odd one.
    """
    import ipaddress

    try:
        addr = ipaddress.ip_address(str(host).strip())
    except ValueError:
        return "That does not look like an IP address."

    if addr.is_loopback:
        return "Loopback addresses point at the platform's own server, not your router."
    if addr.is_link_local:
        return "Link-local addresses are not reachable from the platform."
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return "That address cannot belong to a router."
    return ""


def probe_credentials(host, username, password, port=8728, timeout=4):
    """
    Ask a MikroTik whether these credentials work, and who it is.

    For the form where an operator registers their own hardware. It answers the
    question they actually have — "did I type this right?" — at the moment they
    can still fix it, rather than leaving them to find out when a subscriber
    fails to be provisioned hours later.

    Never raises: every outcome is a dict the caller can show. The distinction
    that matters is `reachable` versus `authenticated`. A box that refuses the
    login is a password problem; one that never answers is a firewall, a wrong
    address, or an API service that was never enabled — and telling an operator
    to check their password when the real problem is a closed port sends them
    looking in the wrong place.

    Bounded deliberately: one host, two short timeouts. This runs inside a
    request, and the reason the router list does not probe is that N routers
    times a timeout each holds a worker for as long as that multiplies out.
    """
    refusal = unreachable_by_policy(host)
    if refusal:
        return {"reachable": False, "authenticated": False, "error": refusal,
                "identity": "", "serial": ""}

    result = {"reachable": False, "authenticated": False, "error": "",
              "identity": "", "serial": ""}

    try:
        sock = socket.create_connection((str(host), int(port)), timeout=timeout)
        sock.close()
        result["reachable"] = True
    except OSError as e:
        result["error"] = (
            f"Could not reach {host} on port {port}. Check the address, that the "
            f"router's API service is enabled, and that its firewall allows this "
            f"platform. ({e})"
        )
        return result

    try:
        api = connect(host=str(host), username=username, password=password,
                      port=int(port), timeout=timeout + 1)
    except (LibRouterosError, TrapError, MultiTrapError, FatalError, ProtocolError) as e:
        # It answered and said no. Almost always the username or password, or
        # an API user without the permissions this platform needs.
        result["error"] = f"The router refused these credentials. ({e})"
        return result
    except Exception as e:
        result["error"] = f"Could not log in to the router. ({e})"
        return result

    result["authenticated"] = True
    result["identity"] = _read_identity(api)
    result["serial"] = _read_serial(api)

    try:
        api.close()
    except Exception:
        # Nothing depends on a clean close, and failing here would turn a
        # successful test into a reported failure.
        pass

    return result


def _read_identity(api):
    """The name the operator gave the box in RouterOS. Absent is not an error."""
    try:
        for row in api.path("system", "identity"):
            return str(row.get("name", ""))
    except Exception:
        logger.debug("[router-probe] could not read identity", exc_info=True)
    return ""


def _read_serial(api):
    """
    The board serial — the only value that is the same on two rows only when
    they are the same physical machine. A CHR or an x86 install has none, which
    is normal and not worth surfacing as a problem.
    """
    try:
        for row in api.path("system", "routerboard"):
            return str(row.get("serial-number", ""))
    except Exception:
        logger.debug("[router-probe] could not read routerboard", exc_info=True)
    return ""


def safe_disconnect_pppoe(customer):
    if not customer.router or not customer.pppoe_username:
        return False

    api = safe_connect_router(customer.router)
    if not api:
        return False

    disconnect_pppoe_session(api, customer.pppoe_username)
    return True

def count_active_sessions(api):
    """
    How many clients this router is serving right now, hotspot and PPPoE.

    Returns None when either list could not be read, and never a partial sum.
    "Nobody is online" and "I could not find out" are opposite answers, and the
    dashboard this feeds shows the second as unknown rather than as a working
    site with nobody on it — see RouterDevice.active_sessions.

    Both types are counted together on purpose. An operator asking how many
    people are on at a site does not mean one or the other, and a box that
    serves both would otherwise report half its load.

    Takes an open api rather than a router, because its one caller is the
    health probe, which is already connected. Reading this on a connection of
    its own would double the sweep's connections to every box on the platform
    to answer a question the sweep is standing in front of anyway.
    """
    total = 0
    for path in (("ip", "hotspot", "active"), ("ppp", "active")):
        try:
            total += sum(1 for _ in api.path(*path))
        except Exception as exc:
            logger.debug(
                "[router] could not read /%s: %s", "/".join(path), exc)
            return None
    return total
