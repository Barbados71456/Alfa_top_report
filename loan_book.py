"""Reconciled liabilities. A complete end-of-day snapshot replaces prior balances.

Pre-cutoff movements, including documented draws in the snapshot, are never
replayed. Ambiguous source events require an explicit, audited decision.
"""
import calendar
import hashlib
import json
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


def save_checkpoint(as_of, extra_label, rows, username, notes=''):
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
        cur.execute('''INSERT INTO reporting.loan_checkpoints (as_of, extra_label, created_by, notes)
                       VALUES (%s, %s, %s, %s)''', (as_of, extra_label, username, notes))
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
    contracts = db.query('''SELECT c.as_of, c.extra_label, c.notes, b.scope, b.lender, b.contract,
                                   b.balance, b.ref, b.draw_date, b.confirmed_draw
                            FROM reporting.loan_checkpoints c
                            JOIN reporting.loan_contract_balances b USING (as_of)
                            ORDER BY c.as_of, b.scope, b.balance DESC, b.lender, b.contract''')
    by_day = {}
    for row in contracts:
        by_day.setdefault(row['as_of'], []).append(row)
    if not by_day:
        return {}, []
    decisions = db.query('SELECT as_of, event_id, target, contract FROM reporting.loan_event_decisions')
    for decision in decisions:
        if decision['as_of'] in by_day:
            by_day[decision['as_of']][0].setdefault('decisions', {})[decision['event_id']] = decision
    events = db.query('''SELECT period, date, lender, line, report_line, amount, memo
                         FROM reporting.loan_principal_candidates
                         WHERE period >= %s AND period <= (now() AT TIME ZONE 'Europe/Moscow')::date
                         ORDER BY date, amount DESC, lender, memo''', (min(by_day).replace(day=1),))
    return by_day, events


def book():
    if not has_request_context():
        return _read_book()
    if 'loan_book' not in g:
        g.loan_book = _read_book()
    return g.loan_book


def _normalize(text):
    return ' '.join((text or '').casefold().replace('«', '"').replace('»', '"').split())


def _id(*parts):
    return hashlib.sha256(json.dumps(parts, default=str).encode()).hexdigest()


def _reference(memo):
    """Only explicit agreement numbers, never arbitrary dates or payment IDs."""
    found = re.findall(r'(?:№|#|\bномер\s+|\bдоговор[ау]?\s+(?:займа\s+)?)\s*'
                       r'([а-яa-z0-9]+(?:[-/][а-яa-z0-9]+)*)(?![\w/-])', memo)
    refs = {r for r in found if any(c.isdigit() for c in r)}
    return next(iter(refs)) if len(refs) == 1 else None


def _validation(e, duplicate):
    if (not e['date'] or e['date'].replace(day=1) != e['period']
            or e['date'] > datetime.now(ZoneInfo('Europe/Moscow')).date()):
        return 'Проверить дату и месяц'
    if duplicate:
        return 'Возможный дубль'
    if not e['amount'] or not e['amount'].is_finite():
        return 'Проверить сумму'
    return None


def _new_row(e, scope, event_id, name=''):
    ref = _reference(_normalize(e['memo']))
    label = ('№' + ref.upper() + ' ') if ref else ''
    return dict(lender=e['lender'], contract=name or f'Заём {label}от {e["date"]:%d.%m.%Y}',
                ref=ref, key=event_id, scope=scope, balance=ZERO, draw=ZERO, repay=ZERO,
                closing=ZERO, draw_date=None, confirmed_draw=None)


def _match(event, rows, event_id, decision):
    amount = event['amount']
    lender = _normalize(event['lender'])
    if decision:
        target = decision['target']
        if target.startswith('contract:'):
            row = next((r for r in rows if r['key'] == target[9:]), None)
            return (row, None) if row else (None, 'Договор не найден на дату операции')
        if target in ('new:1', 'new:2') and amount > 0 and lender:
            return _new_row(event, int(target[-1]), event_id, decision['contract']), None
        return None, 'Не удалось применить решение'

    direction = ('Привлечение Займов', 'Займ приход') if amount > 0 else ('Возврат Займов', 'Возврат тела займа')
    if (event['line'], event['report_line']) != direction:
        return None, 'Проверить направление займа и статью'
    memo = _normalize(event['memo'])
    if (not lender or lender in ('общее', '(без контрагента)', 'без контрагента')
            or any(s in memo for s in ('взнос', 'вступител', 'комисси', 'собственных средств',
                                        'сторно', 'процент', 'перенос', 'выданн', 'дебитор'))
            or (amount > 0 and re.search(r'возвр|погаш|погас|возмещ', memo))):
        return None, 'Проверить назначение и сумму основного долга'

    same = [r for r in rows if _normalize(r['lender']) == lender]
    matches = [r for r in rows if r['ref'] and re.search(
        r'(?<![\w/-])' + re.escape(_normalize(r['ref'])) + r'(?![\w/-])', memo)]
    if matches:
        if len(matches) == 1 and matches[0] in same and len(re.findall(r'[№#]', memo)) <= 1:
            return matches[0], None
        return None, 'Проверить договор и кредитора'

    # Do not silently mix another portfolio, or book the repayment of a loan we issued.
    ref = _reference(memo)
    if amount > 0:
        if any(r['scope'] == 2 for r in same) or _normalize(rows[0].get('extra_label')) in memo:
            return None, 'Уточнить портфель нового договора'
        if ((same and not ref) or not re.search(r'займ|заём|кредит|договор\s*№', memo)
                or re.search(r'договорам|договоры', memo) or len(re.findall(r'[№#]', memo)) > 1):
            return None, 'Уточнить договор нового займа'
        return _new_row(event, 1, event_id), None

    # Without a number, require a single active loan with no conflicting identifiers.
    active = [r for r in same if r['closing'] > 0]
    if (len(active) == 1 and not ref and not re.search(r'№|#|\d+[/.-]\d+|номер', memo)
            and re.search(r'возврат|погаш|закрыт|основн\w* долг', memo)
            and len(same) == 1):
        return active[0], None
    return None, 'Нет однозначной связи с договором'


def checkpoint(period, source):
    by_day, events = source
    end = period.replace(day=calendar.monthrange(period.year, period.month)[1])
    cutoff = max((d for d in by_day if d <= end), default=None)
    if cutoff is None:
        return None
    base = by_day[cutoff][0]
    decisions = base.get('decisions', {})
    labels = {1: 'Наши кредиты', 2: base['extra_label']}
    rows = [dict(r, draw=ZERO, repay=ZERO, closing=r['balance'],
                 key=_id(cutoff, r['scope'], r['lender'], r['contract'])) for r in by_day[cutoff]]
    after = [e for e in events if cutoff.replace(day=1) <= e['period'] <= period
             and (not e['date'] or e['date'].replace(day=1) != e['period'] or e['date'] > cutoff)]

    def key(e):
        return e['date'], _normalize(e['lender']), e['amount'], _normalize(e['memo'])

    counts = Counter(map(key, after))
    pending, applied = [], []
    through = cutoff
    for e in after:
        event_id = _id(cutoff, *key(e), e['line'], e['report_line'])
        issue = _validation(e, counts[key(e)] > 1)
        decision = decisions.get(event_id)
        if not issue and decision and decision['target'] == 'exclude':
            continue
        row, reason = (None, issue) if issue else _match(e, rows, event_id, decision)
        if row and row['closing'] + e['amount'] < 0:
            reason = 'Погашение выше остатка договора'
        if row and row['key'] != event_id and not row['closing'] and not decision:
            reason = 'Договор уже закрыт'
        if reason:
            pending.append(dict(date=e['date'], lender=e['lender'], amount=e['amount'], reason=reason,
                                memo=e['memo'], event_id=None if issue or decision else event_id,
                                conflict=bool(decision)))
            continue
        if row['key'] == event_id:
            rows.append(row)
        row['draw' if e['amount'] > 0 else 'repay'] += e['amount']
        row['closing'] += e['amount']
        through = max(through, e['date'])
        applied.append(dict(event_id=event_id, date=e['date'], lender=row['lender'], contract=row['contract'],
                            amount=e['amount'], portfolio=labels[row['scope']],
                            reason='Подтверждено вручную' if decision else 'По данным учёта'))

    def portfolio(scope):
        contracts = [r for r in rows if r['scope'] == scope]
        return dict(label=labels[scope], rows=contracts, total=sum((r['closing'] for r in contracts), ZERO))

    own, extra = portfolio(1), portfolio(2)
    return dict(as_of=cutoff, through=through, own=own, extra=extra, notes=base.get('notes'),
                combined=own['total'] + extra['total'], pending=pending, applied=applied)


def save_decision(period, event_id, target, contract, username):
    """Revalidate against live movements and serialize with concurrent imports."""
    with db.transaction() as conn, conn.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '4s'")
        cur.execute("SET LOCAL statement_timeout = '20s'")
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('reporting.loan_checkpoints'))")
        source = _read_book()
        cp = checkpoint(period, source)
        if not cp or not any(e['event_id'] == event_id for e in cp['pending']):
            raise ValueError('Операция изменилась или уже обработана. Обновите отчёт.')
        cutoff = cp['as_of']
        decisions = source[0][cutoff][0].setdefault('decisions', {})
        decisions[event_id] = dict(target=target, contract=contract)
        check = checkpoint(period, source)
        if (target != 'exclude' and not any(e['event_id'] == event_id for e in check['applied'])):
            raise ValueError('Нельзя применить операцию. Проверьте сумму, дату и договор.')
        if any(e['conflict'] for e in check['pending']):
            raise ValueError('Решение конфликтует с другой операцией.')
        cur.execute('''INSERT INTO reporting.loan_event_decisions
                       (as_of, event_id, target, contract, created_by)
                       VALUES (%s, %s, %s, %s, %s)''', (cutoff, event_id, target, contract, username))
        cur.execute('''INSERT INTO reporting.audit_log (username, action, details)
                       VALUES (%s, 'loan_decision', %s)''', (username, f'{event_id} {target}'))


def effective_periods(source):
    days, events = source
    return {d.replace(day=1) for d in days} | {e['period'] for e in events}
