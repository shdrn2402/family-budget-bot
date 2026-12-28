-- The anonymized statement copies as they are, one table per bank in the schema raw. dbt builds everything else.
-- Columns have the names from the Parquet copy. ingested_at is when the row was loaded.
-- row_number is the row's place in the file. The same operation can be in several files.

CREATE SCHEMA IF NOT EXISTS raw;

CREATE TABLE IF NOT EXISTS raw.raw_isracard
(
    file_name text NOT NULL,
    row_number integer NOT NULL,
    section text NOT NULL,
    purchase_date date,
    merchant text NOT NULL,
    amount numeric(18, 4),
    currency text,
    charge_amount numeric(18, 4),
    charge_currency text,
    voucher text,
    notes text,
    bank_charge_date date,
    statement_period_start date,
    statement_period_end date,
    statement_month date,
    statement_billing_date date,
    statement_total numeric(18, 4),
    card_owner text NOT NULL,
    parser_version text NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_name, row_number)
);

CREATE TABLE IF NOT EXISTS raw.raw_leumi
(
    file_name text NOT NULL,
    row_number integer NOT NULL,
    date date NOT NULL,
    value_date date,
    description text NOT NULL,
    credit numeric(18, 4),
    debit numeric(18, 4),
    balance numeric(18, 4),
    reference text,
    code text,
    statement_period_start date,
    statement_period_end date,
    statement_opening_balance numeric(18, 4),
    parser_version text NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_name, row_number)
);

CREATE TABLE IF NOT EXISTS raw.raw_bit
(
    file_name text NOT NULL,
    row_number integer NOT NULL,
    date date NOT NULL,
    status text NOT NULL,
    description text NOT NULL,
    amount numeric(18, 4) NOT NULL,
    fee numeric(18, 4),
    payment_method text NOT NULL,
    direction text NOT NULL,
    counterparty text NOT NULL,
    statement_period_start date,
    statement_period_end date,
    parser_version text NOT NULL,
    ingested_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (file_name, row_number)
);
