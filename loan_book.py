"""Reconciled liabilities. A complete end-of-day snapshot replaces prior balances.

Pre-cutoff movements, including documented draws in the snapshot, are never
replayed. Only signed, unambiguous principal events can move an open contract.
"""
import calendar
from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from flask import g, has_request_context
from psycopg2.extras import execute_values

import db


ZERO = Decimal('0.00')
SCHEMA = Path(__file__).with_name('migrations') / 'loan_checkpoints.sql'


def save_checkpoint(as_of, extra_label, rows, username):
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '4s'")
        cur.execute("SET LOCAL statement_timeout = '20s'")
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('reporting.loan_checkpoints'))")
        cur.execute("SELECT to_regclass('reporting.loan_checkpoints') IS NULL")
        if cur.fetchone()[0]:
            cur.execute(SCHEMA.read_text(encoding='utf-8'))
        cur.execute('SELECT max(as_of) FROM reporting.loan_checkpoints')
        previous = cur.fetchone()[0]
        if previous and as_of <= previous:
            raise ValueError(f'На {previous:%d.%m.%Y} уже есть сверка. Нужна более поздняя дата.')
        cur.execute('''INSERT INTO reporting.loan_checkpoints (as_of, extra_label, created_by)
                       VALUES (%s, %s, %s)''', (as_of, extra_label, username))
        execute_values(cur, '''INSERT INTO reporting.loan_contract_balances
            (as_of, scope, lender, contract, balance, ref, draw_date, confirmed_draw) VALUES %s''',
            [(as_of, r['scope'], r['lender'], r['contract'], r['balance'], r['ref'],
              r['draw_date'], r['confirmed_draw']) for r in rows])
        cur.execute('''INSERT INTO reporting.audit_log (username, action, details)
                       VALUES (%s, 'loan_checkpoint', %s)''',
                    (username, f'{as_of:%d.%m.%Y}, договоров {len(rows)}'))


def _read_book():
    if not db.query_one("SELECT to_regclass('reporting.loan_checkpoints') AS name")['name']:
        return {}, []
    contracts = db.query('''SELECT c.as_of, c.extra_label, b.scope, b.lender, b.contract,
                                   b.balance, b.ref, b.draw_date, b.confirmed_draw
                            FROM reporting.loan_checkpoints c
                            JOIN reporting.loan_contract_balances b USING (as_of)
                            ORDER BY c.as_of, b.scope, b.balance DESC, b.lender, b.contract''')
    by_day = {}
    for row in contracts:
        by_day.setdefault(row['as_of'], []).append(row)
    if not by_day:
        return {}, []
    events = db.query('''SELECT period, date, lender, line, report_line, amount, memo
                         FROM reporting.loan_principal_candidates
                         WHERE period >= %s AND period <= current_date
                         ORDER BY date, lender, amount, memo''', (min(by_day).replace(day=1),))
    return by_day, events


def book():
    if not has_request_context():
        return _read_book()
    if 'loan_book' not in g:
        g.loan_book = _read_book()
    return g.loan_book


def _normalize(text):
    return ' '.join((text or '').casefold().replace('«', '"').replace('»', '"').split())


def _match(event, rows, duplicate):
    if (not event['date'] or event['date'].replace(day=1) != event['period']
            or event['date'] > datetime.now(ZoneInfo('Europe/Moscow')).date()):
        return None, 'Проверить дату и месяц'
    if duplicate:
        return None, 'Возможный дубль'
    amount = event['amount']
    if not amount or not amount.is_finite():
        return None, 'Проверить сумму'
    direction = ('Привлечение Займов', 'Займ приход') if amount > 0 else ('Возврат Займов', 'Возврат тела займа')
    if (event['line'], event['report_line']) != direction:
        return None, 'Проверить направление займа и статью'
    memo = _normalize(event['memo'])
    if any(s in memo for s in ('взнос', 'вступител', 'комисси', 'собственных средств',
                                'сторно', 'процент', 'перенос', 'выданн')):
        return None, 'Проверить назначение и сумму основного долга'
    matches = [r for r in rows if r['ref']
               and re.search(r'(?<![\w/])' + re.escape(_normalize(r['ref'])) + r'(?![\w/])', memo)]
    if len(matches) != 1 or _normalize(matches[0]['lender']) != _normalize(event['lender']):
        return None, 'Нет однозначной связи с договором'
    row = matches[0]
    if not row['closing'] or row['closing'] + amount < 0:
        return None, 'Договор закрыт или погашение выше остатка'
    return row, None


def checkpoint(period, source):
    by_day, events = source
    end = period.replace(day=calendar.monthrange(period.year, period.month)[1])
    cutoff = max((d for d in by_day if d <= end), default=None)
    if cutoff is None:
        return None
    rows = [dict(r, draw=ZERO, repay=ZERO, closing=r['balance']) for r in by_day[cutoff]]
    after = [e for e in events if cutoff.replace(day=1) <= e['period'] <= period
             and (not e['date'] or e['date'].replace(day=1) != e['period'] or e['date'] > cutoff)]
    def key(e):
        return e['date'], _normalize(e['lender']), e['amount'], _normalize(e['memo'])

    counts = Counter(map(key, after))
    pending = []
    through = cutoff
    for e in after:
        row, reason = _match(e, rows, counts[key(e)] > 1)
        if reason:
            pending.append(dict(date=e['date'], lender=e['lender'], amount=e['amount'], reason=reason))
            continue
        row['draw' if e['amount'] > 0 else 'repay'] += e['amount']
        row['closing'] += e['amount']
        through = max(through, e['date'])

    def portfolio(scope, label):
        contracts = [r for r in rows if r['scope'] == scope]
        return dict(label=label, rows=contracts, total=sum((r['closing'] for r in contracts), ZERO))

    own = portfolio(1, 'Наши кредиты')
    extra = portfolio(2, rows[0]['extra_label'])
    return dict(as_of=cutoff, through=through, own=own, extra=extra,
                combined=own['total'] + extra['total'], pending=pending)


def effective_periods(source):
    days, events = source
    return {d.replace(day=1) for d in days} | {e['period'] for e in events}
