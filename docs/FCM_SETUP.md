# Firebase Cloud Messaging (FCM) rollout

## Render environment
Set these variables on the ANTER web service:
- `FIREBASE_SERVICE_ACCOUNT_JSON`: the complete JSON contents of a newly generated Firebase Admin service-account key. Store it only as a Render secret; never commit it.
- `FIREBASE_PROJECT_ID`: `anter-1`.

The application initializes Firebase Admin lazily. Missing or invalid credentials disable FCM delivery without breaking ordinary web requests or Web Push.

## Database
This change introduces `fcm_device_tokens`. It is created by the existing startup schema-upgrade path when `STARTUP_SCHEMA_UPGRADES_ENABLED` is enabled. Do not enable that flag blindly on production. Review the current deployment's schema-upgrade procedure and take a database backup first, then apply the table creation in a controlled maintenance window:

```sql
CREATE TABLE IF NOT EXISTS fcm_device_tokens (
  id SERIAL PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token VARCHAR(4096) NOT NULL UNIQUE,
  platform VARCHAR(20) NOT NULL DEFAULT 'android',
  device_name VARCHAR(120) NOT NULL DEFAULT 'ANTER Android',
  created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_fcm_device_tokens_user_id ON fcm_device_tokens(user_id);
```

## Mobile API
Authenticated devices register using:
- `POST /api/mobile/v1/push/fcm/register` with `{ "token": "...", "platform": "android", "deviceName": "ANTER Android" }`
- `POST /api/mobile/v1/push/fcm/unregister` with `{ "token": "..." }`

Both endpoints require the existing mobile Bearer access token. Tokens are associated with the authenticated user and can be reassigned when a device changes accounts.

## Delivery
The existing `send_push_notification` helper now attempts FCM delivery in addition to the existing Web Push path. This preserves browser push behavior. The Android app must obtain its native FCM device token using `expo-notifications` and call the registration endpoint after login; this backend change alone does not make the Android app receive notifications.
