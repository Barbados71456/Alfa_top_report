"""Сверенные остатки по договорам и исходный помесячный расчёт до первой сверки.

"Тело займа" в analiz_zaim — это уже готовый остаток долга, проведённый в том
периоде, в котором он актуален (не поток), поэтому:
  Займ-на-конец-периода = SUM("Тело займа") за период
  Займ-на-начало-периода = тот же остаток за предыдущий период
Источник — reporting.loans_monthly (period, lender, line, pf, amount).
"""
from datetime import date

from db import query
import loan_book

MONTHS_RU = ['Янв', 'Фев', 'Мар', 'Апр', 'Май', 'Июн', 'Июл', 'Авг', 'Сен', 'Окт', 'Ноя', 'Дек']


def get_available_periods():
    rows = query('SELECT DISTINCT period FROM reporting.loans_monthly ORDER BY 1')
    return sorted({r['period'] for r in rows} | loan_book.effective_periods(loan_book.book()))


def _prev_month(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def loans(year, month, pf='факт', top_n=40):
    if pf == 'факт':
        source = loan_book.book()
        period = date(year, month, 1)
        cp = loan_book.checkpoint(period, source)
        if cp:
            return dict(year=year, month=month, month_name=MONTHS_RU[month-1],
                        rows=cp['own']['rows'], total={'closing': cp['own']['total']},
                        checkpoint=cp, raw=_raw_flows(period, source[1]))
    return _legacy_loans(year, month, pf, top_n)


def _raw_flows(period, events):
    # Show source movements separately, never add them to checkpoint totals.
    by_lender = {}

    def add(lender, key, amount):
        if amount:
            r = by_lender.setdefault(lender, dict(lender=lender, draw=0, repay=0, interest=0))
            r[key] += amount

    for event in events:
        if event['period'] == period and event['line']:
            add(event['lender'], 'draw' if event['line'] == 'Привлечение Займов' else 'repay', event['amount'])
    for r in query('''SELECT lender, SUM(amount) AS val FROM reporting.loans_monthly
                      WHERE pf='факт' AND period=%s AND line='Проценты По Займам'
                      GROUP BY lender''', (period,)):
        add(r['lender'], 'interest', r['val'])
    return {'rows': list(by_lender.values())}


def _legacy_loans(year, month, pf, top_n):
    prev_year, prev_month = _prev_month(year, month)

    balance_rows = query(
        '''SELECT extract(year FROM period)::int AS y, extract(month FROM period)::int AS m,
                  lender, SUM(amount) AS val
           FROM reporting.loans_monthly
           WHERE line = 'Тело займа' AND pf = %s
             AND ((extract(year FROM period) = %s AND extract(month FROM period) = %s)
               OR (extract(year FROM period) = %s AND extract(month FROM period) = %s))
           GROUP BY 1, 2, 3''',
        (pf, year, month, prev_year, prev_month)
    )
    closing = {}
    opening = {}
    for r in balance_rows:
        val = float(r['val'] or 0)
        if r['y'] == year and r['m'] == month:
            closing[r['lender']] = val
        else:
            opening[r['lender']] = val

    flow_rows = query(
        '''SELECT lender, line, SUM(amount) AS val
           FROM reporting.loans_monthly
           WHERE pf = %s AND extract(year FROM period) = %s AND extract(month FROM period) = %s
             AND line IN ('Привлечение Займов', 'Возврат Займов', 'Проценты По Займам')
           GROUP BY 1, 2''',
        (pf, year, month)
    )
    draw = {}
    repay = {}
    interest = {}
    for r in flow_rows:
        val = float(r['val'] or 0)
        {'Привлечение Займов': draw, 'Возврат Займов': repay, 'Проценты По Займам': interest}[r['line']][r['lender']] = val

    lenders = set(closing) | set(opening) | set(draw) | set(repay) | set(interest)
    rows = []
    for lender in lenders:
        op = opening.get(lender, 0.0)
        cl = closing.get(lender, opening.get(lender, 0.0) + draw.get(lender, 0.0) + repay.get(lender, 0.0))
        dr = draw.get(lender, 0.0)
        rp = repay.get(lender, 0.0)
        ic = interest.get(lender, 0.0)
        rate = (-ic * 12 / op * 100) if op else None
        rows.append({
            'lender': lender, 'opening': op, 'draw': dr, 'repay': rp,
            'closing': cl, 'interest': ic, 'rate_pct': rate,
        })
    rows.sort(key=lambda r: -abs(r['closing']))
    rows = rows[:top_n]

    total = {
        'opening': sum(r['opening'] for r in rows),
        'draw': sum(r['draw'] for r in rows),
        'repay': sum(r['repay'] for r in rows),
        'closing': sum(r['closing'] for r in rows),
        'interest': sum(r['interest'] for r in rows),
    }
    return {'rows': rows, 'total': total, 'year': year, 'month': month, 'month_name': MONTHS_RU[month - 1]}


def loans_balance_series(pf='факт'):
    """Суммарный остаток долга по месяцам — для графика."""
    rows = query(
        '''SELECT period, SUM(amount) AS val FROM reporting.loans_monthly
           WHERE line = 'Тело займа' AND pf = %s GROUP BY 1 ORDER BY 1''',
        (pf,)
    )
    series = {r['period']: float(r['val'] or 0) for r in rows}
    note = ''
    if pf == 'факт':
        source = loan_book.book()
        if source[0]:
            first = min(source[0])
            periods = loan_book.effective_periods(source)
            # Do not extend the series with empty, generated future months.
            series = {p: v for p, v in series.items() if p < first.replace(day=1)}
            for period in sorted(periods):
                cp = loan_book.checkpoint(period, source)
                series[period] = float(cp['own']['total'])
            note = (f'С {first:%d.%m.%Y} показаны только наши кредиты. '
                    'До сверки использовался прежний расчёт. Разница при переходе включает пересмотр остатков. '
                    f'Последний остаток на {cp["through"]:%d.%m.%Y}.')
            if cp['pending']:
                note += f' Ожидают проверки операции ({len(cp["pending"])}).'
    periods = sorted(series)
    return {'periods': [p.strftime('%Y-%m') for p in periods], 'vals': [series[p] for p in periods], 'note': note}


def export_loans(data):
    if data.get('checkpoint'):
        cp = data['checkpoint']
        sheets = []
        for portfolio in (cp['own'], cp['extra']):
            headers = ['Кредитор', 'Договор', 'Дата сверки', 'На дату сверки, ₽',
                       'Получено после сверки, ₽', 'Возврат после сверки, ₽',
                       'Дата остатка', 'Остаток, ₽', 'Дата привлечения до сверки', 'Уже учтено в сверке, ₽']
            rows = [[r['lender'], r['contract'], cp['as_of'], float(r['balance']), float(r['draw']),
                     float(r['repay']), cp['through'], float(r['closing']), r['draw_date'],
                     float(r['confirmed_draw']) if r['confirmed_draw'] else None]
                    for r in portfolio['rows']]
            rows.append(['Итого', None, cp['as_of'],
                         *[float(sum(r[k] for r in portfolio['rows'])) for k in ('balance','draw','repay')],
                         cp['through'], float(portfolio['total'])])
            sheets.append((portfolio['label'], headers, rows))
        if cp['applied']:
            sheets.append(('Учтённые операции', ['Дата', 'Портфель', 'Кредитор', 'Договор', 'Сумма, ₽', 'Основание'],
                           [[e['date'], e['portfolio'], e['lender'], e['contract'], float(e['amount']), e['reason']]
                            for e in cp['applied']]))
        if cp['pending']:
            sheets.append(('Не включено в остатки', ['Дата', 'Контрагент', 'Сумма, ₽', 'Причина'],
                           [[e['date'], e['lender'], float(e['amount']) if e['amount'] is not None else None,
                             e['reason']] for e in cp['pending']]))
        if data['raw']['rows']:
            sheets.append(('До сверки по договорам', ['Кредитор', 'Привлечение', 'Возврат', 'Проценты', 'Период'],
                           [[r['lender'], float(r['draw']), float(r['repay']), float(r['interest']),
                             date(data['year'], data['month'], 1)] for r in data['raw']['rows']]))
        return sheets
    headers = ['Кредитор', 'На начало', 'Привлечение', 'Возврат', 'На конец', 'Проценты', 'Ставка, %']
    rows = [[r['lender'], r['opening'], r['draw'], r['repay'], r['closing'], r['interest'], r['rate_pct']]
            for r in data['rows']]
    return [('Займы', headers, rows)]
