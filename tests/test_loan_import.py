from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

import loan_import


@pytest.fixture
def form():
    day = date.today().isoformat()
    return dict(as_of=day, extra_label='Дополнительный', own_total='12 345,67', extra_total='10',
                rows=f'1|Кредитор|Договор|12345.67||{day}|12345,67\n2\tКПК\tВторой\t10\t123/45')


@pytest.fixture
def admin(monkeypatch):
    app = Flask(__name__, template_folder=str(Path(loan_import.__file__).parent / 'templates'))
    app.config.update(SECRET_KEY='test-only', TESTING=True)
    app.jinja_loader = ChoiceLoader([DictLoader({'base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.add_url_rule('/import', view_func=loan_import.loan_import, methods=['GET', 'POST'])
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
