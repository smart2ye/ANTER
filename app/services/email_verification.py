from datetime import datetime, timedelta

from flask import current_app

from app.extensions import db
from app.models import Report
from app.utils.email import send_email_verification


VERIFICATION_REASON = 'verification:email'
RESEND_COOLDOWN_SECONDS = 60
PHONE_ONLY_SUFFIX = '@phone-only.anter.local'


def request_account_verification(user, source='web', force_send=False):
    """Create an admin audit request and send a verification email when possible."""

    if getattr(user, 'email_verified', False):
        return 'verified'

    email = (user.email or '').strip().lower()
    is_real_email = bool(email) and not email.endswith(PHONE_ONLY_SUFFIX)

    report = (
        Report.query
        .filter_by(
            reporter_id=user.id,
            reason=VERIFICATION_REASON,
            status='pending',
        )
        .order_by(Report.created_at.desc())
        .first()
    )

    now = datetime.utcnow()

    if not force_send and report and report.created_at:
        elapsed = now - report.created_at
        if elapsed < timedelta(seconds=RESEND_COOLDOWN_SECONDS):
            return 'cooldown'

    if report is None:
        contact = []
        if is_real_email:
            contact.append(f'البريد: {email}')
        if user.phone:
            contact.append(f'الجوال: {user.phone}')

        report = Report(
            reporter_id=user.id,
            reason=VERIFICATION_REASON,
            details=(
                f'طلب تأكيد الحساب من {source} — '
                + (' | '.join(contact) or 'لا توجد وسيلة تواصل مسجلة')
            ),
        )
        db.session.add(report)
    else:
        report.created_at = now

    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception(
            'EMAIL VERIFICATION REQUEST LOG FAILED | user_id=%s',
            user.id,
        )
        return 'failed'

    if not is_real_email:
        return 'no_email'

    try:
        # استيراد مؤجل لتجنب الاعتماد الدائري أثناء تحميل المسارات.
        from app.routes.users import create_email_verification_token

        token = create_email_verification_token(user)
        sent = send_email_verification(user, token)

        current_app.logger.info(
            'EMAIL VERIFICATION SEND | user_id=%s | status=%s',
            user.id,
            'accepted' if sent else 'failed',
        )
        return 'sent' if sent else 'failed'

    except Exception:
        current_app.logger.exception(
            'EMAIL VERIFICATION SEND ERROR | user_id=%s',
            user.id,
        )
        return 'failed'
