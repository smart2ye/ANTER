from unittest.mock import Mock

import pytest

from app.extensions import db
from app.models import User, Report
from app.services import email_verification


@pytest.fixture
def verification_user(db_session):
    user = User(
        username='email_verify_test',
        email='verify@example.test',
        name='مستخدم اختبار التأكيد',
        terms_agreed=True,
    )
    user.set_password('TestPassword123')
    db_session.add(user)
    db_session.commit()
    return user


def test_verification_request_sends_email_and_creates_report(
    app, verification_user, monkeypatch
):
    sender = Mock(return_value=True)
    monkeypatch.setattr(email_verification, 'send_email_verification', sender)

    with app.app_context():
        result = email_verification.request_account_verification(
            verification_user,
            source='test',
            force_send=True,
        )

        assert result == 'sent'
        sender.assert_called_once()

        report = Report.query.filter_by(
            reporter_id=verification_user.id,
            reason='verification:email',
            status='pending',
        ).first()

        assert report is not None


def test_verification_request_enforces_resend_cooldown(
    app, verification_user, monkeypatch
):
    sender = Mock(return_value=True)
    monkeypatch.setattr(email_verification, 'send_email_verification', sender)

    with app.app_context():
        first = email_verification.request_account_verification(
            verification_user,
            source='test',
            force_send=True,
        )
        second = email_verification.request_account_verification(
            verification_user,
            source='test',
        )

        assert first == 'sent'
        assert second == 'cooldown'
        assert sender.call_count == 1


def test_phone_only_account_does_not_send_email(
    app, db_session, monkeypatch
):
    user = User(
        username='phone_verify_test',
        email='phone_verify_test@phone-only.anter.local',
        name='مستخدم هاتف',
        terms_agreed=True,
    )
    user.set_password('TestPassword123')
    db_session.add(user)
    db_session.commit()

    sender = Mock(return_value=True)
    monkeypatch.setattr(email_verification, 'send_email_verification', sender)

    with app.app_context():
        result = email_verification.request_account_verification(
            user,
            source='test',
            force_send=True,
        )

        assert result == 'no_email'
        sender.assert_not_called()

        report = Report.query.filter_by(
            reporter_id=user.id,
            reason='verification:email',
            status='pending',
        ).first()

        assert report is not None


def test_already_verified_account_does_not_send_email(
    app, verification_user, monkeypatch
):
    sender = Mock(return_value=True)
    monkeypatch.setattr(email_verification, 'send_email_verification', sender)

    with app.app_context():
        verification_user.email_verified = True
        db.session.commit()

        result = email_verification.request_account_verification(
            verification_user,
            source='test',
            force_send=True,
        )

        assert result == 'verified'
        sender.assert_not_called()
