"""Проверка и подтверждение остатков по договорам администратором."""
import hashlib
import json
import re
import secrets
import time
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from flask import abort, flash, redirect, render_template, request, session, url_for

import loan_book


FIELDS = ('as_of', 'extra_label', 'own_total', 'extra_total', 'rows', 'notes')


def _money(value):
    value = value.replace('\u00a0', ' ').replace('\u202f', ' ')
    if not re.fullmatch(r'(?:[0-9]{1,14}|[0-9]{1,3}(?: [0-9]{3}){1,4})(?:[,.][0-9]{1,2})?', value):
        raise ValueError('Укажите сумму в рублях без знака, не более двух цифр после запятой.')
    return Decimal(value.replace(' ', '').replace(',', '.'))


def _day(value):
    try:
        day = date.fromisoformat(value)
        if day.isoformat() == value:
            return day
    except ValueError:
        pass
    raise ValueError('Укажите дату в формате ГГГГ-ММ-ДД.')


def _label(value, limit):
    if not value or len(value) > limit or value[0] in '=+-@' or re.search(r'[\x00-\x1f]', value):
        raise ValueError(f'Проверьте текстовое поле. Допустимо от 1 до {limit} символов без формул.')
    return value


def _parse(form):
    as_of = _day(form['as_of'])
    if as_of > datetime.now(ZoneInfo('Europe/Moscow')).date():
        raise ValueError('Дата сверки не может быть в будущем.')
    notes = form.get('notes', '')
    if len(notes) > 6000 or '\x00' in notes:
        raise ValueError('Проверьте текст согласованных решений. Допустимо до 6000 символов.')
    label = _label(form['extra_label'], 100)
    controls = [_money(form['own_total']), _money(form['extra_total'])]
    rows, contracts, refs = [], set(), set()
    totals = [Decimal(0), Decimal(0)]
    for number, line in enumerate(form['rows'].splitlines(), 1):
        if not line.strip():
            continue
        try:
            fields = [v.strip() for v in re.split(r'[|\t]', line)]
            if not 4 <= len(fields) <= 7 or fields[0] not in ('1', '2'):
                raise ValueError('Нужно от 4 до 7 полей. Первое поле — 1 или 2.')
            scope, lender, contract, amount, ref, day, draw = fields + [''] * (7 - len(fields))
            key = (_label(lender, 200).casefold(), _label(contract, 300).casefold())
            if key in contracts:
                raise ValueError('Договор этого кредитора уже есть в списке.')
            contracts.add(key)
            if ref:
                if not (5 <= len(ref) <= 100 and '/' in ref and re.search(r'[0-9]', ref)):
                    raise ValueError('Номер для поиска должен содержать минимум 5 символов, цифру и косую черту.')
                if _label(ref, 100).casefold() in refs:
                    raise ValueError('Номер для поиска уже указан у другого договора.')
                refs.add(ref.casefold())
            if bool(day) != bool(draw):
                raise ValueError('Для привлечения нужны и дата, и сумма.')
            draw_date, confirmed = (_day(day), _money(draw)) if day else (None, None)
            if day and (draw_date > as_of or confirmed <= 0):
                raise ValueError('Укажите положительную сумму привлечения на дату не позже сверки.')
            balance = _money(amount)
            totals[int(scope) - 1] += balance
            rows.append(dict(scope=int(scope), lender=lender, contract=contract, balance=balance,
                             ref=ref or None, draw_date=draw_date, confirmed_draw=confirmed))
        except ValueError as exc:
            raise ValueError(f'Строка {number}. {exc}') from exc
    if not any(row['scope'] == 1 for row in rows):
        raise ValueError('Добавьте договоры основного портфеля.')
    for index, (actual, expected) in enumerate(zip(totals, controls), 1):
        if actual != expected:
            raise ValueError(f'Портфель {index}. Сумма строк {actual:.2f} ₽, контрольный итог {expected:.2f} ₽.')
    return as_of, label, rows


def _digest(form, token):
    data = json.dumps([token, session['username'], form], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def _check_token(key):
    token = session.get(key)
    if not token or not secrets.compare_digest(token.encode(), request.form.get('csrf_token', '').encode()):
        abort(400, description='Форма устарела. Откройте её заново.')
    return session.pop(key)


def loan_decision():
    """Решение по одной операции. Доступ и метод POST ограничены в app.py."""
    if not session.get('username'):
        abort(403)
    _check_token('loan_token')
    raw = request.form.get('period', '')
    try:
        period = _day(raw + '-01')
    except ValueError:
        abort(400, description='Укажите месяц в формате ГГГГ-ММ.')
    if period > datetime.now(ZoneInfo('Europe/Moscow')).date():
        abort(400, description='Нельзя согласовать операцию будущего месяца.')
    event_id = request.form.get('event_id', '')
    target = request.form.get('target', '')
    if not re.fullmatch(r'[0-9a-f]{64}', event_id):
        abort(400, description='Некорректный идентификатор операции.')
    if not re.fullmatch(r'contract:[0-9a-f]{64}|new:[12]|exclude', target):
        abort(400, description='Выберите договор или исключите операцию.')
    contract = request.form.get('contract', '').strip()
    try:
        if contract:
            if not target.startswith('new:'):
                raise ValueError('Название можно указать только для нового договора.')
            _label(contract, 300)
        loan_book.save_decision(period, event_id, target, contract, session['username'])
    except ValueError as exc:
        flash(str(exc), 'danger')
    else:
        flash('Решение по операции сохранено.', 'success')
    return redirect(url_for('loans', year=period.year, month=period.month, pf='факт'))


def loan_import():
    """Регистрируется в app.py под admin_required. Повторную запись даты также блокирует БД."""
    form, preview, error = {}, None, None
    token = secrets.token_urlsafe(32)
    if request.method == 'POST':
        if request.content_length is None or request.content_length > 512 * 1024:
            abort(413)
        previous = _check_token('loan_csrf')
        action = request.form.get('action')
        for key in FIELDS:
            value = request.form.get(key, '').replace('\r\n', '\n').replace('\r', '\n')
            form[key] = value if key == 'notes' else value.strip(' \n')
        pending = session.pop('loan_preview', {})
        if action not in ('edit', 'preview', 'confirm'):
            abort(400)
        if action == 'confirm' and (pending.get('until', 0) < time.time() or
                                    not secrets.compare_digest(pending.get('hash', ''), _digest(form, previous))):
            abort(400, description='Данные изменились или время подтверждения истекло. Повторите проверку.')
        if action != 'edit':
            try:
                as_of, label, rows = _parse(form)
                if action == 'confirm':
                    options = {'notes': form['notes']} if form['notes'].strip() else {}
                    loan_book.save_checkpoint(as_of, label, rows, session['username'], **options)
                    flash('Остатки по договорам сохранены.', 'success')
                    return redirect(url_for('loans', year=as_of.year, month=as_of.month, pf='факт'))
                preview = rows
                session['loan_preview'] = {'hash': _digest(form, token), 'until': time.time() + 900}
            except ValueError as exc:
                error = str(exc)
    else:
        session.pop('loan_preview', None)
    session['loan_csrf'] = token
    html = render_template('loan_import.html', form=form, csrf_token=token, preview=preview, error=error)
    return html, (400 if error else 200), {'Cache-Control': 'no-store'}
