# ANTER Native API parity

Base path: `/api/mobile/v1`

All endpoints in this document require an ANTER mobile bearer token unless explicitly stated otherwise. They are implemented in `mobile_parity_api.py` and `mobile_interactions_api.py`; the original messaging/auth endpoints remain in `mobile_api.py`.

## Discovery
- `GET /explore?limit=15` — ranked people, public posts and reels.
- `GET /search?q=...` — users, posts and reels.
- `GET /hashtags/:tag?page=1&limit=15` — posts for a hashtag.
- `GET /users/:username/followers?page=1&limit=30`
- `GET /users/:username/following?page=1&limit=30`

## Posts and comments
- `GET /posts/:post_id` — privacy-checked post details and first-level comments.
- `PATCH /posts/:post_id` — edit own post text/visibility; multipart image replacement is supported.
- `DELETE /posts/:post_id` — delete own post (admin may moderate).
- `POST /posts/:post_id/repost` — toggle repost.
- `POST /posts/:post_id/hide`, `DELETE /posts/:post_id/hide` — hide/unhide.
- `POST /posts/:post_id/report` — report a post.
- `GET /posts/:post_id/reactions?page=1&limit=30` — reaction totals and users.
- `PATCH /comments/:comment_id`, `DELETE /comments/:comment_id` — edit/delete a comment with ownership checks.
- `POST /comments/:comment_id/like` — toggle comment reaction.

## Reels and videos
- `GET /videos/reels?page=1&limit=10` — paginated reels.
- `POST /videos` — multipart video upload (video, optional thumbnail, description, isReel).
- `POST /videos/:video_id/like` — toggle like.
- `GET /videos/:video_id/comments`, `POST /videos/:video_id/comments` — list/create comments and replies.
- `PATCH /videos/comments/:comment_id`, `DELETE /videos/comments/:comment_id`
- `POST /videos/comments/:comment_id/like`
- `POST /videos/:video_id/view` — record a view.
- `POST /videos/:video_id/report`
- `DELETE /videos/:video_id` — delete own video (admin may moderate).

## Account and platform
- `PATCH /me/profile` — update profile fields; multipart avatar upload supported.
- `POST /notifications/:notification_id/read`, `DELETE /notifications/:notification_id`
- `DELETE /stories/:story_id`, `GET /stories/:story_id/viewers`
- `GET /creator/dashboard` — creator overview counts.
- `POST /verification/request` — submit an account verification request.

## Compatibility corrections
- Mobile follow now follows the same direct-follow behavior as the website, while still enforcing self-follow and block checks. The previous mobile-only rejection of private/profile-restricted accounts was not consistent with the website's follow endpoint.
- Native feed, profile-post and story-owner payloads include the official verification, founder and early-member badge flags.

## Moments, annual review and AI
- `GET /moments` — active moments with visible sample posts.
- `GET /moments/:moment_id` — a moment and its visible posts.
- `GET /year-in-review` and `GET /year-in-review/:year` — the authenticated user's annual summary.
- `GET /year-in-review/:year/card.png` — render the authenticated user's annual share card.
- `POST /ai/assist` — suggest a post, improve text or suggest a comment (`action`, `text` or `postId`).
- `GET /ai/summarize/:post_id` — summarize a visible post.

## Validation
- Automated tests cover bearer authentication, post detail, comment reaction authorization, post edit ownership and repost.
- These endpoints still require deployment to the ANTER server and live integration testing before the Android app can rely on them in production.
