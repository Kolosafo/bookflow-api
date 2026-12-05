"""Verify subscription access with the payment provider, never with client receipts.

RevenueCat v1: https://www.revenuecat.com/docs/api-v1/customers
Paystack: https://paystack.com/docs/api/transaction/#verify
This module deliberately has no Django or third-party dependencies.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

PLANS = {"basic": 1, "premium": 2, "scholar": 3}
DEFAULT_ENTITLEMENTS = {
    "basic": "basic", "bookflowbasic": "basic",
    "premium": "premium", "bookflowpremium": "premium",
    "scholar": "scholar", "bookflowscholar": "scholar",
}


class VerificationError(Exception):
    def __init__(self, message, status=402):
        super().__init__(message)
        self.status = status


def parse_date(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Timezone required")
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        raise VerificationError("The payment provider returned an invalid date.", 503)


@dataclass(frozen=True)
class VerifiedSubscription:
    provider: str
    customer_id: str
    plan: str
    product_id: str
    transaction_id: str
    purchased_at: datetime
    expires_at: datetime
    amount: float = 0
    is_sandbox: bool = False

    @property
    def reference(self):
        # Stable for a billing period. User scoping prevents a shared restore token
        # from ever updating another BookFlow account's payment row.
        period = "|".join((self.provider, self.customer_id, self.product_id,
                           self.transaction_id, self.purchased_at.isoformat()))
        return self.provider + ":" + sha256(period.encode()).hexdigest()

    def audit_data(self):
        return {
            "provider": self.provider, "customer_id": self.customer_id,
            "plan": self.plan, "product_id": self.product_id,
            "transaction_id": self.transaction_id,
            "purchased_at": self.purchased_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "is_sandbox": self.is_sandbox,
        }


def get_json(url, api_key):
    try:
        request = Request(url, headers={"Authorization": "Bearer " + api_key,
                                       "Accept": "application/json"})
        with urlopen(request, timeout=12) as response:
            payload = json.load(response)
        if not isinstance(payload, dict):
            raise ValueError("Invalid response")
        return payload
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        # Do not log provider response bodies or Authorization headers.
        raise VerificationError("We could not verify your purchase. Please try restoring it shortly.", 503)


def mapping_from_env(env, name, default=None):
    try:
        mapping = json.loads(env.get(name, "{}"))
        if not isinstance(mapping, dict) or any(plan not in PLANS for plan in mapping.values()):
            raise ValueError()
        return {**(default or {}), **{str(key).casefold(): value for key, value in mapping.items()}}
    except (ValueError, TypeError):
        raise VerificationError("Subscription verification is not configured correctly.", 503)


def google_product_identifier(product_id, entitlement, subscription):
    """Normalize only provider-returned subscription/base-plan identifiers.

    RevenueCat v1 joins entitlements to subscriptions by product_identifier.
    Its Android SDK then appends the separate product_plan_identifier to expose
    the store product ID. Never join by a caller's product ID or a prefix.
    """
    plans = [record.get("product_plan_identifier") for record in (entitlement, subscription)]
    if any(value is not None and (not isinstance(value, str) or not value
                                 or value != value.strip() or ":" in value) for value in plans):
        return None
    plans = {value for value in plans if value is not None}
    if len(plans) > 1:
        return None
    base_plan = next(iter(plans), None)
    # Accept an exact compound provider ID too, but never append a second or
    # contradictory plan suffix. Legacy products can omit the base plan.
    if ":" in product_id:
        product, _, suffix = product_id.partition(":")
        if not product or not suffix or ":" in suffix or (base_plan and suffix != base_plan):
            return None
        return product_id
    return product_id + ":" + base_plan if base_plan else product_id


def verify_revenuecat(user_id, *, expected_store="app_store", env=None, fetch=get_json, now=None):
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    if expected_store not in ("app_store", "play_store"):
        raise VerificationError("This subscription store is not supported.", 400)
    # v1 customer GET accepts a store's public SDK key; secret-only subscriber
    # attributes are unused. Never fall back to the iOS key for Google requests.
    if expected_store == "play_store":
        api_key = env.get("REVENUECAT_GOOGLE_API_KEY", "")
        wrong_prefixes = ("appl_", "test_")
    else:
        api_key = env.get("REVENUECAT_API_KEY") or env.get("REVENUECAT_SECRET_API_KEY", "")
        wrong_prefixes = ("goog_", "test_")
    if not api_key or api_key.startswith(wrong_prefixes):
        raise VerificationError("Subscription verification is temporarily unavailable.", 503)
    # The authenticated backend ID is also supplied to Purchases.logIn by the app.
    # Neither a client customerInfo nor a caller-supplied RevenueCat ID is accepted.
    payload = fetch("https://api.revenuecat.com/v1/subscribers/" + quote(str(user_id), safe=""), api_key)
    subscriber = payload.get("subscriber") if isinstance(payload, dict) else None
    if not isinstance(subscriber, dict):
        raise VerificationError("The payment provider returned an invalid customer.", 503)
    entitlements = subscriber.get("entitlements") or {}
    subscriptions = subscriber.get("subscriptions") or {}
    if not isinstance(entitlements, dict) or not isinstance(subscriptions, dict):
        raise VerificationError("The payment provider returned an invalid customer.", 503)
    entitlement_plans = mapping_from_env(env, "REVENUECAT_ENTITLEMENT_PLANS", DEFAULT_ENTITLEMENTS)
    product_plans = mapping_from_env(env, "REVENUECAT_PRODUCT_PLANS")
    verified = []
    for identifier, entitlement in entitlements.items():
        if not isinstance(entitlement, dict):
            continue
        product_id = entitlement.get("product_identifier")
        if not isinstance(product_id, str) or not product_id:
            continue
        subscription = subscriptions.get(product_id)
        if not isinstance(subscription, dict) or subscription.get("store") != expected_store:
            continue
        if expected_store == "play_store":
            product_id = google_product_identifier(product_id, entitlement, subscription)
            if product_id is None:
                continue
        plan = entitlement_plans.get(str(identifier).casefold())
        product_plan = product_plans.get(str(product_id).casefold())
        if plan and product_plan and plan != product_plan:
            continue
        plan = plan or product_plan
        if plan not in PLANS or subscription.get("refunded_at"):
            continue
        # BookFlow sells recurring plans. Do not interpret a null/lifetime expiry
        # or an unconfigured promotional entitlement as a monthly membership.
        expiry_dates = [parse_date(value) for value in (
            subscription.get("expires_date"), subscription.get("grace_period_expires_date"),
        ) if value]
        entitlement_dates = [parse_date(value) for value in (
            entitlement.get("expires_date"), entitlement.get("grace_period_expires_date"),
        ) if value]
        if not expiry_dates or not entitlement_dates:
            continue
        expires_at = min(max(expiry_dates), max(entitlement_dates))
        if expires_at <= now:
            continue
        purchased_at = parse_date(subscription.get("purchase_date"))
        if purchased_at > now + timedelta(minutes=5) or purchased_at >= expires_at:
            continue
        verified.append(VerifiedSubscription(
            provider="revenuecat_google" if expected_store == "play_store" else "revenuecat",
            customer_id=str(user_id), plan=plan,
            product_id=str(product_id),
            transaction_id=str(subscription.get("store_transaction_id") or purchased_at.isoformat()),
            purchased_at=purchased_at, expires_at=expires_at,
            is_sandbox=bool(subscription.get("is_sandbox")),
        ))
    if not verified:
        raise VerificationError("No active BookFlow subscription was found for this account.")
    return max(verified, key=lambda item: (PLANS[item.plan], item.expires_at))


def verify_paystack(user_id, user_email, reference, pricing, *, env=None, fetch=get_json, now=None):
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    secret = env.get("PAYSTACK_SECRET_KEY", "")
    if not secret:
        raise VerificationError("Payment verification is temporarily unavailable.", 503)
    if not isinstance(reference, str) or not reference or len(reference) > 200:
        raise VerificationError("A valid payment reference is required.", 400)
    response = fetch("https://api.paystack.co/transaction/verify/" + quote(reference, safe=""), secret)
    payment = response.get("data") or {}
    if response.get("status") is not True or payment.get("status") != "success" or payment.get("reference") != reference:
        raise VerificationError("This payment has not been confirmed.")
    customer = payment.get("customer") or {}
    if not user_email or str(customer.get("email", "")).casefold() != str(user_email).casefold():
        raise VerificationError("This payment belongs to a different account.", 403)
    if payment.get("currency") != "USD":
        raise VerificationError("This payment currency does not match the selected plan.")
    amount = payment.get("amount")
    if not isinstance(amount, int) or isinstance(amount, bool):
        raise VerificationError("The payment provider returned an invalid amount.", 503)
    # Plan comes from the amount and trusted server pricing, never the client type.
    matches = [plan for plan in pricing if plan.get("id") in PLANS
               and plan.get("currencyType") == "USD"
               and int(round(float(plan["price"]) * 100)) == amount]
    if len(matches) != 1:
        raise VerificationError("This payment amount does not match an available plan.")
    purchased_at = parse_date(payment.get("paid_at") or payment.get("paidAt"))
    if purchased_at > now + timedelta(minutes=5) or purchased_at + timedelta(days=30) <= now:
        raise VerificationError("This payment is outside its membership period.")
    plan = matches[0]
    return VerifiedSubscription(
        provider="paystack", customer_id=str(user_id), plan=plan["id"],
        product_id=str(plan.get("packageAppleId") or plan["id"]),
        transaction_id=str(payment.get("id") or reference),
        purchased_at=purchased_at, expires_at=purchased_at + timedelta(days=30),
        amount=amount / 100,
    )
