-- Task 2 database: the fictional demo month (foliochain#3) for the LangFlow agent.
-- Loaded once on a fresh volume by the Postgres image (docker-entrypoint-initdb.d), before roles.sql and seed.sql.
-- The mapping from the manifest and the catalogue to these tables is in task2/README.md.

SET client_encoding = 'UTF8';

-- The suppliers referenced by documents plus every supplier of the expected-monthly catalogue, one row each.
-- Suppliers that the manifest does not describe have only what the catalogue says (identifiers stay NULL).
CREATE TABLE suppliers (
    supplier_id      text PRIMARY KEY,
    name             text NOT NULL,
    category         text NOT NULL,
    default_vat_rate numeric NOT NULL CHECK (default_vat_rate >= 0 AND default_vat_rate < 1),
    expected         boolean NOT NULL,  -- listed in the expected-monthly catalogue
    address          text,
    email            text,
    web              text,
    ico              text,
    dic              text,
    ic_dph           text,
    iban             text
);
COMMENT ON TABLE suppliers IS 'Suppliers referenced by documents plus every expected monthly supplier (fictional).';

-- Every expected monthly supplier from expected-monthly.yaml, including those that sent no document.
CREATE TABLE expected_suppliers (
    supplier_id    text PRIMARY KEY REFERENCES suppliers (supplier_id),
    position       integer NOT NULL UNIQUE CHECK (position > 0),  -- order in the catalogue
    invoice_prefix text NOT NULL,
    net_min        numeric(12, 2) NOT NULL,
    net_max        numeric(12, 2) NOT NULL,
    CHECK (net_min <= net_max)
);
COMMENT ON TABLE expected_suppliers IS 'Suppliers expected to send an invoice every month (expected-monthly.yaml).';

-- One row per document of every manifest collection, duplicates included (duplicate_of points to the original).
-- vat_stated/gross_stated are the amounts printed on the document (a planted wrong VAT stays wrong);
-- vat_corrected/gross_corrected use net x vat_rate rounded half-up to cents.
CREATE TABLE documents (
    document_id       text PRIMARY KEY,
    source_collection text NOT NULL,  -- the manifest collection the document comes from
    supplier_id       text NOT NULL REFERENCES suppliers (supplier_id),
    invoice_number    text NOT NULL,
    issue_date        date NOT NULL,
    delivery_date     date NOT NULL,
    due_date          date NOT NULL,
    currency          text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    vat_rate          numeric NOT NULL CHECK (vat_rate >= 0 AND vat_rate < 1),
    net               numeric(12, 2) NOT NULL,
    vat_stated        numeric(12, 2) NOT NULL,
    gross_stated      numeric(12, 2) NOT NULL,
    vat_corrected     numeric(12, 2) NOT NULL,
    gross_corrected   numeric(12, 2) NOT NULL,
    format            text NOT NULL,  -- pdf or jpg
    file              text NOT NULL,  -- path in the generated month directory
    email_file        text NOT NULL,  -- the .eml that carries the document
    exceptions        text[] NOT NULL DEFAULT ARRAY[]::text[],  -- planted exceptions: duplicate, wrong_vat, ...
    duplicate_of      text REFERENCES documents (document_id) DEFERRABLE INITIALLY DEFERRED,
    CHECK (duplicate_of IS NULL OR duplicate_of <> document_id),
    CHECK (gross_stated = net + vat_stated),
    CHECK (gross_corrected = net + vat_corrected)
);
COMMENT ON TABLE documents IS 'Invoices and receipts of the fictional demo month; duplicates have duplicate_of set.';
CREATE INDEX documents_supplier_id ON documents (supplier_id);

-- Read-only answers for the agent (the read-only role may SELECT them). Duplicates are excluded everywhere.
CREATE VIEW month_totals AS
SELECT count(*)              AS documents,
       sum(net)              AS net,
       sum(vat_stated)       AS vat_stated,
       sum(gross_stated)     AS gross_stated,
       sum(vat_corrected)    AS vat_corrected,
       sum(gross_corrected)  AS gross_corrected
FROM documents
WHERE duplicate_of IS NULL;
COMMENT ON VIEW month_totals IS 'Month totals without duplicates, with stated and with corrected VAT.';

CREATE VIEW vat_by_rate AS
SELECT vat_rate,
       count(*)              AS documents,
       sum(net)              AS net,
       sum(vat_stated)       AS vat_stated,
       sum(gross_stated)     AS gross_stated,
       sum(vat_corrected)    AS vat_corrected,
       sum(gross_corrected)  AS gross_corrected
FROM documents
WHERE duplicate_of IS NULL
GROUP BY vat_rate;
COMMENT ON VIEW vat_by_rate IS 'Totals per VAT rate without duplicates, with stated and with corrected VAT.';

CREATE VIEW missing_expected_suppliers AS
SELECT e.supplier_id, s.name, s.category
FROM expected_suppliers AS e
JOIN suppliers AS s USING (supplier_id)
WHERE NOT EXISTS (SELECT 1 FROM documents AS d WHERE d.supplier_id = e.supplier_id);
COMMENT ON VIEW missing_expected_suppliers IS 'Expected monthly suppliers that sent no document this month.';
