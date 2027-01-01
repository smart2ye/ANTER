from datetime import datetime

from app.extensions import db


class FCMDeviceToken(db.Model):
    """FCM registration token bound to one authenticated ANTER user/device."""

    __tablename__ = "fcm_device_tokens"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token = db.Column(db.String(4096), nullable=False, unique=True)
    platform = db.Column(db.String(20), nullable=False, default="android")
    device_name = db.Column(db.String(120), nullable=False, default="ANTER Android")
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    user = db.relationship("User", backref=db.backref("fcm_device_tokens", lazy="dynamic", cascade="all, delete-orphan"))
