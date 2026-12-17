from datetime import date
from decimal import Decimal as D

import pytest
from openpyxl import load_workbook

import export
import loan_book
import loans_report


MONTH = date(2024, 3, 1)
DAY = MONTH.replace(day=10)


def source(*events):
    row = dict(as_of=DAY, lender='КПК', contract='Договор 12/34', ref='12/34', scope=1,
               balance=D('12.15'), extra_label='Другие', confirmed_draw=D('12.15'), draw_date=DAY)
    extra = dict(row, scope=2, contract='Договор 12/35', ref='12/35', balance=D('3.45'),
                 draw_date=None, confirmed_draw=None)
    return {DAY: [row, extra]}, list(events)


def event(**kw):
    return dict(dict(period=MONTH, date=DAY.replace(day=11), lender='кпк', amount=D('-2.11'),
                     report_line='Возврат тела займа', line='Возврат Займов', memo='Договор №12/34'), **kw)


def test_snapshot_cutoff_distinct_contracts_and_no_legacy_fallback(monkeypatch):
    data = source(event(date=DAY, amount=D('12.15'), line='Привлечение Займов', report_line='Займ приход'),
                  event(memo='Возврат №12/35'), event())
    assert loan_book.checkpoint(date(2024, 2, 1), data) is None
    monkeypatch.setattr(loan_book, 'book', lambda: data)
    monkeypatch.setattr(loans_report, 'query', lambda sql, params: [
        dict(period=MONTH, val=900), dict(period=date(2024, 4, 1), val=900)] if 'SUM(amount) AS val FROM reporting.loans_monthly' in sql and 'lender' not in sql else [])
    report = loans_report.loans(2024, 3)
    assert report['total']['closing'] == D('10.04')
    assert report['checkpoint']['extra']['total'] == D('1.34')
    assert report['checkpoint']['combined'] == D('11.38')
    assert loans_report.loans_balance_series()['vals'] == [10.04]
    assert loans_report.loans_balance_series('план')['vals'] == [900, 900]
    wb = load_workbook(export.build_workbook(loans_report.export_loans(report)), data_only=True)
    assert wb['Наши кредиты']['H3'].value == 10.04
    assert wb['Другие']['H3'].value == 1.34
    assert wb['Наши кредиты']['J2'].value == 12.15


@pytest.mark.parametrize('suspect', [
    dict(lender='Другой'), dict(memo='№12/345'), dict(memo='перевод собственных средств №12/34'),
    dict(date=None), dict(date=date(2024, 4, 3)), dict(amount=D('-15')), dict(amount=D('15')),
    dict(memo='проценты №12/34'), dict(line=None), dict(report_line='Займ приход'),
    dict(memo='Договоры №12/34 и №12/35')
])
def test_pending_never_changes_balances(suspect):
    cp = loan_book.checkpoint(MONTH, source(event(**suspect)))
    assert len(cp['pending']) == 1 and cp['combined'] == D('15.60')


def test_duplicate_candidates_and_next_checkpoint():
    data = source(event(), event())
    cp = loan_book.checkpoint(MONTH, data)
    assert cp['own']['total'] == D('12.15') and len(cp['pending']) == 2
    later = date(2024, 4, 5)
    data[0][later] = [dict(data[0][DAY][0], as_of=later, balance=D('7.77'))]
    cp = loan_book.checkpoint(later.replace(day=1), data)
    assert cp['combined'] == D('7.77') and cp['pending'] == []
