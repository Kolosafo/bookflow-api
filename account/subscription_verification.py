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


def verify_revenuecat(user_id, *, env=None, fetch=get_json, now=None):
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    # The v1 customer GET accepts the project's public iOS SDK key. Its store
    # records are provider-verified; secret-only subscriber attributes are unused.
    # Keep the old environment name as a compatibility fallback.
    api_key = env.get("REVENUECAT_API_KEY") or env.get("REVENUECAT_SECRET_API_KEY", "")
    if not api_key or api_key.startswith(("goog_", "test_")):
        raise VerificationError("Subscription verification is temporarily unavailable.", 503)
    # The authenticated backend ID is also supplied to Purchases.logIn by the app.
    # Neither a client customerInfo nor a caller-supplied RevenueCat ID is accepted.
    payload = fetch("https://api.revenuecat.com/v1/subscribers/" + quote(str(user_id), safe=""), api_key)
    subscriber = payload.get("subscriber")
    if not isinstance(subscriber, dict):
        raise VerificationError("The payment provider returned an invalid customer.", 503)
    entitlements = subscriber.get("entitlements") or {}
    subscriptions = subscriber.get("subscriptions") or {}
    entitlement_plans = mapping_from_env(env, "REVENUECAT_ENTITLEMENT_PLANS", DEFAULT_ENTITLEMENTS)
    product_plans = mapping_from_env(env, "REVENUECAT_PRODUCT_PLANS")
    verified = []
    for identifier, entitlement in entitlements.items():
        if not isinstance(entitlement, dict):
            continue
        product_id = entitlement.get("product_identifier")
        subscription = subscriptions.get(product_id)
        if not isinstance(subscription, dict) or subscription.get("store") != "app_store":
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
        if purchased_at > now + timedelta(minutes=5):
            continue
        verified.append(VerifiedSubscription(
            provider="revenuecat", customer_id=str(user_id), plan=plan,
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
