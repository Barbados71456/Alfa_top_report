"""Reconciled liabilities. A complete end-of-day snapshot replaces prior balances.

Pre-cutoff movements, including documented draws in the snapshot, are never
replayed. Ambiguous source events require an explicit, audited decision.
"""
import calendar
import hashlib
import json
from collections import Counter
from contextlib import closing, contextmanager
from datetime import date, datetime
import sqlite3
from decimal import Decimal
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from flask import g, has_request_context
import db


ZERO = Decimal('0.00')
STORE = Path('/data/loan-register/checkpoints.sqlite3')
SQL = Path(__file__).with_name('migrations') / 'loan_checkpoints.sql'
MOVEMENTS = '''
    SELECT "Период" AS period, "Дата" AS date, trim("Контрагент") AS lender,
           "Строка отчета" AS report_line, round("Сумма"::numeric, 2) AS amount,
           "Комментарии" AS memo,
           CASE WHEN "СтатьяУровень3" IN ('Возврат займов','Возврат Займов','Возврат Займа','Погашение Займа')
                     THEN 'Возврат Займов'
                WHEN "СтатьяУровень3" IN ('Привлечение Займов','Привлечение займов','Кредит')
                     THEN 'Привлечение Займов' END AS line
    FROM public."FinancialData"
    WHERE "п_ф"='факт' AND "Распределение"='до распределения'
      AND "Период" BETWEEN %s AND (now() AT TIME ZONE 'Europe/Moscow')::date
      AND ("СтатьяУровень3" IN ('Возврат займов','Возврат Займов','Возврат Займа',
                              'Привлечение Займов','Привлечение займов','Кредит','Погашение Займа')
           OR "Строка отчета" IN ('Займ приход','Возврат тела займа'))
    ORDER BY date, amount DESC, lender, memo
'''


@contextmanager
def _store(write=False):
    """Use only the persistent volume. Never fall back to a temporary directory."""
    if write:
        if not STORE.parent.parent.is_dir():
            raise ValueError('Постоянное хранилище недоступно. Сверка не сохранена.')
        STORE.parent.mkdir(mode=0o700, exist_ok=True)
    mode = 'rwc' if write else 'ro'
    with closing(sqlite3.connect(STORE.as_uri() + '?mode=' + mode, uri=True, timeout=8)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        with conn:
            if write:
                conn.executescript(SQL.read_text(encoding='utf-8'))
                conn.execute('BEGIN IMMEDIATE')
            else:
                conn.execute('BEGIN')
            yield conn


def save_checkpoint(as_of, extra_label, rows, username, notes=''):
    with _store(write=True) as conn:
        previous = conn.execute('SELECT max(as_of) FROM loan_checkpoints').fetchone()[0]
        if previous and as_of <= date.fromisoformat(previous):
            raise ValueError(f'На {date.fromisoformat(previous):%d.%m.%Y} уже есть сверка. Нужна более поздняя дата.')
        conn.execute('''INSERT INTO loan_checkpoints (as_of, extra_label, created_by, notes)
                        VALUES (?, ?, ?, ?)''', (as_of.isoformat(), extra_label, username, notes))
        conn.executemany('''INSERT INTO loan_contract_balances
            (as_of, scope, lender, contract, balance, ref, draw_date, confirmed_draw)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            [(as_of.isoformat(), r['scope'], r['lender'], r['contract'], int(r['balance'] * 100), r['ref'],
              r['draw_date'].isoformat() if r['draw_date'] else None,
              int(r['confirmed_draw'] * 100) if r['confirmed_draw'] else None) for r in rows])


def _load(conn):
    by_day = {}
    for record in conn.execute('''SELECT c.as_of, c.extra_label, c.notes, b.scope, b.lender, b.contract,
                                        b.balance, b.ref, b.draw_date, b.confirmed_draw
                                 FROM loan_checkpoints c JOIN loan_contract_balances b USING (as_of)
                                 ORDER BY c.as_of, b.scope, b.balance DESC, b.lender, b.contract'''):
        row = dict(record)
        row['as_of'] = date.fromisoformat(row['as_of'])
        row['balance'] = Decimal(row['balance']).scaleb(-2)
        if row['draw_date']:
            row['draw_date'] = date.fromisoformat(row['draw_date'])
            row['confirmed_draw'] = Decimal(row['confirmed_draw']).scaleb(-2)
        by_day.setdefault(row['as_of'], []).append(row)
    if not by_day:
        return {}, []
    for decision in conn.execute('SELECT as_of, event_id, target, contract FROM loan_event_decisions'):
        day = date.fromisoformat(decision['as_of'])
        by_day[day][0].setdefault('decisions', {})[decision['event_id']] = dict(decision)
    return by_day, db.query(MOVEMENTS, (min(by_day).replace(day=1),))


def _read_book():
    if not STORE.exists():
        return {}, []
    with _store() as conn:
        return _load(conn)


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
    with _store(write=True) as conn:
        source = _load(conn)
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
        conn.execute('''INSERT INTO loan_event_decisions (as_of, event_id, target, contract, created_by)
                        VALUES (?, ?, ?, ?, ?)''', (cutoff.isoformat(), event_id, target, contract, username))


def effective_periods(source):
    days, events = source
    return {d.replace(day=1) for d in days} | {e['period'] for e in events}
