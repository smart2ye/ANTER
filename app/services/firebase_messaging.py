"""Firebase Cloud Messaging helpers. Firebase is initialized lazily from a Render secret."""

from __future__ import annotations

import json
import os
from threading import Lock

from flask import current_app

from app.extensions import db
from app.models import FCMDeviceToken

_firebase_lock = Lock()
_firebase_app = None


def _get_firebase_app():
    global _firebase_app
    if _firebase_app is not None:
        return _firebase_app

    raw = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        return None

    with _firebase_lock:
        if _firebase_app is not None:
            return _firebase_app
        try:
            import firebase_admin
            from firebase_admin import credentials

            service_account = json.loads(raw)
            if service_account.get("type") != "service_account":
                raise ValueError("Firebase credential must be a service-account JSON document.")
            expected_project = os.environ.get("FIREBASE_PROJECT_ID", "anter-1").strip()
            actual_project = service_account.get("project_id")
            if expected_project and actual_project != expected_project:
                raise ValueError("Firebase service-account project_id does not match FIREBASE_PROJECT_ID.")
            try:
                _firebase_app = firebase_admin.get_app()
            except ValueError:
                _firebase_app = firebase_admin.initialize_app(
                    credentials.Certificate(service_account),
                    {"projectId": actual_project},
                )
        except Exception:
            current_app.logger.exception("Firebase Admin initialization failed; FCM sending is disabled.")
            return None
    return _firebase_app


def register_fcm_token(user, token, platform="android", device_name="ANTER Android"):
    token = str(token or "").strip()
    if not token or len(token) > 4096:
        return False
    platform = str(platform or "android").lower().strip()
    if platform not in {"android", "ios"}:
        return False

    record = FCMDeviceToken.query.filter_by(token=token).first()
    if record is None:
        record = FCMDeviceToken(token=token)
        db.session.add(record)
    record.user_id = user.id
    record.platform = platform
    record.device_name = (str(device_name or "ANTER Android").strip()[:120] or "ANTER Android")
    db.session.commit()
    return True


def unregister_fcm_token(user, token):
    token = str(token or "").strip()
    if not token:
        return
    FCMDeviceToken.query.filter_by(user_id=user.id, token=token).delete(synchronize_session=False)
    db.session.commit()


def send_fcm_notification(user_id, title, body, data=None):
    """Send to all registered devices for one user; prune invalid FCM tokens."""
    app = _get_firebase_app()
    if app is None:
        return 0

    tokens = FCMDeviceToken.query.filter_by(user_id=user_id).all()
    if not tokens:
        return 0

    from firebase_admin import messaging

    sent = 0
    for record in tokens:
        try:
            message = messaging.Message(
                notification=messaging.Notification(
                    title=str(title or "ANTER")[:120],
                    body=str(body or "")[:1000],
                ),
                data={str(k): str(v) for k, v in (data or {}).items()},
                token=record.token,
                android=messaging.AndroidConfig(
                    priority="high",
                    notification=messaging.AndroidNotification(channel_id="anter-updates"),
                ),
            )
            messaging.send(message, app=app)
            sent += 1
        except messaging.UnregisteredError:
            db.session.delete(record)
        except Exception:
            current_app.logger.exception("FCM delivery failed for device record %s", record.id)
    if db.session.dirty or db.session.deleted:
        db.session.commit()
    return sent
