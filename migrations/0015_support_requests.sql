-- support_requests: what people send through the Contact us form. Anyone can write in, signed in or not, so `email` is
-- simply the address they asked us to reply to -- it proves nothing about who they are. user_id is who was signed in
-- when they sent it, if anyone (a hint for us, nothing more).
-- answered_at/answered_by say an admin has dealt with it (we reply from our own mailbox); NULL means it's still open.
-- ip_address is only there for the per-address hourly limit (services/support_requests).
CREATE TABLE IF NOT EXISTS support_requests
(
    id          BIGSERIAL PRIMARY KEY,
    email       varchar(255) NOT NULL,
    message     text         NOT NULL,
    user_id     BIGINT       REFERENCES users (id),
    ip_address  varchar(45)  NOT NULL,
    answered_by BIGINT       REFERENCES users (id),
    answered_at TIMESTAMPTZ,
    created_at  TIMESTAMPTZ  NOT NULL DEFAULT now()
);

-- The hourly limits count recent rows.
CREATE INDEX IF NOT EXISTS idx_support_requests_created ON support_requests (created_at);
