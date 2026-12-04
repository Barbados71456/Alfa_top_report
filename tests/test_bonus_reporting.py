"""Signed bonus postings must reconcile in every presentation and export.

The November fixture is aggregated from 02_Отчетность_202611_fin_new.xlsx,
base_факт (rubles), checked against Свод1!BN53:BN81 (thousands).
It is a formula reference, NOT a replacement for subsequently updated DB data.
"""
from datetime import date
from unittest.mock import Mock

import pytest

import flash_report
import monthly_etl
import pl_report as pr
from fot_source import FOT_LINES


NOVEMBER = {
    'Выручка DCA (агентская)': 18088.36762,
    'Выручка DP (цессия)': 9901.37418,
    'Депозиты': 187.16684,
    'Агентское вознаграждение': -70.10227,
    'Банковские расходы': -44.51532,
    'Гос. пошлина (ВПК)': -159,
    'Заработная плата (кэшбэк)': -2378,
    'Нотариус и регистрация': -44.67334,
    'Почтовые расходы': -287.35959,
    'Премия за изъятие авто': -1042.06244,
    'Прочие операционные расходы': -2468.36699,
    'Стоянка авто (служба изъятия)': -2333.962,
    'ФОТ переменный': -2630.15007,
    'Эвакуатор (служба изъятия)': -1718.916,
    'IT и оборудование': -439.90195,
    'Аренда': -324.22832,
    'Бонус Генерального директора': -51.23368,
    'Бонус Руководитель взыскания': -25.61684,
    'Бонус Генерального директора (оплата)': -367,
    'Бонус Руководитель взыскания (оплата)': -43,
    'Бонус Генерального директора (сторно)': 366.57678,
    'Бонус Руководитель взыскания (сторно)': 183.28839,
    'Налог на прибыль': -3000,
    'Налоги Зп': -2284.57778,
    'Обслуживание долга (проценты)': -1216.43884,
    'ФОТ постоянный': -5616.86469,
    'Возврат тела займа': -11470.71394,
    'Займ приход': 2700,
    'Покупка портфелей (цессия)': -11412.72137,
    'Внутренние перемещения (нетто)': 10908.71333,
    'Чужие деньги': 1327.40047,
}
EXPECTED = {
    'ПРИБЫЛЬ': 2117.78904,
    'Начисление бонусов': -76.85052,
    'Оплата бонусов': -410,
    'Сторно начислений бонусов': 549.86517,
    'Прибыль после бонусов': 2180.80369,
    'Итого финансирование': 3465.39986,
    '💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ': -5766.51782,
}


@pytest.fixture
def reference(monkeypatch):
    def annual(year, pf, allocation='all'):
        # A previous month and a different scenario make YTD/Δ tests meaningful.
        scale = 1 if (year, pf) == (2026, 'факт') else 0.5
        return {line: {**pr._empty_months(), 10: value * scale * 2, 11: value * scale}
                for line, value in NOVEMBER.items()}

    def batched(lines, years, month, pf, dim, projects=None, allocation='all'):
        result = []
        for cumulative in (False, True):
            data = {}
            for year in years:
                for line, months in annual(year, pf, allocation).items():
                    if line not in lines:
                        continue
                    key = (year, line) if dim == 'line' else (year, line, 'Общее')
                    data[key] = sum(months[m] for m in range(1, month + 1)) if cumulative else months[month]
            result.append(data)
        return tuple(result)

    monkeypatch.setattr(pr, '_fetch_year', annual)
    monkeypatch.setattr(pr, '_fetch_statya3_detail', lambda *args: {})
    monkeypatch.setattr(pr, '_fetch_all_years', lambda years, pf, allocation: {y: annual(y, pf, allocation) for y in years})
    monkeypatch.setattr(pr, '_fetch_year_by_project', lambda *args: {})
    monkeypatch.setattr(pr, '_project_hierarchy', lambda *args: [])
    monkeypatch.setattr(pr, '_project_hierarchy_gm', lambda *args: [])
    monkeypatch.setattr(pr, '_batched_fetch', batched)
    monkeypatch.setattr(pr, 'get_available_years', lambda: [2026])
    return annual


def test_six_disjoint_articles_with_source_signs():
    assert len(pr.BONUS_LINES) == len(set(pr.BONUS_LINES)) == 6
    assert len(pr.ALL_LINES) == len(set(pr.ALL_LINES))
    assert all(pr.line_bucket(line) == 'bonus' for line in pr.BONUS_LINES)
    assert set(FOT_LINES).isdisjoint(pr.BONUS_LINES)  # Separate Excel report blocks.
    for spec in pr.financial_tail():
        assert len(spec.get('lines', [])) == len(set(spec.get('lines', [])))


@pytest.mark.parametrize('builder', [pr.svod1, pr.svod2])
def test_month_and_year_summaries_match_reference(reference, builder):
    data = builder(2026)
    rows = {r['label']: r for r in data['rows']}
    for label, amount in {**EXPECTED, **{l: NOVEMBER[l] for l in pr.BONUS_LINES}}.items():
        assert rows[label]['vals'][10] == pytest.approx(amount, abs=1e-8)
        assert rows[label]['vals'][-1] == pytest.approx(amount * 3, abs=1e-8)
        assert rows[label]['lines']
    assert data['net_profit'][10] == pytest.approx(EXPECTED['💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ'])


@pytest.mark.parametrize('builder', [pr.dashboard1, pr.dashboard2])
@pytest.mark.parametrize('allocation', ['all', 'no_alloc'])
def test_dashboard_month_ytd_and_deltas(reference, builder, allocation):
    data = builder(11, [('факт', 2025), ('факт', 2026)], [(1, 0)], ['Общее'], allocation=allocation)
    rows = {r['label']: r for r in data['rows']}
    for label, amount in EXPECTED.items():
        assert rows[label]['series_month'] == pytest.approx([amount / 2, amount])
        assert rows[label]['series_ytd'] == pytest.approx([amount * 1.5, amount * 3])
        assert rows[label]['delta_month'] == pytest.approx([amount / 2])
        assert rows[label]['delta_ytd'] == pytest.approx([amount * 1.5])
    exports = pr.export_dashboard(data, 'Dashboard')
    for (_, _, exported), field in zip(exports, ('series_month', 'series_ytd')):
        for label in EXPECTED:
            assert next(r for r in exported if r[0] == label)[1:3] == rows[label][field]


def test_unit_and_overview_include_three_components(reference):
    unit = pr.unit_pl(start=9, end=10)
    for row in unit['rows']:
        if row['label'] in EXPECTED:
            expected = EXPECTED[row['label']]
            assert row['vals'] == pytest.approx([expected * 2, expected])
            assert row['endpoint_delta'] == pytest.approx(-expected)
    overview = pr.overview_data(2026)
    assert overview['net_profit_cur'][10] == pytest.approx(EXPECTED['💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ'])
    for group in overview['bonus_groups']:
        assert group['cur'][10] == pytest.approx(EXPECTED[group['label']])
    _, headers, rows = pr.export_overview(overview)[0]
    for _, label, _ in pr.BONUS_GROUPS:
        assert rows[10][headers.index(label + ' 2026')] == pytest.approx(EXPECTED[label])


@pytest.mark.parametrize('mode', ['period', 'ytd'])
def test_arbitrary_periods_reconcile_through_cash_flow(monkeypatch, mode):
    def query(sql, params):
        assert params[4] == 'факт' and params[5] == pr.ALL_LINES
        assert params[-1] == ['Общее']
        assert "allocation = 'до распределения'" in sql
        return [dict(line=line, value_a=value * 2, value_b=value) for line, value in NOVEMBER.items()]
    monkeypatch.setattr(pr, 'query', query)
    data = pr.period_comparison(date(2026, 10, 1), date(2026, 10, 1),
                                date(2026, 11, 1), date(2026, 11, 1), mode, ['Общее'], 'no_alloc')
    for row in data['rows']:
        if row['label'] in EXPECTED:
            value = EXPECTED[row['label']]
            assert (row['value_a'], row['value_b'], row['delta']) == pytest.approx((value * 2, value, -value))
    assert data['rows'][-1]['detail_group'] == 'net_profit'


def test_counterparty_and_flash_match_same_postings(monkeypatch):
    monkeypatch.setattr(pr, 'query', lambda *args: [dict(period=date(2026, 11, 1), line=l, amount=v * 1000)
                                                  for l, v in NOVEMBER.items()])
    cp = pr.counterparty_series([], projects=['Общее'])
    _, headers, rows = pr.export_counterparty(cp)[0]
    for key, label, _ in pr.BONUS_GROUPS:
        assert cp['table'][0][key] == pytest.approx(EXPECTED[label] * 1000)
        assert rows[0][headers.index(label)] == pytest.approx(EXPECTED[label] * 1000)
    monkeypatch.setattr(flash_report, 'query', lambda *args: [
        {'Статья': 'Тест', 'Строка отчета': l, 'amount': v * 1000, 'cnt': 1} for l, v in NOVEMBER.items()])
    flash = flash_report.month_breakdown(date(2026, 11, 1))
    assert flash['net_profit'] == pytest.approx(cp['total_net_profit'])
    assert flash['net_profit'] == pytest.approx(EXPECTED['💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ'] * 1000)
    assert not flash['buckets']['other']
    assert flash['totals']['bonus'] == pytest.approx(63014.65)


def test_current_database_accruals_override_excel_fixture(monkeypatch, reference):
    current = reference(2026, 'факт')
    current[pr.BONUS_ACCRUAL_LINES[0]][11] = -82.31366
    current[pr.BONUS_ACCRUAL_LINES[1]][11] = -41.15683
    monkeypatch.setattr(pr, '_fetch_year', lambda *args: current)
    result = pr.svod1(2026)
    assert result['net_profit'][10] == pytest.approx(-5813.13779)
    comparison = pr._shareholder_comparison([dict((l, v[11]) for l, v in current.items())] * 3, [[], [], []])
    assert comparison['metrics'][-1]['values'] == pytest.approx([-5813.13779] * 3)


def test_unit_future_period_uses_forecast_not_plan_unless_selected(monkeypatch):
    monkeypatch.setattr(pr, 'get_available_years', lambda: [2026])
    def fetch(years, pf, allocation):
        value = {'факт': 0, 'прогноз': -10, 'план': -99}[pf]
        return {2026: {pr.BONUS_PAYMENT_LINES[0]: {**pr._empty_months(), 12: value}}}
    monkeypatch.setattr(pr, '_fetch_all_years', fetch)
    forecast = pr.unit_pl(start=11, end=11)
    plan = pr.unit_pl(pf_forecast='план', start=11, end=11)
    assert forecast['net_profit'] == [-10]
    assert forecast['periods_meta'][0]['pf'] == 'прогноз'
    assert plan['net_profit'] == [-99]


@pytest.mark.parametrize('line', pr.BONUS_LINES)
def test_etl_never_replaces_source_bonus_postings(monkeypatch, line):
    monkeypatch.setattr(monthly_etl, 'compute_profit', lambda *a: 100000)
    monkeypatch.setattr(monthly_etl, 'query', lambda *a: [{'line': line, 'amount': 0}])
    write = Mock(side_effect=AssertionError('Source postings must not be changed'))
    monkeypatch.setattr(monthly_etl, 'execute', write)
    assert monthly_etl.apply_bonuses('etl_load', date(2026, 11, 1))['source_preserved']
    write.assert_not_called()


def test_legacy_etl_delete_is_restricted_to_generated_fact_accruals(monkeypatch):
    monkeypatch.setattr(monthly_etl, 'compute_profit', lambda *a: 100000)
    monkeypatch.setattr(monthly_etl, 'query', lambda *a: [])
    write = Mock()
    monkeypatch.setattr(monthly_etl, 'execute', write)
    monthly_etl.apply_bonuses('etl_load', date(2026, 11, 1))
    sql, params = write.call_args_list[0].args
    assert "\"п_ф\" = 'факт'" in sql and '"Статья" IS NULL' in sql
    assert params[1] == pr.BONUS_ACCRUAL_LINES
    assert set(params[1]).isdisjoint(pr.BONUS_PAYMENT_LINES + pr.BONUS_REVERSAL_LINES)
    assert write.call_count == 3
