-- Paying by bank transfer (SePay, modules/payments). SePay only tells us what reached our bank account: what it was
-- meant to pay for is ours to know, so both halves are kept here, and what's been bought is DERIVED from them
-- (services/sepay_purchases) into `subscriptions`. Neither has a status: a request is open, partly paid or paid by
-- what came in for it, and it never expires (nobody can stop an old QR from being paid).

-- Our bank accounts, added and switched on the admin page. New QRs are for the active one (one at a time). Never deleted,
-- and never turned into another account: a QR already out there still means the one it was made for. Each has to be
-- linked in SePay, and stay so for a while after switching away from it.
CREATE TABLE IF NOT EXISTS bank_accounts
(
    id             BIGSERIAL PRIMARY KEY,
    bank           varchar(32)  NOT NULL,            -- constants.BANKS
    account_number varchar(32)  NOT NULL,
    holder         varchar(100) NOT NULL,            -- as the bank writes it; the buyer sees it
    is_active      boolean      NOT NULL DEFAULT false,
    added_by       BIGINT       REFERENCES users (id),
    created_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (bank, account_number)
);

-- What we asked someone to pay, one row per payment (a plan's every period is its own). `code` goes in the transfer's
-- message, and is how a transfer finds its request. `purchase_ref`: which purchase it pays for, named after the first
-- request's code -- its own for a first payment, the first one's for a renewal. It's subscriptions.provider_ref.
CREATE TABLE IF NOT EXISTS payment_requests
(
    id               BIGSERIAL PRIMARY KEY,
    provider         varchar(32) NOT NULL,           -- sepay | sepay_sandbox
    code             varchar(16) NOT NULL UNIQUE,
    purchase_ref     varchar(16) NOT NULL,
    user_id          BIGINT      NOT NULL REFERENCES users (id),
    target_type      varchar(32) NOT NULL,           -- PROJECT
    target_id        BIGINT      NOT NULL,
    product          varchar(16) NOT NULL,           -- plan | one_time
    plan             varchar(16) NOT NULL,           -- ai_design | specialist | monthly | yearly
    amount           BIGINT      NOT NULL,           -- in VND
    regular_amount   BIGINT,                         -- the price outside the sale it was sold in
    bank_account_id  BIGINT      REFERENCES bank_accounts (id), -- which account it asked to pay to; NULL: a test one's
                                                     -- made-up account (constants.SANDBOX_BANK_ACCOUNT)
    terms_version    varchar(64),                    -- the Terms the buyer agreed to
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_payment_requests_purchase ON payment_requests (purchase_ref);
CREATE INDEX IF NOT EXISTS idx_payment_requests_target ON payment_requests (target_type, target_id, created_at);
CREATE INDEX IF NOT EXISTS idx_payment_requests_created ON payment_requests (created_at);

-- Money that came in, as SePay's API reports it. NOT every transfer: the account also gets ones that have nothing to
-- do with us, and those are nobody's business -- only one with a request's code, or for exactly what an unpaid request
-- still asks (most likely its code got lost), is kept.
CREATE TABLE IF NOT EXISTS bank_transactions
(
    id                 BIGSERIAL PRIMARY KEY,
    provider           varchar(32)  NOT NULL,        -- sepay | sepay_sandbox
    provider_ref       varchar(64)  NOT NULL,        -- the API's id for it (the webhook's is another one)
    amount             BIGINT       NOT NULL,        -- in VND
    content            text         NOT NULL,        -- the transfer's message, as the bank shows it
    code               varchar(16),                  -- the request's code found in it; NULL when there's none
    transferred_at     TIMESTAMPTZ  NOT NULL,
    raw                jsonb        NOT NULL DEFAULT '{}',
    -- An admin said which request it pays, as its code was missing or wrong. Wins over `code`.
    payment_request_id BIGINT       REFERENCES payment_requests (id),
    assigned_by        BIGINT       REFERENCES users (id),
    created_at         TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (provider, provider_ref)
);

CREATE INDEX IF NOT EXISTS idx_bank_transactions_code ON bank_transactions (code);
CREATE INDEX IF NOT EXISTS idx_bank_transactions_request ON bank_transactions (payment_request_id);
