"""
Money that left a customer's M-Pesa and never became a voucher.

The callback is the only thing that turns a payment into access, and there
are two ways it fails a customer who has paid:

1. It never arrives. The prompt went out, Safaricom recorded the outcome, and
   the result was never posted to us -- or was posted and lost. The invoice
   stays "pending" with nothing to say whether the customer paid.
   `recover_unanswered_pushes` asks Safaricom directly (STK Push Query) and
   credits the invoice if they did.

2. It arrives and matches nothing we can act on: paid from a different number
   than the invoice, later than the lost-push window, for a different amount,
   or twice against one invoice. The receipt is stored and the customer gets
   nothing. `claim_unmatched_receipt` lets the customer present that receipt
   at the portal -- they already paste their M-Pesa SMS there -- and turns it
   into the package the money buys.

Neither path takes the customer's word for anything. (1) acts only on
Safaricom's own answer to an authenticated query; (2) acts only on a receipt
Safaricom itself sent us in a callback. A pasted SMS is a way of typing the
receipt, never evidence that a payment happened.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from billing.models import (
    Customer, Invoice, MpesaTransaction, Package, Payment, Subscription,
)
from billing.tenancy import tenant_context

logger = logging.getLogger(__name__)

# A prompt stays on the phone for about a minute and the callback normally
# follows within seconds. Asking sooner than this mostly gets "still
# processing" and races a callback that is about to land.
QUERY_AFTER = timedelta(minutes=2)

# Past this, stop asking. Daraja keeps answering for longer, but a push this
# old with no answer after a dozen queries is not going to get one, and the
# portal claim (2) still covers a customer holding a receipt.
GIVE_UP_AFTER = timedelta(minutes=30)

# Queries per run. Daraja rate-limits the query endpoint; the sweep runs every
# minute, so a backlog clears over a few runs instead of tripping the limit.
MAX_QUERIES_PER_RUN = 20

# The reference a query-credited payment carries until the receipt is known.
# The query reply has no receipt number; the CheckoutRequestID is the only
# identifier both sides share. A late callback replaces it with the receipt --
# see MpesaSTKCallbackView's already-paid branch.
QUERY_CREDIT_NOTE = "Credited from Safaricom status query: the callback never arrived"
CLAIM_NOTE = "Claimed at the portal with this receipt"


# ─────────────────────────────────────────────────────────────────────────────
# 1. The callback never came
# ─────────────────────────────────────────────────────────────────────────────

def invoices_awaiting_a_result(now=None):
    """
    Pushes we sent that have had no result of any kind.

    Pending, carrying the CheckoutRequestID Safaricom gave us, old enough that
    the callback should have come, young enough to still be worth asking about,
    and with no transaction recorded for that push -- a failed callback
    ("cancelled by user") is a result, and is not asked about again.

    A push whose reply was lost has no CheckoutRequestID and cannot be queried;
    that case is the lost-push match in the callback, and the portal claim.
    """
    now = now or timezone.now()
    answered = MpesaTransaction.objects.all_tenants().filter(
        Q(checkout_request_id=OuterRef("mpesa_checkout_request_id"))
        | Q(invoice=OuterRef("pk"))
    )
    return (
        Invoice.objects.all_tenants()
        .filter(
            payment_status="pending",
            created_at__lte=now - QUERY_AFTER,
            created_at__gte=now - GIVE_UP_AFTER,
        )
        .exclude(mpesa_checkout_request_id__isnull=True)
        .exclude(mpesa_checkout_request_id="")
        .exclude(Exists(answered))
        .select_related("tenant", "customer", "subscription")
        .order_by("created_at")
    )


def _result_code(reply):
    """ResultCode as an int, or None while there is no result yet."""
    code = (reply or {}).get("ResultCode")
    if code in (None, ""):
        return None
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def recover_unanswered_pushes(now=None, limit=MAX_QUERIES_PER_RUN, query=None):
    """
    Ask Safaricom about every push still waiting on a callback, and act on it.

    Returns a summary dict. `query` is the Daraja call, injectable for tests.
    """
    if query is None:
        from billing.mpesa_client import query_stk_status as query

    summary = {"asked": 0, "credited": 0, "failed": 0, "pending": 0, "errors": 0}

    for invoice in invoices_awaiting_a_result(now=now)[:limit]:
        checkout_id = invoice.mpesa_checkout_request_id
        summary["asked"] += 1
        try:
            with tenant_context(invoice.tenant_id):
                reply = query(checkout_id, tenant=invoice.tenant)
        except Exception as exc:
            summary["errors"] += 1
            logger.warning(
                "[mpesa-recover] status query for %s (%s) failed: %s",
                invoice.invoice_number, checkout_id, exc)
            continue

        code = _result_code(reply)
        if code is None:
            # "The transaction is being processed", a rate limit, or a reply
            # we do not understand. Not an answer -- ask again next run.
            summary["pending"] += 1
            continue

        if code == 0:
            if _credit_from_query(invoice.pk, checkout_id, reply):
                summary["credited"] += 1
            continue

        # A definite failure: cancelled, timed out, wrong PIN, no balance.
        # Recorded exactly as a failed callback would be, which is also what
        # stops this push being asked about again.
        MpesaTransaction.objects.all_tenants().create(
            tenant_id=invoice.tenant_id,
            invoice=invoice,
            amount=0,
            phone_number=getattr(invoice.customer, "phone", None),
            account_reference=invoice.invoice_number,
            checkout_request_id=checkout_id,
            merchant_request_id=(reply or {}).get("MerchantRequestID"),
            raw_payload={"stk_query": reply},
            status="failed",
            processed=True,
            error_message=str((reply or {}).get("ResultDesc") or code),
        )
        summary["failed"] += 1

    if summary["asked"]:
        logger.info("[mpesa-recover] %s", summary)
    return summary


def _credit_from_query(invoice_id, checkout_id, reply):
    """
    Settle an invoice Safaricom says was paid. True if this call settled it.

    Same lock-and-check as the callback, so a callback landing at the same
    moment cannot produce a second payment -- whichever arrives second sees
    the invoice paid and stops.
    """
    with transaction.atomic():
        invoice = (
            Invoice.objects.all_tenants()
            .select_for_update()
            .select_related("customer", "subscription")
            .get(pk=invoice_id)
        )
        if invoice.payment_status == "paid":
            return False

        with tenant_context(invoice.tenant_id):
            payment = Payment.objects.create(
                tenant_id=invoice.tenant_id,
                customer=invoice.customer,
                subscription=invoice.subscription,
                amount=invoice.total_amount,
                method="mpesa",
                reference=checkout_id[:100],
            )
        MpesaTransaction.objects.all_tenants().create(
            tenant_id=invoice.tenant_id,
            invoice=invoice,
            payment=payment,
            amount=invoice.total_amount,
            phone_number=getattr(invoice.customer, "phone", None),
            account_reference=invoice.invoice_number,
            checkout_request_id=checkout_id,
            merchant_request_id=(reply or {}).get("MerchantRequestID"),
            raw_payload={"stk_query": reply},
            status="success",
            processed=True,
            error_message=QUERY_CREDIT_NOTE,
        )

    logger.warning(
        "[mpesa-recover] Invoice %s credited from a status query: Safaricom "
        "says CheckoutRequestID %s was paid, and its callback never arrived.",
        invoice.invoice_number, checkout_id,
    )
    return True


# ─────────────────────────────────────────────────────────────────────────────
# 2. The callback came and matched nothing
# ─────────────────────────────────────────────────────────────────────────────

class ClaimRefused(Exception):
    """A real unclaimed receipt that cannot be turned into a package on its
    own. The message is for the customer."""


def unclaimed_receipt(code, tenant):
    """
    A receipt Safaricom sent us for money that bought nothing, or None.

    A receipt only exists once the customer has been debited -- Safaricom
    omits it from every unsuccessful callback -- so its presence is the
    evidence, whatever our own status column ended up saying ("Invoice not
    found", "Amount mismatch", "already paid").
    """
    if not code or tenant is None:
        return None
    return (
        MpesaTransaction.objects.all_tenants()
        .filter(tenant=tenant, mpesa_receipt__iexact=code.strip(),
                payment__isnull=True, amount__gt=0)
        .first()
    )


def _invoice_to_settle(tx):
    """The unpaid invoice this money was most likely meant for, or None."""
    phone = (tx.phone_number or "").strip()
    candidates = Invoice.objects.all_tenants().filter(
        tenant_id=tx.tenant_id, total_amount=tx.amount,
    ).exclude(payment_status="paid")

    if tx.invoice_id:
        mine = candidates.filter(pk=tx.invoice_id).first()
        if mine:
            return mine
    if phone:
        return (candidates.filter(customer__phone=phone)
                .select_related("customer", "subscription")
                .order_by("-created_at").first())
    return None


def _package_for(tx):
    """The one hotspot package this amount buys, or None if not exactly one."""
    packages = list(
        Package.objects.all_tenants().filter(
            tenant_id=tx.tenant_id, is_hotspot=True, is_archived=False,
            price=Decimal(str(tx.amount)),
        )[:2]
    )
    return packages[0] if len(packages) == 1 else None


def claim_unmatched_receipt(code, tenant):
    """
    Turn an unclaimed receipt into the package it paid for.

    Returns the Subscription now paid for by it, or None if `code` is not an
    unclaimed receipt of this operator's. Raises ClaimRefused when it is one
    but the package cannot be decided without a person -- several packages at
    that price and no unpaid invoice to say which.

    Settles, in order of preference:
      * the unpaid invoice the callback was for, if it had one;
      * the newest unpaid invoice raised for the paying number at that amount
        -- the purchase the customer was actually making;
      * otherwise a new subscription to the one hotspot package at that price,
        for the paying number's customer record (created if there is none).
    """
    tx = unclaimed_receipt(code, tenant)
    if tx is None:
        return None

    with transaction.atomic(), tenant_context(tenant):
        tx = (MpesaTransaction.objects.all_tenants()
              .select_for_update().get(pk=tx.pk))
        if tx.payment_id:
            # Claimed a moment ago by another request.
            return tx.payment.subscription

        invoice = _invoice_to_settle(tx)
        if invoice is not None:
            invoice = (Invoice.objects.all_tenants().select_for_update()
                       .select_related("customer", "subscription")
                       .get(pk=invoice.pk))
        if invoice is not None and invoice.payment_status != "paid":
            customer, subscription = invoice.customer, invoice.subscription
        else:
            package = _package_for(tx)
            if package is None:
                logger.warning(
                    "[mpesa-claim] receipt %s (%s, %s) is unclaimed but no "
                    "single hotspot package costs that much — needs a person.",
                    tx.mpesa_receipt, tx.phone_number, tx.amount)
                raise ClaimRefused(
                    "We found your payment but could not tell which package "
                    "it was for. Please contact your provider with this "
                    "M-Pesa code.")
            phone = (tx.phone_number or "").strip()
            customer = (Customer.objects.all_tenants()
                        .filter(tenant=tenant, phone=phone).first()
                        if phone else None)
            if customer is None:
                customer = Customer.objects.create(
                    tenant=tenant, phone=phone or "",
                    full_name=f"Hotspot {phone[-4:]}" if phone else "Hotspot",
                    connection_type="hotspot",
                )
            subscription = Subscription.objects.create(
                tenant=tenant, customer=customer, package=package)

        payment = Payment.objects.create(
            tenant=tenant,
            customer=customer,
            subscription=subscription,
            amount=tx.amount,
            method="mpesa",
            reference=tx.mpesa_receipt,
        )

        tx.payment = payment
        tx.invoice = subscription.invoice
        tx.status = "success"
        tx.processed = True
        tx.error_message = (
            f"{tx.error_message} — {CLAIM_NOTE}" if tx.error_message
            else CLAIM_NOTE)[:2000]
        tx.save(update_fields=[
            "payment", "invoice", "status", "processed", "error_message"])

    logger.warning(
        "[mpesa-claim] receipt %s (%s, KES %s) claimed at the portal: "
        "subscription %s on %r.",
        tx.mpesa_receipt, tx.phone_number, tx.amount,
        subscription.pk, subscription.package.name,
    )
    return subscription
