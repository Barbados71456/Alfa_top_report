from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

import loan_import


@pytest.fixture
def form():
    day = datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat()
    return dict(as_of=day, extra_label='Дополнительный', own_total='12 345,67', extra_total='10',
                rows=f'1|Кредитор|Договор|12345.67||{day}|12345,67\n2\tКПК\tВторой\t10\t123/45')


@pytest.fixture
def admin(monkeypatch):
    app = Flask(__name__, template_folder=str(Path(loan_import.__file__).parent / 'templates'))
    app.config.update(SECRET_KEY='test-only', TESTING=True)
    app.jinja_loader = ChoiceLoader([DictLoader({'base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.add_url_rule('/import', view_func=loan_import.loan_import, methods=['GET', 'POST'])
    app.add_url_rule('/decision', view_func=loan_import.loan_decision, methods=['POST'])
    app.add_url_rule('/loans', endpoint='loans', view_func=lambda: '')
    save = Mock()
    monkeypatch.setattr(loan_import.loan_book, 'save_checkpoint', save)
    client = app.test_client()
    with client.session_transaction() as session:
        session['username'] = 'test'
    assert client.get('/import').status_code == 200
    return client, save


def _post(client, form, action):
    with client.session_transaction() as session:
        token = session['loan_csrf']
    return client.post('/import', data=dict(form, action=action, csrf_token=token))


def test_preview_then_confirm_once(admin, form):
    client, save = admin
    assert _post(client, form, 'preview').status_code == 200
    save.assert_not_called()
    with client.session_transaction() as session:
        assert 'Кредитор' not in str(session)
        token = session['loan_csrf']
    data = dict(form, action='confirm', csrf_token=token, rows=form['rows'].replace('\n', '\r\n'))
    assert client.post('/import', data=data).status_code == 302
    assert client.post('/import', data=data).status_code == 400
    save.assert_called_once()
    day, label, rows, user = save.call_args.args
    assert (day, label, user) == (date.fromisoformat(form['as_of']), form['extra_label'], 'test')
    assert rows[0]['balance'] == rows[0]['confirmed_draw'] == Decimal('12345.67')
    assert rows[0]['draw_date'] == day and rows[1]['ref'] == '123/45'


def test_invalid_token_and_modified_confirmation(admin, form):
    client, save = admin
    assert client.post('/import', data=dict(form, action='confirm')).status_code == 400
    assert _post(client, form, 'preview').status_code == 200
    assert _post(client, dict(form, extra_label='Изменено'), 'confirm').status_code == 400
    save.assert_not_called()


@pytest.mark.parametrize('bad', ['-1', '1e2', 'NaN', '1.999', '1 23'])
def test_invalid_amount(bad):
    with pytest.raises(ValueError):
        loan_import._money(bad)


def test_control_totals_and_duplicates(form):
    with pytest.raises(ValueError, match='контрольный итог'):
        loan_import._parse(dict(form, extra_total='20'))
    with pytest.raises(ValueError, match='уже есть'):
        loan_import._parse(dict(form, rows=form['rows'] + '\n2|Кредитор|Договор|0'))


def test_notes_preview_and_save(admin, form):
    client, save = admin
    notes = 'Строка <первая>\n\n  Строка вторая'
    preview = _post(client, dict(form, notes=notes), 'preview')
    assert 'Строка &lt;первая&gt;' in preview.text
    assert '<первая>' not in preview.text
    assert _post(client, dict(form, notes=notes.replace('\n', '\r\n')), 'confirm').status_code == 302
    assert save.call_args.kwargs == {'notes': notes}


def test_notes_bound_to_preview(admin, form):
    client, save = admin
    assert _post(client, dict(form, notes='A' * 6001), 'preview').status_code == 400
    assert _post(client, dict(form, notes='Текст'), 'preview').status_code == 200
    assert _post(client, dict(form, notes='Другой текст'), 'confirm').status_code == 400
    save.assert_not_called()


@pytest.fixture
def decision(admin, monkeypatch):
    client, _ = admin
    save = Mock()
    monkeypatch.setattr(loan_import.loan_book, 'save_decision', save)
    with client.session_transaction() as session:
        session['loan_token'] = 'test-token'
    period = datetime.now(ZoneInfo('Europe/Moscow')).strftime('%Y-%m')
    data = dict(period=period, event_id='a' * 64, csrf_token='test-token', target='exclude')
    return client, save, data


@pytest.mark.parametrize(('target', 'contract'), [
    ('contract:' + 'b' * 64, ''), ('exclude', ''), ('new:1', ' Договор '), ('new:2', ''),
])
def test_decision_saved_once(decision, target, contract):
    client, save, data = decision
    data.update(target=target, contract=contract)
    response = client.post('/decision', data=data)
    assert response.status_code == 302
    period = date.fromisoformat(data['period'] + '-01')
    assert parse_qs(urlsplit(response.location).query) == {
        'year': [str(period.year)], 'month': [str(period.month)], 'pf': ['факт']}
    assert client.post('/decision', data=data).status_code == 400
    save.assert_called_once_with(period, data['event_id'], target, contract.strip(), 'test')


@pytest.mark.parametrize('bad', [
    {'event_id': 'a' * 63}, {'event_id': 'x' * 64}, {'target': 'contract:'}, {'target': 'new:3'},
    {'target': 'contract:' + 'b' * 65}, {'csrf_token': 'чужой'}, {'period': 'не месяц'},
    {'period': date.max.strftime('%Y-%m')},
])
def test_invalid_decision(decision, bad):
    client, save, data = decision
    assert client.post('/decision', data={**data, **bad}).status_code == 400
    save.assert_not_called()


def test_decision_needs_identity(decision):
    client, save, data = decision
    with client.session_transaction() as session:
        session.pop('username')
    assert client.post('/decision', data=data).status_code == 403
    save.assert_not_called()


def test_decision_duplicate(decision):
    client, save, data = decision
    save.side_effect = ValueError('Уже согласовано')
    assert client.post('/decision', data=data).status_code == 302
    with client.session_transaction() as session:
        assert ('danger', 'Уже согласовано') in session['_flashes']
