import pytest

from app.extensions import db
from app.models import User, Post, Comment, Follow
from app.services.mobile_api_auth import issue_mobile_token


def make_user(username):
    user = User(
        username=username,
        email=f"{username}@example.test",
        name=username,
        terms_agreed=True,
    )
    user.set_password("test-password-123")
    db.session.add(user)
    db.session.flush()
    return user


def auth_headers(user):
    raw_token, _token = issue_mobile_token(user, "pytest Android")
    return {"Authorization": f"Bearer {raw_token}"}


def test_mobile_parity_routes_require_bearer_auth(client):
    response = client.get("/api/mobile/v1/explore")
    assert response.status_code == 401


def test_mobile_post_detail_and_comment_interactions(client, app):
    with app.app_context():
        owner = make_user("parity_owner")
        viewer = make_user("parity_viewer")
        post = Post(content="منشور اختبار API", author_id=owner.id, visibility="public")
        db.session.add(post)
        db.session.flush()
        comment = Comment(content="تعليق اختبار", author_id=owner.id, post_id=post.id)
        db.session.add(comment)
        db.session.add(Follow(follower_id=viewer.id, followed_id=owner.id))
        db.session.commit()
        post_id, comment_id = post.id, comment.id
        headers = auth_headers(viewer)

    detail = client.get(f"/api/mobile/v1/posts/{post_id}", headers=headers)
    assert detail.status_code == 200
    payload = detail.get_json()
    assert payload["post"]["content"] == "منشور اختبار API"
    assert payload["comments"][0]["id"] == comment_id

    feed = client.get("/api/mobile/v1/feed", headers=headers)
    assert feed.status_code == 200
    assert any(row["author"]["username"] == "parity_owner" and row["author"]["isFollowing"] for row in feed.get_json()["posts"])

    reaction = client.post(f"/api/mobile/v1/comments/{comment_id}/like", headers=headers)
    assert reaction.status_code == 200
    assert reaction.get_json()["liked"] is True

    denied_edit = client.patch(
        f"/api/mobile/v1/comments/{comment_id}",
        headers=headers,
        json={"content": "تعديل غير مصرح"},
    )
    assert denied_edit.status_code == 403


def test_mobile_post_update_and_repost(client, app):
    with app.app_context():
        owner = make_user("parity_author")
        viewer = make_user("parity_reader")
        post = Post(content="قبل التعديل", author_id=owner.id, visibility="public")
        db.session.add(post)
        db.session.flush()
        db.session.add(Follow(follower_id=viewer.id, followed_id=owner.id))
        db.session.commit()
        post_id = post.id
        owner_headers = auth_headers(owner)
        viewer_headers = auth_headers(viewer)

    denied = client.patch(
        f"/api/mobile/v1/posts/{post_id}",
        headers=viewer_headers,
        json={"content": "محاولة تعديل"},
    )
    assert denied.status_code == 403

    updated = client.patch(
        f"/api/mobile/v1/posts/{post_id}",
        headers=owner_headers,
        json={"content": "بعد التعديل", "visibility": "followers"},
    )
    assert updated.status_code == 200
    assert updated.get_json()["post"]["content"] == "بعد التعديل"

    repost = client.post(f"/api/mobile/v1/posts/{post_id}/repost", headers=viewer_headers)
    assert repost.status_code == 200
    assert repost.get_json()["reposted"] is True

def test_mobile_haraj_and_moments_are_bearer_authenticated(client, app):
    with app.app_context():
        user = make_user("parity_market_user")
        headers = auth_headers(user)

    haraj = client.get("/api/mobile/v1/haraj/listings", headers=headers)
    assert haraj.status_code == 200
    assert haraj.get_json()["listings"] == []

    moments = client.get("/api/mobile/v1/moments", headers=headers)
    assert moments.status_code == 200
    assert "moments" in moments.get_json()

def test_mobile_wall_posts_and_profile_videos(client, app):
    with app.app_context():
        owner = make_user("parity_wall_owner")
        writer = make_user("parity_wall_writer")
        headers = auth_headers(writer)
        owner_name = owner.username

    posted = client.post(
        f"/api/mobile/v1/users/{owner_name}/wall",
        headers=headers,
        json={"content": "منشور على حائط المستخدم"},
    )
    assert posted.status_code == 201

    profile = client.get(f"/api/mobile/v1/users/{owner_name}", headers=headers)
    assert profile.status_code == 200
    assert any(item["content"] == "منشور على حائط المستخدم" and item["author"]["username"] == "parity_wall_writer" for item in profile.get_json()["posts"])

    videos = client.get(f"/api/mobile/v1/users/{owner_name}/videos", headers=headers)
    assert videos.status_code == 200
    assert videos.get_json()["videos"] == []


def test_mobile_privacy_settings_include_mentions(client, app):
    with app.app_context():
        user = make_user("parity_settings_user")
        headers = auth_headers(user)

    current = client.get("/api/mobile/v1/settings", headers=headers)
    assert current.status_code == 200
    assert current.get_json()["mentionPrivacy"] == "followers_only"

    updated = client.post(
        "/api/mobile/v1/settings",
        headers=headers,
        json={"mentionPrivacy": "nobody"},
    )
    assert updated.status_code == 200
    current = client.get("/api/mobile/v1/settings", headers=headers)
    assert current.get_json()["mentionPrivacy"] == "nobody"


def test_mobile_explore_returns_recommendations_and_trends(client, app):
    with app.app_context():
        viewer = make_user("parity_discovery_viewer")
        author = make_user("parity_discovery_author")
        post = Post(content="منشور #انتر لاختبار الترند", author_id=author.id, visibility="public")
        db.session.add(post)
        db.session.commit()
        headers = auth_headers(viewer)

    response = client.get("/api/mobile/v1/explore?limit=10", headers=headers)
    assert response.status_code == 200
    payload = response.get_json()
    assert "users" in payload and "posts" in payload and "reels" in payload
    assert "trendingHashtags" in payload
    assert "ranking" in payload
