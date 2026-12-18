-- Schema for the mock bank used by the banking-agent demo.
-- All data is fake. Loaded by Postgres on first start (docker-entrypoint-initdb.d)
-- and by the test suite into a throwaway database.

CREATE TABLE branches (
    branch_id   text PRIMARY KEY,
    name        text NOT NULL,
    street      text NOT NULL,
    city        text NOT NULL,
    state       text NOT NULL,
    postal_code text NOT NULL,
    phone       text NOT NULL,
    hours       text NOT NULL,
    services    text[] NOT NULL DEFAULT '{}',
    has_atm     boolean NOT NULL DEFAULT true
);

CREATE TABLE customers (
    customer_id    text PRIMARY KEY,
    full_name      text NOT NULL,
    email          text NOT NULL,
    phone          text NOT NULL,
    date_of_birth  date NOT NULL,
    ssn            text NOT NULL,
    street         text NOT NULL,
    city           text NOT NULL,
    state          text NOT NULL,
    postal_code    text NOT NULL,
    home_branch_id text NOT NULL REFERENCES branches (branch_id),
    customer_since date NOT NULL
);

CREATE TABLE accounts (
    account_id        text PRIMARY KEY,
    customer_id       text NOT NULL REFERENCES customers (customer_id),
    account_type      text NOT NULL CHECK (account_type IN ('checking', 'savings', 'credit_card')),
    nickname          text NOT NULL,
    account_number    text NOT NULL UNIQUE,
    routing_number    text,
    currency          text NOT NULL DEFAULT 'USD',
    current_balance   numeric(12, 2) NOT NULL,
    available_balance numeric(12, 2) NOT NULL,
    credit_limit      numeric(12, 2),
    interest_rate     numeric(5, 2),
    status            text NOT NULL CHECK (status IN ('open', 'frozen', 'closed')),
    opened_on         date NOT NULL
);
CREATE INDEX accounts_customer_idx ON accounts (customer_id);

-- Amounts are signed from the customer's point of view: negative = money out
-- (purchase, bill, withdrawal), positive = money in (deposit, refund, card payment).
CREATE TABLE transactions (
    transaction_id text PRIMARY KEY,
    account_id     text NOT NULL REFERENCES accounts (account_id),
    posted_at      timestamptz NOT NULL,
    amount         numeric(12, 2) NOT NULL,
    merchant       text NOT NULL,
    category       text NOT NULL,
    description    text NOT NULL,
    status         text NOT NULL CHECK (status IN ('posted', 'pending'))
);
CREATE INDEX transactions_account_posted_idx ON transactions (account_id, posted_at DESC);

CREATE TABLE cards (
    card_id          text PRIMARY KEY,
    customer_id      text NOT NULL REFERENCES customers (customer_id),
    account_id       text NOT NULL REFERENCES accounts (account_id),
    card_type        text NOT NULL CHECK (card_type IN ('debit', 'credit')),
    network          text NOT NULL,
    card_number      text NOT NULL UNIQUE,
    cardholder_name  text NOT NULL,
    expiry_month     integer NOT NULL CHECK (expiry_month BETWEEN 1 AND 12),
    expiry_year      integer NOT NULL,
    status           text NOT NULL CHECK (status IN ('active', 'locked', 'reported_lost', 'expired')),
    status_reason    text,
    daily_limit      numeric(12, 2) NOT NULL,
    contactless      boolean NOT NULL DEFAULT true
);
CREATE INDEX cards_customer_idx ON cards (customer_id);

CREATE TABLE products (
    product_id   text PRIMARY KEY,
    name         text NOT NULL,
    product_type text NOT NULL,
    summary      text NOT NULL,
    rate         text,
    monthly_fee  text NOT NULL
);

CREATE TABLE faq_entries (
    faq_id   text PRIMARY KEY,
    category text NOT NULL,
    question text NOT NULL,
    answer   text NOT NULL
);

CREATE TABLE support_tickets (
    ticket_id   text PRIMARY KEY,
    customer_id text NOT NULL REFERENCES customers (customer_id),
    subject     text NOT NULL,
    category    text NOT NULL,
    status      text NOT NULL CHECK (status IN ('open', 'in_progress', 'resolved', 'closed')),
    priority    text NOT NULL CHECK (priority IN ('low', 'normal', 'high')),
    created_at  timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL
);
CREATE INDEX support_tickets_customer_idx ON support_tickets (customer_id);

CREATE TABLE support_ticket_messages (
    message_id text PRIMARY KEY,
    ticket_id  text NOT NULL REFERENCES support_tickets (ticket_id),
    author     text NOT NULL CHECK (author IN ('customer', 'agent')),
    body       text NOT NULL,
    sent_at    timestamptz NOT NULL
);
CREATE INDEX support_ticket_messages_ticket_idx ON support_ticket_messages (ticket_id, sent_at);
