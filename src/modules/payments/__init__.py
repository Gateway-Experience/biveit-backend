# The payments module -- what users buy from us, through the payment provider (Polar, merchant of record): plans
# (monthly / yearly: hosting + the agent), the one-time purchase (just the code), and domains (one yearly
# subscription each). It starts purchases (checkouts, each recorded as a payment.checkout_created event), takes in
# the provider's webhooks into our own copy of what's been bought (subscriptions -- recurring, and lifetime for the
# one-time purchase), and answers what a user may do with a project because of it (access).
#
# The provider is the source of truth; our rows follow it through webhooks (each re-fetches the object). Polar has two
# worlds, live and the sandbox (test cards): everyone pays on the server's default one, except admins who switch
# their own payments to the sandbox; each purchase stays in the world it was made in (constants.Provider). An admin
# can also set a project's plan by hand (services/subscriptions: provider ADMIN rows, which count like bought ones).
# Two ways to pay: USD by card at Polar, and VND by bank transfer (SePay), where nobody else holds the purchase: we
# keep what was asked and what came in, and work it out from those (services/sepay_purchases).
# What we sell and for how much: constants.py. The business rules: docs/launchflow.txt.
# Callers import THIS package (`from src.modules import payments`), not the files.

from src.modules.payments.constants import (
    ARE_PRICES_CHARGED,
    BANKS,
    DOMAIN_DISCOUNT_TERMS,
    DOMAIN_PRICE_POINTS,
    GRACE_DAYS,
    PLANS,
    POLAR_PROVIDERS,
    SANDBOX_PROVIDERS,
    SEPAY_PROVIDERS,
    VIETNAM_TIMEZONE,
    Billing,
    Currency,
    PaymentEvent,
    Plan,
    Product,
    Provider,
    ProviderObject,
    SubscriptionStatus,
    TargetType,
)
from src.modules.payments.repositories.bank_accounts import get_all as get_bank_accounts
from src.modules.payments.repositories.bank_transactions import find_unmatched as find_unmatched_transfers
from src.modules.payments.repositories.subscriptions import find as find_subscriptions
from src.modules.payments.repositories.subscriptions import find_by_targets as find_subscriptions_by_targets
from src.modules.payments.services.access import get_grace_end, get_project_access, is_in_grace, is_running, to_access
from src.modules.payments.services.bank_accounts import UnknownBankAccount, activate_bank_account, add_bank_account
from src.modules.payments.services.catalog import describe_product, get_domain_prices, get_plans, to_domain_offer
from src.modules.payments.services.checkouts import (
    change_plan,
    create_domain_checkout,
    create_plan_checkout,
    get_billing_portal_url,
    get_payment_provider,
    get_recorded_checkout,
    is_sandbox,
)
from src.modules.payments.services.payment_requests import (
    NoBankAccount,
    find_renewable_plan,
    get_transfer,
    request_plan_payment,
)
from src.modules.payments.services.polar import ProviderError
from src.modules.payments.services.polar_purchases import catch_up_purchases
from src.modules.payments.services.purchases import InvalidSignature
from src.modules.payments.services.sepay_purchases import (
    TransferNotUnmatched,
    UnknownPaymentRequest,
    assign_transfer,
    catch_up_transfers,
)
from src.modules.payments.services.subscriptions import (
    InvalidPlanPeriod,
    NoPlan,
    PlanExists,
    PlanNotEditable,
    create_admin_plan,
    delete_project_plan,
    find_payments,
    get_project_plan,
    get_purchase_terms,
    refund_latest_payment,
    revoke_subscription,
    update_admin_plan,
)
from src.modules.payments.services.webhooks import handle_webhook

__all__ = [
    "ARE_PRICES_CHARGED",
    "BANKS",
    "DOMAIN_DISCOUNT_TERMS",
    "DOMAIN_PRICE_POINTS",
    "GRACE_DAYS",
    "PLANS",
    "POLAR_PROVIDERS",
    "SANDBOX_PROVIDERS",
    "SEPAY_PROVIDERS",
    "VIETNAM_TIMEZONE",
    "Billing",
    "Currency",
    "InvalidPlanPeriod",
    "InvalidSignature",
    "NoBankAccount",
    "NoPlan",
    "PaymentEvent",
    "Plan",
    "PlanExists",
    "PlanNotEditable",
    "Product",
    "Provider",
    "ProviderError",
    "ProviderObject",
    "SubscriptionStatus",
    "TargetType",
    "TransferNotUnmatched",
    "UnknownBankAccount",
    "UnknownPaymentRequest",
    "activate_bank_account",
    "add_bank_account",
    "assign_transfer",
    "catch_up_purchases",
    "catch_up_transfers",
    "change_plan",
    "create_admin_plan",
    "create_domain_checkout",
    "create_plan_checkout",
    "delete_project_plan",
    "describe_product",
    "find_payments",
    "find_renewable_plan",
    "find_subscriptions",
    "find_subscriptions_by_targets",
    "find_unmatched_transfers",
    "get_bank_accounts",
    "get_billing_portal_url",
    "get_domain_prices",
    "get_grace_end",
    "get_payment_provider",
    "get_plans",
    "get_project_access",
    "get_project_plan",
    "get_purchase_terms",
    "get_recorded_checkout",
    "get_transfer",
    "handle_webhook",
    "is_in_grace",
    "is_running",
    "is_sandbox",
    "refund_latest_payment",
    "request_plan_payment",
    "revoke_subscription",
    "to_access",
    "to_domain_offer",
    "update_admin_plan",
]
