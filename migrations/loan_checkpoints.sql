-- Applied on the first confirmed admin import, in the same transaction.
-- These tables are independent of monthly ETL and reporting refreshes.
CREATE TABLE IF NOT EXISTS reporting.loan_checkpoints (
    as_of date PRIMARY KEY,
    extra_label text NOT NULL,
    notes text NOT NULL DEFAULT '',
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS reporting.loan_contract_balances (
    as_of date NOT NULL REFERENCES reporting.loan_checkpoints,
    scope smallint NOT NULL CHECK (scope IN (1, 2)),
    lender text NOT NULL,
    contract text NOT NULL,
    balance numeric(18,2) NOT NULL CHECK (balance >= 0),
    ref text,
    draw_date date,
    confirmed_draw numeric(18,2),
    PRIMARY KEY (as_of, lender, contract),
    UNIQUE (as_of, lender, ref),
    CHECK ((draw_date IS NULL) = (confirmed_draw IS NULL)),
    CHECK (draw_date <= as_of AND confirmed_draw > 0)
);

-- Overrides affect one source event within one snapshot only. No posted amounts here.
CREATE TABLE IF NOT EXISTS reporting.loan_event_decisions (
    as_of date NOT NULL REFERENCES reporting.loan_checkpoints,
    event_id text NOT NULL,
    target text NOT NULL,
    contract text NOT NULL,
    created_by text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (as_of, event_id)
);

CREATE VIEW reporting.loan_checkpoint_totals AS
SELECT b.as_of, b.scope, CASE WHEN b.scope=1 THEN 'Наши кредиты' ELSE c.extra_label END AS portfolio,
       count(*) AS contracts, sum(b.balance) AS principal
FROM reporting.loan_contract_balances b JOIN reporting.loan_checkpoints c USING (as_of)
GROUP BY b.as_of, b.scope, c.extra_label;

-- Local dictionary for the debt report. Preserve the source label for audit.
-- These are candidates only: neither the sign nor the label proves a liability.
CREATE VIEW reporting.loan_principal_candidates AS
SELECT "Период"::date AS period, "Дата"::date AS date, trim("Контрагент") AS lender,
       "СтатьяУровень3" AS source_line, "Строка отчета" AS report_line,
       CASE WHEN "СтатьяУровень3" IN ('Возврат займов','Возврат Займов','Возврат Займа','Погашение Займа')
                 THEN 'Возврат Займов'
            WHEN "СтатьяУровень3" IN ('Привлечение Займов','Привлечение займов','Кредит')
                 THEN 'Привлечение Займов' END AS line,
       round("Сумма"::numeric, 2) AS amount, "Комментарии" AS memo
FROM public."FinancialData"
WHERE "п_ф"='факт' AND "Распределение"='до распределения'
  AND ("СтатьяУровень3" IN ('Возврат займов','Возврат Займов','Возврат Займа',
                             'Привлечение Займов','Привлечение займов','Кредит','Погашение Займа')
       OR "Строка отчета" IN ('Займ приход','Возврат тела займа'));
