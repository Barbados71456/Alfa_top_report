import logging
import os
import secrets
import threading
from datetime import date, datetime
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from flask import Flask, render_template, request, redirect, url_for, session, flash, jsonify, send_file
from itsdangerous import BadSignature, URLSafeSerializer
from werkzeug.exceptions import BadRequest
from psycopg2 import Error as DatabaseError
from psycopg2.errors import ForeignKeyViolation, LockNotAvailable, QueryCanceled, UniqueViolation

from config import Config
from auth import admin_required, report_required, classifier_required, login_required, authenticate_user, set_password
from auth import hash_password as auth_hash_password
from db import query, query_one, execute, close_connection
from reporting_refresh import refresh_all
import pl_report as pr
import fot_report as fr
import loans_report as lr
from loan_import import loan_import, loan_decision
import investment_report as ir
import cbr_report as cr
import wallet_report as wr
import audit
import chat_assistant
import shareholder_review as sr
import shareholder_export
import export
from employee_directory import (
    MAX_FILE_SIZE,
    EmployeeWorkbookError,
    apply_employee_updates,
    build_employee_summary,
    build_employee_workbook,
    create_employee,
    filter_employee_rows,
    parse_employee_workbook,
)
import monthly_etl as etl
import flash_report as flr
import request_validation as validation

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)
app.config.from_object(Config)
app.teardown_appcontext(close_connection)

try:
    Config.validate()
except ValueError:
    app.logger.exception('Некорректная конфигурация окружения')
    raise

# Автообновление reporting.* — без участия пользователя: сразу при старте процесса
# (в фоновом потоке, чтобы не блокировать старт сервера) и затем каждые 10 минут.
threading.Thread(target=refresh_all, daemon=True).start()

scheduler = BackgroundScheduler(daemon=True)
scheduler.add_job(refresh_all, 'interval', minutes=10)
scheduler.start()


@app.before_request
def validate_request_parameters():
    if request.endpoint not in ('static', 'login', 'healthz') and 'user_id' in session:
        try:
            validation.validate_report_args(request.args, request.endpoint)
        except ValueError as exc:
            return {'error': str(exc)}, 400
    if request.is_json and not isinstance(request.get_json(silent=True), dict):
        return {'error': 'Ожидается JSON-объект'}, 400


@app.errorhandler(BadRequest)
def invalid_request(error):
    return {'error': error.description}, 400


def _pick_year(years, requested):
    if requested and requested in years:
        return requested
    return years[-1] if years else date.today().year


def _parse_series(raw):
    """'факт:2025,прогноз:2026,факт:2026' -> [('факт',2025),('прогноз',2026),('факт',2026)]"""
    return validation.series(raw)


def _parse_deltas(raw):
    """'2-0,2-1' -> [(2,0),(2,1)]"""
    return validation.deltas(raw)


def _format_series(series):
    return ','.join(f'{pf}:{year}' for pf, year in series)


def _format_deltas(deltas):
    return ','.join(f'{i}-{j}' for i, j in deltas)


def _series_deltas_from_request(years, report_module=pr):
    series = _parse_series(request.args.get('series'))
    deltas = _parse_deltas(request.args.get('deltas'))
    default_series, default_deltas = report_module.default_series_deltas(years)
    if series is None:
        series = default_series
    if deltas is None:
        deltas = [(i, j) for i, j in default_deltas if max(i, j) < len(series)]
    if any(max(i, j) >= len(series) for i, j in deltas):
        raise BadRequest('Отклонение ссылается на отсутствующую колонку сравнения')
    return series, deltas


def _previous_month(value):
    if value.month == 1:
        return date(value.year - 1, 12, 1)
    return date(value.year, value.month - 1, 1)


def _parse_month_value(raw, field_name, fallback=None):
    if not raw:
        if fallback is not None:
            return fallback
        raise ValueError(f'{field_name} обязателен')
    try:
        value = date.fromisoformat(f'{raw}-01')
    except ValueError as exc:
        raise ValueError(f'{field_name}: ожидается формат ГГГГ-ММ') from exc
    if value.strftime('%Y-%m') != raw:
        raise ValueError(f'{field_name}: ожидается формат ГГГГ-ММ')
    return value


def _period_comparison_request():
    min_period, max_period = pr.get_period_bounds('факт')
    default_a = max(_previous_month(max_period), min_period)
    mode = request.args.get('mode', 'period')
    allocation = request.args.get('allocation', 'all')
    if mode not in ('period', 'ytd'):
        raise ValueError('Неизвестный режим расчёта')
    if allocation not in ('all', 'no_alloc'):
        raise ValueError('Неизвестный режим распределения затрат')
    return {
        'start_a': _parse_month_value(request.args.get('a_start'), 'Начало периода A', default_a),
        'end_a': _parse_month_value(request.args.get('a_end'), 'Окончание периода A', default_a),
        'start_b': _parse_month_value(request.args.get('b_start'), 'Начало периода B', max_period),
        'end_b': _parse_month_value(request.args.get('b_end'), 'Окончание периода B', max_period),
        'mode': mode,
        'projects': request.args.getlist('project') or None,
        'allocation': allocation,
        'min_period': min_period,
        'max_period': max_period,
    }


def _fot_period_comparison_request():
    min_period, max_period = fr.get_period_bounds('факт')
    default_a = max(_previous_month(max_period), min_period)
    mode = request.args.get('mode', 'period')
    if mode not in ('period', 'ytd'):
        raise ValueError('Неизвестный режим расчёта')
    return {
        'start_a': _parse_month_value(
            request.args.get('a_start'), 'Начало периода A', default_a
        ),
        'end_a': _parse_month_value(
            request.args.get('a_end'), 'Окончание периода A', default_a
        ),
        'start_b': _parse_month_value(
            request.args.get('b_start'), 'Начало периода B', max_period
        ),
        'end_b': _parse_month_value(
            request.args.get('b_end'), 'Окончание периода B', max_period
        ),
        'mode': mode,
        'min_period': min_period,
        'max_period': max_period,
    }


@app.route('/')
def index():
    return redirect(url_for('svod1') if 'user_id' in session else url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        try:
            ok, user = authenticate_user(username, password)
        except Exception:
            app.logger.exception('Ошибка при обращении к БД во время входа')
            flash('Ошибка подключения к базе данных. Сообщите администратору.', 'danger')
            return render_template('login.html')
        if ok:
            session['user_id'] = user['id']
            session['username'] = user['username']
            session['role'] = user['role']
            session.permanent = True
            return redirect(url_for('svod1'))
        flash('Неверный логин или пароль', 'danger')
    return render_template('login.html')


@app.route('/healthz')
def healthz():
    try:
        query('SELECT 1')
        return {'status': 'ok'}
    except Exception:
        app.logger.exception('healthz: БД недоступна')
        return {'status': 'error'}, 500


@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))


@app.route('/overview')
@report_required
def overview():
    years = pr.get_available_years()
    year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
    pf = request.args.get('pf', 'факт')
    allocation = request.args.get('allocation', 'all')
    data = pr.overview_data(year, pf, allocation)
    fot_data = fr.fot1(year, pf)
    fot_total = next((r for r in fot_data['rows'] if r['label'] == 'ФОТ (всего)'), None)
    headcount = next((r for r in fot_data['rows'] if r['label'] == 'Численность (всего)'), None)
    loans_series = lr.loans_balance_series(pf)
    return render_template(
        'overview.html', data=data, years=years, year=year, pf=pf, allocation=allocation,
        fot_total=fot_total, headcount=headcount, loans_series=loans_series,
    )


@app.route('/svod1')
@report_required
def svod1():
    years = pr.get_available_years()
    year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
    pf = request.args.get('pf', 'факт')
    allocation = request.args.get('allocation', 'all')
    data = pr.svod1(year, pf, allocation)
    month = request.args.get('month', type=int)
    refresh = request.args.get('refresh_review') == '1'
    updated_at = None
    refresh_failed = False
    try:
        review = pr.svod1_month_review(year, month, allocation, live=refresh)
        if refresh:
            updated_at = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y в %H:%M:%S')
    except DatabaseError:
        if not refresh and allocation != 'no_alloc':
            raise
        app.logger.exception('Не удалось пересчитать итоги месяца по FinancialData')
        close_connection()
        review = pr.svod1_month_review(year, month, allocation, cached_only=True)
        refresh_failed = True
    cards, _, digest = sr.prepare(review, allocation)
    commentary = sr.snapshot(digest)
    for card in cards:
        for finding in card['comparisons']:
            finding['detail'] = commentary['texts'].get(finding['id'], finding['detail'])
    export_snapshot = None
    if cards:
        export_cards = [dict(card, gaps=window.get('gaps', []),
                             comparisons=card['comparisons'] if window['has_actual'] else [])
                        for card, window in zip(cards, review['windows'])]
        export_snapshot = _review_signer('snapshot').dumps({
            'cards': export_cards, 'digest': digest, 'period': cards[0]['label'],
            'filename': f'Alfa_itogi_{year:04d}-{review["month"]:02d}', 'partial': review['partial'],
            'allocation': 'Без распределения затрат' if allocation == 'no_alloc' else 'С распределением затрат',
        })
    if 'review_token' not in session:
        session['review_token'] = secrets.token_urlsafe(24)
    page = render_template('svod1.html', data=data, years=years, year=year, pf=pf,
                           allocation=allocation, review=review, review_updated_at=updated_at,
                           review_refresh_failed=refresh_failed, review_cards=cards,
                           commentary=commentary, commentary_message=sr.status_message(commentary),
                           review_digest=digest, review_export=export_snapshot)
    return page, 200, {'Cache-Control': 'private, no-store'}


@app.post('/svod1/refresh-review')
@report_required
def refresh_svod1_review():
    token = session.get('review_token')
    if not token or not secrets.compare_digest(request.form.get('token', ''), token):
        raise BadRequest('Откройте «Свод1» заново и нажмите кнопку обновления.')
    try:
        validation.validate_report_args(request.form, 'svod1')
        year = validation.integer(request.form.get('year'), 'Год', 1, 9999)
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    month = request.form.get('month', type=int)
    allocation = request.form.get('allocation', 'all')
    if allocation not in ('all', 'no_alloc'):
        raise BadRequest('Некорректный режим распределения.')
    params = dict(year=year, month=month, allocation=allocation, pf=request.form.get('pf', 'факт'))
    try:
        review = pr.svod1_month_review(year, month, allocation, live=True)
    except DatabaseError:
        app.logger.exception('Свежие данные для выводов недоступны')
        flash('Не удалось получить свежие данные. Показана плановая версия отчёта.', 'warning')
    else:
        _, facts, digest = sr.prepare(review, allocation)
        state = sr.start(digest, facts)
        if state == 'unconfigured':
            flash('Polza не подключена. Выводы сформированы по цифрам отчёта.', 'warning')
        elif state == 'failed':
            flash('Не удалось запустить Polza. Выводы сформированы по цифрам отчёта.', 'warning')
        params.update(month=review['month'], refresh_review='1')
    return redirect(url_for('svod1', **params, _anchor='month-review'), code=303)


@app.get('/api/svod1/commentary/<digest>')
@report_required
def svod1_commentary_status(digest):
    if len(digest) != 64 or any(ch not in '0123456789abcdef' for ch in digest):
        raise BadRequest('Некорректный идентификатор расчёта.')
    status = sr.snapshot(digest)
    status['message'] = sr.status_message(status)
    if status['texts']:
        status['edition'] = _review_signer('edition').dumps([digest, status['texts']])
    return status, 200, {'Cache-Control': 'private, no-store'}


def _review_signer(purpose):
    return URLSafeSerializer(app.secret_key, salt='svod1-export-' + purpose)


@app.post('/svod1/download/<kind>')
@report_required
def download_svod1_review(kind):
    if kind not in shareholder_export.FORMATS:
        return 'Неизвестный формат', 404
    edits = {}
    try:
        snapshot = _review_signer('snapshot').loads(request.form.get('snapshot', ''))
        if request.form.get('edition'):
            digest, edits = _review_signer('edition').loads(request.form['edition'])
            if snapshot['digest'] != digest:
                raise BadSignature('Snapshot mismatch')
    except BadSignature:
        raise BadRequest('Откройте нужный месяц в «Свод1» и скачайте выводы ещё раз.')
    output = shareholder_export.render(kind, snapshot, edits)
    response = send_file(output, mimetype=shareholder_export.FORMATS[kind], as_attachment=True,
                         download_name=f'{snapshot["filename"]}.{kind}')
    response.headers['Cache-Control'] = 'private, no-store'
    return response


def _detail_lines():
    group = request.args.get('line_group')
    if group is None:
        return request.args.getlist('line')
    if group not in pr.PROFIT_DETAIL_GROUPS:
        raise BadRequest('Неизвестная группа статей')
    return pr.PROFIT_DETAIL_GROUPS[group]


@app.route('/api/cell_detail')
@report_required
def api_cell_detail():
    lines = _detail_lines()
    year = request.args.get('year', type=int)
    month = request.args.get('month', type=int)
    pf = request.args.get('pf', 'факт')
    projects = request.args.getlist('project') or None
    employee = request.args.getlist('employee') or None
    allocation = request.args.get('allocation', 'all')
    if not (lines and year and month):
        return {'error': 'line, year, month обязательны'}, 400
    try:
        data = pr.cell_detail(lines, year, month, pf, projects, allocation,
                              contragent=employee, mode=request.args.get('mode', 'month'))
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('cell_detail error')
        return {'error': 'Ошибка при получении детализации'}, 500
    return data


@app.route('/api/cbr_cell_detail')
@report_required
def api_cbr_cell_detail():
    month_str = request.args.get('month')
    metric = request.args.get('metric')
    if not (month_str and metric):
        return {'error': 'month, metric обязательны'}, 400
    try:
        month = date.fromisoformat(month_str)
    except ValueError:
        return {'error': 'Некорректный month'}, 400
    creditor = request.args.getlist('exclude_creditor')
    if creditor:
        all_creditors = cr.get_filter_options()['creditors']
        creditor = [c for c in all_creditors if c not in creditor]
    else:
        creditor = None
    debt_type = request.args.getlist('debt_type') or None
    work_type = request.args.getlist('work_type') or None
    try:
        data = cr.cell_detail(month, metric, creditor, debt_type, work_type)
    except ValueError as e:
        return {'error': str(e)}, 400
    except Exception:
        app.logger.exception('cbr_cell_detail error')
        return {'error': 'Ошибка при получении детализации'}, 500
    return data


@app.route('/svod2')
@report_required
def svod2():
    years = pr.get_available_years()
    year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
    pf = request.args.get('pf', 'факт')
    allocation = request.args.get('allocation', 'all')
    data = pr.svod2(year, pf, allocation)
    return render_template('svod2.html', data=data, years=years, year=year, pf=pf, allocation=allocation)


def _unit_forecast():
    pf = request.args.get('forecast', 'прогноз')
    if pf not in ('план', 'прогноз'):
        raise BadRequest('Выберите план или прогноз для месяцев без факта')
    return pf


@app.route('/unitpl')
@report_required
def unitpl():
    start = request.args.get('start', type=int)
    end = request.args.get('end', type=int)
    allocation = request.args.get('allocation', 'all')
    data = pr.unit_pl(pf_forecast=_unit_forecast(), start=start, end=end, allocation=allocation)
    return render_template('unitpl.html', data=data, allocation=allocation)


@app.route('/api/deviation_detail')
@report_required
def api_deviation_detail():
    lines = _detail_lines()
    projects = request.args.getlist('project') or None
    allocation = request.args.get('allocation', 'all')
    a = request.args.get('a', '')
    b = request.args.get('b', '')
    try:
        a_pf, a_year, a_month = a.split(':')
        b_pf, b_year, b_month = b.split(':')
    except ValueError:
        return {'error': 'Некорректные параметры a/b (ожидается pf:год:месяц)'}, 400
    if not lines:
        return {'error': 'line обязателен'}, 400
    try:
        data = pr.deviation_detail(
            lines, (a_pf, int(a_year), int(a_month)), (b_pf, int(b_year), int(b_month)),
            projects, allocation=allocation, mode=request.args.get('mode', 'month')
        )
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('deviation_detail error')
        return {'error': 'Ошибка при получении акт-анализа'}, 500
    return data


@app.route('/dashboard1')
@report_required
def dashboard1():
    years = pr.get_available_years()
    month = request.args.get('month', type=int) or date.today().month
    series, deltas = _series_deltas_from_request(years)
    projects = request.args.getlist('project') or None
    allocation = request.args.get('allocation', 'all')
    data = pr.dashboard1(month, series, deltas, projects, allocation=allocation)
    return render_template(
        'dashboard1.html', data=data, years=years, month=month, projects=projects, allocation=allocation,
        all_projects=pr.get_projects_with_type(),
        series_str=_format_series(series), deltas_str=_format_deltas(deltas),
    )


@app.route('/dashboard2')
@report_required
def dashboard2():
    years = pr.get_available_years()
    month = request.args.get('month', type=int) or date.today().month
    series, deltas = _series_deltas_from_request(years)
    projects = request.args.getlist('project') or None
    allocation = request.args.get('allocation', 'all')
    data = pr.dashboard2(month, series, deltas, projects, allocation=allocation)
    return render_template(
        'dashboard2.html', data=data, years=years, month=month, projects=projects, allocation=allocation,
        all_projects=pr.get_projects_with_type(),
        series_str=_format_series(series), deltas_str=_format_deltas(deltas),
    )


@app.route('/period-comparison')
@report_required
def period_comparison():
    try:
        params = _period_comparison_request()
        data = pr.period_comparison(
            params['start_a'], params['end_a'], params['start_b'], params['end_b'],
            mode=params['mode'], projects=params['projects'], allocation=params['allocation'],
        )
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('period_comparison'))
    return render_template(
        'period_comparison.html', data=data, projects=params['projects'],
        allocation=params['allocation'], all_projects=pr.get_projects_with_type(),
        min_period=params['min_period'], max_period=params['max_period'],
    )


@app.route('/api/period_detail')
@report_required
def api_period_detail():
    lines = _detail_lines()
    if not lines:
        return {'error': 'line обязателен'}, 400
    try:
        allocation = request.args.get('allocation', 'all')
        if allocation not in ('all', 'no_alloc'):
            raise ValueError('Неизвестный режим распределения затрат')
        start = _parse_month_value(request.args.get('start'), 'Начало периода')
        end = _parse_month_value(request.args.get('end'), 'Окончание периода')
        data = pr.period_detail(
            lines, start, end,
            projects=request.args.getlist('project') or None,
            allocation=allocation,
        )
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('period_detail error')
        return {'error': 'Ошибка при получении детализации периода'}, 500
    return data


@app.route('/api/period_deviation_detail')
@report_required
def api_period_deviation_detail():
    lines = _detail_lines()
    if not lines:
        return {'error': 'line обязателен'}, 400
    try:
        allocation = request.args.get('allocation', 'all')
        if allocation not in ('all', 'no_alloc'):
            raise ValueError('Неизвестный режим распределения затрат')
        start_a = _parse_month_value(request.args.get('a_start'), 'Начало периода A')
        end_a = _parse_month_value(request.args.get('a_end'), 'Окончание периода A')
        start_b = _parse_month_value(request.args.get('b_start'), 'Начало периода B')
        end_b = _parse_month_value(request.args.get('b_end'), 'Окончание периода B')
        data = pr.period_deviation_detail(
            lines, start_a, end_a, start_b, end_b,
            projects=request.args.getlist('project') or None,
            allocation=allocation,
        )
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('period_deviation_detail error')
        return {'error': 'Ошибка при получении анализа отклонений'}, 500
    return data


@app.route('/fot1')
@report_required
def fot1():
    years = fr.get_available_years()
    year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
    pf = request.args.get('pf', 'факт')
    data = fr.fot1(year, pf)
    return render_template('fot1.html', data=data, years=years, year=year, pf=pf)


@app.route('/fot2')
@report_required
def fot2():
    years = fr.get_available_years()
    month = request.args.get('month', type=int) or date.today().month
    series, deltas = _series_deltas_from_request(years, fr)
    data = fr.fot2(month, series, deltas)
    return render_template(
        'fot2.html', data=data, years=years, month=month,
        series_str=_format_series(series), deltas_str=_format_deltas(deltas),
    )


@app.route('/fot-period-comparison')
@report_required
def fot_period_comparison():
    try:
        params = _fot_period_comparison_request()
        data = fr.period_comparison(
            params['start_a'], params['end_a'], params['start_b'], params['end_b'],
            mode=params['mode'],
        )
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('fot_period_comparison'))
    return render_template(
        'fot_period_comparison.html', data=data,
        min_period=params['min_period'], max_period=params['max_period'],
    )


@app.route('/api/fot_period_detail')
@report_required
def api_fot_period_detail():
    try:
        start = _parse_month_value(request.args.get('start'), 'Начало периода')
        end = _parse_month_value(request.args.get('end'), 'Окончание периода')
        data = fr.period_detail(
            start, end,
            department=request.args.get('department') or None,
            employee=request.args.get('employee') or None,
        )
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('fot_period_detail error')
        return {'error': 'Ошибка при получении детализации ФОТ'}, 500
    return data


@app.route('/api/fot_period_deviation_detail')
@report_required
def api_fot_period_deviation_detail():
    try:
        start_a = _parse_month_value(request.args.get('a_start'), 'Начало периода A')
        end_a = _parse_month_value(request.args.get('a_end'), 'Окончание периода A')
        start_b = _parse_month_value(request.args.get('b_start'), 'Начало периода B')
        end_b = _parse_month_value(request.args.get('b_end'), 'Окончание периода B')
        data = fr.period_deviation_detail(
            start_a, end_a, start_b, end_b,
            department=request.args.get('department') or None,
            employee=request.args.get('employee') or None,
        )
    except ValueError as exc:
        return {'error': str(exc)}, 400
    except Exception:
        app.logger.exception('fot_period_deviation_detail error')
        return {'error': 'Ошибка при получении анализа отклонений ФОТ'}, 500
    return data


@app.route('/fot3')
@report_required
def fot3():
    years = fr.get_available_years()
    year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
    pf = request.args.get('pf', 'факт')
    employee = request.args.get('employee', '')
    data = fr.fot3(employee, year, pf) if employee else None
    return render_template(
        'fot3.html', data=data, years=years, year=year, pf=pf,
        employee=employee, employees=fr.get_employees(),
    )


app.add_url_rule('/loans/import', 'loan_import', admin_required(loan_import), methods=['GET', 'POST'])
app.add_url_rule('/loans/decision', 'loan_decision', admin_required(loan_decision), methods=['POST'])


@app.route('/loans')
@report_required
def loans():
    periods = lr.get_available_periods()
    years = sorted({p.year for p in periods}) if periods else [date.today().year]
    year = request.args.get('year', type=int) or years[-1]
    month = request.args.get('month', type=int) or date.today().month
    pf = request.args.get('pf', 'факт')
    data = lr.loans(year, month, pf)
    series = lr.loans_balance_series(pf)
    token = None
    if session.get('role') == 'admin' and data.get('checkpoint', {}).get('pending'):
        token = session.setdefault('loan_token', secrets.token_urlsafe(32))
    return render_template('loans.html', data=data, series=series, years=years, year=year, month=month,
                           pf=pf, loan_token=token)


@app.route('/counterparty')
@report_required
def counterparty():
    contragents = request.args.getlist('name')
    pf = request.args.get('pf', 'факт')
    projects = request.args.getlist('project') or None
    allocation = request.args.get('allocation', 'all')
    default_from, default_to = pr.default_counterparty_range(pf)
    date_from = request.args.get('date_from') or default_from.isoformat()
    date_to = request.args.get('date_to') or default_to.isoformat()
    data = pr.counterparty_series(contragents, pf, projects, date_from, date_to, allocation) if (contragents or projects) else None
    return render_template(
        'counterparty.html', data=data, contragents=contragents, pf=pf, projects=projects,
        date_from=date_from, date_to=date_to, allocation=allocation,
        investment_line=pr.INVESTMENT_LINE, financing_lines=pr.FINANCING_LINES,
        all_projects=pr.get_projects_with_type(),
    )


@app.route('/api/counterparty_search')
@report_required
def api_counterparty_search():
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])
    return jsonify(pr.search_counterparties(q))


@app.route('/cbr')
@report_required
def cbr():
    dept = request.args.getlist('dept') or None
    emp_region = request.args.getlist('emp_region') or None
    employee = request.args.getlist('employee') or None
    network_param = request.args.get('network', 'network')
    is_network = {'network': True, 'non_network': False}.get(network_param)  # None => 'all'
    filter_options = cr.get_filter_options()
    # "Текущий кредитор" отдаётся в URL списком ИСКЛЮЧЕНИЙ (обычно 0-2 записи из ~50),
    # а не включений — иначе GET с полным списком выбранных кредиторов превышает лимит
    # длины request-line на проде (gunicorn limit_request_line=4094) и соединение рвётся
    # ещё до Flask (см. прод-логи: "Request Line is too large (6281 > 4094)").
    exclude_creditor = request.args.getlist('exclude_creditor')
    if exclude_creditor:
        creditor = [c for c in filter_options['creditors'] if c not in exclude_creditor]
    else:
        creditor = None  # cbr_report._core_where по умолчанию сама исключает Займер
    debt_type = request.args.getlist('debt_type') or None
    work_type = request.args.getlist('work_type') or None

    table_data = cr.overall_by_month(creditor, debt_type, work_type)
    creditor_pivot_all = cr.creditor_pivot(creditor=creditor, debt_type=debt_type, work_type=work_type)
    chart_filtered = cr.filtered_monthly(dept, emp_region, employee, is_network, creditor, debt_type, work_type)
    creditor_pivot_partners = cr.creditor_pivot(is_network=is_network, creditor=creditor, debt_type=debt_type, work_type=work_type)
    region_dept_pivot = cr.region_department_pivot(is_network=is_network, creditor=creditor, debt_type=debt_type, work_type=work_type)

    legacy_dim = request.args.get('dim', 'department')
    if legacy_dim not in ('department', 'employee', 'region', 'creditor', 'debt_type'):
        legacy_dim = 'department'
    legacy_by_dim = cr.by_dim(legacy_dim, creditor=creditor, debt_type=debt_type, work_type=work_type)
    months_raw = table_data['months_raw']
    latest_month = months_raw[-1] if months_raw else None
    legacy_perf = cr.top_bottom_performers(latest_month, legacy_dim, creditor=creditor, debt_type=debt_type, work_type=work_type) if latest_month else {'top': [], 'bottom': []}
    legacy_recommendations = cr.analysis_and_recommendations(legacy_dim, creditor, debt_type, work_type)

    return render_template(
        'cbr.html',
        table_data=table_data, creditor_pivot_all=creditor_pivot_all,
        chart_filtered=chart_filtered, creditor_pivot_partners=creditor_pivot_partners,
        region_dept_pivot=region_dept_pivot, filter_options=filter_options,
        dept=dept or [], emp_region=emp_region or [], employee=employee or [], network_param=network_param,
        exclude_creditor=exclude_creditor or [cr._ZAYMER_CREDITOR],
        debt_type=debt_type or cr.DEFAULT_DEBT_TYPES, work_type=work_type or cr.DEFAULT_WORK_TYPES,
        legacy_dim=legacy_dim, legacy_by_dim=legacy_by_dim, legacy_perf=legacy_perf,
        legacy_recommendations=legacy_recommendations, dim_labels=cr.DIM_LABELS,
    )


@app.route('/cbr/admin')
@classifier_required
def cbr_admin():
    rows = cr.get_employee_mapping()
    return render_template('cbr_admin.html', rows=rows)


@app.route('/cbr/admin/<path:employee>', methods=['POST'])
@classifier_required
def cbr_admin_update(employee):
    cr.update_employee_mapping(
        employee,
        request.form.get('department', '').strip(),
        request.form.get('region', '').strip(),
        request.form.get('is_fired') == 'on',
        request.form.get('employment_type', '').strip(),
    )
    audit.log_action(session.get('username'), 'edit_cbr_employee', employee)
    flash(f'Данные «{employee}» обновлены', 'success')
    return redirect(url_for('cbr_admin'))


@app.route('/cbr/admin/creditors')
@classifier_required
def cbr_admin_creditors():
    rows = cr.get_creditor_project_mapping()
    return render_template('cbr_creditor_mapping.html', rows=rows, all_projects=pr.get_projects_with_type())


@app.route('/cbr/admin/creditors/<path:creditor>', methods=['POST'])
@classifier_required
def cbr_admin_creditors_update(creditor):
    cr.set_creditor_project(creditor, request.form.get('project', '').strip())
    audit.log_action(session.get('username'), 'edit_cbr_creditor_mapping', creditor)
    flash(f'Кредитор «{creditor}» сопоставлен', 'success')
    return redirect(url_for('cbr_admin_creditors'))


@app.route('/cbr/admin/creditors/auto_match', methods=['POST'])
@classifier_required
def cbr_admin_creditors_auto_match():
    matched = cr.auto_match_creditor_projects()
    audit.log_action(session.get('username'), 'auto_match_cbr_creditors', f'{matched} сопоставлено')
    flash(f'Автосопоставлено по выручке: {matched}', 'success')
    return redirect(url_for('cbr_admin_creditors'))


@app.route('/admin/monthly_load')
@classifier_required
def monthly_load():
    return render_template('monthly_load.html', runs=etl.get_run_log(), result=None)


@app.route('/admin/monthly_load', methods=['POST'])
@classifier_required
def monthly_load_run():
    file = request.files.get('excel_file')
    if not file or not file.filename:
        flash('Выберите файл .xlsx', 'danger')
        return redirect(url_for('monthly_load'))

    try:
        period, steps = etl.run_pipeline('etl_load', file.stream, session.get('username'))
        diffs = etl.compare_with_public('etl_load', period)
        result = {'period': period, 'steps': steps, 'diffs': diffs, 'error': None}
        audit.log_action(session.get('username'), 'monthly_load_run', f'{period}, шагов: {len(steps)}')
    except Exception as e:
        result = {'period': None, 'steps': [], 'diffs': [], 'error': str(e)}
        audit.log_action(session.get('username'), 'monthly_load_error', str(e))

    return render_template('monthly_load.html', runs=etl.get_run_log(), result=result)


@app.route('/flash')
@report_required
def flash_page():
    periods_rows = query(
        "SELECT DISTINCT date_trunc('month', operation_date)::date AS p FROM flash.transactions ORDER BY 1 DESC"
    )
    periods = [r['p'] for r in periods_rows]
    period_str = request.args.get('period')
    if period_str:
        period = date.fromisoformat(period_str)
    elif periods:
        period = periods[0]
    else:
        period = date.today().replace(day=1)

    data = flr.month_breakdown(period) if periods else None
    smry = flr.summary(period) if periods else None
    unmatched = flr.get_unmatched(period, limit=200) if periods else []
    wallets_recon = flr.wallet_reconciliation(period) if periods else []
    projects_data = flr.by_project(period) if periods else None
    dim_rows = query('SELECT DISTINCT "Признак", "Категория", "Статья" FROM dim_level_report')
    projects = [p for _, names in pr.get_projects_with_type() for p in names]
    return render_template(
        'flash.html', data=data, summary=smry, unmatched=unmatched, wallets_recon=wallets_recon,
        projects_data=projects_data,
        period=period, periods=periods, all_lines=pr.ALL_LINES,
        priznaki=sorted({r['Признак'] for r in dim_rows if r['Признак']}),
        kategorii=sorted({r['Категория'] for r in dim_rows if r['Категория']}),
        statyi=sorted({r['Статья'] for r in dim_rows if r['Статья']}),
        projects=sorted(set(projects)),
    )


@app.route('/flash/upload', methods=['POST'])
@classifier_required
def flash_upload():
    files = [f for f in request.files.getlist('statements') if f and f.filename]
    period_str = request.form.get('period')
    results, errors, warnings = [], [], []
    crm_reapplied = 0
    history_reapplied = 0
    period = None
    if period_str:
        try:
            period = date.fromisoformat(period_str)
        except ValueError:
            flash('Некорректный период загрузки', 'danger')
            return redirect(url_for('flash_page'))

    # Историю FinancialData загружаем один раз на весь комплект выписок, а не
    # заново для каждого банковского файла.
    historical_project_index = None
    if files and period:
        try:
            historical_project_index = flr.load_historical_project_index(period)
            if not historical_project_index.get('is_fresh', True):
                expected = historical_project_index.get('expected_previous_period')
                latest = historical_project_index.get('latest_period')
                latest_label = latest.strftime('%m.%Y') if latest else 'нет данных'
                warnings.append(
                    f'Проекты расходов из истории не применены: ожидался факт за '
                    f'{expected.strftime("%m.%Y")}, последний доступный период — {latest_label}.'
                )
        except Exception as e:
            errors.append(('Исторические проекты', str(e)))
            historical_project_index = {'exact': {}, 'period': {}}

    for f in files:
        try:
            res = flr.import_statement(
                f.stream, f.filename, session.get('username'),
                historical_project_index=historical_project_index,
            )
            results.append((f.filename, res))
        except Exception as e:
            errors.append((f.filename, str(e)))

    if period and results:
        learned = flr.learn_rules(period, created_by=session.get('username'))
        wallets_learned = flr.learn_wallet_aliases(period, created_by=session.get('username'))
        history_reapplied = flr.enrich_projects_from_history(
            period, historical_project_index=historical_project_index
        )
        crm_reapplied = flr.enrich_projects_from_crm(period)
        audit.log_action(
            session.get('username'), 'flash_upload',
            f'файлов: {len(results)}, период: {period}, новых правил: {learned}, '
            f'кошельков: {wallets_learned}, проектов из истории применено: {history_reapplied}, '
            f'CRM-проектов применено: {crm_reapplied}'
        )

    if errors:
        flash('Ошибки при загрузке: ' + '; '.join(f'{fn}: {e}' for fn, e in errors), 'danger')
    if warnings:
        flash(' '.join(warnings), 'warning')
    if results:
        total = sum(r['total'] for _, r in results)
        matched = sum(r['matched'] for _, r in results)
        crm_projects = sum(r.get('crm_projects', 0) for _, r in results)
        history_projects = sum(r.get('history_projects', 0) for _, r in results)
        flash(
            f'Загружено файлов: {len(results)}, операций: {total}, размечено сразу: {matched}, '
            f'проект из CRM найден: {crm_projects}, из прошлых периодов: {history_projects}',
            'success'
        )
    elif not errors:
        flash('Выберите хотя бы один файл выписки', 'danger')

    return redirect(url_for('flash_page', period=period_str))


@app.route('/flash/relearn', methods=['POST'])
@classifier_required
def flash_relearn():
    period_str = request.form.get('period')
    if not period_str:
        flash('Не выбран период', 'danger')
        return redirect(url_for('flash_page'))
    period = date.fromisoformat(period_str)
    learned = flr.learn_rules(period, created_by=session.get('username'))
    wallets_learned = flr.learn_wallet_aliases(period, created_by=session.get('username'))
    reclassified = flr.reclassify_unmatched(period)
    history_enriched = flr.enrich_projects_from_history(period)
    crm_enriched = flr.enrich_projects_from_crm(period)
    audit.log_action(
        session.get('username'), 'flash_relearn',
        f'период: {period}, новых правил: {learned}, кошельков: {wallets_learned}, '
        f'доразмечено по правилам: {reclassified}, проектов из истории: {history_enriched}, '
        f'CRM-проектов применено: {crm_enriched}'
    )
    flash(
        f'Классификация пересчитана против FinancialData (новых правил: {learned}, кошельков: {wallets_learned}) '
        f'и по уже известным правилам доразмечено ещё {reclassified} операций. '
        f'Проект из прошлых периодов применён к {history_enriched} отрицательным операциям, '
        f'из CRM — к {crm_enriched} положительным.',
        'success'
    )
    return redirect(url_for('flash_page', period=period_str))


@app.route('/flash/classify/<int:txn_id>', methods=['POST'])
@classifier_required
def flash_classify(txn_id):
    fields = {
        'Признак': (request.form.get('priznak') or '').strip() or None,
        'Категория': (request.form.get('kategoria') or '').strip() or None,
        'Статья': (request.form.get('statya') or '').strip() or None,
        'Проект': (request.form.get('proekt') or '').strip() or None,
        'Контрагент_report': (request.form.get('kontragent') or '').strip() or None,
        'Строка отчета': (request.form.get('stroka') or '').strip() or None,
    }
    flr.set_manual_classification(txn_id, fields, session.get('username'))
    audit.log_action(session.get('username'), 'flash_classify', f'txn_id={txn_id}')
    flash('Операция размечена. Правило заведено для будущих загрузок, но на уже загруженные похожие операции не распространяется — их нужно проверить и разметить отдельно.', 'success')
    return redirect(url_for('flash_page', period=request.form.get('period')))


@app.route('/api/flash_transactions')
@report_required
def api_flash_transactions():
    period_str = request.args.get('period')
    if not period_str:
        return jsonify([])
    period = date.fromisoformat(period_str)
    rows = flr.get_transactions(
        period, statya=request.args.get('statya') or None, stroka=request.args.get('stroka') or None,
        proekt=request.args.get('proekt') or None, wallet=request.args.get('wallet') or None,
    )
    return jsonify([{
        'id': r['id'], 'split_id': r['split_id'], 'operation_date': r['operation_date'].isoformat(), 'amount': float(r['amount']),
        'counterparty_name': r['counterparty_name'], 'purpose_text': r['purpose_text'], 'wallet': r['wallet'],
        'Признак': r['Признак'], 'Категория': r['Категория'], 'Статья': r['Статья'], 'Проект': r['Проект'],
        'Контрагент_report': r['Контрагент_report'], 'Строка отчета': r['Строка отчета'],
        'classification_source': r['classification_source'],
    } for r in rows])


@app.route('/api/flash_transactions/<int:txn_id>')
@report_required
def api_flash_transaction_one(txn_id):
    txn = query_one(
        '''SELECT id, operation_date, amount, counterparty_name, purpose_text
           FROM flash.transactions WHERE id = %s''',
        (txn_id,)
    )
    if txn is None:
        return {'error': 'Операция не найдена'}, 404
    splits = flr.get_transaction_splits(txn_id)
    return jsonify({
        'id': txn['id'], 'operation_date': txn['operation_date'].isoformat(), 'amount': float(txn['amount']),
        'counterparty_name': txn['counterparty_name'], 'purpose_text': txn['purpose_text'],
        'splits': [{
            'id': s['id'], 'amount': float(s['amount']), 'Признак': s['Признак'], 'Категория': s['Категория'],
            'Статья': s['Статья'], 'Проект': s['Проект'], 'Контрагент_report': s['Контрагент_report'],
            'Строка отчета': s['Строка отчета'],
        } for s in splits],
    })


@app.route('/flash/split/<int:txn_id>', methods=['POST'])
@classifier_required
def flash_split(txn_id):
    payload = request.get_json(silent=True) or {}
    splits = payload.get('splits') or []
    period_str = payload.get('period')
    try:
        flr.set_transaction_splits(txn_id, splits, session.get('username'))
    except ValueError as e:
        return {'error': str(e)}, 400
    audit.log_action(session.get('username'), 'flash_split', f'txn_id={txn_id}, частей: {len(splits)}')
    return {'ok': True}


@app.route('/flash/split/<int:txn_id>/clear', methods=['POST'])
@classifier_required
def flash_split_clear(txn_id):
    try:
        flr.clear_transaction_splits(txn_id)
    except ValueError as exc:
        return {'error': str(exc)}, 400
    audit.log_action(session.get('username'), 'flash_split_clear', f'txn_id={txn_id}')
    return {'ok': True}


@app.route('/investment')
@report_required
def investment():
    rows = ir.all_dp_summary()
    return render_template('investment_summary.html', rows=rows)


@app.route('/investment/<path:name>')
@report_required
def investment_detail(name):
    include_allocation = request.args.get('allocation', '1') != '0'
    data = ir.portfolio_detail(name, include_allocation)
    if data is None:
        flash(f'Портфель «{name}» не найден', 'danger')
        return redirect(url_for('investment'))
    return render_template('investment_detail.html', data=data, name=name, include_allocation=include_allocation)


@app.route('/investment/admin')
@classifier_required
def investment_admin():
    portfolios = ir.get_dp_portfolios()
    for p in portfolios:
        p['aliases'] = ir.get_portfolio_aliases(p['id'])
    unmatched = ir.get_unmatched_dp_projects()
    return render_template('investment_admin.html', portfolios=portfolios, unmatched=unmatched)


@app.route('/investment/admin/<int:portfolio_id>', methods=['POST'])
@classifier_required
def investment_admin_update(portfolio_id):
    ir.update_portfolio(
        portfolio_id,
        request.form.get('purchase_date') or None,
        request.form.get('units') or None,
        request.form.get('face_value_rub') or None,
        request.form.get('price_rub') or None,
        request.form.get('notes', '').strip(),
    )
    audit.log_action(session.get('username'), 'edit_investment_portfolio', f'portfolio_id={portfolio_id}')
    flash('Карточка портфеля обновлена', 'success')
    return redirect(url_for('investment_admin'))


@app.route('/investment/admin/new', methods=['POST'])
@classifier_required
def investment_admin_new():
    name = request.form.get('canonical_name', '').strip()
    if name:
        ir.create_portfolio(
            name,
            request.form.get('purchase_date') or None,
            request.form.get('units') or None,
            request.form.get('face_value_rub') or None,
            request.form.get('price_rub') or None,
            request.form.get('notes', '').strip(),
        )
        alias_for = request.form.get('alias_for_project', '').strip()
        if alias_for:
            portfolio = query('SELECT id FROM reporting.dp_portfolios WHERE canonical_name = %s', (name,))
            if portfolio:
                ir.add_alias(portfolio[0]['id'], alias_for)
        audit.log_action(session.get('username'), 'create_investment_portfolio', name)
        flash(f'Портфель «{name}» создан', 'success')
    return redirect(url_for('investment_admin'))


@app.route('/investment/admin/alias', methods=['POST'])
@classifier_required
def investment_admin_add_alias():
    portfolio_id = request.form.get('portfolio_id', type=int)
    project_name = request.form.get('project_name', '').strip()
    if portfolio_id and project_name:
        ir.add_alias(portfolio_id, project_name)
        audit.log_action(session.get('username'), 'add_investment_alias', f'{project_name} -> portfolio_id={portfolio_id}')
        flash(f'«{project_name}» привязан к портфелю', 'success')
    return redirect(url_for('investment_admin'))


@app.route('/investment/admin/alias/remove', methods=['POST'])
@classifier_required
def investment_admin_remove_alias():
    project_name = request.form.get('project_name', '').strip()
    if project_name:
        ir.remove_alias(project_name)
        audit.log_action(session.get('username'), 'remove_investment_alias', project_name)
        flash(f'«{project_name}» отвязан', 'success')
    return redirect(url_for('investment_admin'))


@app.route('/wallets')
@report_required
def wallets():
    data = wr.all_wallets_reconciliation()
    foreign_money = wr.foreign_money_reconciliation()
    return render_template('wallets_summary.html', data=data, foreign_money=foreign_money)


@app.route('/wallets/foreign_money/opening', methods=['POST'])
@classifier_required
def wallets_foreign_money_opening():
    year = request.form.get('year', type=int) or date.today().year
    balance = request.form.get('balance')
    if balance:
        wr.add_foreign_money_balance(date(year, 1, 1), balance, None, session.get('username'))
        audit.log_action(session.get('username'), 'foreign_money_opening', f'01.01.{year} = {balance}')
        flash('Входящий остаток «Чужие деньги» сохранён', 'success')
    return redirect(url_for('wallets'))


@app.route('/wallets/foreign_money/current', methods=['POST'])
@classifier_required
def wallets_foreign_money_current():
    balance = request.form.get('balance')
    if balance:
        period = date.today().replace(day=1)
        wr.add_foreign_money_balance(period, balance, None, session.get('username'))
        audit.log_action(session.get('username'), 'foreign_money_reconcile', f'{period} = {balance}')
        flash('Точка сверки «Чужие деньги» сохранена', 'success')
    return redirect(url_for('wallets'))


@app.route('/wallets/reconcile', methods=['POST'])
@classifier_required
def wallets_reconcile():
    entries = {k[len('balance_'):]: v for k, v in request.form.items() if k.startswith('balance_')}
    saved, period = wr.save_reconciliation(entries, session.get('username'))
    if saved:
        audit.log_action(session.get('username'), 'wallets_reconcile', f'{saved} кошельков на {period}')
        flash(f'Сохранено точек сверки: {saved}', 'success')
    return redirect(url_for('wallets'))


@app.route('/wallets/<path:name>')
@report_required
def wallets_detail(name):
    year = request.args.get('year', type=int)
    data = wr.wallet_detail(name, year)
    if data is None:
        flash(f'Кошелёк «{name}» не найден', 'danger')
        return redirect(url_for('wallets'))
    return render_template('wallets_detail.html', data=data, name=name)


@app.route('/wallets/<path:name>/balance', methods=['POST'])
@classifier_required
def wallets_add_balance(name):
    wallet = query('SELECT id FROM reporting.wallets WHERE canonical_name = %s', (name,))
    if not wallet:
        flash(f'Кошелёк «{name}» не найден', 'danger')
        return redirect(url_for('wallets'))
    period_month = request.form.get('period_month')
    period = f'{period_month}-01' if period_month else None
    balance = request.form.get('balance')
    year = request.form.get('year', type=int)
    if period and balance:
        wr.add_balance_entry(wallet[0]['id'], period, balance, request.form.get('notes', '').strip(), session.get('username'))
        audit.log_action(session.get('username'), 'add_wallet_balance', f'{name} @ {period} = {balance}')
        flash('Точка сверки сохранена', 'success')
    if request.form.get('return_to') == 'summary':
        return redirect(url_for('wallets'))
    return redirect(url_for('wallets_detail', name=name, year=year))


@app.route('/wallets/ledger')
@report_required
def wallets_ledger():
    today = date.today()
    name = request.args.get('name', '')
    date_from = request.args.get('date_from') or f'{today.year}-01-01'
    date_to = request.args.get('date_to') or today.isoformat()
    data = wr.wallet_ledger(name, date_from, date_to) if name else None
    if name and data is None:
        flash(f'Кошелёк «{name}» не найден', 'danger')
        name = ''
    wallets = wr.get_wallets()
    return render_template('wallets_ledger.html', data=data, name=name, date_from=date_from, date_to=date_to, wallets=wallets)


@app.route('/wallets/admin')
@classifier_required
def wallets_admin():
    wallets_list = wr.get_wallets()
    for w in wallets_list:
        w['aliases'] = wr.get_wallet_aliases(w['id'])
    unmatched = wr.get_unmatched_wallets()
    return render_template('wallets_admin.html', wallets=wallets_list, unmatched=unmatched, group_order=wr.GROUP_ORDER)


@app.route('/wallets/admin/<int:wallet_id>', methods=['POST'])
@classifier_required
def wallets_admin_update(wallet_id):
    wr.update_wallet(wallet_id, request.form.get('group_name', '').strip(), request.form.get('notes', '').strip())
    audit.log_action(session.get('username'), 'edit_wallet', f'wallet_id={wallet_id}')
    flash('Карточка кошелька обновлена', 'success')
    return redirect(url_for('wallets_admin'))


@app.route('/wallets/admin/new', methods=['POST'])
@classifier_required
def wallets_admin_new():
    name = request.form.get('canonical_name', '').strip()
    if name:
        wr.create_wallet(name, request.form.get('group_name', '').strip(), request.form.get('notes', '').strip())
        alias_for = request.form.get('alias_for_raw', '').strip()
        if alias_for:
            wallet = query('SELECT id FROM reporting.wallets WHERE canonical_name = %s', (name,))
            if wallet:
                wr.add_alias(wallet[0]['id'], alias_for)
        audit.log_action(session.get('username'), 'create_wallet', name)
        flash(f'Кошелёк «{name}» создан', 'success')
    return redirect(url_for('wallets_admin'))


@app.route('/wallets/admin/alias', methods=['POST'])
@classifier_required
def wallets_admin_add_alias():
    wallet_id = request.form.get('wallet_id', type=int)
    raw_name = request.form.get('raw_name', '').strip()
    if wallet_id and raw_name:
        wr.add_alias(wallet_id, raw_name)
        audit.log_action(session.get('username'), 'add_wallet_alias', f'{raw_name} -> wallet_id={wallet_id}')
        flash(f'«{raw_name}» привязан к кошельку', 'success')
    return redirect(url_for('wallets_admin'))


@app.route('/wallets/admin/alias/remove', methods=['POST'])
@classifier_required
def wallets_admin_remove_alias():
    raw_name = request.form.get('raw_name', '').strip()
    if raw_name:
        wr.remove_alias(raw_name)
        audit.log_action(session.get('username'), 'remove_wallet_alias', raw_name)
        flash(f'«{raw_name}» отвязан', 'success')
    return redirect(url_for('wallets_admin'))


@app.route('/employees')
@classifier_required
def employees():
    search = request.args.get('q', '').strip()
    department_filter = request.args.get('department') or None
    status_filter = request.args.get('status') or None
    sql = '''SELECT contragent, department, position, status
             FROM reporting.employees
             WHERE contragent <> %s'''
    params = ['(без сотрудника)']
    if search:
        sql += ' AND contragent ILIKE %s'
        params.append(f'%{search}%')
    sql += ' ORDER BY department NULLS LAST, contragent'
    all_rows = query(sql, params)
    return render_template(
        'employees.html',
        rows=filter_employee_rows(all_rows, department_filter, status_filter),
        search=search,
        department_filter=department_filter,
        status_filter=status_filter,
        dept_order=fr.DEPT_ORDER,
        employee_summary=build_employee_summary(all_rows, fr.DEPT_ORDER),
    )


@app.route('/employees/export.xlsx')
@classifier_required
def employees_export():
    rows = query(
        '''SELECT contragent, department, position, status
           FROM reporting.employees
           WHERE contragent <> '(без сотрудника)'
           ORDER BY department NULLS LAST, contragent'''
    )
    workbook = build_employee_workbook(rows, fr.DEPT_ORDER)
    audit.log_action(
        session.get('username'), 'export_employee_directory', f'rows={len(rows)}'
    )
    return send_file(
        workbook,
        as_attachment=True,
        download_name=f'Alfa_Top_Report_employees_{date.today().isoformat()}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )


@app.route('/employees/import.xlsx', methods=['POST'])
@classifier_required
def employees_import():
    return_filters = {
        'q': request.form.get('q', ''),
        'department': request.form.get('department', ''),
        'status': request.form.get('status', ''),
        '_anchor': 'employees-directory',
    }
    if request.content_length and request.content_length > MAX_FILE_SIZE + 1024 * 1024:
        flash('Файл больше 10 МБ.', 'danger')
        return redirect(url_for('employees', **return_filters))
    uploaded = request.files.get('file')
    if not uploaded or not uploaded.filename:
        flash('Выберите XLSX-файл для загрузки.', 'danger')
        return redirect(url_for('employees', **return_filters))
    if not uploaded.filename.lower().endswith('.xlsx'):
        flash('Поддерживается только формат XLSX.', 'danger')
        return redirect(url_for('employees', **return_filters))

    payload = uploaded.stream.read(MAX_FILE_SIZE + 1)
    try:
        employees_to_update = parse_employee_workbook(payload)
        result = apply_employee_updates(employees_to_update)
    except EmployeeWorkbookError as exc:
        flash(f'Импорт не выполнен: {exc}', 'danger')
        return redirect(url_for('employees', **return_filters))
    except Exception:
        app.logger.exception('Ошибка импорта справочника сотрудников')
        flash('Не удалось импортировать файл. Данные не изменены.', 'danger')
        return redirect(url_for('employees', **return_filters))

    safe_filename = os.path.basename(uploaded.filename.replace('\\', '/'))
    audit.log_action(
        session.get('username'),
        'import_employee_directory',
        f'file={safe_filename}; processed={result["processed"]}; '
        f'updated={result["updated"]}; unchanged={result["unchanged"]}',
    )
    flash(
        f'Импорт завершён: проверено {result["processed"]}, '
        f'обновлено {result["updated"]}, без изменений {result["unchanged"]}.',
        'success',
    )
    return redirect(url_for('employees', **return_filters))


@app.route('/employees/new', methods=['POST'])
@classifier_required
def employees_new():
    department = request.form.get('department', '').strip()
    if department == '__custom__':
        department = request.form.get('department_custom', '').strip()
    try:
        employee = create_employee(
            request.form.get('contragent', ''),
            department=department,
            position=request.form.get('position', ''),
            status=request.form.get('status', 'Работает'),
        )
    except EmployeeWorkbookError as exc:
        flash(f'Сотрудник не добавлен: {exc}', 'danger')
        return redirect(url_for('employees', _anchor='employee-add-form'))
    except Exception:
        app.logger.exception('Ошибка ручного добавления сотрудника')
        flash('Не удалось добавить сотрудника.', 'danger')
        return redirect(url_for('employees', _anchor='employee-add-form'))

    audit.log_action(session.get('username'), 'create_employee', employee['contragent'])
    flash(f'Сотрудник «{employee["contragent"]}» добавлен в справочник', 'success')
    return redirect(url_for(
        'employees', q=employee['contragent'], _anchor='employees-directory'
    ))


@app.route('/employees/<contragent>', methods=['POST'])
@classifier_required
def employees_update(contragent):
    department = request.form.get('department', '').strip()
    if department == '__custom__':
        department = request.form.get('department_custom', '').strip()
    execute(
        '''UPDATE reporting.employees SET department = %s, position = %s, status = %s, updated_at = now()
           WHERE contragent = %s''',
        (department or None, request.form.get('position', '').strip() or None,
         request.form.get('status', 'Работает'), contragent)
    )
    audit.log_action(session.get('username'), 'edit_employee', contragent)
    flash(f'Данные сотрудника «{contragent}» обновлены', 'success')
    return redirect(url_for(
        'employees',
        q=request.form.get('q', ''),
        department=request.form.get('department_filter', ''),
        status=request.form.get('status_filter', ''),
        _anchor='employees-directory',
    ))


@app.route('/classifier')
@classifier_required
def classifier():
    search = request.args.get('q', '').strip()
    sql = 'SELECT * FROM dim_level_report'
    params = ()
    if search:
        sql += ' WHERE "Статья" ILIKE %s OR "Категория" ILIKE %s'
        params = (f'%{search}%', f'%{search}%')
    sql += ' ORDER BY id'
    rows = query(sql, params)
    return render_template('classifier.html', rows=rows, search=search)


@app.route('/classifier/<int:row_id>', methods=['POST'])
@classifier_required
def classifier_update(row_id):
    execute(
        '''UPDATE dim_level_report
           SET "СтатьяУровень0" = %s, "СтатьяУровень1" = %s, "СтатьяУровень2" = %s, "СтатьяУровень3" = %s
           WHERE id = %s''',
        (
            request.form.get('u0', '').strip(),
            request.form.get('u1', '').strip(),
            request.form.get('u2', '').strip(),
            request.form.get('u3', '').strip(),
            row_id,
        )
    )
    audit.log_action(session.get('username'), 'edit_classifier', f'row_id={row_id}')
    flash('Строка обновлена', 'success')
    return redirect(url_for('classifier', q=request.form.get('q', '')))


@app.route('/admin/log')
@admin_required
def admin_log():
    search = request.args.get('q', '').strip()
    rows = audit.get_log(search)
    return render_template('admin_log.html', rows=rows, search=search)


@app.route('/admin/users')
@admin_required
def admin_users():
    rows = query('SELECT id, username, email, role, is_active, created_at FROM users ORDER BY username')
    return render_template('admin_users.html', rows=rows)


@app.route('/admin/refresh_views', methods=['POST'])
@admin_required
def admin_refresh_views():
    result = refresh_all()
    failures = result['failed']
    audit.log_action(session.get('username'), 'refresh_views', f'Ошибки: {failures}')
    if failures:
        flash('Не удалось обновить: ' + ', '.join(failures) + '. Подробности в журнале сервера.', 'danger')
    else:
        flash('Все reporting-вьюшки обновлены', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/create', methods=['POST'])
@admin_required
def admin_users_create():
    username = request.form.get('username', '').strip()
    password = request.form.get('password', '')
    role = request.form.get('role', 'shareholder')
    if role not in ('admin', 'accountant', 'shareholder'):
        flash('Недопустимая роль пользователя', 'danger')
        return redirect(url_for('admin_users'))
    email = request.form.get('email', '').strip() or None
    if username and password:
        try:
            execute(
                'INSERT INTO users (username, password_hash, email, role, is_active) VALUES (%s, %s, %s, %s, true)',
                (username, auth_hash_password(password), email, role)
            )
        except UniqueViolation:
            flash('Пользователь с таким логином или email уже существует', 'danger')
            return redirect(url_for('admin_users'))
        audit.log_action(session.get('username'), 'create_user', f'{username} ({role})')
        flash(f'Пользователь «{username}» создан', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/update', methods=['POST'])
@admin_required
def admin_users_update(user_id):
    role = request.form.get('role')
    is_active = request.form.get('is_active') == 'on'
    if role not in ('admin', 'accountant', 'shareholder'):
        flash('Недопустимая роль пользователя', 'danger')
        return redirect(url_for('admin_users'))
    if user_id == session.get('user_id') and (role != 'admin' or not is_active):
        flash('Нельзя отключить свою учётную запись или снять у себя права администратора', 'danger')
        return redirect(url_for('admin_users'))
    execute('UPDATE users SET role = %s, is_active = %s WHERE id = %s', (role, is_active, user_id))
    audit.log_action(session.get('username'), 'update_user', f'user_id={user_id} role={role} is_active={is_active}')
    flash('Пользователь обновлён', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/password', methods=['POST'])
@admin_required
def admin_users_password(user_id):
    new_password = request.form.get('password', '')
    user = query('SELECT username FROM users WHERE id = %s', (user_id,))
    if user and new_password:
        set_password(user[0]['username'], new_password)
        audit.log_action(session.get('username'), 'reset_password', f'user_id={user_id}')
        flash(f'Пароль для «{user[0]["username"]}» обновлён', 'success')
    return redirect(url_for('admin_users'))


@app.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@admin_required
def admin_users_delete(user_id):
    if user_id == session.get('user_id'):
        flash('Нельзя удалить свою же учётную запись', 'danger')
        return redirect(url_for('admin_users'))
    user = query('SELECT username FROM users WHERE id = %s', (user_id,))
    if user:
        try:
            execute('DELETE FROM users WHERE id = %s', (user_id,),
                    statement_timeout_ms=10000, lock_timeout_ms=3000)
        except ForeignKeyViolation:
            flash(
                f'Пользователь «{user[0]["username"]}» связан с расходами или другими записями. '
                'Удаление отменено, данные сохранены. Чтобы закрыть доступ, снимите '
                'галочку «Активен» и нажмите «Сохранить».',
                'warning',
            )
            return redirect(url_for('admin_users'))
        except (LockNotAvailable, QueryCanceled):
            flash('База данных занята. Пользователь не удалён. Повторите попытку позже.', 'warning')
            return redirect(url_for('admin_users'))
        audit.log_action(session.get('username'), 'delete_user', f'user_id={user_id} username={user[0]["username"]}')
        flash(f'Пользователь «{user[0]["username"]}» удалён', 'success')
    return redirect(url_for('admin_users'))


@app.route('/my/profile')
@login_required
def my_profile():
    user = query_one('SELECT id, username, email, full_name, role, created_at FROM users WHERE id = %s', (session['user_id'],))
    return render_template('my_profile.html', user=user)


@app.route('/my/profile', methods=['POST'])
@login_required
def my_profile_update():
    email = request.form.get('email', '').strip() or None
    full_name = request.form.get('full_name', '').strip() or None
    execute('UPDATE users SET email = %s, full_name = %s WHERE id = %s', (email, full_name, session['user_id']))
    audit.log_action(session.get('username'), 'update_own_profile', f'email={email} full_name={full_name}')
    flash('Профиль обновлён', 'success')
    return redirect(url_for('my_profile'))


@app.route('/my/password', methods=['POST'])
@login_required
def my_password_update():
    current_password = request.form.get('current_password', '')
    new_password = request.form.get('new_password', '')
    confirm_password = request.form.get('confirm_password', '')
    ok, _ = authenticate_user(session['username'], current_password)
    if not ok:
        flash('Текущий пароль неверен', 'danger')
    elif not new_password or new_password != confirm_password:
        flash('Новый пароль и подтверждение не совпадают', 'danger')
    else:
        set_password(session['username'], new_password)
        audit.log_action(session.get('username'), 'change_own_password', '')
        flash('Пароль изменён', 'success')
    return redirect(url_for('my_profile'))


@app.route('/export/<kind>')
@report_required
def export_report(kind):
    try:
        if kind == 'svod1':
            years = pr.get_available_years()
            year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
            pf = request.args.get('pf', 'факт')
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_svod1(pr.svod1(year, pf, allocation))
        elif kind == 'svod2':
            years = pr.get_available_years()
            year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
            pf = request.args.get('pf', 'факт')
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_svod2(pr.svod2(year, pf, allocation))
        elif kind == 'dashboard1':
            years = pr.get_available_years()
            month = request.args.get('month', type=int) or date.today().month
            series, deltas = _series_deltas_from_request(years)
            projects = request.args.getlist('project') or None
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_dashboard(pr.dashboard1(month, series, deltas, projects, allocation=allocation), 'Dashboard1')
        elif kind == 'dashboard2':
            years = pr.get_available_years()
            month = request.args.get('month', type=int) or date.today().month
            series, deltas = _series_deltas_from_request(years)
            projects = request.args.getlist('project') or None
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_dashboard(pr.dashboard2(month, series, deltas, projects, allocation=allocation), 'Dashboard2')
        elif kind == 'period_comparison':
            params = _period_comparison_request()
            data = pr.period_comparison(
                params['start_a'], params['end_a'], params['start_b'], params['end_b'],
                mode=params['mode'], projects=params['projects'], allocation=params['allocation'],
            )
            sheets = pr.export_period_comparison(data)
        elif kind == 'unitpl':
            start = request.args.get('start', type=int)
            end = request.args.get('end', type=int)
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_unitpl(pr.unit_pl(pf_forecast=_unit_forecast(), start=start, end=end, allocation=allocation))
        elif kind == 'fot1':
            years = fr.get_available_years()
            year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
            pf = request.args.get('pf', 'факт')
            sheets = fr.export_fot1(fr.fot1(year, pf))
        elif kind == 'fot2':
            years = fr.get_available_years()
            month = request.args.get('month', type=int) or date.today().month
            series, deltas = _series_deltas_from_request(years, fr)
            sheets = fr.export_fot2(fr.fot2(month, series, deltas))
        elif kind == 'fot_period_comparison':
            params = _fot_period_comparison_request()
            data = fr.period_comparison(
                params['start_a'], params['end_a'],
                params['start_b'], params['end_b'], mode=params['mode'],
            )
            sheets = fr.export_period_comparison(data)
        elif kind == 'fot3':
            employee = request.args.get('employee', '').strip()
            if not employee:
                return {'error': 'employee обязателен'}, 400
            years = fr.get_available_years()
            year = _pick_year(years, request.args.get('year', type=int))
            pf = request.args.get('pf', 'факт')
            sheets = fr.export_fot3(fr.fot3(employee, year, pf), year=year, pf=pf)
        elif kind == 'loans':
            periods = lr.get_available_periods()
            years = sorted({p.year for p in periods}) if periods else [date.today().year]
            year = request.args.get('year', type=int) or years[-1]
            month = request.args.get('month', type=int) or date.today().month
            pf = request.args.get('pf', 'факт')
            sheets = lr.export_loans(lr.loans(year, month, pf))
        elif kind == 'counterparty':
            contragents = request.args.getlist('name')
            pf = request.args.get('pf', 'факт')
            projects = request.args.getlist('project') or None
            if not contragents and not projects:
                return {'error': 'Укажите контрагента или проект'}, 400
            allocation = request.args.get('allocation', 'all')
            default_from, default_to = pr.default_counterparty_range(pf)
            date_from = request.args.get('date_from') or default_from.isoformat()
            date_to = request.args.get('date_to') or default_to.isoformat()
            sheets = pr.export_counterparty(
                pr.counterparty_series(contragents, pf, projects, date_from, date_to, allocation)
            )
        elif kind == 'overview':
            years = pr.get_available_years()
            year = request.args.get('year', type=int) or (years[-1] if years else date.today().year)
            pf = request.args.get('pf', 'факт')
            allocation = request.args.get('allocation', 'all')
            sheets = pr.export_overview(pr.overview_data(year, pf, allocation))
        elif kind == 'investment':
            sheets = ir.export_summary(ir.all_dp_summary())
        elif kind == 'investment_detail':
            name = request.args.get('name', '')
            include_allocation = request.args.get('allocation', '1') != '0'
            data = ir.portfolio_detail(name, include_allocation)
            if data is None:
                return {'error': 'Портфель не найден'}, 404
            sheets = ir.export_detail(data)
        elif kind == 'cbr':
            exclude_creditor = request.args.getlist('exclude_creditor')
            if exclude_creditor:
                all_creditors = cr.get_filter_options()['creditors']
                creditor = [c for c in all_creditors if c not in exclude_creditor]
            else:
                creditor = None
            debt_type = request.args.getlist('debt_type') or None
            work_type = request.args.getlist('work_type') or None
            sheets = cr.export_rows(cr.overall_by_month(creditor, debt_type, work_type))
        elif kind == 'wallets':
            sheets = wr.export_summary(wr.all_wallets_reconciliation())
        elif kind == 'wallets_detail':
            name = request.args.get('name', '')
            data = wr.wallet_detail(name, year='all')
            if data is None:
                return {'error': 'Кошелёк не найден'}, 404
            sheets = wr.export_detail(data)
        elif kind == 'wallets_ledger':
            name = request.args.get('name', '')
            date_from = request.args.get('date_from') or None
            date_to = request.args.get('date_to') or None
            data = wr.wallet_ledger(name, date_from, date_to)
            if data is None:
                return {'error': 'Кошелёк не найден'}, 404
            sheets = wr.export_ledger(data)
        elif kind == 'flash_load':
            period_str = request.args.get('period')
            if not period_str:
                return {'error': 'period обязателен'}, 400
            period = date.fromisoformat(period_str)
            rows = flr.export_for_load(period)
            sheets = [('загрузка', etl.FACT_COLUMNS, [[r[c] for c in etl.FACT_COLUMNS] for r in rows])]
        elif kind == 'flash_combined':
            period_str = request.args.get('period')
            if not period_str:
                return {'error': 'period обязателен'}, 400
            period = date.fromisoformat(period_str)
            rows = flr.export_combined(period)
            sheets = [('сводная', etl.FACT_COLUMNS, [[r[c] for c in etl.FACT_COLUMNS] for r in rows])]
        elif kind == 'flash_review':
            period_str = request.args.get('period')
            if not period_str:
                return {'error': 'period обязателен'}, 400
            period = date.fromisoformat(period_str)
            headers, rows = flr.export_for_review(period)
            sheets = [('flash', headers, rows)]
        else:
            return {'error': f'Неизвестный отчёт: {kind}'}, 404
    except (ValueError, BadRequest) as exc:
        return {'error': exc.description if isinstance(exc, BadRequest) else str(exc)}, 400
    except Exception:
        app.logger.exception('Ошибка экспорта kind=%s', kind)
        return {'error': 'Ошибка при формировании отчёта'}, 500

    audit.log_action(session.get('username'), 'export', kind)
    buf = export.build_workbook(sheets)
    return send_file(
        buf, as_attachment=True, download_name=f'{kind}.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@app.route('/chat')
@report_required
def chat():
    return render_template('chat.html', configured=bool(Config.POLZA_AI_API_KEY))


@app.route('/api/chat', methods=['POST'])
@report_required
def api_chat():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get('question', ''), str) or not isinstance(payload.get('history', []), list):
        return {'error': 'Некорректный вопрос или история чата'}, 400
    question = (payload.get('question') or '').strip()
    history = payload.get('history') or []
    if not question:
        return jsonify({'error': 'Пустой вопрос'}), 400
    result = chat_assistant.ask(question, history)
    audit.log_action(session.get('username'), 'chat', question[:500])
    if 'error' in result:
        return jsonify(result), 200
    return jsonify(result)


if __name__ == '__main__':
    Config.validate()
    app.run(host='0.0.0.0', port=int(os.environ.get('PORT', 5001)), debug=True, use_reloader=False)
