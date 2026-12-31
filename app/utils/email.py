import os
import smtplib
import ssl
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from flask import url_for

MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").lower() in {"1", "true", "yes", "on"}
MAIL_USERNAME = os.environ.get("MAIL_USERNAME") or os.environ.get("MAIL_FROM")
MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD")
MAIL_FROM = os.environ.get("MAIL_FROM") or MAIL_USERNAME


def _anter_base_url():
    """يرجع رابط ANTER العام (للاستخدام في البريد)."""
    try:
        from flask import current_app
        return current_app.config.get(
            'ANTER_PUBLIC_URL', 'https://anter-1.onrender.com'
        ).rstrip('/')
    except Exception:
        return 'https://anter-1.onrender.com'


def _render_anter_email(title, subtitle, body_html, button=None, preheader=''):
    """قالب ANTER الموحد لكل رسائل البريد."""
    base = _anter_base_url()
    logo_url = f"{base}/static/img/logo-white.png"

    button_html = ''
    if button:
        button_html = f"""
        <tr>
          <td align="center" style="padding:8px 28px 28px;">
            <table role="presentation" cellspacing="0" cellpadding="0" border="0">
              <tr>
                <td align="center" style="border-radius:10px;background-color:#003AAB;">
                  <a href="{button['url']}" target="_blank" rel="noopener"
                     style="display:inline-block;padding:14px 36px;font-family:Cairo,Arial,sans-serif;font-size:15px;font-weight:700;color:#ffffff;text-decoration:none;border-radius:10px;">
                    {button['text']}
                  </a>
                </td>
              </tr>
            </table>
          </td>
        </tr>"""

    preheader_html = ''
    if preheader:
        preheader_html = f"""
        <div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;color:#ffffff;">
          {preheader}
        </div>"""

    subtitle_html = ''
    if subtitle:
        subtitle_html = f'<p style="margin:0 0 22px;font-family:Cairo,Arial,sans-serif;font-size:14px;color:#65676b;line-height:1.6;">{subtitle}</p>'

    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>أنتر — ANTER</title>
</head>
<body style="margin:0;padding:0;background-color:#f0f2f5;font-family:Cairo,Tajawal,Segoe UI,Arial,sans-serif;color:#050505;">
{preheader_html}
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background-color:#f0f2f5;">
  <tr>
    <td align="center" style="padding:24px 12px;">
      <table role="presentation" width="600" cellspacing="0" cellpadding="0" border="0"
             style="width:100%;max-width:600px;background-color:#ffffff;border-radius:16px;overflow:hidden;border-collapse:separate;box-shadow:0 4px 20px rgba(3,30,100,0.10);">

        <tr>
          <td align="center" style="background-color:#031E64;background-image:linear-gradient(135deg,#031E64 0%,#003AAB 55%,#160B8E 100%);padding:28px 20px 22px;">
            <img src="{logo_url}" alt="ANTER" width="64" height="64"
                 style="display:block;margin:0 auto 10px;border:0;outline:none;text-decoration:none;">
            <div style="font-family:Cairo,Arial,sans-serif;font-size:24px;font-weight:900;color:#ffffff;line-height:1.2;letter-spacing:-0.5px;">أنتر</div>
            <div style="font-family:Cairo,Arial,sans-serif;font-size:11px;font-weight:700;color:#78F7FD;letter-spacing:4px;margin-top:4px;">ANTER</div>
          </td>
        </tr>

        <tr>
          <td style="background-color:#00C8F8;font-size:1px;line-height:4px;height:4px;">&nbsp;</td>
        </tr>

        <tr>
          <td style="padding:32px 28px 8px;text-align:right;direction:rtl;">
            <h1 style="margin:0 0 8px;font-family:Cairo,Arial,sans-serif;font-size:22px;font-weight:800;color:#031E64;line-height:1.35;">{title}</h1>
            {subtitle_html}
            <div style="font-family:Cairo,Arial,sans-serif;font-size:15px;line-height:1.9;color:#1a1a1a;">
              {body_html}
            </div>
          </td>
        </tr>

        {button_html}

        <tr>
          <td align="center" style="background-color:#f8fafc;border-top:1px solid #e4e6eb;padding:20px 28px;">
            <p style="margin:0 0 6px;font-family:Cairo,Arial,sans-serif;font-size:12px;font-weight:700;color:#003AAB;">أنتر — شبكة التواصل العربي</p>
            <p style="margin:0 0 6px;font-family:Cairo,Arial,sans-serif;font-size:12px;color:#65676b;">
              <a href="{base}" style="color:#003AAB;text-decoration:none;">افتح أنتر</a>
            </p>
            <p style="margin:0;font-family:Cairo,Arial,sans-serif;font-size:11px;color:#9ca3af;line-height:1.6;">
              هذه رسالة تلقائية، يُرجى عدم الرد عليها · © 2026 ANTER
            </p>
          </td>
        </tr>

      </table>
    </td>
  </tr>
</table>
</body>
</html>"""


def send_email(to, subject, html_content):
    """Send ANTER email through Brevo API, with legacy SMTP fallback."""
    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()

    if brevo_key:
        sender_email = os.environ.get("BREVO_SENDER_EMAIL") or MAIL_FROM
        sender_name = os.environ.get("BREVO_SENDER_NAME", "ANTER")

        if not sender_email:
            print("ERROR: BREVO_SENDER_EMAIL missing")
            return False

        try:
            import requests

            response = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={
                    "api-key": brevo_key,
                    "accept": "application/json",
                    "content-type": "application/json",
                },
                json={
                    "sender": {
                        "name": sender_name,
                        "email": sender_email,
                    },
                    "to": [{"email": to}],
                    "subject": str(subject),
                    "htmlContent": html_content,
                },
                timeout=30,
            )

            if response.status_code not in (200, 201, 202):
                print(
                    f"ERROR: Brevo API returned HTTP "
                    f"{response.status_code}: {response.text[:500]}"
                )
                return False

            print(f"OK: Brevo email accepted for {to}")
            return True

        except Exception as e:
            print(
                f"ERROR: Brevo send failed: "
                f"{type(e).__name__}: {e}"
            )
            return False

    # Legacy SMTP fallback
    try:
        if not MAIL_USERNAME or not MAIL_PASSWORD:
            print("ERROR: SMTP credentials missing")
            return False

        msg = MIMEMultipart("alternative")
        msg["Subject"] = str(subject)
        msg["From"] = f"ANTER <{MAIL_FROM}>"
        msg["To"] = to
        msg.attach(MIMEText(html_content, "html", "utf-8"))

        context = ssl.create_default_context()

        if MAIL_PORT == 465:
            with smtplib.SMTP_SSL(
                MAIL_SERVER, MAIL_PORT, timeout=30, context=context
            ) as server:
                server.login(MAIL_USERNAME, MAIL_PASSWORD)
                server.sendmail(MAIL_FROM, [to], msg.as_string())
        else:
            with smtplib.SMTP(MAIL_SERVER, MAIL_PORT, timeout=30) as server:
                server.ehlo()
                if MAIL_USE_TLS:
                    server.starttls(context=context)
                    server.ehlo()
                server.login(MAIL_USERNAME, MAIL_PASSWORD)
                server.sendmail(MAIL_FROM, [to], msg.as_string())

        print(f"OK: SMTP email sent to {to}")
        return True

    except Exception as e:
        print(f"ERROR: SMTP send failed: {type(e).__name__}: {e}")
        return False


def send_reset_email(user, token):
    reset_link = url_for('auth.reset_password', token=token, _external=True)
    first_name = (user.name or user.username or 'صديقنا').strip().split()[0]
    body = f"""
      <p style="margin:0 0 14px;">أهلاً <strong style="color:#031E64;">{first_name}</strong>،</p>
      <p style="margin:0 0 14px;">
        طلبت إعادة تعيين كلمة السر لحسابك في <strong style="color:#003AAB;">أنتر</strong>.
        اضغط على الزر أدناه لاختيار كلمة سر جديدة (صالح لمدة 48 ساعة).
      </p>
      <p style="margin:16px 0 0;font-size:13px;color:#65676b;line-height:1.7;">
        إذا لم تطلب إعادة التعيين، يمكنك تجاهل هذه الرسالة — لن يتغير شيء في حسابك.
      </p>
      <p style="margin:12px 0 0;font-size:12px;color:#65676b;">لم يعمل الزر؟ انسخ الرابط التالي:</p>
      <p style="margin:6px 0 0;font-size:11px;color:#003AAB;word-break:break-all;background-color:#f8fafc;border:1px solid #e4e6eb;border-radius:8px;padding:10px 12px;direction:ltr;text-align:left;font-family:Courier New,monospace;">{reset_link}</p>
    """
    html = _render_anter_email(
        title='إعادة تعيين كلمة السر',
        subtitle='خطوة واحدة لاستعادة الوصول إلى حسابك.',
        body_html=body,
        button={'text': 'تغيير كلمة السر', 'url': reset_link},
        preheader='رابط استعادة كلمة السر — صالح 48 ساعة.',
    )
    return send_email(user.email, "🔑 إعادة تعيين كلمة السر – ANTER", html)


def send_email_verification(user, token):
    """إرسال رسالة تأكيد البريد الإلكتروني."""
    if not user.email or user.email.endswith("@phone-only.anter.local"):
        return False

    verification_link = url_for(
        'users.confirm_email',
        token=token,
        _external=True,
    )
    first_name = (user.name or user.username or "صديقنا").strip().split()[0]

    body = f"""
      <p style="margin:0 0 14px;">أهلاً <strong style="color:#031E64;">{first_name}</strong>،</p>
      <p style="margin:0 0 14px;">
        شكراً لانضمامك إلى <strong style="color:#003AAB;">أنتر</strong>.
        لتأكيد بريدك الإلكتروني وإكمال تفعيل حسابك، اضغط على الزر أدناه.
      </p>
      <p style="margin:16px 0 0;font-size:13px;color:#65676b;line-height:1.7;">
        الرابط صالح لمدة 24 ساعة. إذا لم تطلب تأكيد بريدك، يمكنك تجاهل هذه الرسالة بأمان.
      </p>
      <p style="margin:12px 0 0;font-size:12px;color:#65676b;">لم يعمل الزر؟ انسخ الرابط التالي:</p>
      <p style="margin:6px 0 0;font-size:11px;color:#003AAB;word-break:break-all;background-color:#f8fafc;border:1px solid #e4e6eb;border-radius:8px;padding:10px 12px;direction:ltr;text-align:left;font-family:Courier New,monospace;">{verification_link}</p>
    """
    html = _render_anter_email(
        title='تأكيد البريد الإلكتروني',
        subtitle='خطوة واحدة تفعّل حسابك في أنتر.',
        body_html=body,
        button={'text': 'تأكيد البريد الآن', 'url': verification_link},
        preheader='أكمل تأكيد بريدك الإلكتروني في أنتر بخطوة واحدة.',
    )
    return send_email(user.email, "✉️ تأكيد بريدك الإلكتروني – ANTER", html)


def send_welcome_email(user):
    """Send a welcome email after successful registration."""
    if not user.email or user.email.endswith("@phone-only.anter.local"):
        return False

    base = _anter_base_url()
    first_name = (user.name or user.username or "صديقنا").strip().split()[0]

    body = f"""
      <p style="margin:0 0 14px;">أهلاً <strong style="color:#031E64;">{first_name}</strong> 👋</p>
      <p style="margin:0 0 14px;">
        يسعدنا انضمامك إلى <strong style="color:#003AAB;">أنتر</strong>.
        حسابك جاهز، ويمكنك الآن المشاركة، ومتابعة من يهمك، واكتشاف مجتمعك.
      </p>
      <div style="background-color:#f0f6ff;border-right:4px solid #003AAB;border-radius:10px;padding:14px 16px;margin:16px 0;">
        <div style="font-weight:700;color:#003AAB;margin-bottom:6px;">🔐 نصيحة لحماية حسابك</div>
        <p style="margin:0;font-size:13px;color:#4b5563;line-height:1.7;">
          بريدك الإلكتروني غير مؤكد حتى الآن. ننصحك بتأكيده من الإعدادات لاحقاً،
          حتى تتمكن من استعادة الوصول إلى حسابك بسهولة عند الحاجة.
        </p>
      </div>
      <p style="margin:0;">نتمنى لك تجربة جميلة ومفيدة مع أنتر 💙</p>
    """
    html = _render_anter_email(
        title='مرحباً بك في أنتر 🎉',
        subtitle='بداية رحلتك معنا — خطوة واحدة.',
        body_html=body,
        button={'text': 'ابدأ الآن', 'url': base},
        preheader='مرحباً بك في أنتر — ابدأ رحلتك.',
    )
    return send_email(user.email, "🎉 مرحباً بك في ANTER", html)


def send_password_change_confirmation(user):
    first_name = (user.name or user.username or 'صديقنا').strip().split()[0]
    body = f"""
      <p style="margin:0 0 14px;">أهلاً <strong style="color:#031E64;">{first_name}</strong>،</p>
      <p style="margin:0 0 14px;">
        تم تغيير كلمة السر الخاصة بحسابك على <strong style="color:#003AAB;">أنتر</strong> بنجاح.
      </p>
      <div style="background-color:#fef3c7;border:1px solid #fcd34d;border-radius:10px;padding:14px 16px;margin:16px 0;color:#78350f;">
        <div style="font-weight:700;margin-bottom:4px;">⚠️ إن لم تكن أنت</div>
        <p style="margin:0;font-size:13px;line-height:1.7;">
          إذا لم تقم بهذا التغيير، يُرجى التواصل مع فريق الدعم فوراً لتأمين حسابك.
        </p>
      </div>
      <p style="margin:0;font-size:13px;color:#65676b;line-height:1.7;">
        لأي استفسار، رُد على هذه الرسالة وسنكون معك.
      </p>
    """
    html = _render_anter_email(
        title='تم تغيير كلمة السر',
        subtitle='تأكيد أمني لحسابك في أنتر.',
        body_html=body,
        button=None,
        preheader='تم تغيير كلمة السر الخاصة بحسابك في أنتر.',
    )
    return send_email(user.email, "🔐 تم تغيير كلمة السر بنجاح – ANTER", html)


def send_early_member_email(user):
    """إرسال بريد تهنئة عند منح شارة العضو المبكر."""
    if not user.email or user.email.endswith("@phone-only.anter.local"):
        return False

    base = _anter_base_url()
    first_name = (user.name or user.username or "صديقنا").strip().split()[0]

    body = f"""
      <div style="text-align:center;margin:0 0 12px;">
        <div style="display:inline-block;width:80px;height:80px;border-radius:50%;
                    background-color:#f5a623;
                    background-image:linear-gradient(135deg,#FFD766 0%,#F5A623 60%,#E08E00 100%);
                    line-height:80px;font-size:38px;color:#ffffff;">★</div>
      </div>
      <div style="text-align:center;margin:0 0 18px;">
        <span style="display:inline-block;background-color:#fff4d6;border:1px solid #f2d79a;color:#a56500;font-size:13px;font-weight:700;padding:6px 14px;border-radius:999px;">
          ⭐ عضو مبكر
        </span>
      </div>
      <p style="margin:0 0 14px;">أهلاً <strong style="color:#031E64;">{first_name}</strong> 👋</p>
      <p style="margin:0 0 14px;">
        يسعدنا أن نُبلغك أننا منحناك شارة <strong style="color:#a56500;">«عضو مبكر»</strong>
        تقديراً لثقتك بالمشروع في بدايته، ولأنك كنت من أوائل من آمنوا بـ
        <strong style="color:#003AAB;">أنتر</strong>.
      </p>
      <p style="margin:0 0 14px;">
        ستظهر الشارة بجانب اسمك في ملفك الشخصي وفي المنصة، ليعرف الجميع أنك كنت هنا من البداية 🌟
      </p>
      <div style="background-color:#f0f6ff;border-right:4px solid #003AAB;border-radius:10px;padding:14px 16px;margin:16px 0;">
        <div style="font-weight:700;color:#003AAB;margin-bottom:4px;">💙 كلمة منّا</div>
        <p style="margin:0;font-size:13px;color:#4b5563;line-height:1.7;">
          شكراً لأنك كنت جزءاً من الحلم من أول يوم. شارتك رمز صغير، لكنها تعني لنا الكثير.
        </p>
      </div>
    """
    html = _render_anter_email(
        title='مبروك! حصلت على شارة عضو مبكر 🎉',
        subtitle='أنت الآن واحدٌ من أوائل من آمنوا بأنتر.',
        body_html=body,
        button={'text': 'تفقّد شارتك في أنتر', 'url': base},
        preheader='أنت من أوائل من آمنوا بأنتر — إليك شارتك.',
    )
    return send_email(user.email, "🌟 مبروك! حصلت على شارة «عضو مبكر» – ANTER", html)
