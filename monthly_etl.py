"""Автозагрузка отчётности: воспроизводит вручную запускаемый через KNIME-десктоп
процесс (см. /Users/borisfedulov/.claude/plans/inherited-twirling-dawn.md) как
шаги внутри приложения — сначала на отдельной схеме `etl_load`, со сверкой
против `public` перед тем, как это когда-либо тронет прод-данные.

SQL-шаги перенесены из KNIME (Alfa_для_Claude.knwf) почти дословно — тексты
лежат в etl_sql/*.sql. Ровно три места сознательно отступают от буквального
SQL узла (см. комментарии прямо в файлах 02/04/12_*.sql) — везде вместо
TRUNCATE всей таблицы используется точечный DELETE, чтобы при загрузке файла
только за один месяц не терялась история остальных месяцев. Бонусы (шаг 16)
считаются по формуле (см. ниже), а не вбиваются вручную, как в KNIME.
"""
import datetime
import json
import pathlib

import openpyxl

from db import execute, execute_returning, execute_values, query, query_one
import pl_report as pr

SQL_DIR = pathlib.Path(__file__).parent / 'etl_sql'

# Таблицы конвейера — при подстановке схемы public.<table> заменяется на
# <schema>.<table>. Справочники (dim_level_report, dim_ШР, dim_ОД_расп,
# plan_post_fin, Forecast_fin) в этот список сознательно не входят — это общие
# для факта и плана статичные данные, которые всегда читаются из public,
# конвейер их не пересобирает и не зеркалит по схемам.
PIPELINE_TABLES = [
    'FinancialData_GM', 'FinancialData', 'fact_step_0', 'fact_step_1',
    'base_report_park1', 'report_do_rasp', 'base_driver', 'rasp_FOT',
    'rasp_Ostatki', 'analiz_zaim', 'analiz_кошелек',
]

# Колонки листа "загрузка" Excel-файла = колонки public.fact_step_0.
FACT_COLUMNS = [
    'Дата', 'Год', 'месяц', 'Признак', 'Категория', 'Статья', 'Проект',
    'Контрагент', 'Тип Кошелька', 'Кошелек', 'Сумма', 'Комментарии',
]

_MONTH_NAMES = {
    'январь': 1, 'февраль': 2, 'март': 3, 'апрель': 4, 'май': 5, 'июнь': 6,
    'июль': 7, 'август': 8, 'сентябрь': 9, 'октябрь': 10, 'ноябрь': 11, 'декабрь': 12,
}

# Автоматический расчёт старого конвейера может создавать только начисления.
# Оплаты и сторно — самостоятельные проводки источника, не расчётные строки.
BONUS_LINES = pr.BONUS_ACCRUAL_LINES
CEO_BONUS_RATE = 0.03
HEAD_COLLECTIONS_BONUS_RATE = 0.015


def _retarget(sql, schema):
    """public.xxx / public."xxx" -> <schema>.xxx / <schema>."xxx", только для
    таблиц самого конвейера (PIPELINE_TABLES). Сортировка по убыванию длины
    имени — чтобы "FinancialData" не задело "FinancialData_GM" раньше времени."""
    if schema == 'public':
        return sql
    for table in sorted(PIPELINE_TABLES, key=len, reverse=True):
        sql = sql.replace(f'public."{table}"', f'{schema}."{table}"')
        sql = sql.replace(f'public.{table}', f'{schema}.{table}')
    return sql


def _read_sql(filename):
    return (SQL_DIR / filename).read_text(encoding='utf-8')


def _prepare_sql(sql):
    """Экранирует буквальные "%" (LIKE/ILIKE-шаблоны из исходного KNIME-SQL,
    например "Проект" like '%вакуатор') под psycopg2 — иначе он пытается
    распарсить любой "%" как формат-спецификатор и падает (та же ловушка,
    что уже встречалась с ILIKE '%кошелек%' в db.query()). Единственный
    настоящий плейсхолдер %(period)s сохраняется нетронутым."""
    sentinel = '\x00PERIOD\x00'
    sql = sql.replace('%(period)s', sentinel)
    sql = sql.replace('%', '%%')
    return sql.replace(sentinel, '%(period)s')


def _month_num(raw):
    if raw is None:
        return None
    s = str(raw).strip().lower()
    if s in _MONTH_NAMES:
        return _MONTH_NAMES[s]
    try:
        n = int(float(s))
        if 1 <= n <= 12:
            return n
    except ValueError:
        pass
    return None


def parse_excel(file_obj):
    """Читает лист "загрузка" (те же 12 колонок, что в public.fact_step_0).
    Возвращает (rows, period) — период определяется по единственному
    встречающемуся сочетанию Год+месяц (файл должен быть за один месяц)."""
    wb = openpyxl.load_workbook(file_obj, data_only=True, read_only=True)
    if 'загрузка' not in wb.sheetnames:
        raise ValueError('На листе нет вкладки "загрузка"')
    ws = wb['загрузка']
    header = [str(c).strip() if c is not None else c for c in next(ws.iter_rows(min_row=1, max_row=1, values_only=True))]
    col_idx = {}
    for name in FACT_COLUMNS:
        if name not in header:
            raise ValueError(f'В файле нет колонки "{name}"')
        col_idx[name] = header.index(name)

    rows = []
    periods = set()
    for raw_row in ws.iter_rows(min_row=2, values_only=True):
        if raw_row is None or all(v is None for v in raw_row):
            continue
        rec = {name: raw_row[col_idx[name]] for name in FACT_COLUMNS}
        rows.append(rec)
        m = _month_num(rec.get('месяц'))
        god = rec.get('Год')
        if m and god:
            periods.add((int(god), m))

    if not rows:
        raise ValueError('На листе "загрузка" нет строк с данными')
    if len(periods) != 1:
        raise ValueError(f'Файл должен быть за один месяц, а найдено периодов: {sorted(periods)}')
    god, m = periods.pop()
    period = datetime.date(god, m, 1)
    return rows, period


def load_fact_step_0(schema, rows):
    """Полностью заменяет {schema}.fact_step_0 содержимым файла (сама таблица
    хранит только "сырые" данные последней загрузки, история копится дальше
    по цепочке — см. _retarget'нутый 04_financial_data_base.sql). Один
    round-trip на весь файл (execute_values), а не строка за строкой — на
    удалённой Render Postgres это разница в разы на файле в тысячи строк."""
    execute(f'TRUNCATE TABLE {schema}.fact_step_0')
    # месяц — единственная строчная колонка без пробелов и заглавных букв в
    # исходном SQL (см. etl_sql/01_fact_step1.sql), остальные квалифицируем кавычками.
    cols_sql = ', '.join('месяц' if c == 'месяц' else f'"{c}"' for c in FACT_COLUMNS)
    sql = f'INSERT INTO {schema}.fact_step_0 ({cols_sql}) VALUES %s'
    values = [tuple(r[c] for c in FACT_COLUMNS) for r in rows]
    execute_values(sql, values)
    return len(rows)


def compute_profit(schema, period):
    """Повторяет формулу прибыли из pl_report.svod1() (Итого выручка + Итого
    переменные + Итого постоянные), но напрямую по {schema}."FinancialData"
    (сумма в рублях, без allocation-фильтра — те же условия, что дефолт
    svod1(allocation='all'), это и есть база для бонусов в исходном узле 194)."""
    lines = pr.REVENUE_LINES + pr.VARIABLE_LINES + pr.FIXED_LINES
    row = query_one(
        f'''SELECT COALESCE(SUM("Сумма"), 0) AS total
           FROM {schema}."FinancialData"
           WHERE "Период" = %s AND "п_ф" = 'факт' AND "Строка отчета" = ANY(%s)''',
        (period, lines)
    )
    return row['total']


CEO_NAME = 'Мезенцев Сергей Сергеевич'
HEAD_COLLECTIONS_NAME = 'Кожевников Антон Алексеевич'

# Признаки строки, созданной именно старым автоматическим расчётом ниже.
# Новая отчётность содержит готовые начисления/оплаты/сторно: их суммы
# являются первичными и не должны заменяться на 3%/1.5% от прибыли.
_GENERATED_BONUS_WHERE = '''"Категория" = 'Бонус' AND "Признак" = 'финансы'
    AND "Статья" IS NULL AND "Проект" = 'Общее'
    AND "Контрагент_report" = 'Дирекция' AND "Распределение" = 'до распределения'
    AND "Контрагент" = ANY(%s)'''


def apply_bonuses(schema, period):
    """Сохраняет проводки новой схемы; старый расчёт — только при их отсутствии.

    Ни план/прогноз, ни оплаты/сторно никогда не входят в область DELETE.
    """
    profit = compute_profit(schema, period)
    source_rows = query(
        f'''SELECT "Строка отчета" AS line, SUM("Сумма") AS amount
            FROM {schema}."FinancialData"
            WHERE "Период" = %s AND "п_ф" = 'факт' AND "Строка отчета" = ANY(%s)
              AND NOT COALESCE(("Строка отчета" = ANY(%s) AND {_GENERATED_BONUS_WHERE}), false)
            GROUP BY "Строка отчета"''',
        (period, pr.BONUS_LINES, BONUS_LINES, [CEO_NAME, HEAD_COLLECTIONS_NAME]),
    )
    if source_rows:
        amounts = {r['line']: float(r['amount'] or 0) for r in source_rows}
        return {'profit': profit, 'ceo_bonus': amounts.get(BONUS_LINES[0], 0),
                'head_bonus': amounts.get(BONUS_LINES[1], 0), 'source_preserved': True}
    ceo_bonus = -round(profit * CEO_BONUS_RATE, 2)
    head_bonus = -round(profit * HEAD_COLLECTIONS_BONUS_RATE, 2)

    execute(
        f'''DELETE FROM {schema}."FinancialData"
           WHERE "Период" = %s AND "п_ф" = 'факт' AND "Строка отчета" = ANY(%s)
             AND {_GENERATED_BONUS_WHERE}''',
        (period, BONUS_LINES, [CEO_NAME, HEAD_COLLECTIONS_NAME])
    )

    cols = ['Распределение', 'Период', 'Признак', 'Категория', 'Проект',
            'Контрагент', 'Контрагент_report', 'п_ф', 'Строка отчета', 'Сумма']
    cols_sql = ', '.join(f'"{c}"' for c in cols)
    placeholders = ', '.join(['%s'] * len(cols))
    sql = f'INSERT INTO {schema}."FinancialData" ({cols_sql}) VALUES ({placeholders})'

    for line, contragent, amount in (
        (BONUS_LINES[0], CEO_NAME, ceo_bonus),
        (BONUS_LINES[1], HEAD_COLLECTIONS_NAME, head_bonus),
    ):
        row = {
            'Распределение': 'до распределения', 'Период': period, 'Признак': 'финансы',
            'Категория': 'Бонус', 'Проект': 'Общее', 'Контрагент': contragent,
            'Контрагент_report': 'Дирекция', 'п_ф': 'факт', 'Строка отчета': line, 'Сумма': amount,
        }
        execute(sql, tuple(row[c] for c in cols))
    return {'profit': profit, 'ceo_bonus': ceo_bonus, 'head_bonus': head_bonus}


# Шаги конвейера в порядке восстановленного графа связей workflow.knime.
# (id, label, sql_filename или None для питон-шагов)
STEPS = [
    ('fact_step_1', 'Fact step 1 (перенос сырых данных)', '01_fact_step1.sql'),
    ('base_report_park1', 'Base report park1', '02_base_report_park1.sql'),
    ('report_do_rasp', 'Report до распределения (классификация статей)', '03_report_do_rasp.sql'),
    ('financial_data_base', 'FinancialData: факт "до распределения"', '04_financial_data_base.sql'),
    ('classify_1', 'Доклассификация 1/4', '05_classify_1.sql'),
    ('classify_2', 'Доклассификация 2/4', '06_classify_2.sql'),
    ('classify_3', 'Доклассификация 3/4', '07_classify_3.sql'),
    ('classify_4', 'Доклассификация 4/4', '08_classify_4.sql'),
    ('base_driver', 'Драйверы распределения затрат', '09_base_driver.sql'),
    ('rasp_fot', 'Распределение ФОТ по проектам', '10_rasp_fot.sql'),
    ('rasp_ostatki', 'Распределение прочих расходов по проектам', '11_rasp_ostatki.sql'),
    ('financial_data_allocated', 'FinancialData: строки "распределение"', '12_financial_data_allocated.sql'),
    ('analiz_zaim', 'Анализ займов', '13_analiz_zaim.sql'),
    ('analiz_koshelek', 'Анализ кошельков', '14_analiz_koshelek.sql'),
    ('financial_data_gm', 'FinancialData_GM (GM/OIBDA/прибыль)', '15_financial_data_gm.sql'),
]


BONUS_START_PERIOD = datetime.date(2026, 6, 1)  # см. заголовок в pl_report.svod1()


def seed_base_report_park1_from_public(schema):
    """Альтернатива Excel-загрузке: копирует ВСЮ историю (2020-2026) из
    public.base_report_park1 напрямую в {schema}, без загрузки Excel-файлов
    по месяцам. public.base_report_park1 накапливает историю через append (в
    отличие от fact_step_0/fact_step_1, которые каждый месяц перезаписываются
    только текущим файлом) — это единственная существующая точка в БД, откуда
    можно взять полную историю "как есть", не трогая public на запись."""
    execute(f'TRUNCATE TABLE {schema}.base_report_park1')
    execute(f'INSERT INTO {schema}.base_report_park1 SELECT * FROM public.base_report_park1')
    count = query_one(f'SELECT count(*) AS n FROM {schema}.base_report_park1')
    return count['n']


def _full_rebuild_sql(sql):
    """Для полного пересчёта истории (см. run_full_rebuild) точечный DELETE по
    одному месяцу (см. 04_financial_data_base.sql) не подходит — нужно
    очистить всю секцию "до распределения"/"факт" целиком, т.к. INSERT ниже
    зальёт её заново из report_do_rasp, который теперь содержит ВСЮ историю."""
    return sql.replace(
        '''delete from public."FinancialData" where "Период" = %(period)s and "Распределение" = 'до распределения' and "п_ф" = 'факт';''',
        '''delete from public."FinancialData" where "Распределение" = 'до распределения' and "п_ф" = 'факт';''',
    )


def run_full_rebuild(schema, started_by):
    """Полный пересчёт ВСЕЙ истории на {schema}, минуя Excel — источник сырых
    данных не файл, а public.base_report_park1 (см. seed_base_report_park1_from_public).
    Позволяет сравнить весь конвейер классификации с public один-в-один по
    всем периодам сразу, а не по одному месяцу за раз. Бонусы считаются только
    для периодов >= BONUS_START_PERIOD (программа бонусов не существовала
    раньше, ретроактивно их считать не нужно)."""
    steps_result = []

    def _step(step_id, label, fn):
        try:
            detail = fn()
            steps_result.append({'step': step_id, 'label': label, 'status': 'ok', 'detail': detail})
        except Exception as e:
            steps_result.append({'step': step_id, 'label': label, 'status': 'error', 'detail': str(e)})
            raise

    run_id = _log_run_start(None, started_by)
    try:
        _step('seed', 'Копирование истории из public.base_report_park1 (минуя Excel)',
              lambda: f'{seed_base_report_park1_from_public(schema)} строк')

        for step_id, label, filename in STEPS:
            if step_id in ('fact_step_1', 'base_report_park1'):
                continue  # заменены шагом seed выше
            sql = _prepare_sql(_retarget(_read_sql(filename), schema))
            if step_id == 'financial_data_base':
                sql = _full_rebuild_sql(sql)
            _step(step_id, label, lambda sql=sql: _run_sql(sql, None))

        periods = query(
            f'''SELECT DISTINCT "Период" AS p FROM {schema}."FinancialData"
               WHERE "п_ф" = 'факт' AND "Период" >= %s ORDER BY 1''',
            (BONUS_START_PERIOD,)
        )
        bonus_details = []
        for p in periods:
            b = apply_bonuses(schema, p['p'])
            bonus_details.append(f'{p["p"]}: {_format_bonus_detail(b)}')
        _step('bonuses', f'Бонусы за {len(periods)} период(ов) с {BONUS_START_PERIOD}',
              lambda: '; '.join(bonus_details) if bonus_details else 'нет периодов после старта программы бонусов')
    finally:
        _log_run_finish(run_id, steps_result)

    return steps_result


def run_pipeline(schema, file_obj, started_by):
    """Прогоняет весь конвейер на указанной схеме. Возвращает
    (period, steps) — steps это список {step, label, status, detail}."""
    steps_result = []

    def _step(step_id, label, fn):
        try:
            detail = fn()
            steps_result.append({'step': step_id, 'label': label, 'status': 'ok', 'detail': detail})
        except Exception as e:
            steps_result.append({'step': step_id, 'label': label, 'status': 'error', 'detail': str(e)})
            raise

    period = None
    run_id = None
    try:
        rows, period = parse_excel(file_obj)
        run_id = _log_run_start(period, started_by)

        _step('excel', 'Чтение Excel-файла (лист "загрузка")', lambda: f'{len(rows)} строк, период {period}')
        _step('fact_step_0', 'Загрузка в fact_step_0', lambda: f'{load_fact_step_0(schema, rows)} строк')

        for step_id, label, filename in STEPS:
            sql = _prepare_sql(_retarget(_read_sql(filename), schema))
            _step(step_id, label, lambda sql=sql, period=period: _run_sql(sql, period))

        _step('bonuses', 'Бонусы (3% ГД / 1.5% рук. взыскания от прибыли месяца)',
              lambda: _format_bonus_detail(apply_bonuses(schema, period)))
    finally:
        if run_id is not None:
            _log_run_finish(run_id, steps_result)

    return period, steps_result


def _format_bonus_detail(b):
    if b.get('source_preserved'):
        return 'Начисления, оплаты и сторно сохранены из источника; автоматический пересчёт не выполнялся'
    fmt = lambda v: f'{v:,.2f}'.replace(',', ' ')
    return (f'Прибыль {fmt(b["profit"])} ₽; бонус ГД {fmt(b["ceo_bonus"])} ₽; '
            f'бонус рук. взыскания {fmt(b["head_bonus"])} ₽')


def _run_sql(sql, period):
    execute(sql, {'period': period})
    return 'ok'


def _log_run_start(period, started_by):
    row = execute_returning(
        '''INSERT INTO etl_load.run_log (period, started_by, status) VALUES (%s, %s, 'running') RETURNING id''',
        (period, started_by)
    )
    return row['id']


def _log_run_finish(run_id, steps_result):
    status = 'error' if any(s['status'] == 'error' for s in steps_result) else 'ok'
    execute(
        'UPDATE etl_load.run_log SET steps = %s, status = %s WHERE id = %s',
        (json.dumps(steps_result, default=str), status, run_id)
    )


def compare_with_public(schema, period=None):
    """Сравнивает суммы по (Период, "Строка отчета") между {schema}."FinancialData"
    и public."FinancialData". period=None — сравнить ВСЕ периоды сразу (полный
    пересчёт, см. run_full_rebuild), иначе — только указанный месяц. Возвращает
    список расхождений {period, line, schema_val, public_val, diff} (пустой
    список = 1-в-1).

    Сравнение сознательно ограничено "Распределение"='до распределения' —
    это классифицированный факт (единственное, что можно сравнить 1-в-1
    построчно). Секцию "распределение" (косвенные затраты) сравнивать
    некорректно: в public она на момент внедрения была пустая (видимо, после
    какой-то из прошлых полных перезаливок эти строки потерялись и не были
    пересчитаны) — и даже когда она появится, зависит от полноты истории
    "до распределения" в обеих схемах."""
    where = 'WHERE "Распределение" = \'до распределения\''
    params = ()
    if period is not None:
        where += ' AND "Период" = %s'
        params = (period,)

    schema_rows = {
        (r['period'], r['line']): r['val'] for r in query(
            f'''SELECT "Период" AS period, "Строка отчета" AS line, SUM("Сумма") AS val
               FROM {schema}."FinancialData" {where} GROUP BY 1, 2''',
            params
        )
    }
    public_rows = {
        (r['period'], r['line']): r['val'] for r in query(
            f'''SELECT "Период" AS period, "Строка отчета" AS line, SUM("Сумма") AS val
               FROM public."FinancialData" {where} GROUP BY 1, 2''',
            params
        )
    }
    diffs = []
    for key in sorted(set(schema_rows) | set(public_rows)):
        sv = schema_rows.get(key, 0) or 0
        pv = public_rows.get(key, 0) or 0
        if abs(sv - pv) > 0.01:
            diffs.append({'period': key[0], 'line': key[1], 'schema_val': sv, 'public_val': pv, 'diff': sv - pv})
    return diffs


def get_run_log(limit=20):
    return query('SELECT * FROM etl_load.run_log ORDER BY started_at DESC LIMIT %s', (limit,))
