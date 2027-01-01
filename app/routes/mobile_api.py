from datetime import datetime, timedelta

import hashlib
import json
from datetime import datetime

from flask import Blueprint, Response, current_app, g, jsonify, request
from sqlalchemy import and_, or_
from werkzeug.utils import secure_filename
from app.utils.helpers import allowed_audio_file, verify_audio_magic

from app.extensions import csrf, db
from app.models import CallLog, CallSignal, Follow, Message, MobileAccessToken, MutedConversation, Report, TypingState, User, UserBlock
from app.services.message_safety import block_user, is_blocked_between, unblock_user
from app.services.anter_assistant import get_assistant_reply, is_anter_assistant
from app.services.anter_memory import clear_memory, remember_assistant_reply, remember_user_message
from app.utils.image_storage import prepare_image_data
from app.services.mobile_api_auth import (
    exchange_mobile_browser_authorization,
    issue_mobile_token,
    mobile_api_required,
    revoke_mobile_token,
)


mobile_api_bp = Blueprint('mobile_api', __name__, url_prefix='/api/mobile/v1')
csrf.exempt(mobile_api_bp)


def _json_error(message, status):
    return jsonify({'error': message}), status


def _user_payload(user):
    from app.utils.media_urls import avatar_url
    return {
        'id': user.id,
        'username': user.username,
        'name': user.name,
        'avatar': avatar_url(user),
        'isOnline': bool(getattr(user, 'show_online_status', True) and user.last_seen and (datetime.utcnow() - user.last_seen).total_seconds() < 180),
        'bio': (user.bio or '').strip(),
        'lastSeen': user.last_seen.isoformat() + 'Z' if user.last_seen else None,
        'emailVerified': bool(user.email_verified),
        'phoneVerified': bool(user.phone_verified),
        'isVerified': bool(user.is_verified),
        'isFounder': bool(user.is_founder),
        'isEarlyMember': bool(user.is_early_member),
    }


def _mobile_device_payload(token, current_token_id):
    return {
        'id': token.id,
        'deviceName': token.device_name,
        'createdAt': token.created_at.isoformat() + 'Z',
        'lastUsedAt': token.last_used_at.isoformat() + 'Z' if token.last_used_at else None,
        'expiresAt': token.expires_at.isoformat() + 'Z',
        'isCurrent': token.id == current_token_id,
    }


def _is_mutual_follow(user, other):
    return (
        user.id != other.id
        and not is_blocked_between(user.id, other.id)
        and user.is_following(other)
        and other.is_following(user)
    )


def _is_muted(user, other):
    return MutedConversation.query.filter_by(
        user_id=user.id,
        muted_user_id=other.id,
    ).first() is not None


AUDIO_MIME_BY_EXTENSION = {
    'webm': 'audio/webm', 'ogg': 'audio/ogg',
    'mp3': 'audio/mpeg', 'wav': 'audio/wav',
    'm4a': 'audio/mp4', 'aac': 'audio/aac',
}


def _message_payload(message):
    parent = message.parent
    return {
        'id': message.id,
        'senderId': message.sender_id,
        'receiverId': message.receiver_id,
        'content': message.content or '',
        'createdAt': message.created_at.isoformat() + 'Z',
        'isRead': bool(message.is_read),
        'parentId': message.parent_id,
        'parent': {
            'id': parent.id,
            'senderId': parent.sender_id,
            'content': '' if parent.is_deleted_everyone else (parent.content or ''),
            'isDeletedEveryone': bool(parent.is_deleted_everyone),
        } if parent is not None else None,
        'attachment': {
            'name': message.attachment_name or 'مرفق',
            'mimeType': message.attachment_mime or 'application/octet-stream',
            'kind': message.attachment_kind or 'file',
            'downloadPath': f'/messages/{message.id}/attachment',
        } if message.attachment_data else None,
        'audio': {
            'mimeType': message.audio_mime or 'application/octet-stream',
            'downloadPath': f'/messages/{message.id}/audio',
        } if message.audio_data else None,
    }


def _prepare_mobile_attachment(uploaded_file):
    """تحقق من مرفق Mobile API قبل تخزينه في سجل الرسالة نفسه."""
    if not uploaded_file or not uploaded_file.filename:
        return None, None, None, None
    filename = secure_filename(uploaded_file.filename)
    if not filename or '.' not in filename:
        return None, None, None, None
    extension = filename.rsplit('.', 1)[1].lower()
    if extension in current_app.config['ALLOWED_EXTENSIONS']:
        data, mime_type = prepare_image_data(uploaded_file)
        return (data, mime_type, filename, 'image') if data else (None, None, None, None)
    if extension not in current_app.config['ALLOWED_CHAT_FILE_EXTENSIONS']:
        return None, None, None, None
    max_bytes = current_app.config['MAX_CHAT_ATTACHMENT_BYTES']
    data = uploaded_file.read(max_bytes + 1)
    if not data or len(data) > max_bytes:
        return None, None, None, None
    return data, uploaded_file.mimetype or 'application/octet-stream', filename, 'file'


def _update_mobile_call_log(caller, receiver, call_id, signal_type, payload):
    now = datetime.utcnow()
    if signal_type == 'invite':
        existing = CallLog.query.filter_by(call_id=call_id).first()
        if existing is None:
            requested = str((payload or {}).get('callType', 'voice')).lower()
            db.session.add(CallLog(
                call_id=call_id,
                caller_id=caller.id,
                receiver_id=receiver.id,
                call_type=requested if requested in {'voice', 'video'} else 'voice',
                status='ringing',
                started_at=now,
            ))
        return
    call_log = CallLog.query.filter_by(call_id=call_id).first()
    if call_log is None or {call_log.caller_id, call_log.receiver_id} != {caller.id, receiver.id}:
        return
    if signal_type == 'answer' and call_log.status == 'ringing':
        call_log.status = 'answered'
        call_log.answered_at = now
    elif signal_type == 'decline' and call_log.status == 'ringing':
        call_log.status = 'declined'
        call_log.ended_at = now
    elif signal_type == 'hangup' and call_log.ended_at is None:
        call_log.status = 'completed' if call_log.answered_at else 'missed'
        call_log.ended_at = now
        if call_log.answered_at:
            call_log.duration_seconds = max(0, int((now - call_log.answered_at).total_seconds()))


def _expire_mobile_stale_ringing_calls():
    cutoff = datetime.utcnow() - timedelta(seconds=30)
    stale = CallLog.query.filter(
        CallLog.status == 'ringing',
        CallLog.started_at < cutoff,
    ).all()
    if not stale:
        return
    now = datetime.utcnow()
    for call_log in stale:
        call_log.status = 'missed'
        call_log.ended_at = now
    db.session.commit()


def _target_from_username(username):
    return User.query.filter_by(username=(username or '').strip().lstrip('@')).first()


def _typing_state_payload(sender, receiver):
    cutoff = datetime.utcnow() - timedelta(seconds=current_app.config['MOBILE_API_TYPING_TTL_SECONDS'])
    state = TypingState.query.filter_by(sender_id=sender.id, receiver_id=receiver.id).first()
    if state is not None and state.updated_at < cutoff:
        db.session.delete(state)
        db.session.commit()
        state = None
    return {'isTyping': state is not None}


def _create_assistant_reply(user, assistant, user_message):
    """ينشئ رد مساعد أنتر لمسار Messenger من دون التأثير على حفظ رسالة المستخدم."""
    try:
        remember_user_message(user, assistant, user_message.content)
        assistant_reply, public_error = get_assistant_reply(
            user_message.content,
            user=user,
            assistant=assistant,
        )
        assistant_reply = assistant_reply or public_error
        if not assistant_reply:
            return None

        reply = Message(
            sender_id=assistant.id,
            receiver_id=user.id,
            content=assistant_reply,
            parent_id=user_message.id,
            is_ai=True,
        )
        db.session.add(reply)
        db.session.commit()
        remember_assistant_reply(user, assistant, assistant_reply)
        return reply
    except Exception:
        # رسالة المستخدم حُفظت قبل هذا الاستدعاء، لذا لا ينبغي لفشل المساعد أن يلغيها.
        db.session.rollback()
        current_app.logger.exception('تعذر حفظ رد مساعد أنتر عبر الواجهة المحمولة')
        return None


@mobile_api_bp.route('/auth/register', methods=['POST'])
def register_mobile():
    """إنشاء حساب جديد وفق قواعد تسجيل ANTER الحالية."""
    import re
    from app.utils.public_ids import generate_public_id
    from app.utils.helpers import log_user_activity
    from app.services.anter_assistant import ensure_anter_assistant_user, follow_anter_assistant_for_user
    from app.services.anter_user_messages import send_welcome_message
    from app.utils.email import send_welcome_email

    data = request.get_json(silent=True) or {}
    name = str(data.get('name', '')).strip()
    email = str(data.get('email', '')).strip().lower()
    phone = str(data.get('phone', '')).strip()
    country_code = str(data.get('countryCode', '+967')).strip()
    password = str(data.get('password', ''))
    ref_code = str(data.get('ref', '')).strip()
    terms_accepted = data.get('termsAccepted') is True
    if not terms_accepted:
        return _json_error('يجب الموافقة على شروط الاستخدام وسياسة الخصوصية.', 400)
    allowed_country_codes = {'+20', '+966', '+971', '+965', '+974', '+968', '+973', '+967', '+962', '+961', '+963', '+970', '+964', '+218', '+216', '+213', '+212', '+222', '+252', '+253', '+249', '+90', '+1', '+44', '+33', '+49', '+39', '+34', '+61', '+81', '+86', '+91'}
    if country_code not in allowed_country_codes:
        return _json_error('مفتاح الدولة غير مدعوم.', 400)

    if len(name) < 2 or len(name) > 100:
        return _json_error('الاسم يجب أن يكون بين حرفين و100 حرف.', 400)
    if not email and not phone:
        return _json_error('أدخل البريد الإلكتروني أو رقم الجوال على الأقل.', 400)
    if email and (len(email) > 120 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email)):
        return _json_error('البريد الإلكتروني غير صحيح.', 400)
    if phone:
        phone = phone.lstrip('0')
        if not phone.isdigit() or not 6 <= len(phone) <= 15:
            return _json_error('رقم الجوال غير صحيح.', 400)
        if country_code == '+967' and (len(phone) != 9 or not phone.startswith('7')):
            return _json_error('رقم الجوال اليمني يجب أن يتكون من 9 أرقام ويبدأ بالرقم 7.', 400)
        if country_code == '+966' and (len(phone) != 9 or not phone.startswith('5')):
            return _json_error('رقم الجوال السعودي يجب أن يتكون من 9 أرقام ويبدأ بالرقم 5.', 400)
    if len(password) < 8 or len(password) > 256 or not re.search(r'[A-Za-z\u0600-\u06FF]', password) or not re.search(r'\d', password):
        return _json_error('كلمة المرور يجب أن تكون 8 أحرف على الأقل وتحتوي حرفاً ورقماً.', 400)

    full_phone = country_code + phone if phone else None
    if email and User.query.filter_by(email=email).first():
        return _json_error('البريد الإلكتروني مستخدم بالفعل.', 409)
    if full_phone and User.query.filter_by(phone=full_phone).first():
        return _json_error('رقم الجوال مستخدم بالفعل.', 409)

    username = generate_public_id('u')
    while User.query.filter_by(username=username).first() is not None:
        username = generate_public_id('u')
    stored_email = email or f'{username}@phone-only.anter.local'
    referrer = None
    if ref_code:
        try:
            from app.services.referral import find_by_code
            referrer = find_by_code(ref_code)
        except Exception:
            referrer = None

    user = User(
        username=username, email=stored_email, name=name,
        avatar='img/default_avatar_male.webp', country_code=country_code,
        phone=full_phone, phone_verified=False, terms_agreed=terms_accepted,
        referred_by_id=referrer.id if referrer else None,
    )
    user.set_password(password)
    try:
        assistant = ensure_anter_assistant_user()
        db.session.add(user)
        db.session.flush()
        follow_anter_assistant_for_user(user, assistant)
        send_welcome_message(user)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception('Native registration failed')
        return _json_error('تعذر إنشاء الحساب حالياً. حاول مرة أخرى.', 500)

    try:
        from app.services.referral import get_or_create_referral_code
        get_or_create_referral_code(user)
    except Exception:
        current_app.logger.exception('Referral code generation failed (non-fatal)')
    try:
        log_user_activity(user.id, 'registration')
    except Exception:
        current_app.logger.exception('Registration activity logging failed')

    verification_result = 'failed'
    try:
        from app.services.email_verification import request_account_verification
        verification_result = request_account_verification(
            user,
            source='mobile-registration',
            force_send=True,
        )
    except Exception:
        current_app.logger.exception(
            'Registration email verification failed | user_id=%s',
            user.id,
        )

    verification_messages = {
        'sent': 'تم إنشاء الحساب وإرسال رابط تأكيد البريد الإلكتروني.',
        'no_email': 'تم إنشاء الحساب. أضف بريدًا إلكترونيًا حقيقيًا لتأكيده.',
        'failed': 'تم إنشاء الحساب، لكن تعذر إرسال رسالة التأكيد. يمكنك إعادة المحاولة من الإعدادات.',
        'verified': 'تم إنشاء الحساب والبريد الإلكتروني مؤكّد بالفعل.',
    }
    verification_message = verification_messages.get(
        verification_result,
        verification_messages['failed'],
    )
    try:
        send_welcome_email(user)
    except Exception:
        current_app.logger.exception('Welcome email failed (non-fatal)')

    raw_token, token = issue_mobile_token(user, str(data.get('deviceName', 'ANTER Android')).strip())
    return jsonify({
        'accessToken': raw_token, 'tokenType': 'Bearer',
        'expiresAt': token.expires_at.isoformat() + 'Z',
        'user': _user_payload(user),
        'message': verification_message,
    }), 201


@mobile_api_bp.route('/auth/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    identifier = str(data.get('identifier', '')).strip()
    password = str(data.get('password', ''))
    device_name = str(data.get('deviceName', 'ANTER Messenger')).strip()
    if not identifier or not password or len(identifier) > 120 or len(password) > 256:
        return _json_error('بيانات تسجيل الدخول غير صالحة.', 400)

    user = User.query.filter(
        (User.username == identifier.lstrip('@')) |
        (User.email == identifier.lower()) |
        (User.phone == identifier)
    ).first()
    if user is None or not user.is_active or getattr(user, 'is_deleted', False) or getattr(user, 'is_banned', False) or not user.check_password(password):
        return _json_error('بيانات تسجيل الدخول غير صحيحة.', 401)

    raw_token, token = issue_mobile_token(user, device_name)
    return jsonify({
        'accessToken': raw_token,
        'tokenType': 'Bearer',
        'expiresAt': token.expires_at.isoformat() + 'Z',
        'user': _user_payload(user),
    }), 201


@mobile_api_bp.route('/auth/browser/exchange', methods=['POST'])
def exchange_browser_authorization():
    data = request.get_json(silent=True) or {}
    code = str(data.get('code', '')).strip()
    state = str(data.get('state', '')).strip()
    redirect_uri = str(data.get('redirectUri', '')).strip()
    if redirect_uri != current_app.config['MOBILE_BROWSER_AUTH_REDIRECT_URI']:
        return _json_error('مسار العودة إلى التطبيق غير صالح.', 400)

    issued = exchange_mobile_browser_authorization(code, state, redirect_uri)
    if issued is None:
        return _json_error('رمز الدخول غير صالح أو انتهت صلاحيته. أعد تسجيل الدخول من الموقع.', 401)

    raw_token, token, user = issued
    return jsonify({
        'accessToken': raw_token,
        'tokenType': 'Bearer',
        'expiresAt': token.expires_at.isoformat() + 'Z',
        'user': _user_payload(user),
    }), 201


@mobile_api_bp.route('/auth/logout', methods=['POST'])
@mobile_api_required
def logout():
    revoke_mobile_token(g.mobile_access_token)
    return jsonify({'success': True})


@mobile_api_bp.route('/push/fcm/register', methods=['POST'])
@mobile_api_required
def register_fcm_device():
    from app.services.firebase_messaging import register_fcm_token
    data = request.get_json(silent=True) or {}
    token = str(data.get('token') or '').strip()
    if not token or len(token) > 4096:
        return _json_error('رمز الإشعار غير صالح.', 400)
    if not register_fcm_token(
        g.mobile_user,
        token,
        platform=data.get('platform', 'android'),
        device_name=data.get('deviceName', 'ANTER Android'),
    ):
        return _json_error('بيانات الجهاز غير صالحة.', 400)
    return jsonify({'success': True})


@mobile_api_bp.route('/push/fcm/unregister', methods=['POST'])
@mobile_api_required
def unregister_fcm_device():
    from app.services.firebase_messaging import unregister_fcm_token
    data = request.get_json(silent=True) or {}
    token = str(data.get('token') or '').strip()
    if not token or len(token) > 4096:
        return _json_error('رمز الإشعار غير صالح.', 400)
    unregister_fcm_token(g.mobile_user, token)
    return jsonify({'success': True})


@mobile_api_bp.route('/me', methods=['GET'])
@mobile_api_required
def me():
    return jsonify({'user': _user_payload(g.mobile_user)})


@mobile_api_bp.route('/me', methods=['PATCH'])
@mobile_api_required
def update_me():
    data = request.get_json(silent=True) or {}
    user = g.mobile_user
    if 'name' in data:
        name = str(data.get('name') or '').strip()
        if len(name) < 2 or len(name) > 100:
            return _json_error('الاسم يجب أن يكون بين حرفين و100 حرف.', 400)
        user.name = name
    if 'bio' in data:
        bio = str(data.get('bio') or '').strip()
        if len(bio) > 500:
            return _json_error('النبذة لا يمكن أن تتجاوز 500 حرف.', 400)
        user.bio = bio
    if 'gender' in data:
        gender = str(data.get('gender') or '')
        if gender not in ('', 'male', 'female'):
            return _json_error('قيمة الجنس غير صالحة.', 400)
        user.gender = gender
    db.session.commit()
    return jsonify({'success': True, 'user': _user_payload(user)})


@mobile_api_bp.route('/auth/change-password', methods=['POST'])
@mobile_api_required
def change_mobile_password():
    data = request.get_json(silent=True) or {}
    current_password = str(data.get('currentPassword') or '')
    new_password = str(data.get('newPassword') or '')
    import re
    user = g.mobile_user
    if not current_password or not user.check_password(current_password):
        return _json_error('كلمة المرور الحالية غير صحيحة.', 400)
    if len(new_password) < 8 or len(new_password) > 256 or not re.search(r'[A-Za-z\u0600-\u06FF]', new_password) or not re.search(r'\d', new_password):
        return _json_error('كلمة المرور الجديدة يجب أن تكون 8 أحرف على الأقل وتحتوي حرفاً ورقماً.', 400)
    user.set_password(new_password)
    db.session.commit()
    return jsonify({'success': True, 'message': 'تم تغيير كلمة المرور.'})


@mobile_api_bp.route('/devices', methods=['GET'])
@mobile_api_required
def list_trusted_devices():
    now = datetime.utcnow()
    tokens = MobileAccessToken.query.filter(
        MobileAccessToken.user_id == g.mobile_user.id,
        MobileAccessToken.revoked_at.is_(None),
        MobileAccessToken.expires_at > now,
    ).order_by(MobileAccessToken.last_used_at.desc(), MobileAccessToken.created_at.desc()).all()
    return jsonify({
        'devices': [_mobile_device_payload(token, g.mobile_access_token.id) for token in tokens]
    })


@mobile_api_bp.route('/devices/<int:device_id>', methods=['DELETE'])
@mobile_api_required
def revoke_trusted_device(device_id):
    token = MobileAccessToken.query.filter_by(
        id=device_id,
        user_id=g.mobile_user.id,
    ).first()
    if token is None or token.revoked_at is not None:
        return _json_error('لم يُعثر على الجهاز المطلوب.', 404)
    was_current_device = token.id == g.mobile_access_token.id
    revoke_mobile_token(token)
    return jsonify({'success': True, 'wasCurrentDevice': was_current_device})


@mobile_api_bp.route('/contacts', methods=['GET'])
@mobile_api_required
def contacts():
    user = g.mobile_user
    following = Follow.query.filter_by(follower_id=user.id).all()
    ids = [row.followed_id for row in following]
    candidates = User.query.filter(User.id.in_(ids)).order_by(User.last_seen.desc()).all() if ids else []
    return jsonify({'contacts': [_user_payload(other) for other in candidates if _is_mutual_follow(user, other)]})


@mobile_api_bp.route('/find-friends', methods=['POST'])
@mobile_api_required
def find_friends():
    """POST /api/mobile/v1/find-friends
    Body: { "hashes": ["<sha256 hex>", ...] }
    يقارن البصمات بأرقام المستخدمين ويعيد المقترحين.
    """
    data = request.get_json(silent=True) or {}
    raw_hashes = data.get('hashes')

    if not isinstance(raw_hashes, list):
        return _json_error('يجب إرسال قائمة hashes.', 400)
    if len(raw_hashes) > 500:
        return _json_error('عدد البصمات كبير جدًا (الحد 500).', 400)

    hashes = set()
    for h in raw_hashes:
        if isinstance(h, str) and len(h) == 64:
            try:
                int(h, 16)
                hashes.add(h.lower())
            except ValueError:
                pass

    if not hashes:
        return jsonify({'success': True, 'suggested': [], 'matched': 0, 'submitted': 0})

    user = g.mobile_user

    already_following = {
        row.followed_id
        for row in Follow.query.filter_by(follower_id=user.id).all()
    }
    blocked_ids = {
        row.blocked_id
        for row in UserBlock.query.filter_by(blocker_id=user.id).all()
    }
    blocked_ids.update(
        row.blocker_id
        for row in UserBlock.query.filter_by(blocked_id=user.id).all()
    )

    matches = []
    for other in User.query.filter(User.phone.isnot(None), User.phone != '').all():
        if other.id == user.id or other.id in blocked_ids:
            continue
        normalized = _normalize_phone(other.phone)
        if not normalized:
            continue
        h = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
        if h in hashes:
            payload = _user_payload(other)
            payload['isFollowing'] = other.id in already_following
            matches.append(payload)

    matches.sort(key=lambda x: x['isFollowing'])

    return jsonify({
        'success': True,
        'suggested': matches,
        'matched': len(matches),
        'submitted': len(hashes),
    })


@mobile_api_bp.route('/search/users', methods=['GET'])
@mobile_api_required
def search_mobile_users():
    query = str(request.args.get('q', '')).strip()
    if len(query) < 2:
        return jsonify({'users': []})
    pattern = f'%{query[:80]}%'
    blocked_ids = {
        row.blocked_id for row in UserBlock.query.filter_by(blocker_id=g.mobile_user.id).all()
    }
    blocked_ids.update({
        row.blocker_id for row in UserBlock.query.filter_by(blocked_id=g.mobile_user.id).all()
    })
    query_users = User.query.filter(
        User.is_active.is_(True),
        User.is_deleted.is_(False),
        or_(User.username.ilike(pattern), User.name.ilike(pattern)),
    ).order_by(User.name.asc()).limit(40).all()
    items = []
    for other in query_users:
        if other.id == g.mobile_user.id or other.id in blocked_ids:
            continue
        payload = _user_payload(other)
        payload['isFollowing'] = Follow.query.filter_by(follower_id=g.mobile_user.id, followed_id=other.id).first() is not None
        payload['isPrivate'] = bool(other.is_private)
        items.append(payload)
    return jsonify({'users': items})


@mobile_api_bp.route('/users/<string:username>/follow', methods=['POST'])
@mobile_api_required
def follow_mobile_user(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if other.id == user.id:
        return _json_error('لا يمكنك متابعة نفسك.', 400)
    if is_blocked_between(user.id, other.id):
        return _json_error('لا يمكن متابعة هذا الحساب.', 403)
    row = Follow.query.filter_by(follower_id=user.id, followed_id=other.id).first()
    if row is None:
        db.session.add(Follow(follower_id=user.id, followed_id=other.id))
        from app.models import Notification
        db.session.add(Notification(user_id=other.id, actor_id=user.id, action='follow'))
        db.session.commit()
    return jsonify({'success': True, 'isFollowing': True})


@mobile_api_bp.route('/users/<string:username>/follow', methods=['DELETE'])
@mobile_api_required
def unfollow_mobile_user(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    row = Follow.query.filter_by(follower_id=user.id, followed_id=other.id).first()
    if row is not None:
        db.session.delete(row)
        db.session.commit()
    return jsonify({'success': True, 'isFollowing': False})


@mobile_api_bp.route('/users/<string:username>', methods=['GET'])
@mobile_api_required
def user_profile(username):
    """عرض بروفايل مستخدم آخر مع حالة المتابعة والحظر."""
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    from app.services.privacy import can_view_profile
    # Respect profile visibility and bilateral blocks before exposing profile metadata.
    if is_blocked_between(user.id, other.id):
        return _json_error('هذا الملف الشخصي غير متاح.', 403)
    if not can_view_profile(user, other):
        return _json_error('هذا الملف الشخصي خاص.', 403)

    is_following = Follow.query.filter_by(follower_id=user.id, followed_id=other.id).first() is not None
    is_followed_by = Follow.query.filter_by(follower_id=other.id, followed_id=user.id).first() is not None
    is_blocked = UserBlock.query.filter_by(blocker_id=user.id, blocked_id=other.id).first() is not None

    payload = _user_payload(other)
    payload.update({
        'isFollowing': is_following,
        'isFollowedBy': is_followed_by,
        'isBlocked': is_blocked,
        'isMutual': is_following and is_followed_by,
        'isSelf': other.id == user.id,
        # Counts remain visible like the website; the underlying lists still obey hide_followers.
        'followerCount': other.followers.join(User, Follow.follower_id == User.id).filter(
            User.is_deleted.is_(False), User.is_active.is_(True), User.is_banned.is_(False)
        ).count(),
        'followingCount': other.following.join(User, Follow.followed_id == User.id).filter(
            User.is_deleted.is_(False), User.is_active.is_(True), User.is_banned.is_(False)
        ).count(),
        'hideFollowers': bool(other.hide_followers),
    })

    # Return the visible posts on this user's profile, respecting wall/privacy rules.
    from app.models import Post, HiddenPost
    from app.services.privacy import can_view_post
    from app.utils.media_urls import avatar_url, post_image_url
    hidden_ids = {
        row.post_id for row in HiddenPost.query.filter_by(user_id=user.id).all()
    }
    post_query = Post.query.filter(
        or_(
            Post.wall_owner_id == other.id,
            and_(Post.author_id == other.id, Post.wall_owner_id.is_(None)),
        ),
        Post.moderation_status.in_(['clean', 'approved']),
    ).order_by(Post.created_at.desc(), Post.id.desc())
    if hidden_ids:
        post_query = post_query.filter(~Post.id.in_(hidden_ids))
    profile_posts = []
    for post in post_query.limit(60).all():
        if not can_view_post(user, post):
            continue
        my_like = post.likes.filter_by(user_id=user.id).first()
        post_author = post.author
        profile_posts.append({
            'id': post.id,
            'publicId': post.public_id,
            'content': post.content or '',
            'createdAt': post.created_at.isoformat() + 'Z',
            'author': {
                'id': post_author.id,
                'username': post_author.username,
                'name': post_author.name or post_author.username,
                'avatar': avatar_url(post_author),
                'isVerified': bool(post_author.is_verified),
                'isFounder': bool(post_author.is_founder),
                'isEarlyMember': bool(post_author.is_early_member),
            },
            'wallOwner': {'id': other.id, 'username': other.username} if post.wall_owner_id else None,
            'likeCount': post.likes.count(),
            'commentCount': post.comments.count(),
            'liked': my_like is not None,
            'reaction': my_like.reaction_type if my_like else None,
            'imageUrl': post_image_url(post),
        })
    return jsonify({'user': payload, 'posts': profile_posts})


@mobile_api_bp.route('/users/<string:username>/report', methods=['POST'])
@mobile_api_required
def report_user(username):
    """بلاغ عن مستخدم — يُخزَّن في جدول Report بنمط user-report:<reason>."""
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if other.id == user.id:
        return _json_error('لا يمكنك الإبلاغ عن نفسك.', 400)

    data = request.get_json(silent=True) or {}
    reason = (data.get('reason') or '').strip()
    details = (data.get('details') or '').strip()
    if not reason:
        return _json_error('الرجاء تحديد سبب الإبلاغ.', 400)
    if len(reason) > 100:
        reason = reason[:100]
    if len(details) > 2000:
        details = details[:2000]

    existing = Report.query.filter(
        Report.reporter_id == user.id,
        Report.reason.like('user-report:%'),
        Report.status == 'pending',
    ).filter(Report.details.like(f'%[بلاغ عن مستخدم: {other.username}]%')).first()
    if existing is not None:
        return _json_error('لديك بلاغ معلّق بالفعل عن هذا المستخدم.', 409)

    report = Report(
        reporter_id=user.id,
        reason=f'user-report:{reason}',
        details=f'[بلاغ عن مستخدم: {other.username}]\n{details}',
    )
    db.session.add(report)
    db.session.commit()
    return jsonify({'success': True, 'reportId': report.id}), 201


@mobile_api_bp.route('/settings', methods=['GET'])
@mobile_api_required
def get_settings():
    """إرجاع إعدادات الخصوصية الحالية للمستخدم."""
    user = g.mobile_user
    return jsonify({
        'profileVisibility': user.profile_visibility or 'public',
        'wallVisibility': user.wall_visibility or 'public',
        'hideFollowers': bool(user.hide_followers),
        'showOnlineStatus': bool(user.show_online_status),
        'messagePrivacy': user.message_privacy or 'everyone',
        'mentionPrivacy': user.mention_privacy or 'followers_only',
    })


@mobile_api_bp.route('/settings', methods=['POST'])
@mobile_api_required
def update_settings():
    """تحديث إعدادات الخصوصية (الحقول المُرسَلة فقط)."""
    user = g.mobile_user
    data = request.get_json(silent=True) or {}
    changed = False

    if 'profileVisibility' in data:
        v = data['profileVisibility']
        if v in ('public', 'followers'):
            user.profile_visibility = v
            changed = True

    if 'wallVisibility' in data:
        v = data['wallVisibility']
        if v in ('public', 'followers', 'mutual', 'none'):
            user.wall_visibility = v
            changed = True

    if 'hideFollowers' in data:
        user.hide_followers = bool(data['hideFollowers'])
        changed = True

    if 'showOnlineStatus' in data:
        user.show_online_status = bool(data['showOnlineStatus'])
        changed = True

    if 'messagePrivacy' in data:
        v = data['messagePrivacy']
        if v in ('everyone', 'followers', 'none'):
            user.message_privacy = v
            changed = True

    if 'mentionPrivacy' in data:
        v = data['mentionPrivacy']
        if v in ('everyone', 'followers_only', 'nobody'):
            user.mention_privacy = v
            changed = True

    if changed:
        db.session.commit()
    return jsonify({'success': True})


@mobile_api_bp.route('/settings/email/verify/request', methods=['POST'])
@mobile_api_required
def request_mobile_email_verification():
    from app.services.email_verification import request_account_verification

    user = g.mobile_user
    result = request_account_verification(user, source='mobile')

    if result == 'verified':
        return jsonify({'success': True, 'message': 'البريد الإلكتروني مؤكّد بالفعل.'})

    if result == 'cooldown':
        return _json_error('انتظر 60 ثانية قبل طلب إرسال رابط جديد.', 429)

    if result == 'no_email':
        return _json_error('أضف بريدًا إلكترونيًا حقيقيًا إلى حسابك أولاً.', 400)

    if result == 'failed':
        return _json_error('تعذر إرسال رسالة التأكيد حاليًا. حاول لاحقًا.', 502)

    return jsonify({
        'success': True,
        'message': 'تم إرسال رابط تأكيد البريد الإلكتروني. تحقق من صندوق الوارد.',
    })


@mobile_api_bp.route('/blocked-users', methods=['GET'])
@mobile_api_required
def blocked_users():
    """قائمة المستخدمين المحظورين من قِبَل المستخدم الحالي."""
    user = g.mobile_user
    blocks = (
        UserBlock.query
        .filter_by(blocker_id=user.id)
        .order_by(UserBlock.created_at.desc())
        .all()
    )
    ids = [b.blocked_id for b in blocks]
    users = User.query.filter(User.id.in_(ids)).all() if ids else []
    by_id = {u.id: u for u in users}
    items = []
    for b in blocks:
        u = by_id.get(b.blocked_id)
        if u is None:
            continue
        payload = _user_payload(u)
        payload['blockedAt'] = b.created_at.isoformat() + 'Z'
        items.append(payload)
    return jsonify({'blocked': items})


@mobile_api_bp.route('/users/<string:username>/block', methods=['POST'])
@mobile_api_required
def block_user(username):
    """حظر مستخدم (دائم في هذه المرحلة)."""
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if other.id == user.id:
        return _json_error('لا يمكنك حظر نفسك.', 400)

    existing = UserBlock.query.filter_by(blocker_id=user.id, blocked_id=other.id).first()
    if existing is None:
        db.session.add(UserBlock(blocker_id=user.id, blocked_id=other.id))
        db.session.commit()
    return jsonify({'success': True, 'isBlocked': True})


@mobile_api_bp.route('/users/<string:username>/block', methods=['DELETE'])
@mobile_api_required
def unblock_user(username):
    """رفع الحظر."""
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)

    existing = UserBlock.query.filter_by(blocker_id=user.id, blocked_id=other.id).first()
    if existing is not None:
        db.session.delete(existing)
        db.session.commit()
    return jsonify({'success': True, 'isBlocked': False})


@mobile_api_bp.route('/conversations', methods=['GET'])
@mobile_api_required
def conversations():
    user = g.mobile_user
    message_rows = Message.query.filter(
        or_(Message.sender_id == user.id, Message.receiver_id == user.id)
    ).order_by(Message.created_at.desc()).all()
    latest_by_other = {}
    for message in message_rows:
        if message.is_deleted_everyone:
            continue
        other_id = message.receiver_id if message.sender_id == user.id else message.sender_id
        if other_id not in latest_by_other:
            latest_by_other[other_id] = message

    users = User.query.filter(User.id.in_(latest_by_other.keys())).all() if latest_by_other else []
    result = []
    for other in users:
        if not _is_mutual_follow(user, other):
            continue
        latest = latest_by_other[other.id]
        unread_count = Message.query.filter_by(receiver_id=user.id, sender_id=other.id, is_read=False, deleted_by_receiver=False).count()
        result.append({
            'user': _user_payload(other),
            'latestMessage': _message_payload(latest),
            'unreadCount': unread_count,
            'isMuted': _is_muted(user, other),
        })
    result.sort(key=lambda item: item['latestMessage']['createdAt'], reverse=True)
    return jsonify({'conversations': result})


@mobile_api_bp.route('/conversations/<string:username>/messages', methods=['GET'])
@mobile_api_required
def list_messages(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, other):
        return _json_error('تتطلب المحادثة متابعة متبادلة بين الحسابين.', 403)
    after_id = request.args.get('afterId', type=int) or 0
    visible_to_user = or_(
        (Message.sender_id == user.id) & (Message.receiver_id == other.id) & (Message.deleted_by_sender == False),
        (Message.sender_id == other.id) & (Message.receiver_id == user.id) & (Message.deleted_by_receiver == False),
    )
    rows = Message.query.filter(
        visible_to_user,
        Message.id > max(after_id, 0),
        Message.is_deleted_everyone == False,
    ).order_by(Message.id.asc()).limit(100).all()
    changed = False
    for message in rows:
        if message.receiver_id == user.id and not message.is_read:
            message.is_read = True
            changed = True
    if changed:
        db.session.commit()
    return jsonify({'user': _user_payload(other), 'messages': [_message_payload(row) for row in rows]})


@mobile_api_bp.route('/conversations/<string:username>/activity', methods=['GET'])
@mobile_api_required
def conversation_activity(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, other):
        return _json_error('تتطلب المحادثة متابعة متبادلة بين الحسابين.', 403)
    return jsonify(_typing_state_payload(other, user))


@mobile_api_bp.route('/conversations/<string:username>/safety', methods=['GET'])
@mobile_api_required
def conversation_safety(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    return jsonify({
        'isMuted': _is_muted(user, other),
        'hasBlocked': UserBlock.query.filter_by(blocker_id=user.id, blocked_id=other.id).first() is not None,
        'canMessage': _is_mutual_follow(user, other),
    })


@mobile_api_bp.route('/conversations/<string:username>/block', methods=['POST'])
@mobile_api_required
def set_conversation_block(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    data = request.get_json(silent=True) or {}
    should_block = data.get('blocked') is not False
    try:
        changed = block_user(user, other) if should_block else unblock_user(user, other)
        db.session.commit()
    except ValueError as error:
        return _json_error(str(error), 400)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('تعذر تحديث الحظر عبر الواجهة المحمولة')
        return _json_error('تعذر تحديث الحظر حالياً.', 500)
    return jsonify({'success': True, 'blocked': should_block, 'changed': changed})


@mobile_api_bp.route('/conversations/<string:username>/mute', methods=['POST'])
@mobile_api_required
def set_conversation_mute(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if user.id == other.id:
        return _json_error('لا يمكن كتم محادثة حسابك نفسه.', 400)
    data = request.get_json(silent=True) or {}
    should_mute = data.get('muted') is not False
    row = MutedConversation.query.filter_by(user_id=user.id, muted_user_id=other.id).first()
    changed = False
    if should_mute and row is None:
        db.session.add(MutedConversation(user_id=user.id, muted_user_id=other.id))
        changed = True
    elif not should_mute and row is not None:
        db.session.delete(row)
        changed = True
    db.session.commit()
    return jsonify({'success': True, 'muted': should_mute, 'changed': changed})


@mobile_api_bp.route('/conversations/<string:username>/assistant-memory/clear', methods=['POST'])
@mobile_api_required
def clear_conversation_assistant_memory(username):
    """يمسح ذاكرة مساعد ANTER للمستخدم صاحب الرمز فقط، لا سجل الرسائل."""
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, other):
        return _json_error('تتطلب المحادثة متابعة متبادلة بين الحسابين.', 403)
    if not is_anter_assistant(other):
        return _json_error('هذه الميزة متاحة داخل محادثة مساعد أنتر فقط.', 404)
    try:
        clear_memory(user, other)
    except Exception:
        db.session.rollback()
        current_app.logger.exception('تعذر مسح ذاكرة مساعد أنتر عبر الواجهة المحمولة')
        return _json_error('تعذر مسح ذاكرة مساعد أنتر حالياً. حاول مجدداً.', 500)
    return jsonify({'success': True, 'message': 'تم مسح ذاكرة مساعد أنتر. بقي سجل المحادثة كما هو.'})


@mobile_api_bp.route('/conversations/<string:username>/typing', methods=['POST'])
@mobile_api_required
def update_typing_state(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, other):
        return _json_error('تتطلب المحادثة متابعة متبادلة بين الحسابين.', 403)
    data = request.get_json(silent=True) or {}
    is_typing = data.get('isTyping') is True
    state = TypingState.query.filter_by(sender_id=user.id, receiver_id=other.id).first()
    if is_typing:
        if state is None:
            state = TypingState(sender_id=user.id, receiver_id=other.id)
            db.session.add(state)
        else:
            state.updated_at = datetime.utcnow()
    elif state is not None:
        db.session.delete(state)
    db.session.commit()
    return jsonify({'isTyping': is_typing})


@mobile_api_bp.route('/conversations/<string:username>/messages', methods=['POST'])
@mobile_api_required
def send_message(username):
    user = g.mobile_user
    other = _target_from_username(username)
    if other is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, other):
        return _json_error('يتطلب إرسال الرسالة متابعة متبادلة بين الحسابين.', 403)
    is_multipart = request.mimetype == 'multipart/form-data'
    data = request.form if is_multipart else (request.get_json(silent=True) or {})
    content = data.get('content', '')
    if not isinstance(content, str):
        return _json_error('محتوى الرسالة غير صالح.', 400)
    content = content.strip()
    if len(content) > current_app.config['MOBILE_API_MAX_MESSAGE_CHARS']:
        return _json_error('الرسالة أطول من الحد المسموح.', 400)
    parent_id = data.get('parentId')
    if parent_id is not None and (not isinstance(parent_id, int) or parent_id < 1):
        return _json_error('الرسالة المرجعية غير صالحة.', 400)
    if parent_id is not None:
        parent = Message.query.filter(
            Message.id == parent_id,
            or_(
                (Message.sender_id == user.id) & (Message.receiver_id == other.id),
                (Message.sender_id == other.id) & (Message.receiver_id == user.id),
            ),
        ).first()
        if parent is None:
            return _json_error('لا يمكنك الرد على رسالة خارج هذه المحادثة.', 403)
    attachment_data = attachment_mime = attachment_name = attachment_kind = None
    audio_data = audio_mime = None
    uploaded_audio = request.files.get('audio') if is_multipart else None
    uploaded_attachment = request.files.get('attachment') if is_multipart else None
    has_audio = bool(uploaded_audio and uploaded_audio.filename)
    has_attachment = bool(uploaded_attachment and uploaded_attachment.filename)
    if has_audio and has_attachment:
        return _json_error('أرسل رسالة صوتية أو مرفقًا واحدًا في كل مرة.', 400)
    if has_audio:
        if not allowed_audio_file(uploaded_audio.filename):
            return _json_error('صيغة الرسالة الصوتية غير مدعومة.', 400)
        if not verify_audio_magic(uploaded_audio.stream):
            return _json_error('ملف الصوت غير صالح.', 400)
        audio_data = uploaded_audio.read(current_app.config['MAX_AUDIO_MESSAGE_BYTES'] + 1)
        if not audio_data or len(audio_data) > current_app.config['MAX_AUDIO_MESSAGE_BYTES']:
            return _json_error('يجب ألا تتجاوز الرسالة الصوتية 10 ميجابايت.', 413)
        extension = uploaded_audio.filename.rsplit('.', 1)[1].lower()
        audio_mime = AUDIO_MIME_BY_EXTENSION.get(extension, 'application/octet-stream')
    if has_attachment:
        attachment_data, attachment_mime, attachment_name, attachment_kind = _prepare_mobile_attachment(uploaded_attachment)
        if not attachment_data:
            return _json_error('نوع المرفق غير مدعوم أو حجمه أكبر من 8 ميجابايت.', 400)
    if not content and not attachment_data and not audio_data:
        return _json_error('اكتب رسالة أو اختر مرفقاً أو سجّل رسالة صوتية.', 400)
    message = Message(
        sender_id=user.id,
        receiver_id=other.id,
        content=content or (f'مرفق: {attachment_name}' if attachment_data else ('رسالة صوتية' if audio_data else '')),
        parent_id=parent_id,
        attachment_data=attachment_data,
        attachment_mime=attachment_mime,
        attachment_name=attachment_name,
        attachment_kind=attachment_kind,
        audio_data=audio_data,
        audio_mime=audio_mime,
    )
    db.session.add(message)
    db.session.commit()
    assistant_message = _create_assistant_reply(user, other, message) if is_anter_assistant(other) and not attachment_data and not audio_data else None
    payload = {'message': _message_payload(message)}
    if assistant_message is not None:
        payload['assistantMessage'] = _message_payload(assistant_message)
    return jsonify(payload), 201


@mobile_api_bp.route('/messages/<int:message_id>/attachment', methods=['GET'])
@mobile_api_required
def download_message_attachment(message_id):
    message = Message.query.get(message_id)
    if message is None or not message.attachment_data:
        return _json_error('المرفق غير موجود.', 404)
    if g.mobile_user.id not in {message.sender_id, message.receiver_id}:
        return _json_error('غير مصرح لك بالوصول إلى هذا المرفق.', 403)
    filename = secure_filename(message.attachment_name or f'attachment-{message.id}')
    return Response(
        message.attachment_data,
        mimetype=message.attachment_mime or 'application/octet-stream',
        headers={
            'Content-Length': str(len(message.attachment_data)),
            'Content-Disposition': f"attachment; filename*=UTF-8''{filename}",
            'Cache-Control': 'private, max-age=300',
        },
    )


@mobile_api_bp.route('/messages/<int:message_id>/audio', methods=['GET'])
@mobile_api_required
def download_message_audio(message_id):
    message = Message.query.get(message_id)
    if message is None or not message.audio_data:
        return _json_error('الرسالة الصوتية غير موجودة.', 404)
    if g.mobile_user.id not in {message.sender_id, message.receiver_id}:
        return _json_error('غير مصرح لك بالوصول إلى هذه الرسالة الصوتية.', 403)
    return Response(
        message.audio_data,
        mimetype=message.audio_mime or 'application/octet-stream',
        headers={
            'Content-Length': str(len(message.audio_data)),
            'Content-Disposition': f'inline; filename="voice-message-{message.id}"',
            'Cache-Control': 'private, max-age=300',
            'Accept-Ranges': 'bytes',
        },
    )


@mobile_api_bp.route('/calls', methods=['GET'])
@mobile_api_required
def list_mobile_call_logs():
    user = g.mobile_user
    rows = CallLog.query.filter(
        or_(CallLog.caller_id == user.id, CallLog.receiver_id == user.id)
    ).order_by(CallLog.started_at.desc()).limit(100).all()
    result = []
    for row in rows:
        other_id = row.receiver_id if row.caller_id == user.id else row.caller_id
        other = db.session.get(User, other_id)
        if other is None:
            continue
        result.append({
            'id': row.id,
            'callId': row.call_id,
            'otherUser': _user_payload(other),
            'direction': 'outgoing' if row.caller_id == user.id else 'incoming',
            'callType': row.call_type,
            'status': row.status,
            'startedAt': row.started_at.isoformat() + 'Z',
            'durationSeconds': row.duration_seconds,
        })
    return jsonify({'calls': result})


@mobile_api_bp.route('/calls/<string:username>/signal', methods=['POST'])
@mobile_api_required
def send_mobile_call_signal(username):
    caller = g.mobile_user
    receiver = _target_from_username(username)
    if receiver is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(caller, receiver):
        return _json_error('يتطلب الاتصال متابعة متبادلة بين الحسابين.', 403)
    data = request.get_json(silent=True) or {}
    call_id = str(data.get('callId', '')).strip()
    signal_type = str(data.get('type', '')).strip().lower()
    payload = data.get('payload', {})
    if not isinstance(payload, dict):
        return _json_error('محتوى إشارة المكالمة غير صالح.', 400)
    if not call_id or len(call_id) > 64 or signal_type not in {'invite', 'answer', 'candidate', 'decline', 'hangup'}:
        return _json_error('بيانات المكالمة غير صالحة.', 400)
    try:
        payload_json = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        return _json_error('محتوى الإشارة غير صالح.', 400)
    if len(payload_json) > 65535:
        return _json_error('محتوى الإشارة كبير جدًا.', 413)
    expiry = datetime.utcnow() - timedelta(hours=1)
    CallSignal.query.filter(CallSignal.created_at < expiry).delete(synchronize_session=False)
    _update_mobile_call_log(caller, receiver, call_id, signal_type, payload)
    db.session.add(CallSignal(
        call_id=call_id,
        signal_type=signal_type,
        payload=payload_json,
        sender_id=caller.id,
        receiver_id=receiver.id,
    ))
    db.session.commit()
    return jsonify({'success': True, 'callId': call_id, 'type': signal_type})


@mobile_api_bp.route('/calls/<string:username>/signals', methods=['GET'])
@mobile_api_required
def poll_mobile_call_signals(username):
    receiver = g.mobile_user
    sender = _target_from_username(username)
    if sender is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(receiver, sender):
        return _json_error('يتطلب استقبال إشارات المكالمة متابعة متبادلة بين الحسابين.', 403)
    _expire_mobile_stale_ringing_calls()
    signals = CallSignal.query.filter_by(
        sender_id=sender.id,
        receiver_id=receiver.id,
        delivered_at=None,
    ).order_by(CallSignal.created_at.asc()).limit(50).all()
    result = []
    now = datetime.utcnow()
    for signal in signals:
        try:
            payload = json.loads(signal.payload or '{}')
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        result.append({
            'id': signal.id,
            'callId': signal.call_id,
            'type': signal.signal_type,
            'payload': payload,
            'senderId': signal.sender_id,
            'receiverId': signal.receiver_id,
            'createdAt': signal.created_at.isoformat(),
        })
        signal.delivered_at = now
    if signals:
        db.session.commit()
    return jsonify({'signals': result})


@mobile_api_bp.route('/messages/<int:message_id>', methods=['DELETE'])
@mobile_api_required
def delete_message(message_id):
    user = g.mobile_user
    message = Message.query.get(message_id)
    if message is None:
        return _json_error('الرسالة غير موجودة.', 404)
    if user.id not in {message.sender_id, message.receiver_id}:
        return _json_error('غير مصرح لك بحذف هذه الرسالة.', 403)
    data = request.get_json(silent=True) or {}
    scope = data.get('scope', 'me')
    if scope not in {'me', 'everyone'}:
        return _json_error('نطاق الحذف غير صالح.', 400)
    if scope == 'everyone':
        if message.sender_id != user.id:
            return _json_error('لا يمكنك حذف رسالة غير مرسلة منك عند الجميع.', 403)
        message.is_deleted_everyone = True
    elif message.sender_id == user.id:
        message.deleted_by_sender = True
    else:
        message.deleted_by_receiver = True
    db.session.commit()
    return jsonify({'success': True, 'scope': scope})


@mobile_api_bp.route('/messages/<int:message_id>/forward', methods=['POST'])
@mobile_api_required
def forward_message(message_id):
    user = g.mobile_user
    original = Message.query.get(message_id)
    if original is None:
        return _json_error('الرسالة غير موجودة.', 404)
    if user.id not in {original.sender_id, original.receiver_id}:
        return _json_error('غير مصرح لك بإعادة توجيه هذه الرسالة.', 403)
    if original.is_deleted_everyone:
        return _json_error('لا يمكن إعادة توجيه رسالة محذوفة عند الجميع.', 409)
    data = request.get_json(silent=True) or {}
    target_username = data.get('targetUsername')
    if not isinstance(target_username, str) or not target_username.strip():
        return _json_error('يجب تحديد مستلم الرسالة.', 400)
    target = _target_from_username(target_username)
    if target is None:
        return _json_error('المستخدم غير موجود.', 404)
    if not _is_mutual_follow(user, target):
        return _json_error('تتطلب إعادة التوجيه متابعة متبادلة مع المستلم.', 403)
    forwarded = Message(
        sender_id=user.id,
        receiver_id=target.id,
        content=original.content,
        audio_data=original.audio_data,
        audio_mime=original.audio_mime,
        attachment_data=original.attachment_data,
        attachment_mime=original.attachment_mime,
        attachment_name=original.attachment_name,
        attachment_kind=original.attachment_kind,
    )
    db.session.add(forwarded)
    db.session.commit()
    return jsonify({'success': True, 'message': _message_payload(forwarded)}), 201


@mobile_api_bp.route('/messages/<int:message_id>/report', methods=['POST'])
@mobile_api_required
def report_message(message_id):
    user = g.mobile_user
    message = Message.query.get(message_id)
    if message is None:
        return _json_error('الرسالة غير موجودة.', 404)
    if user.id not in {message.sender_id, message.receiver_id}:
        return _json_error('لا يمكنك الإبلاغ عن رسالة خارج محادثتك.', 403)
    data = request.get_json(silent=True) or {}
    reason = str(data.get('reason', '')).strip().lower()
    details = str(data.get('details', '')).strip()
    if reason not in {'spam', 'harassment', 'inappropriate', 'other'}:
        return _json_error('يرجى اختيار سبب صحيح للبلاغ.', 400)
    if len(details) > 1000:
        return _json_error('تفاصيل البلاغ طويلة جداً.', 400)
    if Report.query.filter_by(reporter_id=user.id, message_id=message.id).first() is not None:
        return _json_error('لقد أرسلت بلاغاً عن هذه الرسالة سابقاً.', 409)
    db.session.add(Report(
        reporter_id=user.id,
        message_id=message.id,
        reason=reason,
        details=details,
        status='pending',
    ))
    db.session.commit()
    return jsonify({'success': True, 'message': 'تم إرسال البلاغ للمراجعة.'}), 201


# ============================================================
# ANTER: اقتراح متابعة من جهات اتصال الهاتف (Contacts Matching)
# ------------------------------------------------------------
# يستقبل قائمة أرقام هواتف (من تطبيق ANTER Messenger) ويعيد
# المستخدمين المطابقين. لا يُخزّن الأرقام، ولا يكشف غير المسجّلين.
# ============================================================

import re as _re

_PHONE_CLEAN_RE = _re.compile(r'[^\d+]')


def _normalize_phone(raw):
    """يوحّد صيغة الرقم: +<digits> بدون مسافات/رموز. يعيد '' إذا غير صالح."""
    if not raw:
        return ''
    s = str(raw).strip()
    # إزالة المسافات والشرطات والأقواس
    s = _PHONE_CLEAN_RE.sub('', s)
    # معالجة البدايات المختلفة
    if s.startswith('00'):
        s = '+' + s[2:]
    if not s.startswith('+'):
        s = '+' + s

    # إزالة الصفر الزائد بعد كود الدولة (خطأ شائع في الأرقام السعودية والخليجية)
    # مثال: +966052800941 ← +96652800941
    if len(s) > 4 and s[1:4].isdigit() and s[4] == '0':
        s = s[:4] + s[5:]

    # يجب أن يكون 8 إلى 15 رقمًا (معيار E.164)
    digits = s[1:]
    if not digits.isdigit() or not (8 <= len(digits) <= 15):
        return ''
    return s


@mobile_api_bp.route('/suggested-follows', methods=['POST'])
@mobile_api_required
def suggested_follows_from_contacts():
    """POST /api/mobile/suggested-follows
    Body: { "hashes": ["<64-char sha256 hex>", ...] }
    Returns matches by comparing hashes with normalized user phones.
    """
    import hashlib

    user = g.mobile_user
    data = request.get_json(silent=True) or {}
    raw_hashes = data.get('hashes')

    if not isinstance(raw_hashes, list):
        return _json_error('يجب إرسال قائمة hashes في الحقل hashes.', 400)
    if len(raw_hashes) > 500:
        return _json_error('عدد البصمات كبير جدًا (الحد 500).', 400)

    hashes = set()
    for h in raw_hashes:
        if isinstance(h, str) and len(h) == 64:
            try:
                int(h, 16)
                hashes.add(h.lower())
            except ValueError:
                pass
    if not hashes:
        return jsonify({'suggested': [], 'matched': 0, 'submitted': 0})

    already_following = {
        row.followed_id
        for row in Follow.query.filter_by(follower_id=user.id).all()
    }

    blocked_ids = {
        row.blocked_id
        for row in UserBlock.query.filter_by(blocker_id=user.id).all()
    }
    blocked_ids.update(
        row.blocker_id
        for row in UserBlock.query.filter_by(blocked_id=user.id).all()
    )

    hash_to_user = {}
    all_with_phone = User.query.filter(User.phone.isnot(None), User.phone != '').all()
    for other in all_with_phone:
        if other.id == user.id:
            continue
        if other.id in blocked_ids:
            continue
        normalized = _normalize_phone(other.phone)
        if not normalized:
            continue
        h = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
        if h in hashes:
            hash_to_user[h] = other

    suggested = []
    for h, other in hash_to_user.items():
        suggested.append({
            'hash': h,
            'user': _user_payload(other),
            'isFollowing': other.id in already_following,
        })

    suggested.sort(key=lambda item: (
        item['isFollowing'],
        not item['user'].get('isOnline'),
    ))

    return jsonify({
        'suggested': suggested,
        'matched': len(suggested),
        'submitted': len(hashes),
    })



# ---------------------------------------------------------------------------
# Native social feed API. All endpoints below use the bearer-token guard.
# ---------------------------------------------------------------------------
@mobile_api_bp.route('/feed', methods=['GET'])
@mobile_api_required
def native_feed():
    from app.models import Post, HiddenPost
    from app.services.privacy import can_view_post
    user = g.mobile_user
    followed_ids = [row.followed_id for row in Follow.query.filter_by(follower_id=user.id).all()]
    author_ids = list(set(followed_ids + [user.id]))
    page = max(1, request.args.get('page', 1, type=int))
    per_page = min(30, max(1, request.args.get('limit', 15, type=int)))
    query = Post.query.filter(
        Post.author_id.in_(author_ids),
        Post.moderation_status.in_(['clean', 'approved']),
    ).order_by(Post.created_at.desc(), Post.id.desc())
    hidden_ids = [row.post_id for row in HiddenPost.query.filter_by(user_id=user.id).all()]
    if hidden_ids:
        query = query.filter(~Post.id.in_(hidden_ids))
    rows = query.limit(per_page * page).all()
    rows = [p for p in rows if can_view_post(user, p)]
    rows = rows[(page - 1) * per_page: page * per_page]
    result = []
    for post in rows:
        author = User.query.get(post.author_id)
        if not author or getattr(author, 'is_deleted', False):
            continue
        from app.utils.media_urls import avatar_url, post_image_url
        my_like = post.likes.filter_by(user_id=user.id).first()
        result.append({
            'id': post.id, 'publicId': post.public_id, 'content': post.content or '',
            'createdAt': post.created_at.isoformat() + 'Z',
            'author': {'id': author.id, 'username': author.username, 'name': author.name or author.username, 'avatar': avatar_url(author), 'isVerified': bool(author.is_verified), 'isFounder': bool(author.is_founder), 'isEarlyMember': bool(author.is_early_member), 'isFollowing': Follow.query.filter_by(follower_id=user.id, followed_id=author.id).first() is not None},
            'likeCount': post.likes.count(), 'commentCount': post.comments.count(),
            'liked': my_like is not None, 'reaction': my_like.reaction_type if my_like else None,
            'imageUrl': post_image_url(post),
        })
    return jsonify({'posts': result, 'page': page, 'hasMore': len(result) == per_page})


@mobile_api_bp.route('/posts', methods=['POST'])
@mobile_api_required
def native_create_post():
    from app.models import Post
    is_multipart = request.mimetype == 'multipart/form-data'
    data = request.form if is_multipart else (request.get_json(silent=True) or {})
    content = str(data.get('content', '')).strip()
    if len(content) > 2000:
        return _json_error('المنشور لا يمكن أن يتجاوز 2000 حرف.', 400)
    image_data = image_mime = None
    if is_multipart and request.files.get('image'):
        image_data, image_mime = prepare_image_data(request.files.get('image'))
        if not image_data:
            return _json_error('الصورة غير صالحة أو تجاوزت الحجم المسموح.', 400)
    if not content and not image_data:
        return _json_error('اكتب نصًا أو اختر صورة قبل النشر.', 400)
    post = Post(content=content, author_id=g.mobile_user.id, visibility='public', image_data=image_data, image_mime=image_mime)
    post.moderation_status = 'clean'
    db.session.add(post)
    db.session.commit()
    return jsonify({'message': 'تم نشر المنشور.', 'postId': post.id}), 201


@mobile_api_bp.route('/posts/<int:post_id>', methods=['GET'])
@mobile_api_required
def native_post_detail(post_id):
    from app.models import Post, Like, Comment
    from app.services.privacy import can_view_post
    from app.utils.media_urls import avatar_url, post_image_url
    post = Post.query.get_or_404(post_id)
    user = g.mobile_user
    if not can_view_post(user, post):
        return _json_error('هذا المنشور غير متاح.', 403)
    author = post.author
    if not author or getattr(author, 'is_deleted', False):
        return _json_error('صاحب المنشور غير متاح.', 404)
    my_like = Like.query.filter_by(user_id=user.id, post_id=post.id).first()
    comments = []
    for row in (post.comments.filter_by(parent_id=None).order_by(Comment.created_at.asc()).limit(100).all()):
        comment_author = row.author
        if not comment_author or getattr(comment_author, 'is_deleted', False):
            continue
        comments.append({
            'id': row.id, 'content': row.content,
            'createdAt': row.created_at.isoformat() + 'Z' if row.created_at else '',
            'parentId': row.parent_id, 'likeCount': row.likes.count(),
            'liked': False,
            'author': {'id': comment_author.id, 'username': comment_author.username,
                       'name': comment_author.name or comment_author.username,
                       'avatar': avatar_url(comment_author)},
            'replies': [],
        })
    return jsonify({
        'post': {
            'id': post.id, 'publicId': post.public_id, 'content': post.content or '',
            'createdAt': post.created_at.isoformat() + 'Z' if post.created_at else '',
            'author': {'id': author.id, 'username': author.username,
                       'name': author.name or author.username, 'avatar': avatar_url(author),
                       'isVerified': bool(author.is_verified), 'isFounder': bool(author.is_founder),
                       'isEarlyMember': bool(author.is_early_member)},
            'likeCount': post.likes.count(), 'commentCount': post.comments.count(),
            'liked': my_like is not None, 'imageUrl': post_image_url(post),
        },
        'comments': comments,
    })


@mobile_api_bp.route('/posts/<int:post_id>/like', methods=['POST'])
@mobile_api_required
def native_toggle_like(post_id):
    from app.models import Post, Like, Notification
    from app.services.privacy import can_view_post
    post = Post.query.get_or_404(post_id)
    user = g.mobile_user
    if not can_view_post(user, post):
        return _json_error('هذا المنشور غير متاح.', 403)
    data = request.get_json(silent=True) or {}
    reaction = str(data.get('reaction', 'like'))
    if reaction not in {'like', 'love', 'haha', 'angry', 'sad'}:
        reaction = 'like'
    existing = Like.query.filter_by(user_id=user.id, post_id=post.id).first()
    if existing and existing.reaction_type == reaction:
        db.session.delete(existing)
        liked = False
    elif existing:
        existing.reaction_type = reaction
        liked = True
    else:
        db.session.add(Like(user_id=user.id, post_id=post.id, reaction_type=reaction))
        liked = True
        if post.author_id != user.id:
            db.session.add(Notification(user_id=post.author_id, actor_id=user.id, action='like', post_id=post.id))
    db.session.commit()
    return jsonify({'liked': liked, 'likeCount': post.likes.count()})


@mobile_api_bp.route('/posts/<int:post_id>/comments', methods=['GET', 'POST'])
@mobile_api_required
def native_post_comments(post_id):
    from app.models import Post, Comment, CommentLike, Notification
    from app.services.privacy import can_view_post
    from app.utils.media_urls import avatar_url
    post = Post.query.get_or_404(post_id)
    user = g.mobile_user
    if not can_view_post(user, post):
        return _json_error('هذا المنشور غير متاح.', 403)
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        content = str(data.get('content', '')).strip()
        if not content or len(content) > 1000:
            return _json_error('اكتب تعليقًا لا يتجاوز 1000 حرف.', 400)
        parent_id = data.get('parentId')
        parent = None
        if parent_id is not None:
            try:
                parent = Comment.query.filter_by(id=int(parent_id), post_id=post.id).first()
            except (TypeError, ValueError):
                parent = None
            if parent is None:
                return _json_error('التعليق المراد الرد عليه غير موجود.', 404)
            if parent.parent_id is not None:
                parent = Comment.query.filter_by(id=parent.parent_id, post_id=post.id).first()
                if parent is None:
                    return _json_error('سلسلة الرد غير صالحة.', 400)
        comment = Comment(content=content, author_id=user.id, post_id=post.id,
                          parent_id=parent.id if parent else None)
        db.session.add(comment)
        db.session.flush()
        if parent:
            if parent.author_id != user.id:
                db.session.add(Notification(user_id=parent.author_id, actor_id=user.id,
                                            action='reply', post_id=post.id, comment=comment))
        elif post.author_id != user.id:
            db.session.add(Notification(user_id=post.author_id, actor_id=user.id,
                                        action='comment', post_id=post.id, comment=comment))
        try:
            from app.services.mentions import process_mentions
            process_mentions(content, actor=user, post_id=post.id, comment_id=comment.id,
                             reply_to_user_id=parent.author_id if parent else None)
        except Exception:
            current_app.logger.exception('Mobile comment mention processing failed')
        db.session.commit()

    def serialize_one(row):
        author = row.author
        if not author or getattr(author, 'is_deleted', False):
            return None
        return {
            'id': row.id, 'content': row.content,
            'createdAt': row.created_at.isoformat() + 'Z' if row.created_at else '',
            'parentId': row.parent_id, 'likeCount': row.likes.count(),
            'liked': CommentLike.query.filter_by(user_id=user.id, comment_id=row.id).first() is not None,
            'canEdit': row.author_id == user.id,
            'author': {'id': author.id, 'username': author.username,
                       'name': author.name or author.username, 'avatar': avatar_url(author)},
        }

    rows = (Comment.query.filter_by(post_id=post.id, parent_id=None)
            .order_by(Comment.created_at.asc()).limit(100).all())
    comments = []
    for row in rows:
        item = serialize_one(row)
        if item is None:
            continue
        replies = (Comment.query.filter_by(post_id=post.id, parent_id=row.id)
                   .order_by(Comment.created_at.asc()).limit(50).all())
        item['replies'] = [payload for reply in replies
                           if (payload := serialize_one(reply)) is not None]
        comments.append(item)
    return jsonify({'comments': comments, 'commentCount': post.comments.count()})


@mobile_api_bp.route('/comments/<int:comment_id>/like', methods=['POST'])
@mobile_api_required
def native_toggle_comment_like(comment_id):
    from app.models import Comment, CommentLike, Notification
    from app.services.privacy import can_view_post
    user = g.mobile_user
    comment = Comment.query.get_or_404(comment_id)
    if not can_view_post(user, comment.post):
        return _json_error('هذا التعليق غير متاح.', 403)
    existing = CommentLike.query.filter_by(user_id=user.id, comment_id=comment.id).first()
    if existing:
        db.session.delete(existing)
        liked = False
    else:
        db.session.add(CommentLike(user_id=user.id, comment_id=comment.id))
        liked = True
        if comment.author_id != user.id:
            db.session.add(Notification(user_id=comment.author_id, actor_id=user.id,
                                        action='like_comment', post_id=comment.post_id,
                                        comment=comment))
    db.session.commit()
    return jsonify({'liked': liked, 'likeCount': comment.likes.count()})


@mobile_api_bp.route('/stories', methods=['GET', 'POST'])
@mobile_api_required
def native_stories_feed():
    from app.models import Story
    now = datetime.utcnow()
    if request.method == 'POST':
        is_multipart = request.mimetype == 'multipart/form-data'
        data = request.form if is_multipart else (request.get_json(silent=True) or {})
        caption = str(data.get('caption') or '').strip()
        if len(caption) > 200:
            return _json_error('وصف القصة لا يمكن أن يتجاوز 200 حرف.', 400)
        media_data = media_mime = None
        media_type = 'text'
        if is_multipart and request.files.get('media'):
            media_data, media_mime = prepare_image_data(request.files.get('media'))
            if not media_data:
                return _json_error('صورة القصة غير صالحة أو تجاوزت الحجم المسموح.', 400)
            media_type = 'image'
        if not caption and not media_data:
            return _json_error('اكتب قصة أو اختر صورة.', 400)
        story = Story(user_id=g.mobile_user.id, caption=caption, media_type=media_type, media_data=media_data, media_mime=media_mime, is_active=True, expires_at=now + timedelta(hours=24))
        db.session.add(story)
        db.session.commit()
        return jsonify({'success': True, 'story': story.to_dict(g.mobile_user.id)}), 201
    ids = [row.followed_id for row in Follow.query.filter_by(follower_id=g.mobile_user.id).all()]
    ids.append(g.mobile_user.id)
    stories = Story.query.filter(Story.user_id.in_(ids), Story.is_active.is_(True), Story.expires_at > now).order_by(Story.created_at.desc()).all()
    groups = {}
    from app.utils.media_urls import avatar_url
    for story in stories:
        owner = story.user
        if not owner or getattr(owner, 'is_deleted', False):
            continue
        entry = groups.setdefault(owner.id, {'user': {'id': owner.id, 'username': owner.username, 'name': owner.name or owner.username, 'avatar': avatar_url(owner), 'isVerified': bool(owner.is_verified), 'isFounder': bool(owner.is_founder), 'isEarlyMember': bool(owner.is_early_member)}, 'stories': []})
        entry['stories'].append(story.to_dict(g.mobile_user.id))
    return jsonify({'users': list(groups.values())})


@mobile_api_bp.route('/stories/<int:story_id>/view', methods=['POST'])
@mobile_api_required
def native_view_story(story_id):
    from app.models import Story, StoryView
    story = Story.query.get_or_404(story_id)
    if not story.is_active or story.expires_at <= datetime.utcnow():
        return _json_error('هذه القصة لم تعد متاحة.', 410)
    if story.user_id != g.mobile_user.id and not StoryView.query.filter_by(story_id=story.id, viewer_id=g.mobile_user.id).first():
        db.session.add(StoryView(story_id=story.id, viewer_id=g.mobile_user.id))
        db.session.commit()
    return jsonify({'story': story.to_dict(g.mobile_user.id)})


@mobile_api_bp.route('/stories/<int:story_id>/react', methods=['POST'])
@mobile_api_required
def native_react_story(story_id):
    from app.models import Story, StoryReaction
    story = Story.query.get_or_404(story_id)
    if not story.is_active or story.expires_at <= datetime.utcnow():
        return _json_error('هذه القصة لم تعد متاحة.', 410)
    reaction = str((request.get_json(silent=True) or {}).get('reaction_type', 'like'))
    if reaction not in {'like', 'love', 'haha', 'wow', 'sad', 'fire'}:
        return _json_error('نوع التفاعل غير صالح.', 400)
    existing = StoryReaction.query.filter_by(story_id=story.id, user_id=g.mobile_user.id).first()
    if existing and existing.reaction_type == reaction:
        db.session.delete(existing)
    elif existing:
        existing.reaction_type = reaction
    else:
        db.session.add(StoryReaction(story_id=story.id, user_id=g.mobile_user.id, reaction_type=reaction))
    db.session.commit()
    return jsonify({'story': story.to_dict(g.mobile_user.id)})


@mobile_api_bp.route('/notifications', methods=['GET'])
@mobile_api_required
def native_notifications():
    from app.models import Notification
    from app.utils.media_urls import avatar_url
    user = g.mobile_user
    rows = Notification.query.filter_by(user_id=user.id).order_by(Notification.created_at.desc()).limit(50).all()
    items = []
    for row in rows:
        actor = row.actor
        if actor is None:
            continue
        items.append({'id': row.id, 'action': row.action, 'isRead': bool(row.is_read),
            'createdAt': row.created_at.isoformat() + 'Z',
            'actor': {'id': actor.id, 'username': actor.username, 'name': actor.name or actor.username, 'avatar': avatar_url(actor)},
            'postId': row.post_id, 'commentId': row.comment_id})
    return jsonify({'notifications': items, 'unreadCount': sum(1 for row in rows if not row.is_read)})


@mobile_api_bp.route('/notifications/read', methods=['POST'])
@mobile_api_required
def native_mark_notifications_read():
    from app.models import Notification
    Notification.query.filter_by(user_id=g.mobile_user.id, is_read=False).update({'is_read': True}, synchronize_session=False)
    db.session.commit()
    return jsonify({'success': True})
