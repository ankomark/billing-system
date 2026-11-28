import base64
import logging
import requests
from datetime import datetime

from django.conf import settings

from billing.config import get_setting

logger = logging.getLogger(__name__)

# Credentials every operator must supply before they can take payments. Each is
# theirs alone — this is what makes subscriber money settle into their own till
# rather than the platform's.
REQUIRED_MPESA_KEYS = (
    "MPESA_CONSUMER_KEY",
    "MPESA_CONSUMER_SECRET",
    "MPESA_SHORTCODE",
    "MPESA_PASSKEY",
)


class PaymentsNotConfigured(Exception):
    """
    The operator has not finished M-Pesa onboarding.

    Distinct from a transient Daraja failure: this is waiting on a human to
    obtain credentials from Safaricom, so callers should surface it to the
    operator rather than retry.
    """


# =====================================================
# CONFIGURATION
# =====================================================

def missing_mpesa_keys(tenant=None):
    """Which required credentials this operator still lacks."""
    return [k for k in REQUIRED_MPESA_KEYS if not get_setting(k, tenant=tenant)]


def payments_configured(tenant=None) -> bool:
    return not missing_mpesa_keys(tenant=tenant)


def callback_url_for(tenant=None) -> str:
    """
    Where Safaricom should post this operator's results.

    Prefers an explicit MPESA_CALLBACK_URL if the operator set one — some
    deployments sit behind a bespoke gateway. Otherwise derives a per-operator
    URL carrying their public token, so the callback loads the right
    credentials without having to infer the operator from the payload.
    """
    explicit = get_setting("MPESA_CALLBACK_URL", tenant=tenant)
    if explicit:
        return explicit

    base = (getattr(settings, "PLATFORM_BASE_URL", "") or "").rstrip("/")
    token = getattr(tenant, "public_token", None)
    if not base or not token:
        raise PaymentsNotConfigured(
            "No M-Pesa callback URL. Set MPESA_CALLBACK_URL for this operator, "
            "or set PLATFORM_BASE_URL so a per-operator callback can be derived."
        )
    return f"{base}/api/mpesa/callback/{token}/"


def _require_configured(tenant):
    missing = missing_mpesa_keys(tenant=tenant)
    if missing:
        name = getattr(tenant, "name", "this operator")
        raise PaymentsNotConfigured(
            f"M-Pesa is not configured for {name}. Missing: {', '.join(missing)}."
        )


# =====================================================
# ACCESS TOKEN
# =====================================================

def get_mpesa_access_token(tenant=None):
    """
    Fetch OAuth token using this operator's Consumer Key + Secret.
    """
    env = get_setting("MPESA_ENV", "sandbox", tenant=tenant)
    consumer_key = get_setting("MPESA_CONSUMER_KEY", tenant=tenant)
    consumer_secret = get_setting("MPESA_CONSUMER_SECRET", tenant=tenant)

    if not consumer_key or not consumer_secret:
        raise PaymentsNotConfigured(
            "Missing M-Pesa Consumer Key or Consumer Secret for this operator"
        )

    url = (
        "https://api.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials"
        if env == "production"
        else "https://sandbox.safaricom.co.ke/oauth/v1/generate?grant_type=client_credentials"
    )

    response = requests.get(url, auth=(consumer_key, consumer_secret), timeout=15)
    response.raise_for_status()

    return response.json()["access_token"]


# =====================================================
# PASSWORD GENERATION
# =====================================================

def shortcode_config(tenant=None):
    """
    How this operator takes money, and the two numbers that follow from it.

    A PayBill and a Buy Goods till are different products on Daraja, and an
    STK push has to say which. This assumed PayBill for everyone:

        "TransactionType": "CustomerPayBillOnline"

    Pushed against a till, Safaricom accepts the request — ResponseCode 0,
    "Request accepted for processing" — and then fails it a second later with
    ResultCode 2029, "Failed due to an unresolved reason type", delivering no
    prompt to the customer's phone. Nothing in that says which field was
    wrong. Diagnosed the slow way on a real till.

    The two numbers differ as well. A PayBill uses one number for both the
    account being billed and the party being paid. Buy Goods separates them:
    the **store number** identifies the merchant and signs the password, and
    the **till number** is what the money goes to. They are often the same
    value, which is why defaulting the store to the till is safe — and why
    getting it wrong is invisible until an operator has genuinely distinct
    numbers.
    """
    kind = (get_setting("MPESA_SHORTCODE_TYPE", "paybill", tenant=tenant) or
            "paybill").strip().lower()
    till = (get_setting("MPESA_SHORTCODE", "174379", tenant=tenant) or "").strip()

    if kind == "till":
        store = (get_setting("MPESA_STORE_NUMBER", "", tenant=tenant) or "").strip()
        return {
            "transaction_type": "CustomerBuyGoodsOnline",
            # Signs the password and identifies the merchant. Most tills are
            # issued with the store number equal to the till number.
            "business_shortcode": store or till,
            # Where the money actually lands.
            "party_b": till,
        }

    return {
        "transaction_type": "CustomerPayBillOnline",
        "business_shortcode": till,
        "party_b": till,
    }


def generate_password(tenant=None):
    """
    Base64 password for STK Push, from this operator's shortcode and passkey.

    Signed with the *business* shortcode, which for a Buy Goods till is the
    store number rather than the till. Signing with the till instead produces
    a password Safaricom rejects without saying why.
    """
    shortcode = shortcode_config(tenant=tenant)["business_shortcode"]
    passkey = get_setting("MPESA_PASSKEY", tenant=tenant)

    if not passkey:
        raise PaymentsNotConfigured("Missing MPESA_PASSKEY for this operator")

    timestamp = datetime.now().strftime("%Y%m%d%H%M%S")
    data = f"{shortcode}{passkey}{timestamp}"

    encoded = base64.b64encode(data.encode()).decode()
    return encoded, timestamp


# =====================================================
# STK PUSH
# =====================================================

def initiate_stk_push(
    phone_number,
    amount,
    account_reference,
    description="WiFi Payment",
    tenant=None,
):
    """
    Initiate an STK Push against one operator's shortcode.

    Every credential is read for `tenant` (or the tenant in context), so the
    charge appears on that operator's till and settles to their account.
    """
    _require_configured(tenant)

    access_token = get_mpesa_access_token(tenant=tenant)
    password, timestamp = generate_password(tenant=tenant)

    env = get_setting("MPESA_ENV", "sandbox", tenant=tenant)
    shortcode = shortcode_config(tenant=tenant)
    callback_url = callback_url_for(tenant=tenant)

    url = (
        "https://api.safaricom.co.ke/mpesa/stkpush/v1/processrequest"
        if env == "production"
        else "https://sandbox.safaricom.co.ke/mpesa/stkpush/v1/processrequest"
    )

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    payload = {
        "BusinessShortCode": shortcode["business_shortcode"],
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": shortcode["transaction_type"],
        "Amount": int(amount),
        "PartyA": phone_number,
        "PartyB": shortcode["party_b"],
        "PhoneNumber": phone_number,
        "CallBackURL": callback_url,
        "AccountReference": account_reference,
        "TransactionDesc": description,
    }

    logger.info(
        "[mpesa] STK push %s to %s via %s (shortcode %s, party_b %s)",
        account_reference, phone_number, shortcode["transaction_type"],
        shortcode["business_shortcode"], shortcode["party_b"],
    )

    response = requests.post(url, json=payload, headers=headers, timeout=20)
    response.raise_for_status()

    return response.json()


# =====================================================
# STK STATUS QUERY
# =====================================================

# Daraja's answer while the customer is still looking at the prompt. Not a
# result: the caller asks again later.
STILL_PROCESSING = "500.001.1001"


def query_stk_status(checkout_request_id, tenant=None):
    """
    Ask Safaricom how one STK push ended.

    The callback is the normal way to learn this, and it does not always come.
    When it does not, the invoice sits "pending" with nobody told whether the
    customer paid. This is the same answer, fetched instead of waited for.

    Returns the parsed body whatever the HTTP status, because Daraja reports
    "still processing" as a 500 carrying JSON, and that is an answer, not a
    failure. Raises only when there is no JSON to read.

    The reply carries a ResultCode and ResultDesc. It does NOT carry the
    receipt number or the amount — only the callback does.
    """
    _require_configured(tenant)

    access_token = get_mpesa_access_token(tenant=tenant)
    password, timestamp = generate_password(tenant=tenant)
    env = get_setting("MPESA_ENV", "sandbox", tenant=tenant)
    shortcode = shortcode_config(tenant=tenant)

    url = (
        "https://api.safaricom.co.ke/mpesa/stkpushquery/v1/query"
        if env == "production"
        else "https://sandbox.safaricom.co.ke/mpesa/stkpushquery/v1/query"
    )
    payload = {
        "BusinessShortCode": shortcode["business_shortcode"],
        "Password": password,
        "Timestamp": timestamp,
        "CheckoutRequestID": checkout_request_id,
    }
    response = requests.post(
        url, json=payload,
        headers={"Authorization": f"Bearer {access_token}",
                 "Content-Type": "application/json"},
        timeout=20,
    )
    try:
        return response.json()
    except ValueError:
        response.raise_for_status()
        raise
