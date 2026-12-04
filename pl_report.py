"""П&Л-отчётность: Свод1, Свод2, Dashboard1, Dashboard2, UNIT+PL.

Структура строк построчно снята с формул эталонного Excel-отчёта
(02_Отчетность_202611_fin_new.xlsx, листы Свод1/Свод2/UNIT+PL).
Источник данных — reporting.pl_monthly (period, line, project, pf, amount),
материализованное представление поверх public."FinancialData".
"""
from collections import defaultdict
from datetime import date

from db import query
import export

MONTHS_RU = ['Янв', 'Фев', 'Мар', 'Апр', 'Май', 'Июн', 'Июл', 'Авг', 'Сен', 'Окт', 'Ноя', 'Дек']
MONTHS_FULL_RU = [
    'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
    'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
]
INTERNAL_TRANSFER_LINE = 'Внутренние перемещения (нетто)'
ONE_OFF_PORTFOLIO_PURCHASE_LINE = 'Покупка портфелей (разовая)'
OPENING_BALANCE_LINE = 'Не в отчёте (остатки на начало)'

REVENUE_LINES = [
    'Выручка DP (цессия)',
    'Выручка DCA (агентская)',
    'Депозиты',
    'Прочая выручка (перепродажа)',
]

VARIABLE_LINES = [
    'Агентское вознаграждение',
    'Гос. пошлина (ВПК)',
    'Нотариус и регистрация',
    'ФОТ переменный',
    'Заработная плата (кэшбэк)',
    'Премия за изъятие авто',
    'Стоянка авто (служба изъятия)',
    'Эвакуатор (служба изъятия)',
    'ГСМ (служба изъятия)',
    'Почтовые расходы',
    'Банковские расходы',
    'Прочие операционные расходы',
    'Информация',
    'Командировка',
    'Офисные Расходы',
    'Представительские Расходы, Поездки',
    'Прочие Доходы',
    'Прочие Расходы',
    'Связь',
    'Штраф',
    'Экспертиза',
    'Прочие',
    'Налоги на дивиденды',
    'Штрафы',
    ONE_OFF_PORTFOLIO_PURCHASE_LINE,
]

FIXED_LINES = [
    'ФОТ постоянный',
    'Аренда',
    'IT и оборудование',
    'Налог на прибыль',
    'Налоги Зп',
    'Лизинг и авто',
    'Не в отчёте (остатки на начало)',
    'Обслуживание долга (проценты)',
]

BONUS_ACCRUAL_LINES = ['Бонус Генерального директора', 'Бонус Руководитель взыскания']
BONUS_PAYMENT_LINES = [f'{line} (оплата)' for line in BONUS_ACCRUAL_LINES]
BONUS_REVERSAL_LINES = [f'{line} (сторно)' for line in BONUS_ACCRUAL_LINES]
BONUS_GROUPS = [
    ('bonus_accrual', 'Начисление бонусов', BONUS_ACCRUAL_LINES),
    ('bonus_payment', 'Оплата бонусов', BONUS_PAYMENT_LINES),
    ('bonus_reversal', 'Сторно начислений бонусов', BONUS_REVERSAL_LINES),
]
# Все три вида проводок уже имеют знак в источнике. Не инвертируем оплаты
# или сторно и не пересчитываем начисления из процентов при построении отчёта.
BONUS_LINES = BONUS_ACCRUAL_LINES + BONUS_PAYMENT_LINES + BONUS_REVERSAL_LINES
INVESTMENT_LINE = 'Покупка портфелей (цессия)'
# Денежные потоки финансирования не участвуют в операционной прибыли, но входят
# в чистую прибыль / кэш-флоу. Единый список используется всеми отчётами.
FINANCING_LINES = [
    INTERNAL_TRANSFER_LINE,
    'Займ приход',
    'Возврат тела займа',
    'Чужие деньги',
    'Дивиденды учредителям',
]

PROFIT_LINES = REVENUE_LINES + VARIABLE_LINES + FIXED_LINES
AFTER_BONUS_LINES = PROFIT_LINES + BONUS_LINES
ALL_LINES = AFTER_BONUS_LINES + [INVESTMENT_LINE] + FINANCING_LINES
PROFIT_DETAIL_GROUPS = {
    'profit': PROFIT_LINES,
    'after_bonus': AFTER_BONUS_LINES,
    'net_profit': ALL_LINES,
}

SECTIONS = [
    ('  ВЫРУЧКА', REVENUE_LINES, 'Итого выручка'),
    ('  РАСХОДЫ ПЕРЕМЕННЫЕ', VARIABLE_LINES, 'Итого переменные'),
    ('  РАСХОДЫ ПОСТОЯННЫЕ', FIXED_LINES, 'Итого постоянные'),
]

# В анализе изменений остаток на начало не смешивается с оборотами периода:
# это балансовая величина, а не доход/расход. Для сверки кэш-флоу с Свод1
# остаток показываем отдельным мостом после операционной прибыли.
COMPARISON_FIXED_LINES = [line for line in FIXED_LINES if line != OPENING_BALANCE_LINE]
COMPARISON_SECTIONS = [
    ('  ВЫРУЧКА', REVENUE_LINES, 'Итого выручка'),
    ('  РАСХОДЫ ПЕРЕМЕННЫЕ', VARIABLE_LINES, 'Итого переменные'),
    ('  РАСХОДЫ ПОСТОЯННЫЕ', COMPARISON_FIXED_LINES, 'Итого постоянные'),
]
PROFIT_DETAIL_GROUPS.update({
    'operating_profit': REVENUE_LINES + VARIABLE_LINES + COMPARISON_FIXED_LINES,
    'gross_margin': REVENUE_LINES + VARIABLE_LINES,
})


def financial_tail():
    """Одинаковые статьи и формулы после прибыли во всех П&Л-отчётах.

    Подытоги — только представление, а не слагаемые других итогов: каждый
    результат суммируется непосредственно по уникальным исходным статьям.
    """
    rows = [{'kind': 'header', 'label': '  БОНУСЫ РУКОВОДИТЕЛЕЙ'}]
    for key, label, lines in BONUS_GROUPS:
        rows.extend({'kind': 'line', 'label': line, 'lines': [line]} for line in lines)
        rows.append({'kind': 'subtotal', 'label': label, 'lines': lines, 'group': key})
    rows.extend([
        {'kind': 'subtotal', 'label': 'Прибыль после бонусов', 'lines': AFTER_BONUS_LINES,
         'detail_group': 'after_bonus'},
        {'kind': 'header', 'label': '  ИНВЕСТИЦИИ В ПОРТФЕЛИ'},
        {'kind': 'line', 'label': INVESTMENT_LINE, 'lines': [INVESTMENT_LINE]},
        {'kind': 'header', 'label': '  ФИНАНСИРОВАНИЕ'},
    ])
    rows.extend({'kind': 'line', 'label': line, 'lines': [line]} for line in FINANCING_LINES)
    rows.extend([
        {'kind': 'subtotal', 'label': 'Итого финансирование', 'lines': FINANCING_LINES},
        {'kind': 'total', 'label': '💰 ЧИСТАЯ ПРИБЫЛЬ / КЭШ ФЛОУ', 'lines': ALL_LINES,
         'detail_group': 'net_profit'},
    ])
    return rows


def _monthly_financial_tail(by_line, detail=None):
    rows = financial_tail()
    for row in rows:
        if row['kind'] == 'header':
            continue
        row['vals'] = _series(_sum_lines(by_line, row['lines']))
        row['focus'] = 'statya'
        if detail is not None and row['kind'] == 'line':
            line_detail = detail.get(row['label'], {})
            row['detail'] = [line_detail.get(m, []) for m in range(1, 13)]
    return rows


def line_bucket(line):
    """Единая классификация строки для отчётов с денежными блоками."""
    if line in REVENUE_LINES:
        return 'revenue'
    if line in VARIABLE_LINES:
        return 'variable'
    if line in FIXED_LINES:
        return 'fixed'
    if line in BONUS_LINES:
        return 'bonus'
    if line == INVESTMENT_LINE:
        return 'investment'
    if line in FINANCING_LINES:
        return 'financing'
    return None


def _empty_months():
    return {m: 0.0 for m in range(1, 13)}


def _alloc_where(allocation='all'):
    """С учётом распределения (по умолчанию, 'all') — берём обе строки
    "Распределение" (до распределения + распределение), т.е. без фильтра.
    Без учёта ('no_alloc') — только строки "до распределения", отбрасываем
    распределённую по проектам часть постоянных затрат целиком. Тот же принцип,
    что investment_report._cost_case()."""
    return " AND allocation = 'до распределения'" if allocation == 'no_alloc' else ''


def _fetch_year(year, pf, allocation='all'):
    """{line: {month: amount_thousands}} для всех ALL_LINES за год."""
    rows = query(
        f'''SELECT extract(month FROM period)::int AS m, line, SUM(amount) / 1000.0 AS val
           FROM reporting.pl_monthly
           WHERE extract(year FROM period) = %s AND pf = %s AND line = ANY(%s){_alloc_where(allocation)}
           GROUP BY 1, 2''',
        (year, pf, ALL_LINES)
    )
    by_line = defaultdict(_empty_months)
    for r in rows:
        by_line[r['line']][r['m']] = r['val']
    return by_line


def _fetch_all_years(years, pf, allocation='all'):
    """{year: {line: {month: amount_thousands}}} одним запросом на все года сразу."""
    rows = query(
        f'''SELECT extract(year FROM period)::int AS y, extract(month FROM period)::int AS m,
                  line, SUM(amount) / 1000.0 AS val
           FROM reporting.pl_monthly
           WHERE extract(year FROM period) = ANY(%s) AND pf = %s AND line = ANY(%s){_alloc_where(allocation)}
           GROUP BY 1, 2, 3''',
        (years, pf, ALL_LINES)
    )
    by_year = {y: defaultdict(_empty_months) for y in years}
    for r in rows:
        by_year[r['y']][r['line']][r['m']] = r['val']
    return by_year


def _sum_lines(by_line, lines, months=range(1, 13)):
    total = _empty_months()
    for line in lines:
        vals = by_line.get(line, {})
        for m in months:
            total[m] += vals.get(m, 0.0)
    return total


def _series(d):
    return [d[m] for m in range(1, 13)]


def _is_all_zero(vals):
    return all(abs(v) < 0.005 for v in vals)


def _fetch_statya3_detail(year, pf, lines, allocation='all'):
    """{line: {month: [{stat3, val}, ...]}} — для подсказки при наведении, из
    reporting.pl_monthly_stat3 (не из "живой" FinancialData — там широкий запрос
    на год выполняется секунды, таблица не помещается в кеш на этом тарифе)."""
    rows = query(
        f'''SELECT extract(month FROM period)::int AS m, line, stat3, SUM(amount) / 1000.0 AS val
           FROM reporting.pl_monthly_stat3
           WHERE extract(year FROM period) = %s AND pf = %s AND line = ANY(%s){_alloc_where(allocation)}
           GROUP BY 1, 2, 3''',
        (year, pf, lines)
    )
    detail = defaultdict(lambda: defaultdict(list))
    for r in rows:
        detail[r['line']][r['m']].append({'stat3': r['stat3'], 'val': r['val']})
    for line, months in detail.items():
        for m in months:
            months[m].sort(key=lambda d: -abs(d['val']))
    return detail


def svod1(year, pf='факт', allocation='all'):
    """Свод1: П&Л по месяцам одного года. Строки, пустые за весь период
    (сейчас неактуальные для этого п_ф в текущей классификации БД), не показываем —
    как только по ним появятся данные, они вернутся сами. Для каждой строки
    добавлена детализация до СтатьяУровень3 (row['detail'][m]) — используется
    подсказкой при наведении на клиенте, без дополнительных запросов.
    allocation: 'all' (с распределением затрат, по умолчанию) / 'no_alloc' (без)."""
    by_line = _fetch_year(year, pf, allocation)
    # Инвестиции/Финансирование кликабельны так же, как Выручка/Переменные/Постоянные —
    # тултип до СтатьяУровень3 нужен и для них, поэтому считаем деталь сразу на весь набор.
    statya3_detail = _fetch_statya3_detail(year, pf, ALL_LINES, allocation)
    rows = []
    section_totals = {}

    for header, lines, total_label in SECTIONS:
        focus = 'projects' if lines is REVENUE_LINES else 'statya'
        rows.append({'kind': 'header', 'label': header})
        for line in lines:
            vals = _series(by_line.get(line, _empty_months()))
            if _is_all_zero(vals):
                continue
            line_detail = statya3_detail.get(line, {})
            rows.append({
                'kind': 'line', 'label': line, 'lines': [line], 'vals': vals, 'focus': focus,
                'detail': [line_detail.get(m, []) for m in range(1, 13)],
            })
        total = _sum_lines(by_line, lines)
        section_totals[total_label] = total
        rows.append({'kind': 'subtotal', 'label': total_label, 'lines': lines, 'vals': _series(total)})

    profit = _empty_months()
    for m in range(1, 13):
        profit[m] = (section_totals['Итого выручка'][m] + section_totals['Итого переменные'][m]
                     + section_totals['Итого постоянные'][m])
    rows.append({'kind': 'total', 'label': 'ПРИБЫЛЬ', 'lines': PROFIT_LINES, 'detail_group': 'profit', 'vals': _series(profit)})
    rows.extend(_monthly_financial_tail(by_line, statya3_detail))
    net_profit = _sum_lines(by_line, ALL_LINES)

    gm = _empty_months()
    for m in range(1, 13):
        gm[m] = section_totals['Итого выручка'][m] + section_totals['Итого переменные'][m]

    for row in rows:
        if 'vals' in row:
            row['vals'] = row['vals'] + [sum(row['vals'])]

    return {
        'rows': rows, 'months': MONTHS_RU + ['Итого'], 'profit': _series(profit), 'net_profit': _series(net_profit),
        'revenue_series': _series(section_totals['Итого выручка']),
        'variable_series': _series(section_totals['Итого переменные']),
        'fixed_series': _series(section_totals['Итого постоянные']),
        'gm_series': _series(gm),
    }


def get_available_years():
    rows = query('SELECT DISTINCT extract(year FROM period)::int AS y FROM reporting.pl_monthly ORDER BY 1')
    return [r['y'] for r in rows]


def get_pf_values():
    rows = query('SELECT DISTINCT pf FROM reporting.pl_monthly ORDER BY 1')
    return [r['pf'] for r in rows]


def get_projects():
    rows = query(
        '''SELECT DISTINCT project FROM reporting.pl_monthly
           WHERE project ILIKE '(DCA)%%' OR project ILIKE '(DP)%%' ORDER BY 1'''
    )
    return [r['project'] for r in rows]


def get_projects_with_type():
    """Справочник проектов для мультиселекта на Dashboard1/2: [(tip_project_1, [name, ...])]."""
    rows = query('SELECT "name", tip_project_1 FROM public.projects ORDER BY tip_project_1, "name"')
    groups = defaultdict(list)
    for r in rows:
        groups[r['tip_project_1'] or 'Прочие'].append(r['name'])
    return sorted(groups.items())


def _fetch_year_by_project(year, pf, lines, allocation='all'):
    rows = query(
        f'''SELECT extract(month FROM period)::int AS m, project, SUM(amount) / 1000.0 AS val
           FROM reporting.pl_monthly
           WHERE extract(year FROM period) = %s AND pf = %s AND line = ANY(%s){_alloc_where(allocation)}
           GROUP BY 1, 2''',
        (year, pf, lines)
    )
    by_project = defaultdict(_empty_months)
    for r in rows:
        by_project[r['project']][r['m']] = r['val']
    return by_project


_PROJECT_TYPE_CACHE = None


def _project_type_map():
    """{project_name: (tip_project_1, tip_project_2)} — из public.projects; кэш на процесс
    (справочник маленький и меняется редко, но переживём рестарт процесса при деплое)."""
    global _PROJECT_TYPE_CACHE
    if _PROJECT_TYPE_CACHE is None:
        rows = query('SELECT "name", tip_project_1, tip_project_2 FROM public.projects')
        _PROJECT_TYPE_CACHE = {r['name']: (r['tip_project_1'] or 'Прочие', r['tip_project_2'] or 'Прочие') for r in rows}
    return _PROJECT_TYPE_CACHE


def _project_hierarchy_from_dict(by_project, section_id):
    """Общая сборка свёрнутой по умолчанию 3-уровневой иерархии tip_project_1 ->
    tip_project_2 -> проект из уже посчитанного {project: {month: val}} — используется
    и для секций-строк (выручка/переменные/постоянные), и для производных (GM)."""
    type_map = _project_type_map()

    tree = defaultdict(lambda: defaultdict(list))
    for p in by_project:
        tip1, tip2 = type_map.get(p, ('Прочие', 'Прочие'))
        tree[tip1][tip2].append(p)

    rows = []
    for i1, tip1 in enumerate(sorted(tree)):
        row_id1 = f'{section_id}-{i1}'
        tip1_total = _empty_months()
        for tip2, projects in tree[tip1].items():
            for p in projects:
                for m in range(1, 13):
                    tip1_total[m] += by_project[p][m]
        rows.append({
            'kind': 'subtotal', 'label': tip1, 'vals': _series(tip1_total),
            'level': 1, 'row_id': row_id1, 'parent_id': None,
        })
        for i2, tip2 in enumerate(sorted(tree[tip1])):
            row_id2 = f'{row_id1}-{i2}'
            projects = tree[tip1][tip2]
            tip2_total = _sum_lines(by_project, projects)
            rows.append({
                'kind': 'subtotal', 'label': tip2, 'vals': _series(tip2_total),
                'level': 2, 'row_id': row_id2, 'parent_id': row_id1,
            })
            for p in sorted(projects):
                rows.append({
                    'kind': 'line', 'label': p, 'vals': _series(by_project[p]),
                    'level': 3, 'row_id': f'{row_id2}-{p}', 'parent_id': row_id2,
                })
    return rows


def _project_hierarchy(year, pf, lines, section_id, allocation='all'):
    """Свёрнутая по умолчанию 3-уровневая иерархия: tip_project_1 -> tip_project_2 ->
    проект (справочник public.projects; проекты не из справочника — в "Прочие"). Полное
    разбиение — сумма всех строк уровня 1 точно равна итогу секции."""
    by_project = _fetch_year_by_project(year, pf, lines, allocation)
    return _project_hierarchy_from_dict(by_project, section_id)


def _project_hierarchy_gm(year, pf, section_id, allocation='all'):
    """GM по портфелям = выручка + переменные по каждому проекту (переменные уже со
    знаком минус — как и для итогового GM в svod2/overview, просто складываем)."""
    revenue_by_project = _fetch_year_by_project(year, pf, REVENUE_LINES, allocation)
    variable_by_project = _fetch_year_by_project(year, pf, VARIABLE_LINES, allocation)
    gm_by_project = defaultdict(_empty_months)
    for p in set(revenue_by_project) | set(variable_by_project):
        for m in range(1, 13):
            gm_by_project[p][m] = revenue_by_project[p][m] + variable_by_project[p][m]
    return _project_hierarchy_from_dict(gm_by_project, section_id)


def svod2(year, pf='факт', allocation='all'):
    """Свод2: Свод1, но ВЫРУЧКА/ПЕРЕМЕННЫЕ/ПОСТОЯННЫЕ разбиты по иерархии портфелей
    tip_project_1 -> tip_project_2 -> проект (public.projects), свёрнуто по умолчанию."""
    by_line = _fetch_year(year, pf, allocation)
    revenue_total = _sum_lines(by_line, REVENUE_LINES)
    variable_total = _sum_lines(by_line, VARIABLE_LINES)
    fixed_total = _sum_lines(by_line, FIXED_LINES)

    rows = []
    rows.append({'kind': 'header', 'label': '  ВЫРУЧКА'})
    rows.append({'kind': 'total', 'label': 'Итого выручка', 'vals': _series(revenue_total)})
    rows.extend(_project_hierarchy(year, pf, REVENUE_LINES, 'rev', allocation))

    rows.append({'kind': 'header', 'label': '  РАСХОДЫ ПЕРЕМЕННЫЕ'})
    rows.append({'kind': 'total', 'label': 'Итого переменные', 'vals': _series(variable_total)})
    rows.extend(_project_hierarchy(year, pf, VARIABLE_LINES, 'var', allocation))

    gm_total = _empty_months()
    for m in range(1, 13):
        gm_total[m] = revenue_total[m] + variable_total[m]
    rows.append({'kind': 'header', 'label': '  GM (Выручка + Переменные)'})
    rows.append({'kind': 'total', 'label': 'GM', 'vals': _series(gm_total)})
    rows.extend(_project_hierarchy_gm(year, pf, 'gm', allocation))

    rows.append({'kind': 'header', 'label': '  РАСХОДЫ ПОСТОЯННЫЕ'})
    rows.append({'kind': 'total', 'label': 'Итого постоянные', 'vals': _series(fixed_total)})
    rows.extend(_project_hierarchy(year, pf, FIXED_LINES, 'fix', allocation))

    profit = _empty_months()
    for m in range(1, 13):
        profit[m] = revenue_total[m] + variable_total[m] + fixed_total[m]
    rows.append({'kind': 'total', 'label': 'ПРИБЫЛЬ', 'lines': PROFIT_LINES, 'detail_group': 'profit', 'vals': _series(profit)})
    rows.extend(_monthly_financial_tail(by_line))

    for row in rows:
        if 'vals' in row:
            row['vals'] = row['vals'] + [sum(row['vals'])]

    return {'rows': rows, 'months': MONTHS_RU + ['Итого'], 'profit': _series(profit),
            'net_profit': _series(_sum_lines(by_line, ALL_LINES))}


def unit_pl(pf_history='факт', pf_forecast='прогноз', start=None, end=None, allocation='all'):
    """UNIT+PL: факт там, где он есть, иначе выбранный прогноз/план.
    start/end — индексы диапазона (включительно) в полном списке периодов; None = весь ряд."""
    years = get_available_years()
    rows_by_line = {line: [] for line in ALL_LINES}
    period_labels = []
    periods_meta = []

    fact_by_year = _fetch_all_years(years, pf_history, allocation)
    plan_by_year = _fetch_all_years(years, pf_forecast, allocation)

    profit_series = []
    net_profit_series = []

    for y in years:
        fact = fact_by_year[y]
        plan = plan_by_year[y]
        for m in range(1, 13):
            has_fact = any(fact.get(line, {}).get(m, 0.0) != 0.0 for line in ALL_LINES)
            src = fact if has_fact else plan
            pf = pf_history if has_fact else pf_forecast
            label = f'{MONTHS_RU[m - 1]} {y}'
            period_labels.append(label)
            periods_meta.append({'label': label, 'year': y, 'month': m, 'pf': pf})
            for line in ALL_LINES:
                rows_by_line[line].append(src.get(line, {}).get(m, 0.0))

    def col_sum(lines, idx):
        return sum(rows_by_line[line][idx] for line in lines)

    n_full = len(period_labels)
    for i in range(n_full):
        rev = col_sum(REVENUE_LINES, i)
        var = col_sum(VARIABLE_LINES, i)
        fix = col_sum(FIXED_LINES, i)
        profit = rev + var + fix
        bonus = col_sum(BONUS_LINES, i)
        fin = col_sum(FINANCING_LINES, i)
        inv = rows_by_line[INVESTMENT_LINE][i]
        profit_series.append(profit)
        net_profit_series.append(bonus + fin + inv + profit)

    start = start if start is not None and 0 <= start < n_full else 0
    end = end if end is not None and start <= end < n_full else n_full - 1
    sl = slice(start, end + 1)

    def endpoint_delta(vals):
        rng = vals[sl]
        return (rng[-1] - rng[0]) if len(rng) > 1 else 0.0

    rows = []
    all_profit_lines = REVENUE_LINES + VARIABLE_LINES + FIXED_LINES

    for header, lines, total_label in SECTIONS:
        rows.append({'kind': 'header', 'label': header})
        for line in lines:
            vals = rows_by_line[line]
            rows.append({'kind': 'line', 'label': line, 'lines': [line],
                         'vals': vals[sl], 'endpoint_delta': endpoint_delta(vals)})
        subtotal_vals = [col_sum(lines, i) for i in range(n_full)]
        rows.append({'kind': 'subtotal', 'label': total_label, 'lines': lines,
                     'vals': subtotal_vals[sl], 'endpoint_delta': endpoint_delta(subtotal_vals)})
    rows.append({'kind': 'total', 'label': 'ПРИБЫЛЬ', 'lines': all_profit_lines,
                 'detail_group': 'profit',
                 'vals': profit_series[sl], 'endpoint_delta': endpoint_delta(profit_series)})
    for spec in financial_tail():
        row = dict(spec)
        if row['kind'] != 'header':
            vals = [col_sum(row['lines'], i) for i in range(n_full)]
            row.update(vals=vals[sl], endpoint_delta=endpoint_delta(vals))
        rows.append(row)

    revenue_series = [col_sum(REVENUE_LINES, i) for i in range(n_full)]
    cost_series = [col_sum(VARIABLE_LINES, i) + col_sum(FIXED_LINES, i) for i in range(n_full)]

    return {
        'rows': rows,
        'pf_forecast': pf_forecast,
        'periods': period_labels[sl],
        'periods_meta': periods_meta[sl],
        'full_periods_meta': periods_meta,
        'start_idx': start, 'end_idx': end,
        'profit': profit_series[sl], 'net_profit': net_profit_series[sl],
        'revenue_series': revenue_series[sl], 'cost_series': cost_series[sl],
        'endpoint_a': periods_meta[end], 'endpoint_b': periods_meta[start],
    }


def _batched_fetch(lines, years, month, pf, dim=None, projects=None, allocation='all'):
    """Одним проходом (2 запроса: месяц + накопительно) тянет суммы по всем годам сразу,
    опционально разбитые по dim (имя колонки, либо список колонок, например ['line','project'])
    и отфильтрованные по списку проектов. Возвращает (month_map, ytd_map), ключ — год,
    либо (год, *значения dim)."""
    dims = [] if dim is None else ([dim] if isinstance(dim, str) else list(dim))
    group_cols = ['extract(year FROM period)::int AS y'] + dims
    group_sql = ', '.join(group_cols)
    group_by = ', '.join(str(i + 1) for i in range(len(group_cols)))
    project_filter = ' AND project = ANY(%s)' if projects else ''

    def run(month_cmp):
        sql = f'''SELECT {group_sql}, SUM(amount) / 1000.0 AS val FROM reporting.pl_monthly
                  WHERE pf = %s AND line = ANY(%s) AND extract(year FROM period) = ANY(%s)
                    AND extract(month FROM period) {month_cmp} %s{project_filter}{_alloc_where(allocation)}
                  GROUP BY {group_by}'''
        params = [pf, lines, years, month]
        if projects:
            params.append(projects)
        return query(sql, params)

    def to_map(rows):
        if dims:
            return {(r['y'], *(r[d] for d in dims)): float(r['val'] or 0) for r in rows}
        return {r['y']: float(r['val'] or 0) for r in rows}

    return to_map(run('=')), to_map(run('<='))


def default_series_deltas(years):
    """Дефолт: факт(N-1), прогноз(N), факт(N) + отклонения факт(N)-факт(N-1) и
    факт(N)-прогноз(N), где N — последний доступный год."""
    if not years:
        return [], []
    latest = max(years)
    sorted_years = sorted(years)
    prev = latest - 1 if (latest - 1) in years else (sorted_years[-2] if len(sorted_years) > 1 else latest)
    series = [('факт', prev), ('прогноз', latest), ('факт', latest)]
    deltas = [(2, 0), (2, 1)]
    return series, deltas


def _series_row(label, series, deltas, month_map, ytd_map, bold=False, lines=None, project=None, polarity=1):
    """polarity: +1 — рост показателя это хорошо (зелёный при Δ>0), по умолчанию;
    -1 — для показателей вроде остатка долга, где рост это плохо (зелёный при Δ<0)."""
    sm = [month_map.get(key, 0.0) for key in series]
    sy = [ytd_map.get(key, 0.0) for key in series]
    return {
        'kind': 'subtotal' if bold else 'line',
        'label': label,
        'series_month': sm,
        'series_ytd': sy,
        'delta_month': [sm[i] - sm[j] for i, j in deltas],
        'delta_ytd': [sy[i] - sy[j] for i, j in deltas],
        'lines': lines,
        'project': project,
        'polarity': polarity,
    }


def dashboard2(month, series, deltas, projects=None, allocation='all'):
    """Dashboard2: Свод1-строки за один месяц, настраиваемые колонки сравнения
    (series = [(pf, year), ...], deltas = [(i, j), ...] => series[i]-series[j]),
    опционально отфильтровано по проектам. Кол-во SQL = 2 × число разных pf в series."""
    by_pf = defaultdict(set)
    for pf, year in series:
        by_pf[pf].add(year)

    month_map, ytd_map = {}, {}
    for pf, years_set in by_pf.items():
        m, y = _batched_fetch(ALL_LINES, sorted(years_set), month, pf, dim='line', projects=projects, allocation=allocation)
        for (yr, line), v in m.items():
            month_map[(pf, yr, line)] = v
        for (yr, line), v in y.items():
            ytd_map[(pf, yr, line)] = v

    def comparison_row(label, lines, bold=False):
        mm = {(pf, yr): sum(month_map.get((pf, yr, line), 0.0) for line in lines) for pf, yr in series}
        ym = {(pf, yr): sum(ytd_map.get((pf, yr, line), 0.0) for line in lines) for pf, yr in series}
        return _series_row(label, series, deltas, mm, ym, bold=bold, lines=lines, project=projects)

    rows = []

    def add_section(header, lines):
        rows.append({'kind': 'header', 'label': header})
        for line in lines:
            row = comparison_row(line, [line])
            if _is_all_zero(row['series_month']) and _is_all_zero(row['series_ytd']):
                continue
            rows.append(row)

    def add_profit(label, group):
        row = comparison_row(label, PROFIT_DETAIL_GROUPS[group], bold=True)
        row['detail_group'] = group
        rows.append(row)

    for header, lines, total_label in SECTIONS:
        add_section(header, lines)
        rows.append(comparison_row(total_label, lines, bold=True))
    add_profit('ПРИБЫЛЬ', 'profit')
    for spec in financial_tail():
        if spec['kind'] == 'header':
            rows.append(spec)
        else:
            row = comparison_row(spec['label'], spec['lines'], bold=spec['kind'] != 'line')
            row.update(spec)
            rows.append(row)
    return {'rows': rows, 'series': series, 'deltas': deltas, 'month_name': MONTHS_RU[month - 1]}


def _months_between(start, end):
    """Количество календарных месяцев в замкнутом диапазоне."""
    return (end.year - start.year) * 12 + end.month - start.month + 1


def _period_label(start, end, mode='period'):
    if start == end:
        label = f'{MONTHS_FULL_RU[start.month - 1]} {start.year}'
    elif start.year == end.year:
        label = f'{MONTHS_FULL_RU[start.month - 1]} — {MONTHS_FULL_RU[end.month - 1]} {end.year}'
    else:
        label = (
            f'{MONTHS_FULL_RU[start.month - 1]} {start.year} — '
            f'{MONTHS_FULL_RU[end.month - 1]} {end.year}'
        )
    return f'{label} · накопительно' if mode == 'ytd' else label


def _comparison_period(start, end, mode):
    start = start.replace(day=1)
    end = end.replace(day=1)
    if start > end:
        raise ValueError('Начало периода не может быть позже окончания')
    effective_start = date(end.year, 1, 1) if mode == 'ytd' else start
    return {
        'selected_start': start,
        'selected_end': end,
        'start': effective_start,
        'end': end,
        'months_count': _months_between(effective_start, end),
        'label': _period_label(effective_start, end, mode),
    }


def _comparison_delta(value_a, value_b):
    delta = value_b - value_a
    if abs(value_a) < 0.005:
        percent = 0.0 if abs(value_b) < 0.005 else None
    else:
        percent = delta / abs(value_a) * 100.0
    return delta, percent


def svod1_month_review(year, month=None, allocation='all', *, live=False, cached_only=False):
    """Месяц и январь–выбранный месяц против прогноза и прошлого года, тыс. руб."""
    # A manual recalculation can see a completed KNIME load before the periodic
    # refresh of pl_monthly. The same line whitelist and sums apply to both sources.
    source = 'reporting.pl_monthly'
    if live:
        source = '''(SELECT "Период" AS period, "Строка отчета" AS line,
                            COALESCE(NULLIF(trim("Проект"), ''), '(без проекта)') AS project,
                            COALESCE(NULLIF(trim("СтатьяУровень3"), ''), '(без статьи)') AS stat3,
                            COALESCE(NULLIF(trim("Контрагент_report"), ''), '(без подразделения)') AS dept,
                            "п_ф" AS pf, "Распределение" AS allocation, "Сумма" AS amount
                     FROM public."FinancialData") AS entries'''
    today = date.today().replace(day=1)
    if month is None:
        latest = query(
            f'''SELECT max(period) AS period FROM {source}
                WHERE pf = 'факт' AND line = ANY(%s) AND amount IS NOT NULL
                  AND period BETWEEN %s AND %s AND period < %s{_alloc_where(allocation)}''',
            (ALL_LINES, date(year, 1, 1), date(year, 12, 1), today),
        )[0]['period']
        month = latest.month if latest else None
    result = {'month': month, 'months': MONTHS_FULL_RU}
    if month is None:
        return result

    period = date(year, month, 1)
    prior_start = date(year - 1, 1, 1) if year > 1 else None
    prior_end = date(year - 1, month, 1) if year > 1 else None
    where = f'''WHERE ((period BETWEEN %s AND %s AND pf IN ('факт', 'прогноз'))
                OR (period BETWEEN %s AND %s AND pf = 'факт'))
              AND line = ANY(%s) AND amount IS NOT NULL{_alloc_where(allocation)}'''
    if live:
        breakdown = f'''SELECT period, pf, line, CASE WHEN grouping(project)=0 THEN 'project'
                                      WHEN grouping(stat3)=0 THEN 'subitem' ELSE 'dept' END AS kind,
                               coalesce(project, stat3, dept) AS name, sum(amount) / 1000.0 AS value
                        FROM {source} {where}
                        GROUP BY GROUPING SETS ((period,pf,line,project), (period,pf,line,stat3), (period,pf,line,dept))
                        HAVING grouping(dept)=1 OR line IN ('ФОТ постоянный','ФОТ переменный','Премия за изъятие авто')'''
    else:
        dept_source = "SELECT period,pf,line,NULL::text,amount,'dept',dept FROM reporting.fot_monthly"
        if allocation == 'no_alloc' and not cached_only:
            # The scheduled payroll view combines both allocation modes.
            dept_source = '''SELECT "Период","п_ф","Строка отчета","Распределение","Сумма",'dept',
                                    COALESCE(NULLIF(trim("Контрагент_report"), ''), '(без подразделения)')
                             FROM public."FinancialData"
                             WHERE "Строка отчета" IN ('ФОТ постоянный','ФОТ переменный','Премия за изъятие авто')'''
        breakdown = f'''SELECT period, pf, line, kind, name, sum(amount) / 1000.0 AS value FROM (
                          SELECT period,pf,line,allocation,amount,'project' AS kind,project AS name FROM reporting.pl_monthly
                          UNION ALL
                          SELECT period,pf,line,allocation,amount,'subitem',stat3 FROM reporting.pl_monthly_stat3
                          UNION ALL
                          {dept_source}
                        ) AS entries {where} GROUP BY period,pf,line,kind,name'''
    rows = query(breakdown, (date(year, 1, 1), period, prior_start, prior_end, ALL_LINES))
    monthly = defaultdict(lambda: defaultdict(float))
    cumulative = defaultdict(lambda: defaultdict(float))
    month_detail = defaultdict(lambda: defaultdict(float))
    ytd_detail = defaultdict(lambda: defaultdict(float))
    coverage = defaultdict(set)
    for row in rows:
        booked, pf, line = row['period'], row['pf'], row['line']
        if booked > today and pf == 'факт':
            continue
        key = (booked.year, pf)
        value = float(row['value'])
        detail_key = (row.get('kind', 'project'), line, row.get('name') or '(без проекта)')
        ytd_detail[key][detail_key] += value
        if booked.month == month:
            month_detail[key][detail_key] += value
        if detail_key[0] != 'project':
            continue  # Subarticles describe the same money as the project totals.
        cumulative[key][line] += value
        coverage[key].add(booked.month)
        if booked.month == month:
            monthly[key][line] += value

    scenarios = [(year, 'факт'), (year, 'прогноз'), (year - 1, 'факт')]
    month_name = MONTHS_FULL_RU[month - 1]
    month_label = f'{month_name} {year}'
    ytd_label = f'Январь — {month_name.lower()} {year}' if month > 1 else month_label
    windows = []
    for title, label, source_values, expected in (
        ('За месяц', month_label, monthly, {month}),
        ('С начала года', ytd_label, cumulative, set(range(1, month + 1))),
    ):
        periods = [source_values[key] for key in scenarios]
        if period > today:
            periods[0] = {}
        missing = [sorted(expected - coverage[key]) for key in scenarios]
        window = _shareholder_comparison(periods, missing)
        breakdown = ytd_detail if source_values is cumulative else month_detail
        window['details'] = [breakdown[key] for key in scenarios]
        window.update(title=title, label=label)
        if source_values is cumulative:
            window['gaps'] = [
                (name, ', '.join(MONTHS_RU[m - 1].lower() for m in gaps))
                for name, gaps in zip(('Факт', 'Прогноз', f'Факт {year - 1}'), missing) if gaps
            ]
        windows.append(window)
    return dict(result, windows=windows, partial=period == today, future=period > today,
                month_name=month_name)


def _cash_flow_drivers(current, baseline):
    changes = [{'name': line, 'delta': current.get(line, 0) - baseline.get(line, 0)}
               for line in ALL_LINES]
    changes = sorted((item for item in changes if item['delta'] != 0),
                     key=lambda item: (-abs(item['delta']), item['name']))
    positive = [item for item in changes if item['delta'] >= .05][:2]
    negative = [item for item in changes if item['delta'] <= -.05][:2]
    leaders = [item for item in changes if item in positive or item in negative]
    others = [item for item in changes if item not in leaders]
    return {'leaders': leaders, 'others': others, 'other_total': sum(item['delta'] for item in others)}


def _shareholder_comparison(periods, missing):
    current = periods[0]
    costs = VARIABLE_LINES + COMPARISON_FIXED_LINES

    def amounts(names, sign):
        # An absent scenario/metric is unknown. Individual absent lines within
        # a populated metric have no booked amount in the monthly view.
        return [sign * sum(source.get(n, 0) for n in names)
                if any(n in source for n in names) else None for source in periods]

    revenue = amounts(REVENUE_LINES, 1)
    expense = amounts(costs, -1)
    profit = [r - c if r is not None and c is not None else None for r, c in zip(revenue, expense)]

    def metric(label, amounts, polarity):
        deltas = []
        for base, gaps in zip(amounts[1:], missing[1:]):
            if amounts[0] is None or base is None or missing[0] or gaps:
                deltas.append(None)
            else:
                delta, pct = _comparison_delta(base, amounts[0])
                deltas.append({'value': delta, 'pct': pct if base >= .005 else None})
        return {'label': label, 'values': amounts, 'deltas': deltas, 'polarity': polarity}

    metrics = [metric('Выручка', revenue, 1), metric('Затраты', expense, -1),
               metric('Операционная прибыль', profit, 1),
               metric('Чистая прибыль / кэш флоу', amounts(ALL_LINES, 1), 1)]
    comparisons = []
    for index, title in enumerate(('К прогнозу', 'К прошлому году')):
        baseline = periods[index + 1]
        groups = []
        for row, names in zip(metrics[:2], (REVENUE_LINES, costs)):
            changes = []
            if row['deltas'][index] is not None:
                for name in names:
                    delta = (current.get(name, 0) - baseline.get(name, 0)) * row['polarity']
                    if abs(delta) >= .05:
                        changes.append({'name': name, 'delta': delta})
            changes.sort(key=lambda item: (-abs(item['delta']), item['name']))
            leaders = [next((item for item in changes if item['delta'] * direction > 0), None)
                       for direction in (1, -1)]
            groups.append({'metric': row, 'leaders': [item for item in leaders if item]})
        net_delta = metrics[3]['deltas'][index]
        comparisons.append({'title': title, 'groups': groups, 'profit_delta': metrics[2]['deltas'][index],
                            'net_delta': net_delta,
                            'drivers': _cash_flow_drivers(current, baseline) if net_delta is not None else None})
    return dict(metrics=metrics, comparisons=comparisons, has_actual=bool(current))


def period_comparison(start_a, end_a, start_b, end_b, mode='period', projects=None, allocation='all'):
    """Сравнение двух произвольных периодов в структуре Dashboard2.

    Источник жёстко ограничен фактом. ``period`` суммирует выбранные диапазоны,
    ``ytd`` считает каждый период с января по его конечный месяц. Все суммы
    возвращаются в тыс. руб., как в Dashboard2.
    """
    if mode not in ('period', 'ytd'):
        raise ValueError('Неизвестный режим расчёта')
    if allocation not in ('all', 'no_alloc'):
        raise ValueError('Неизвестный режим распределения затрат')

    period_a = _comparison_period(start_a, end_a, mode)
    period_b = _comparison_period(start_b, end_b, mode)
    all_lines = ALL_LINES
    project_filter = ' AND project = ANY(%s)' if projects else ''
    sql = f'''SELECT line,
                     COALESCE(SUM(amount) FILTER (WHERE period BETWEEN %s AND %s), 0) / 1000.0 AS value_a,
                     COALESCE(SUM(amount) FILTER (WHERE period BETWEEN %s AND %s), 0) / 1000.0 AS value_b
              FROM reporting.pl_monthly
              WHERE pf = %s AND line = ANY(%s)
                AND ((period BETWEEN %s AND %s) OR (period BETWEEN %s AND %s))
                {project_filter}{_alloc_where(allocation)}
              GROUP BY line'''
    params = [
        period_a['start'], period_a['end'], period_b['start'], period_b['end'],
        'факт', all_lines,
        period_a['start'], period_a['end'], period_b['start'], period_b['end'],
    ]
    if projects:
        params.append(projects)
    values = {
        row['line']: (float(row['value_a'] or 0), float(row['value_b'] or 0))
        for row in query(sql, params)
    }

    def make_row(label, lines, kind='line'):
        value_a = sum(values.get(line, (0.0, 0.0))[0] for line in lines)
        value_b = sum(values.get(line, (0.0, 0.0))[1] for line in lines)
        delta, delta_percent = _comparison_delta(value_a, value_b)
        return {
            'kind': kind,
            'label': label,
            'lines': list(lines),
            'detail_group': next((key for key, group in PROFIT_DETAIL_GROUPS.items() if group == lines), None),
            'value_a': value_a,
            'value_b': value_b,
            'delta': delta,
            'delta_percent': delta_percent,
            'monthly_average_a': value_a / period_a['months_count'],
            'monthly_average_b': value_b / period_b['months_count'],
        }

    rows = []
    detail_rows = []
    for header, lines, total_label in COMPARISON_SECTIONS:
        rows.append({'kind': 'header', 'label': header})
        for line in lines:
            row = make_row(line, [line])
            if abs(row['value_a']) < 0.005 and abs(row['value_b']) < 0.005:
                continue
            rows.append(row)
            detail_rows.append(row)
        rows.append(make_row(total_label, lines, kind='subtotal'))

    revenue = make_row('Выручка', REVENUE_LINES, kind='kpi')
    gross_margin = make_row('GM (валовая прибыль)', REVENUE_LINES + VARIABLE_LINES, kind='kpi')
    operating_profit = make_row(
        'Операционная прибыль',
        REVENUE_LINES + VARIABLE_LINES + COMPARISON_FIXED_LINES,
        kind='kpi',
    )
    fixed_costs = make_row('Постоянные расходы', COMPARISON_FIXED_LINES, kind='kpi')

    rows.append(make_row('Операционная прибыль', REVENUE_LINES + VARIABLE_LINES + COMPARISON_FIXED_LINES, kind='subtotal'))
    rows.append(make_row(OPENING_BALANCE_LINE, [OPENING_BALANCE_LINE]))
    rows.append(make_row('ПРИБЫЛЬ', PROFIT_LINES, kind='total'))
    for spec in financial_tail():
        if spec['kind'] == 'header':
            rows.append(spec)
        else:
            row = make_row(spec['label'], spec['lines'], kind=spec['kind'])
            rows.append(row)
            if row['kind'] == 'line':
                detail_rows.append(row)
    net_profit = make_row('Чистая прибыль / кэш флоу', ALL_LINES, kind='kpi')

    drivers = sorted(detail_rows, key=lambda row: -abs(row['delta']))[:8]
    return {
        'rows': rows,
        'kpis': [revenue, gross_margin, operating_profit, fixed_costs, net_profit],
        'drivers': drivers,
        'period_a': period_a,
        'period_b': period_b,
        'mode': mode,
        'fact_only': True,
        'opening_balance_excluded': True,
        'cash_flow_includes_opening_balance': True,
    }


def dashboard1(month, series, deltas, projects=None, top_n=12, allocation='all'):
    """Dashboard1: Свод2-разбивка по портфелям, настраиваемые колонки сравнения (см.
    dashboard2). Кол-во SQL = 2 × число разных pf в series."""
    all_lines = ALL_LINES
    by_pf = defaultdict(set)
    for pf, year in series:
        by_pf[pf].add(year)

    month_map, ytd_map = {}, {}
    for pf, years_set in by_pf.items():
        m, y = _batched_fetch(all_lines, sorted(years_set), month, pf, dim=['line', 'project'], projects=projects, allocation=allocation)
        for (yr, line, p), v in m.items():
            month_map[(pf, yr, line, p)] = v
        for (yr, line, p), v in y.items():
            ytd_map[(pf, yr, line, p)] = v

    def agg(data, pf, yr, lines, project=None):
        total = 0.0
        for (p_, y_, line_, proj_), v in data.items():
            if p_ == pf and y_ == yr and line_ in lines and (project is None or proj_ == project):
                total += v
        return total

    latest_pf, latest_year = series[-1]

    rows = []
    for header, lines, total_label in SECTIONS:
        rows.append({'kind': 'header', 'label': header})
        mm = {(pf, yr): agg(month_map, pf, yr, lines) for pf, yr in series}
        ym = {(pf, yr): agg(ytd_map, pf, yr, lines) for pf, yr in series}
        rows.append(_series_row(total_label, series, deltas, mm, ym, bold=True, lines=lines, project=projects))

        candidate_projects = projects or sorted(
            {p for (p_, y_, l_, p) in month_map if p_ == latest_pf and y_ == latest_year and l_ in lines},
            key=lambda p: -abs(agg(month_map, latest_pf, latest_year, lines, project=p))
        )[:top_n]
        for p in candidate_projects:
            mmp = {(pf, yr): agg(month_map, pf, yr, lines, project=p) for pf, yr in series}
            ymp = {(pf, yr): agg(ytd_map, pf, yr, lines, project=p) for pf, yr in series}
            row = _series_row(p, series, deltas, mmp, ymp, lines=lines, project=[p])
            if _is_all_zero(row['series_month']) and _is_all_zero(row['series_ytd']):
                continue
            rows.append(row)

        if lines is VARIABLE_LINES:
            gm_lines = REVENUE_LINES + VARIABLE_LINES
            mm_gm = {(pf, yr): agg(month_map, pf, yr, gm_lines) for pf, yr in series}
            ym_gm = {(pf, yr): agg(ytd_map, pf, yr, gm_lines) for pf, yr in series}
            rows.append(_series_row('GM (Валовая прибыль)', series, deltas, mm_gm, ym_gm, bold=True, lines=gm_lines, project=projects))
    for spec in [{'kind': 'total', 'label': 'ПРИБЫЛЬ', 'lines': PROFIT_LINES, 'detail_group': 'profit'}, *financial_tail()]:
        if spec['kind'] == 'header':
            rows.append(spec)
            continue
        mm = {(pf, yr): agg(month_map, pf, yr, spec['lines']) for pf, yr in series}
        ym = {(pf, yr): agg(ytd_map, pf, yr, spec['lines']) for pf, yr in series}
        row = _series_row(spec['label'], series, deltas, mm, ym,
                          bold=spec['kind'] != 'line', lines=spec['lines'], project=projects)
        row.update(spec)
        rows.append(row)
    return {'rows': rows, 'series': series, 'deltas': deltas, 'month_name': MONTHS_RU[month - 1]}


def portfolio_pl_summary(project, year=None, pf='факт', allocation='all'):
    """Выручка/переменные/постоянные расходы/GM по ОДНОМУ портфелю (проекту) —
    для чат-тула (вопросы про маржинальность конкретного портфеля). Переиспользует
    dashboard1() с фильтром projects=[project]: раз запрос уже ограничен одним
    проектом, его "Итого X" строки (обычно свод по компании) фактически и есть
    показатели этого портфеля. Возвращает None, если портфель не найден (в т.ч.
    по частичному регистронезависимому совпадению имени)."""
    all_projects = get_projects()
    match = next((p for p in all_projects if p == project), None)
    if match is None:
        match = next((p for p in all_projects if project.lower() in p.lower()), None)
    if match is None:
        return None
    if year is None:
        year = get_latest_period(pf).year
    latest = get_latest_period(pf)
    month = latest.month if latest.year == year else 12
    data = dashboard1(month, [(pf, year)], [], projects=[match], top_n=1, allocation=allocation)
    out = {'project': match, 'year': year, 'pf': pf, 'month_name': data['month_name']}
    wanted = {'Итого выручка': 'revenue', 'Итого переменные': 'variable_costs',
              'Итого постоянные': 'fixed_costs', 'GM (Валовая прибыль)': 'gm'}
    for row in data['rows']:
        key = wanted.get(row.get('label'))
        if key:
            out[key] = {'month': row['series_month'][0], 'ytd': row['series_ytd'][0]}
    if 'revenue' in out and 'gm' in out:
        rev_m, gm_m = out['revenue']['month'], out['gm']['month']
        rev_y, gm_y = out['revenue']['ytd'], out['gm']['ytd']
        out['gm_pct'] = {
            'month': (gm_m / rev_m * 100) if rev_m else None,
            'ytd': (gm_y / rev_y * 100) if rev_y else None,
        }
    return out


def cell_detail(lines, year, month, pf, projects=None, allocation='all', contragent=None, mode='month'):
    """Детализация ячейки Свод1/Dashboard2 (lines — список "Строка отчета", обычно
    одна строка, для итоговых строк — весь список секции): дерево
    СтатьяУровень3 -> Контрагент -> [{comment, amount, project}], плюс отдельно
    разбивка по проектам. Живой запрос к FinancialData — узкий фильтр
    (Строка отчета + Период + п_ф), под индекс idx_financialdata_line_period_pf,
    выполняется за единицы миллисекунд. contragent — доп. фильтр по "Контрагент"
    (используется ФОТ v3 для детализации начисления одному сотруднику)."""
    if isinstance(lines, str):
        lines = [lines]
    period = date(year, month, 1)
    if mode not in ('month', 'ytd'):
        raise ValueError('Неизвестный режим детализации')
    start = date(year, 1, 1) if mode == 'ytd' else period
    sql = '''SELECT "СтатьяУровень3" AS stat3, "Контрагент" AS contragent, "Комментарии" AS comment,
                    "Проект" AS project, "Сумма" AS amount
             FROM public."FinancialData"
             WHERE "Строка отчета" = ANY(%s) AND "Период" BETWEEN %s AND %s AND "п_ф" = %s'''
    params = [lines, start, period, pf]
    if projects:
        sql += ' AND "Проект" = ANY(%s)'
        params.append(projects)
    if contragent:
        sql += ' AND "Контрагент" = ANY(%s)'
        params.append(contragent)
    if allocation == 'no_alloc':
        sql += " AND \"Распределение\" = 'до распределения'"
    rows = query(sql, params)

    by_stat3 = {}
    by_project = defaultdict(float)
    total = 0.0
    for r in rows:
        amt = float(r['amount'] or 0)
        total += amt
        proj = (r['project'] or '').strip() or '(без проекта)'
        by_project[proj] += amt

        stat3 = (r['stat3'] or '').strip() or '(без статьи)'
        contragent = (r['contragent'] or '').strip() or '(без контрагента)'
        comment = (r['comment'] or '').strip()

        s = by_stat3.setdefault(stat3, {'total': 0.0, 'contragents': {}})
        s['total'] += amt
        c = s['contragents'].setdefault(contragent, {'total': 0.0, 'comments': []})
        c['total'] += amt
        if comment:
            c['comments'].append({'comment': comment, 'amount': amt, 'project': proj})

    stat3_list = []
    for stat3, s in by_stat3.items():
        contragents = []
        for contragent, c in s['contragents'].items():
            c['comments'].sort(key=lambda x: -abs(x['amount']))
            contragents.append({
                'contragent': contragent, 'total': c['total'],
                'comments': c['comments'][:50],
            })
        contragents.sort(key=lambda x: -abs(x['total']))
        stat3_list.append({'stat3': stat3, 'total': s['total'], 'contragents': contragents})
    stat3_list.sort(key=lambda x: -abs(x['total']))

    project_list = sorted(
        ({'project': p, 'total': t} for p, t in by_project.items()),
        key=lambda x: -abs(x['total'])
    )

    return {'total': total, 'by_statya3': stat3_list, 'by_project': project_list, 'row_count': len(rows)}


def _raw_group(lines, year, month, pf, projects=None, allocation='all', mode='month'):
    """{(project, stat3, contragent): amount} — живой запрос, узкий фильтр (под
    idx_financialdata_line_period_pf), для акт-анализа отклонений."""
    period = date(year, month, 1)
    if mode not in ('month', 'ytd'):
        raise ValueError('Неизвестный режим детализации')
    start = date(year, 1, 1) if mode == 'ytd' else period
    sql = '''SELECT "Проект" AS project, "СтатьяУровень3" AS stat3, "Контрагент" AS contragent,
                    SUM("Сумма") AS amount
             FROM public."FinancialData"
             WHERE "Строка отчета" = ANY(%s) AND "Период" BETWEEN %s AND %s AND "п_ф" = %s'''
    params = [lines, start, period, pf]
    if projects:
        sql += ' AND "Проект" = ANY(%s)'
        params.append(projects)
    if allocation == 'no_alloc':
        sql += " AND \"Распределение\" = 'до распределения'"
    sql += ' GROUP BY 1, 2, 3'
    result = {}
    for r in query(sql, params):
        key = (
            (r['project'] or '').strip() or '(без проекта)',
            (r['stat3'] or '').strip() or '(без статьи)',
            (r['contragent'] or '').strip() or '(без контрагента)',
        )
        result[key] = result.get(key, 0.0) + float(r['amount'] or 0)
    return result


def deviation_detail(lines, series_a, series_b, projects=None, top_n=20, allocation='all', mode='month'):
    """Акт-анализ отклонения между двумя срезами (series_a, series_b — каждый
    (pf, year, month)): топ-N (проект, СтатьяУровень3, Контрагент) по |разница|.
    Сортировка — сначала строки того же знака, что и общее отклонение (по
    убыванию модуля), затем строки противоположного знака (тоже по модулю)."""
    a = _raw_group(lines, series_a[1], series_a[2], series_a[0], projects, allocation, mode)
    b = _raw_group(lines, series_b[1], series_b[2], series_b[0], projects, allocation, mode)
    drivers = []
    for key in set(a) | set(b):
        va, vb = a.get(key, 0.0), b.get(key, 0.0)
        delta = va - vb
        if abs(delta) < 0.5:
            continue
        drivers.append({'project': key[0], 'stat3': key[1], 'contragent': key[2],
                         'a': va, 'b': vb, 'delta': delta})
    total_delta = sum(a.values()) - sum(b.values())
    drivers.sort(key=lambda d: (0 if (d['delta'] >= 0) == (total_delta >= 0) else 1, -abs(d['delta'])))
    return {'total_delta': total_delta, 'drivers': drivers[:top_n]}


def period_detail(lines, start, end, projects=None, allocation='all'):
    """Детализация суммы за диапазон факта до статьи, контрагента и комментария."""
    if isinstance(lines, str):
        lines = [lines]
    period = _comparison_period(start, end, 'period')
    sql = '''SELECT "СтатьяУровень3" AS stat3, "Контрагент" AS contragent,
                    "Комментарии" AS comment, "Проект" AS project,
                    SUM("Сумма") AS amount, COUNT(*) AS operation_count
             FROM public."FinancialData"
             WHERE "Строка отчета" = ANY(%s) AND "Период" BETWEEN %s AND %s
               AND "п_ф" = 'факт' '''
    params = [lines, period['start'], period['end']]
    if projects:
        sql += ' AND "Проект" = ANY(%s)'
        params.append(projects)
    if allocation == 'no_alloc':
        sql += " AND \"Распределение\" = 'до распределения'"
    sql += ' GROUP BY 1, 2, 3, 4'
    rows = query(sql, params)

    by_stat3 = {}
    by_project = defaultdict(float)
    total = 0.0
    row_count = 0
    for row in rows:
        amount = float(row['amount'] or 0)
        operations = int(row['operation_count'] or 0)
        total += amount
        row_count += operations
        project = (row['project'] or '').strip() or '(без проекта)'
        by_project[project] += amount

        stat3 = (row['stat3'] or '').strip() or '(без статьи)'
        contragent = (row['contragent'] or '').strip() or '(без контрагента)'
        comment = (row['comment'] or '').strip()
        section = by_stat3.setdefault(stat3, {'total': 0.0, 'contragents': {}})
        section['total'] += amount
        counterparty = section['contragents'].setdefault(
            contragent, {'total': 0.0, 'comments': []}
        )
        counterparty['total'] += amount
        if comment:
            if operations > 1:
                comment = f'{comment} · {operations} оп.'
            counterparty['comments'].append({
                'comment': comment, 'amount': amount, 'project': project,
            })

    stat3_list = []
    for stat3, section in by_stat3.items():
        counterparties = []
        for contragent, counterparty in section['contragents'].items():
            counterparty['comments'].sort(key=lambda item: -abs(item['amount']))
            counterparties.append({
                'contragent': contragent,
                'total': counterparty['total'],
                'comments': counterparty['comments'][:50],
            })
        counterparties.sort(key=lambda item: -abs(item['total']))
        stat3_list.append({
            'stat3': stat3, 'total': section['total'], 'contragents': counterparties,
        })
    stat3_list.sort(key=lambda item: -abs(item['total']))
    projects_list = sorted(
        ({'project': project, 'total': amount} for project, amount in by_project.items()),
        key=lambda item: -abs(item['total']),
    )
    return {
        'total': total,
        'by_statya3': stat3_list,
        'by_project': projects_list,
        'row_count': row_count,
        'period_label': period['label'],
    }


def _raw_group_period(lines, start, end, projects=None, allocation='all'):
    sql = '''SELECT "Проект" AS project, "СтатьяУровень3" AS stat3,
                    "Контрагент" AS contragent, SUM("Сумма") AS amount
             FROM public."FinancialData"
             WHERE "Строка отчета" = ANY(%s) AND "Период" BETWEEN %s AND %s
               AND "п_ф" = 'факт' '''
    params = [lines, start, end]
    if projects:
        sql += ' AND "Проект" = ANY(%s)'
        params.append(projects)
    if allocation == 'no_alloc':
        sql += " AND \"Распределение\" = 'до распределения'"
    sql += ' GROUP BY 1, 2, 3'
    result = {}
    for row in query(sql, params):
        key = (
            (row['project'] or '').strip() or '(без проекта)',
            (row['stat3'] or '').strip() or '(без статьи)',
            (row['contragent'] or '').strip() or '(без контрагента)',
        )
        result[key] = result.get(key, 0.0) + float(row['amount'] or 0)
    return result


def period_deviation_detail(lines, start_a, end_a, start_b, end_b, projects=None,
                            top_n=30, allocation='all'):
    """Крупнейшие драйверы отклонения B − A между двумя диапазонами факта."""
    if isinstance(lines, str):
        lines = [lines]
    period_a = _comparison_period(start_a, end_a, 'period')
    period_b = _comparison_period(start_b, end_b, 'period')
    values_a = _raw_group_period(
        lines, period_a['start'], period_a['end'], projects, allocation
    )
    values_b = _raw_group_period(
        lines, period_b['start'], period_b['end'], projects, allocation
    )
    drivers = []
    for key in set(values_a) | set(values_b):
        value_a = values_a.get(key, 0.0)
        value_b = values_b.get(key, 0.0)
        delta = value_b - value_a
        if abs(delta) < 0.5:
            continue
        drivers.append({
            'project': key[0], 'stat3': key[1], 'contragent': key[2],
            'a': value_a, 'b': value_b, 'delta': delta,
        })
    # Итог должен в точности сходиться с ячейкой отчёта. Мелкие драйверы ниже
    # порога не показываем в таблице, но не вычитаем их из общего отклонения.
    total_delta = sum(values_b.values()) - sum(values_a.values())
    drivers.sort(
        key=lambda item: (
            0 if (item['delta'] >= 0) == (total_delta >= 0) else 1,
            -abs(item['delta']),
        )
    )
    return {
        'total_delta': total_delta,
        'drivers': drivers[:top_n],
        'label_a': period_a['label'],
        'label_b': period_b['label'],
    }


def get_counterparties():
    rows = query('SELECT name FROM reporting.counterparty_list ORDER BY 1')
    return [r['name'] for r in rows]


def search_counterparties(q, limit=50):
    """Список контрагентов (~10 тыс. записей) слишком большой, чтобы отдавать
    целиком в select — ищем по подстроке для Tom-Select remote search."""
    rows = query(
        'SELECT name FROM reporting.counterparty_list WHERE name ILIKE %s ORDER BY 1 LIMIT %s',
        (f'%{q}%', limit),
    )
    return [r['name'] for r in rows]


def get_latest_period(pf='факт'):
    rows = query('SELECT MAX(period) AS mx FROM reporting.pl_monthly WHERE pf = %s', (pf,))
    return rows[0]['mx'] if rows and rows[0]['mx'] else date.today().replace(day=1)


def get_period_bounds(pf='факт'):
    row = query(
        'SELECT MIN(period) AS mn, MAX(period) AS mx FROM reporting.pl_monthly WHERE pf = %s',
        (pf,),
    )[0]
    fallback = date.today().replace(day=1)
    return row['mn'] or fallback, row['mx'] or fallback


def default_counterparty_range(pf='факт'):
    """Диапазон по умолчанию — последние 12 месяцев доступных данных для этого pf."""
    latest = get_latest_period(pf)
    y, m = latest.year, latest.month - 11
    while m <= 0:
        m += 12
        y -= 1
    return date(y, m, 1), latest


def counterparty_series(contragents, pf='факт', projects=None, date_from=None, date_to=None, allocation='all'):
    """Динамика по одному или нескольким контрагентам и/или проектам (индекс по
    "Контрагент" уже есть — idx_financial_data_contragent, запрос быстрый),
    опционально отфильтрованная по диапазону дат. Несколько контрагентов/проектов
    суммируются в один ряд (не сравниваются по отдельности). Можно указать только
    contragents, только projects, или оба вместе — хотя бы один обязателен (иначе
    это будет агрегат по всей компании, не для этого отчёта).

    Разбивка по секциям — та же, что в svod1() (Выручка/Переменные/Постоянные/
    Прибыль/Инвестиции в портфели/Финансирование/Чистая прибыль), формула
    ЧИСТОЙ ПРИБЫЛИ идентична svod1: профит + бонусы + инвестиции + финансирование.
    allocation: 'all' (с распределением затрат, по умолчанию) / 'no_alloc' (без)."""
    if isinstance(contragents, str):
        contragents = [contragents]
    if not contragents and not projects:
        raise ValueError('Нужно указать хотя бы контрагента или проект')
    sql = '''SELECT "Период" AS period, "Строка отчета" AS line, SUM("Сумма") AS amount
             FROM public."FinancialData"
             WHERE "п_ф" = %s AND "Строка отчета" = ANY(%s)'''
    params = [pf, ALL_LINES]
    if contragents:
        sql += ' AND "Контрагент" = ANY(%s)'
        params.append(contragents)
    if projects:
        sql += ' AND "Проект" = ANY(%s)'
        params.append(projects)
    if date_from:
        sql += ' AND "Период" >= %s'
        params.append(date_from)
    if date_to:
        sql += ' AND "Период" <= %s'
        params.append(date_to)
    if allocation == 'no_alloc':
        sql += " AND \"Распределение\" = 'до распределения'"
    sql += ' GROUP BY 1, 2 ORDER BY 1'
    rows = query(sql, params)

    by_period = defaultdict(lambda: {'revenue': 0.0, 'variable': 0.0, 'fixed': 0.0,
                                      'bonus': 0.0, 'investment': 0.0, 'financing': 0.0,
                                      **{key: 0.0 for key, _, _ in BONUS_GROUPS}})
    for r in rows:
        amount = float(r['amount'] or 0)
        bucket = line_bucket(r['line'])
        if bucket is None:
            continue
        by_period[r['period']][bucket] += amount
        for key, _, lines in BONUS_GROUPS:
            if r['line'] in lines:
                by_period[r['period']][key] += amount

    periods = sorted(by_period)
    table = []
    for p in periods:
        d = by_period[p]
        profit = d['revenue'] + d['variable'] + d['fixed']
        net_profit = profit + d['bonus'] + d['investment'] + d['financing']
        table.append({
            'period': p.strftime('%m.%Y'), 'year': p.year, 'month': p.month,
            'revenue': d['revenue'], 'variable': d['variable'], 'fixed': d['fixed'],
            'profit': profit, 'investment': d['investment'], 'financing': d['financing'],
            'net_profit': net_profit,
            **{key: d[key] for key, _, _ in BONUS_GROUPS},
        })

    def _total(key):
        return sum(row[key] for row in table)

    return {
        'periods': [p.strftime('%Y-%m') for p in periods],
        'table': table,
        'revenue': [row['revenue'] for row in table],
        'profit': [row['profit'] for row in table],
        'net_profit': [row['net_profit'] for row in table],
        'total_revenue': _total('revenue'),
        'total_variable': _total('variable'),
        'total_fixed': _total('fixed'),
        'total_profit': _total('profit'),
        'total_investment': _total('investment'),
        'total_financing': _total('financing'),
        'total_net_profit': _total('net_profit'),
        'bonus_groups': BONUS_GROUPS,
        **{f'total_{key}': _total(key) for key, _, _ in BONUS_GROUPS},
    }


def overview_data(year, pf='факт', allocation='all'):
    """Обзорный дашборд: выручка/прибыль/GM%/структура расходов/топ-5 портфелей,
    этот год против прошлого, тыс. руб."""
    prev_year = year - 1
    cur = _fetch_year(year, pf, allocation)
    prev = _fetch_year(prev_year, pf, allocation)

    def sums(by_line, lines):
        return [sum(by_line.get(l, _empty_months())[m] for l in lines) for m in range(1, 13)]

    revenue_cur, revenue_prev = sums(cur, REVENUE_LINES), sums(prev, REVENUE_LINES)
    variable_cur, variable_prev = sums(cur, VARIABLE_LINES), sums(prev, VARIABLE_LINES)
    fixed_cur, fixed_prev = sums(cur, FIXED_LINES), sums(prev, FIXED_LINES)
    gm_cur = [revenue_cur[i] + variable_cur[i] for i in range(12)]
    gm_prev = [revenue_prev[i] + variable_prev[i] for i in range(12)]
    profit_cur = [gm_cur[i] + fixed_cur[i] for i in range(12)]
    profit_prev = [gm_prev[i] + fixed_prev[i] for i in range(12)]

    bonus_cur, bonus_prev = sums(cur, BONUS_LINES), sums(prev, BONUS_LINES)
    fin_cur, fin_prev = sums(cur, FINANCING_LINES), sums(prev, FINANCING_LINES)
    inv_cur = _series(cur.get(INVESTMENT_LINE, _empty_months()))
    inv_prev = _series(prev.get(INVESTMENT_LINE, _empty_months()))
    net_profit_cur = [profit_cur[i] + bonus_cur[i] + fin_cur[i] + inv_cur[i] for i in range(12)]
    net_profit_prev = [profit_prev[i] + bonus_prev[i] + fin_prev[i] + inv_prev[i] for i in range(12)]

    gm_pct_cur = [(gm_cur[i] / revenue_cur[i] * 100) if revenue_cur[i] else 0.0 for i in range(12)]
    gm_pct_prev = [(gm_prev[i] / revenue_prev[i] * 100) if revenue_prev[i] else 0.0 for i in range(12)]

    by_project_cur = _fetch_year_by_project(year, pf, REVENUE_LINES, allocation)
    top_projects = sorted(
        ((p, sum(vals.values())) for p, vals in by_project_cur.items()),
        key=lambda kv: -kv[1]
    )[:5]

    return {
        'year': year, 'prev_year': prev_year, 'months': MONTHS_RU, 'pf': pf,
        'revenue_cur': revenue_cur, 'revenue_prev': revenue_prev,
        'variable_cur': variable_cur, 'variable_prev': variable_prev,
        'gm_cur': gm_cur, 'gm_prev': gm_prev,
        'fixed_cur': fixed_cur, 'fixed_prev': fixed_prev,
        'profit_cur': profit_cur, 'profit_prev': profit_prev,
        'investment_cur': inv_cur, 'investment_prev': inv_prev,
        'financing_cur': fin_cur, 'financing_prev': fin_prev,
        'net_profit_cur': net_profit_cur, 'net_profit_prev': net_profit_prev,
        'gm_pct_cur': gm_pct_cur, 'gm_pct_prev': gm_pct_prev,
        'total_variable': abs(sum(variable_cur)), 'total_fixed': abs(sum(fixed_cur)),
        'top_projects': [{'project': p, 'revenue': v} for p, v in top_projects],
        # Списки строк отчёта для клика-провала (window.showCellDetail) по каждому
        # из графиков левой колонки — те же построчные группы, что в Свод1.
        'revenue_lines': REVENUE_LINES, 'variable_lines': VARIABLE_LINES, 'fixed_lines': FIXED_LINES,
        'gm_lines': REVENUE_LINES + VARIABLE_LINES,
        'profit_lines': REVENUE_LINES + VARIABLE_LINES + FIXED_LINES,
        'investment_lines': [INVESTMENT_LINE], 'financing_lines': FINANCING_LINES,
        'net_profit_lines': ALL_LINES,
        'bonus_groups': [dict(key=key, label=label, lines=lines,
                              cur=sums(cur, lines), prev=sums(prev, lines))
                         for key, label, lines in BONUS_GROUPS],
    }


def export_svod1(data):
    headers = ['Статья'] + data['months']
    return [('Свод1', headers, export.flatten_rows(data['rows'], ('vals',)))]


def export_svod2(data):
    headers = ['Портфель'] + data['months']
    return [('Свод2', headers, export.flatten_rows(data['rows'], ('vals',)))]


def export_unitpl(data):
    headers = ['Статья'] + data['periods'] + [f"Δ ({data['endpoint_a']['label']}-{data['endpoint_b']['label']})"]
    return [('UNIT+PL', headers, export.flatten_rows(data['rows'], ('vals', 'endpoint_delta')))]


def _dashboard_headers(data):
    series_headers = [f'{pf} {y}' for pf, y in data['series']]
    delta_headers = [f'Δ ({data["series"][i][0]}{data["series"][i][1]}-{data["series"][j][0]}{data["series"][j][1]})'
                      for i, j in data['deltas']]
    return ['Статья'] + series_headers + delta_headers


def export_dashboard(data, sheet_prefix):
    headers = _dashboard_headers(data)
    month_rows = export.flatten_rows(data['rows'], ('series_month', 'delta_month'))
    ytd_rows = export.flatten_rows(data['rows'], ('series_ytd', 'delta_ytd'))
    return [(f'{sheet_prefix} Месяц', headers, month_rows), (f'{sheet_prefix} Накопительно', headers, ytd_rows)]


def export_period_comparison(data):
    label_a = data['period_a']['label']
    label_b = data['period_b']['label']
    headers = [
        'Статья', f'A: {label_a}, тыс. руб.', f'B: {label_b}, тыс. руб.',
        'Δ B−A, тыс. руб.', 'Δ, %', 'Среднее/мес. A', 'Среднее/мес. B',
    ]
    rows = []
    for row in data['rows']:
        if row['kind'] == 'header':
            rows.append([row['label']])
            continue
        rows.append([
            row['label'], row['value_a'], row['value_b'], row['delta'],
            row['delta_percent'], row['monthly_average_a'], row['monthly_average_b'],
        ])
    parameters = [
        ['Параметр', 'Значение'],
        ['Источник', 'Только факт'],
        ['Период A', label_a],
        ['Период B', label_b],
        ['Режим', 'Накопительно с начала года' if data['mode'] == 'ytd' else 'За выбранный период'],
        ['Остатки на начало', 'Исключены из операционной прибыли; включены отдельно в кэш-флоу, как в Свод1'],
    ]
    return [
        ('Анализ изменений', headers, rows),
        ('Параметры', parameters[0], parameters[1:]),
    ]


def export_overview(data):
    headers = ['Месяц', f'Выручка {data["year"]}', f'Выручка {data["prev_year"]}',
               f'Прибыль {data["year"]}', f'Прибыль {data["prev_year"]}',
               f'Чистая прибыль {data["year"]}', f'GM% {data["year"]}', f'GM% {data["prev_year"]}']
    rows = [
        [m, data['revenue_cur'][i], data['revenue_prev'][i], data['profit_cur'][i], data['profit_prev'][i],
         data['net_profit_cur'][i], data['gm_pct_cur'][i], data['gm_pct_prev'][i]]
        for i, m in enumerate(data['months'])
    ]
    for group in data['bonus_groups']:
        headers.extend([f'{group["label"]} {data["year"]}', f'{group["label"]} {data["prev_year"]}'])
        for i, row in enumerate(rows):
            row.extend([group['cur'][i], group['prev'][i]])
    return [('Обзор', headers, rows)]


def export_counterparty(data):
    headers = ['Месяц', 'Выручка', 'Переменные', 'Постоянные', 'Прибыль',
               *[label for _, label, _ in BONUS_GROUPS], 'Инвестиции в портфели',
               'Финансирование', 'Чистая прибыль / Кэш флоу']
    rows = [
        [r['period'], r['revenue'], r['variable'], r['fixed'], r['profit'],
         *[r[key] for key, _, _ in BONUS_GROUPS], r['investment'],
         r['financing'], r['net_profit']]
        for r in data['table']
    ]
    return [('По контрагенту', headers, rows)]
