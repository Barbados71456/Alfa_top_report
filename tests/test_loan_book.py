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


def draw(**kw):
    return event(**dict(dict(lender='Новый банк', memo='Кредит по договору №77/42',
                             line='Привлечение Займов', report_line='Займ приход', amount=D('100.01')), **kw))


def test_new_borrowing_partial_payment_and_closure_in_new_year():
    next_month = date(2025, 1, 1)
    partial = event(lender='Новый банк', memo='Погашение №77/42', amount=D('-10.00'), date=DAY.replace(day=17))
    closing = dict(partial, amount=D('-90.01'), date=next_month, period=next_month)
    data = source(draw(), partial, closing)
    assert loan_book.checkpoint(MONTH, data)['own']['total'] == D('102.16')
    cp = loan_book.checkpoint(next_month, data)
    assert cp['own']['total'] == D('12.15') and cp['extra']['total'] == D('3.45')
    assert len(cp['applied']) == 3 and not cp['pending']
    assert cp['own']['rows'][-1]['closing'] == 0
    assert cp == loan_book.checkpoint(next_month, data)


def test_numberless_loan_can_close_without_double_counting():
    data = source(draw(memo='Поступление займа'),
                  event(lender='Новый банк', memo='Возврат займа', amount=D('-100.01'), date=DAY.replace(day=12)))
    assert len(loan_book.checkpoint(MONTH, data)['applied']) == 2
    assert loan_book.checkpoint(MONTH, data)['own']['total'] == D('12.15')


def test_manual_portfolio_keeps_unknown_and_issued_loans_out_of_own():
    data = source(draw(lender='КПК'), draw(memo='Возврат займа по договору №302/51'),
                  event(memo='Закрытие займа'))
    cp = loan_book.checkpoint(MONTH, data)
    assert len(cp['pending']) == 3 and not cp['applied']
    data[0][DAY][0]['decisions'] = {
        cp['pending'][0]['event_id']: dict(target='new:2', contract='Новый'),
        cp['pending'][1]['event_id']: dict(target='exclude', contract=''),
        cp['pending'][2]['event_id']: dict(target='contract:' + cp['own']['rows'][0]['key'], contract='')}
    cp = loan_book.checkpoint(MONTH, data)
    assert not cp['pending'] and len(cp['applied']) == 2
    assert cp['own']['total'] == D('10.04') and cp['extra']['total'] == D('103.46')


def test_exact_repayment_without_contract_or_loan_date_is_not_guessed():
    data = source(event(memo='Погашение займа', amount=D('-12.15')))
    assert loan_book.checkpoint(MONTH, data)['pending']
    data[0][DAY] = [dict(data[0][DAY][0], ref=None)]
    assert loan_book.checkpoint(MONTH, data)['own']['total'] == 0
    data[1][0]['memo'] = 'Возврат по договору от 13.01.2020'
    assert loan_book.checkpoint(MONTH, data)['pending']


def test_persistent_store_reopens_safely_without_postgres_writes(monkeypatch, tmp_path):
    monkeypatch.setattr(loan_book, 'STORE', tmp_path / 'private' / 'register.sqlite3')
    def actuals(sql, params):
        assert sql.strip().startswith('SELECT') and params == (MONTH,)
        return [draw(lender='КПК')]
    monkeypatch.setattr(loan_book.db, 'query', actuals)
    assert loan_book.book() == ({}, [])
    loan_book.save_checkpoint(DAY, 'Другие', source()[0][DAY], 'test', notes='Сверка')
    with pytest.raises(ValueError):
        loan_book.save_checkpoint(DAY, 'Другие', source()[0][DAY], 'test')
    cp = loan_book.checkpoint(MONTH, loan_book.book())
    assert cp['notes'] == 'Сверка' and cp['combined'] == D('15.60')
    assert cp['own']['rows'][0]['draw_date'] == DAY
    event_id = cp['pending'][0]['event_id']
    loan_book.save_decision(MONTH, event_id, 'new:2', 'Договор', 'test')
    with pytest.raises(ValueError):
        loan_book.save_decision(MONTH, event_id, 'new:1', 'Другой', 'test')
    cp = loan_book.checkpoint(MONTH, loan_book.book())
    assert cp['own']['total'] == D('12.15') and cp['extra']['total'] == D('103.46')


def test_refuse_temporary_storage_without_mount(monkeypatch, tmp_path):
    monkeypatch.setattr(loan_book, 'STORE', tmp_path / 'missing' / 'private' / 'register.sqlite3')
    with pytest.raises(ValueError, match='хранилище'):
        loan_book.save_checkpoint(DAY, 'Другие', source()[0][DAY], 'test')
