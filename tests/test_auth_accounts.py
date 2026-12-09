from unittest.mock import Mock, MagicMock

import pytest
from flask import Flask
from psycopg2.errors import ForeignKeyViolation

import auth
import db


@pytest.mark.parametrize('active', [True, None])
@pytest.mark.parametrize('role', ['admin', 'accountant', 'shareholder'])
def test_valid_credentials_preserve_role(monkeypatch, active, role):
    app = Flask(__name__)
    user = {'id': 4, 'username': 'sample', 'password_hash': auth.hash_password('valid-password'),
            'role': role, 'is_active': active}
    monkeypatch.setattr(auth, 'query_one', Mock(return_value=user))
    audit = Mock()
    monkeypatch.setattr(auth.audit, 'log_action', audit)
    with app.test_request_context('/login'):
        ok, identity = auth.authenticate_user('sample', 'valid-password')
    assert ok and identity == {'id': 4, 'username': 'sample', 'role': role}
    assert 'password_hash' not in identity
    assert 'valid-password' not in str(audit.call_args)


@pytest.mark.parametrize('case', ['wrong-password', 'disabled', 'missing', 'wrong-case'])
def test_rejected_login_creates_no_identity(monkeypatch, case):
    app = Flask(__name__)
    user = {'id': 4, 'username': 'sample', 'password_hash': auth.hash_password('valid-password'),
            'role': 'admin', 'is_active': case != 'disabled'}
    lookup = Mock(return_value=None if case in ('missing', 'wrong-case') else user)
    monkeypatch.setattr(auth, 'query_one', lookup)
    monkeypatch.setattr(auth.audit, 'log_action', Mock())
    name = 'Sample' if case == 'wrong-case' else 'sample'
    with app.test_request_context('/login'):
        ok, identity = auth.authenticate_user(name, 'wrong-password' if case == 'wrong-password' else 'valid-password')
    assert not ok and identity is None
    assert lookup.call_args.args[1] == (name,)


def test_failed_write_rolls_back_request_connection_and_can_be_reused(monkeypatch):
    app = Flask(__name__)
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(db, '_connect', lambda: conn)
    with app.app_context():
        cur.execute.side_effect = ForeignKeyViolation()
        with pytest.raises(ForeignKeyViolation):
            db.execute('DELETE FROM users WHERE id = %s', (4,))
        conn.rollback.assert_called_once()
        conn.commit.assert_not_called()
        cur.execute.side_effect = None
        db.execute('UPDATE users SET is_active = %s WHERE id = %s', (False, 4))
        conn.commit.assert_called_once()
        conn.close.assert_not_called()
        db.close_connection()
    conn.close.assert_called_once()


def test_delete_timeouts_are_local_to_transaction(monkeypatch):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    monkeypatch.setattr(db, '_connect', lambda: conn)
    db.execute('DELETE FROM users WHERE id = %s', (4,), statement_timeout_ms=10000, lock_timeout_ms=3000)
    assert [call.args for call in cur.execute.call_args_list] == [
        ('SELECT set_config(%s, %s, true)', ('statement_timeout', '10000')),
        ('SELECT set_config(%s, %s, true)', ('lock_timeout', '3000')),
        ('DELETE FROM users WHERE id = %s', (4,)),
    ]
    conn.commit.assert_called_once()
    conn.close.assert_called_once()
