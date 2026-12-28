"""Native ANTER parity endpoints.

This blueprint fills the mobile API gaps without changing the website routes.
All endpoints use the same bearer-token authentication as mobile_api.py.
"""
from datetime import datetime
from flask import Blueprint, Response, current_app, g, jsonify, request, url_for
from sqlalchemy import or_, func
from werkzeug.utils import secure_filename

from app.extensions import csrf, db
from app.models import (
    User, Follow, Post, Like, Comment, CommentLike, Repost, HiddenPost,
    Hashtag, Video, VideoLike, VideoComment, VideoCommentLike,
    Notification, Report, Story, StoryView,
)
from app.services.mobile_api_auth import mobile_api_required
from app.services.privacy import can_view_profile, can_view_post, can_post_on_wall
from app.utils.image_storage import prepare_image_data, prepare_avatar_data

mobile_parity_bp = Blueprint("mobile_parity", __name__, url_prefix="/api/mobile/v1")
csrf.exempt(mobile_parity_bp)


def _error(message, status=400):
    return jsonify({"error": message}), status

def _blocked_ids(viewer):
    from app.models import UserBlock
    ids = {row.blocked_id for row in UserBlock.query.filter_by(blocker_id=viewer.id).all()}
    ids.update(row.blocker_id for row in UserBlock.query.filter_by(blocked_id=viewer.id).all())
    return ids


def _user(user, viewer=None):
    from app.utils.media_urls import avatar_url
    following = False
    followed_by = False
    if viewer is not None:
        following = Follow.query.filter_by(follower_id=viewer.id, followed_id=user.id).first() is not None
        followed_by = Follow.query.filter_by(follower_id=user.id, followed_id=viewer.id).first() is not None
    return {
        "id": user.id, "username": user.username, "name": user.name or user.username,
        "avatar": avatar_url(user), "bio": (user.bio or "").strip(),
        "isOnline": bool(getattr(user, "show_online_status", True) and user.last_seen and
                         (datetime.utcnow() - user.last_seen).total_seconds() < 180),
        "emailVerified": bool(user.email_verified), "phoneVerified": bool(user.phone_verified),
        "isVerified": bool(user.is_verified), "isFounder": bool(user.is_founder),
        "isEarlyMember": bool(user.is_early_member),
        "followerCount": user.follower_count(), "followingCount": user.following_count(),
        "isFollowing": following, "isFollowedBy": followed_by,
        "isMutual": following and followed_by,
    }


def _post(post, viewer):
    from app.utils.media_urls import avatar_url, post_image_url
    author = post.author
    like = Like.query.filter_by(post_id=post.id, user_id=viewer.id).first()
    return {
        "id": post.id, "publicId": post.public_id, "content": post.content or "",
        "createdAt": post.created_at.isoformat() + "Z" if post.created_at else None,
        "updatedAt": post.updated_at.isoformat() + "Z" if post.updated_at else None,
        "author": {
            "id": author.id, "username": author.username, "name": author.name or author.username,
            "avatar": avatar_url(author), "isVerified": bool(author.is_verified),
            "isFounder": bool(author.is_founder), "isEarlyMember": bool(author.is_early_member),
            "isFollowing": Follow.query.filter_by(follower_id=viewer.id, followed_id=author.id).first() is not None,
        },
        "likeCount": post.likes.count(), "commentCount": post.comments.count(),
        "repostCount": Repost.query.filter_by(post_id=post.id).count(), "liked": like is not None,
        "reaction": like.reaction_type if like else None,
        "reposted": Repost.query.filter_by(user_id=viewer.id, post_id=post.id).first() is not None,
        "imageUrl": post_image_url(post),
        "visibility": post.visibility,
        "link": {"url": post.link_url, "title": post.link_title,
                 "description": post.link_description, "image": post.link_image}
                if post.link_url else None,
    }


def _video(video, viewer):
    from app.utils.media_urls import avatar_url
    liked = VideoLike.query.filter_by(video_id=video.id, user_id=viewer.id).first() is not None
    return {
        "id": video.id, "publicId": video.public_id, "title": video.title,
        "description": video.description or "", "isReel": bool(video.is_reel),
        "videoUrl": url_for("media.video_stream", public_id=video.public_id),
        "thumbnailUrl": url_for("media.video_thumbnail", public_id=video.public_id),
        "createdAt": video.created_at.isoformat() + "Z" if video.created_at else None,
        "viewCount": int(video.views or 0), "likeCount": video.like_count(),
        "commentCount": video.comment_count(), "shareCount": int(video.shares or 0),
        "liked": liked, "author": _user(video.author, viewer),
    }


@mobile_parity_bp.route("/explore", methods=["GET"])
@mobile_api_required
def explore():
    from collections import Counter
    from app.services.explore_service import trending_posts, trending_users
    from app.services.reels_ranker import rank_reels
    viewer = g.mobile_user
    limit = min(30, max(1, request.args.get("limit", 15, type=int)))
    blocked = _blocked_ids(viewer)

    # Reuse the website's recommendation engines: mutual-follow suggestions,
    # hot posts and personalized Reels ranking. Keep privacy/block filtering.
    users = [item for item in trending_users(viewer, limit=limit * 3)
             if item.id not in blocked and not item.is_deleted][:limit]
    candidates = trending_posts(viewer, limit=limit * 3)
    posts = [item for item in candidates
             if item.author_id not in blocked and can_view_post(viewer, item)][:limit]
    reels = [item for item in rank_reels(viewer, limit=limit * 3)
             if item.author_id not in blocked and not item.author.is_deleted][:limit]

    # Trending hashtags are derived from the same hot-post candidate set.
    tag_counts = Counter()
    for post in candidates:
        if post.author_id in blocked or not can_view_post(viewer, post):
            continue
        try:
            for tag in post.hashtags:
                tag_counts[(tag.name or "").strip().lstrip("#").lower()] += 1
        except Exception:
            continue
    trending_hashtags = [
        {"tag": tag, "postCount": count}
        for tag, count in tag_counts.most_common(12) if tag
    ]

    return jsonify({
        "users": [_user(item, viewer) for item in users],
        "posts": [_post(item, viewer) for item in posts],
        "reels": [_video(item, viewer) for item in reels],
        "trendingHashtags": trending_hashtags,
        "ranking": {"posts": "hot+freshness+local_relevance", "reels": "personalized_engagement_freshness"},
    })


@mobile_parity_bp.route("/search", methods=["GET"])
@mobile_api_required
def search_all():
    from app.services.explore_service import search_users, trending_posts, trending_reels
    viewer = g.mobile_user
    term = str(request.args.get("q", "")).strip()[:80]
    if len(term) < 2:
        return jsonify({"users": [], "posts": [], "reels": []})
    blocked = _blocked_ids(viewer)
    posts = [item for item in trending_posts(viewer, limit=40, query=term, hours=24 * 90)
             if can_view_post(viewer, item)][:20]
    reels = [item for item in trending_reels(viewer, limit=40, query=term, days=365)
             if item.author_id not in blocked and not item.author.is_deleted][:20]
    users = [item for item in search_users(viewer, term, limit=40)
             if item.id not in blocked and not item.is_deleted][:20]
    return jsonify({
        "users": [_user(item, viewer) for item in users],
        "posts": [_post(item, viewer) for item in posts],
        "reels": [_video(item, viewer) for item in reels],
    })


@mobile_parity_bp.route("/hashtags/<string:tag>", methods=["GET"])
@mobile_api_required
def hashtag_posts(tag):
    viewer = g.mobile_user
    normalized = tag.strip().lstrip("#").lower()[:80]
    record = Hashtag.query.filter(func.lower(Hashtag.name) == normalized).first()
    if record is None:
        return jsonify({"tag": normalized, "posts": []})
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(30, max(1, request.args.get("limit", 15, type=int)))
    rows = record.posts.order_by(Post.created_at.desc(), Post.id.desc()).limit(limit * page).all()
    visible = [p for p in rows if can_view_post(viewer, p)]
    visible = visible[(page - 1) * limit:page * limit]
    return jsonify({"tag": normalized, "posts": [_post(p, viewer) for p in visible],
                    "page": page, "hasMore": len(visible) == limit})


@mobile_parity_bp.route("/users/<string:username>/followers", methods=["GET"])
@mobile_api_required
def followers(username):
    viewer = g.mobile_user
    target = User.query.filter_by(username=username).first()
    if target is None or not can_view_profile(viewer, target) or (
        target.hide_followers and target.id != viewer.id and not viewer.is_admin
    ):
        return _error("قائمة المتابعين غير متاحة.", 403 if target else 404)
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(50, max(1, request.args.get("limit", 30, type=int)))
    rows = target.followers.order_by(Follow.created_at.desc()).offset((page-1)*limit).limit(limit+1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    blocked = _blocked_ids(viewer)
    visible = [row.follower for row in rows if row.follower and row.follower.id not in blocked and not row.follower.is_deleted]
    return jsonify({"users": [_user(person, viewer) for person in visible],
                    "page": page, "hasMore": has_more})


@mobile_parity_bp.route("/users/<string:username>/following", methods=["GET"])
@mobile_api_required
def following(username):
    viewer = g.mobile_user
    target = User.query.filter_by(username=username).first()
    if target is None or not can_view_profile(viewer, target) or (
        target.hide_followers and target.id != viewer.id and not viewer.is_admin
    ):
        return _error("قائمة المتابَعين غير متاحة.", 403 if target else 404)
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(50, max(1, request.args.get("limit", 30, type=int)))
    rows = target.following.order_by(Follow.created_at.desc()).offset((page-1)*limit).limit(limit+1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    blocked = _blocked_ids(viewer)
    visible = [row.followed for row in rows if row.followed and row.followed.id not in blocked and not row.followed.is_deleted]
    return jsonify({"users": [_user(person, viewer) for person in visible],
                    "page": page, "hasMore": has_more})


@mobile_parity_bp.route("/posts/<int:post_id>", methods=["GET", "PATCH", "DELETE"])
@mobile_api_required
def update_or_delete_post(post_id):
    viewer = g.mobile_user
    post = Post.query.get_or_404(post_id)
    if request.method == "GET":
        if not can_view_post(viewer, post):
            return _error("هذا المنشور غير متاح.", 403)
        comments = Comment.query.filter_by(post_id=post.id, parent_id=None).order_by(Comment.created_at.asc()).limit(100).all()
        return jsonify({"post": _post(post, viewer), "comments": [{
            "id": row.id, "content": row.content, "createdAt": row.created_at.isoformat() + "Z",
            "parentId": row.parent_id, "likeCount": row.likes.count(),
            "liked": row.likes.filter_by(user_id=viewer.id).first() is not None,
            "author": _user(row.author, viewer),
        } for row in comments]})
    if post.author_id != viewer.id and not viewer.is_admin:
        return _error("لا تملك صلاحية تعديل أو حذف هذا المنشور.", 403)
    if request.method == "DELETE":
        db.session.delete(post)
        db.session.commit()
        return jsonify({"success": True, "deleted": True})
    is_multipart = request.mimetype == "multipart/form-data"
    data = request.form if is_multipart else (request.get_json(silent=True) or {})
    if "content" in data:
        content = str(data.get("content") or "").strip()
        if not content or len(content) > 3000:
            return _error("يجب أن يكون نص المنشور بين حرف واحد و3000 حرف.")
        post.content = content
    if "visibility" in data:
        visibility = str(data.get("visibility") or "")
        if visibility not in {"public", "followers", "only_me"}:
            return _error("مستوى الخصوصية غير صالح.")
        post.visibility = visibility
    if is_multipart and request.files.get("image"):
        image_data, image_mime = prepare_image_data(request.files["image"])
        if not image_data:
            return _error("الصورة غير صالحة أو تجاوزت الحجم المسموح.")
        post.image_data, post.image_mime = image_data, image_mime
    post.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "post": _post(post, viewer)})

@mobile_parity_bp.route("/posts/<int:post_id>/repost", methods=["POST"])
@mobile_api_required
def repost_post(post_id):
    from app.models import Notification
    viewer = g.mobile_user
    post = Post.query.get_or_404(post_id)
    if not can_view_post(viewer, post):
        return _error("هذا المنشور غير متاح.", 403)
    existing = Repost.query.filter_by(user_id=viewer.id, post_id=post.id).first()
    if existing:
        db.session.delete(existing)
        reposted = False
    else:
        db.session.add(Repost(user_id=viewer.id, post_id=post.id))
        reposted = True
        if post.author_id != viewer.id:
            db.session.add(Notification(user_id=post.author_id, actor_id=viewer.id,
                                        action="repost", post_id=post.id))
    db.session.commit()
    return jsonify({"reposted": reposted, "count": Repost.query.filter_by(post_id=post.id).count()})


@mobile_parity_bp.route("/posts/<int:post_id>/hide", methods=["POST", "DELETE"])
@mobile_api_required
def hide_post(post_id):
    viewer = g.mobile_user
    post = Post.query.get_or_404(post_id)
    existing = HiddenPost.query.filter_by(user_id=viewer.id, post_id=post.id).first()
    if request.method == "DELETE":
        if existing:
            db.session.delete(existing)
        hidden = False
    else:
        if existing is None:
            db.session.add(HiddenPost(user_id=viewer.id, post_id=post.id))
        hidden = True
    db.session.commit()
    return jsonify({"hidden": hidden})


@mobile_parity_bp.route("/posts/<int:post_id>/report", methods=["POST"])
@mobile_api_required
def report_post(post_id):
    viewer = g.mobile_user
    post = Post.query.get_or_404(post_id)
    if post.author_id == viewer.id:
        return _error("لا يمكنك الإبلاغ عن منشورك.", 400)
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason", "")).strip().lower()
    details = str(data.get("details", "")).strip()
    allowed = {"spam", "harassment", "violence", "sexual", "hate", "misinformation", "copyright", "other"}
    if reason not in allowed or len(details) > 2000:
        return _error("بيانات البلاغ غير صالحة.")
    if Report.query.filter_by(reporter_id=viewer.id, post_id=post.id).first():
        return _error("سبق أن أرسلت بلاغاً عن هذا المنشور.", 409)
    report = Report(reporter_id=viewer.id, post_id=post.id, reason=reason, details=details, status="pending")
    db.session.add(report)
    db.session.commit()
    return jsonify({"success": True, "reportId": report.id}), 201


@mobile_parity_bp.route("/posts/<int:post_id>/reactions", methods=["GET"])
@mobile_api_required
def post_reactions(post_id):
    viewer = g.mobile_user
    post = Post.query.get_or_404(post_id)
    if not can_view_post(viewer, post):
        return _error("هذا المنشور غير متاح.", 403)
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(50, max(1, request.args.get("limit", 30, type=int)))
    rows = Like.query.filter_by(post_id=post.id).order_by(Like.created_at.desc()).offset((page-1)*limit).limit(limit+1).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    counts = {key: 0 for key in ("like", "love", "haha", "angry", "sad")}
    for kind, count in db.session.query(Like.reaction_type, func.count(Like.id)).filter_by(post_id=post.id).group_by(Like.reaction_type):
        counts[kind] = count
    return jsonify({"counts": counts, "users": [
        {"user": _user(row.user, viewer), "reaction": row.reaction_type, "createdAt": row.created_at.isoformat() + "Z"}
        for row in rows if row.user and not row.user.is_deleted
    ], "page": page, "hasMore": has_more})


@mobile_parity_bp.route("/videos/reels", methods=["GET"])
@mobile_api_required
def reels_feed():
    from sqlalchemy.orm import defer
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(20, max(1, request.args.get("limit", 10, type=int)))
    rows = (Video.query.options(defer(Video.video_data), defer(Video.thumbnail_data))
            .filter_by(is_reel=True).order_by(Video.created_at.desc(), Video.id.desc())
            .offset((page-1)*limit).limit(limit+1).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    return jsonify({"reels": [_video(v, g.mobile_user) for v in rows], "page": page, "hasMore": has_more})


@mobile_parity_bp.route("/videos/<int:video_id>/like", methods=["POST"])
@mobile_api_required
def like_video(video_id):
    from app.models import Notification
    viewer = g.mobile_user
    video = Video.query.get_or_404(video_id)
    row = VideoLike.query.filter_by(video_id=video.id, user_id=viewer.id).first()
    if row:
        db.session.delete(row)
        liked = False
    else:
        db.session.add(VideoLike(video_id=video.id, user_id=viewer.id))
        liked = True
        if video.author_id != viewer.id:
            db.session.add(Notification(user_id=video.author_id, actor_id=viewer.id, action="like_video"))
    db.session.commit()
    return jsonify({"liked": liked, "count": video.like_count()})


@mobile_parity_bp.route("/videos/<int:video_id>/comments", methods=["GET", "POST"])
@mobile_api_required
def video_comments(video_id):
    from app.models import Notification
    viewer = g.mobile_user
    video = Video.query.get_or_404(video_id)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        content = str(data.get("content", "")).strip()
        parent_id = data.get("parentId")
        if not content or len(content) > 2000:
            return _error("التعليق يجب أن يكون بين حرف واحد و2000 حرف.")
        parent = None
        if parent_id is not None:
            parent = VideoComment.query.filter_by(id=parent_id, video_id=video.id).first()
            if parent is None:
                return _error("التعليق الأصلي غير موجود.", 404)
        row = VideoComment(content=content, author_id=viewer.id, video_id=video.id, parent_id=parent.id if parent else None)
        db.session.add(row)
        target_id = parent.author_id if parent and parent.author_id != viewer.id else video.author_id
        if target_id != viewer.id:
            db.session.add(Notification(user_id=target_id, actor_id=viewer.id,
                                        action="reply_video" if parent else "comment_video"))
        db.session.commit()
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(100, max(1, request.args.get("limit", 50, type=int)))
    rows = video.comments.filter_by(parent_id=None).order_by(VideoComment.created_at.desc()).offset((page-1)*limit).limit(limit).all()
    return jsonify({"comments": [{
        "id": row.id, "content": row.content, "createdAt": row.created_at.isoformat() + "Z",
        "parentId": row.parent_id, "likeCount": row.like_count(),
        "liked": row.likes.filter_by(user_id=viewer.id).first() is not None,
        "author": _user(row.author, viewer),
        "replies": [{
            "id": reply.id, "content": reply.content, "createdAt": reply.created_at.isoformat() + "Z",
            "parentId": reply.parent_id, "likeCount": reply.like_count(),
            "liked": reply.likes.filter_by(user_id=viewer.id).first() is not None,
            "author": _user(reply.author, viewer),
        } for reply in row.replies.order_by(VideoComment.created_at.asc()).limit(50).all()]
    } for row in rows], "commentCount": video.comment_count(), "page": page})


@mobile_parity_bp.route("/videos/<int:video_id>/view", methods=["POST"])
@mobile_api_required
def view_video(video_id):
    video = Video.query.get_or_404(video_id)
    video.views = (video.views or 0) + 1
    db.session.commit()
    return jsonify({"success": True, "views": video.views})


@mobile_parity_bp.route("/videos/<int:video_id>/report", methods=["POST"])
@mobile_api_required
def report_video(video_id):
    viewer = g.mobile_user
    video = Video.query.get_or_404(video_id)
    if video.author_id == viewer.id:
        return _error("لا يمكنك الإبلاغ عن الريل الخاص بك.", 400)
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason", "")).strip().lower()
    details = str(data.get("details", "")).strip()
    if reason not in {"spam", "harassment", "violence", "sexual", "hate", "misinformation", "copyright", "other"} or len(details) > 2000:
        return _error("بيانات البلاغ غير صالحة.")
    if Report.query.filter_by(reporter_id=viewer.id, video_id=video.id).first():
        return _error("سبق أن أرسلت بلاغاً عن هذا الريل.", 409)
    db.session.add(Report(reporter_id=viewer.id, video_id=video.id, reason=reason, details=details, status="pending"))
    db.session.commit()
    return jsonify({"success": True}), 201


@mobile_parity_bp.route("/videos/<int:video_id>", methods=["DELETE"])
@mobile_api_required
def delete_video(video_id):
    viewer = g.mobile_user
    video = Video.query.get_or_404(video_id)
    if video.author_id != viewer.id and not viewer.is_admin:
        return _error("لا تملك صلاحية حذف هذا الفيديو.", 403)
    db.session.delete(video)
    db.session.commit()
    return jsonify({"success": True, "deleted": True})


@mobile_parity_bp.route("/videos", methods=["POST"])
@mobile_api_required
def upload_video():
    from app.utils.helpers import save_video_bytes
    viewer = g.mobile_user
    if request.mimetype != "multipart/form-data":
        return _error("يجب رفع الفيديو بصيغة multipart/form-data.")
    uploaded = request.files.get("video")
    if not uploaded or not uploaded.filename:
        return _error("اختر ملف فيديو أولاً.")
    is_reel = str(request.form.get("isReel", "true")).lower() in {"true", "1", "yes", "on"}
    description = str(request.form.get("description", "")).strip()[:2000] or "فيديو جديد"
    video_bytes, video_mime, file_path = save_video_bytes(uploaded, is_reel)
    if not video_bytes:
        return _error("ملف الفيديو غير صالح أو تجاوز الحجم المسموح.")
    thumb_data = thumb_mime = None
    thumb_path = "default_thumb.png"
    thumbnail = request.files.get("thumbnail")
    if thumbnail and thumbnail.filename:
        thumb_data, thumb_mime = prepare_image_data(thumbnail)
        if not thumb_data:
            return _error("الصورة المصغرة غير صالحة.")
        thumb_path = "mobile-upload-thumb"
    video = Video(title=description, description=description, file_path=file_path,
                  is_reel=is_reel, author_id=viewer.id, video_data=video_bytes,
                  video_mime=video_mime, thumbnail_data=thumb_data,
                  thumbnail_mime=thumb_mime, thumbnail_path=thumb_path)
    db.session.add(video)
    db.session.commit()
    return jsonify({"success": True, "video": _video(video, viewer)}), 201


@mobile_parity_bp.route("/me/profile", methods=["PATCH"])
@mobile_api_required
def update_mobile_profile():
    viewer = g.mobile_user
    is_multipart = request.mimetype == "multipart/form-data"
    data = request.form if is_multipart else (request.get_json(silent=True) or {})
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if len(name) < 2 or len(name) > 100:
            return _error("الاسم يجب أن يكون بين حرفين و100 حرف.")
        viewer.name = name
    if "bio" in data:
        bio = str(data.get("bio") or "").strip()
        if len(bio) > 200:
            return _error("النبذة لا يمكن أن تتجاوز 200 حرف.")
        viewer.bio = bio
    if "gender" in data:
        gender = str(data.get("gender") or "")
        if gender not in {"", "male", "female"}:
            return _error("قيمة الجنس غير صالحة.")
        viewer.gender = gender
    if is_multipart and request.files.get("avatar"):
        avatar_data, avatar_mime, error = prepare_avatar_data(request.files["avatar"])
        if not avatar_data:
            return _error(error or "صورة الملف الشخصي غير صالحة.")
        viewer.avatar_data, viewer.avatar_mime, viewer.avatar = avatar_data, avatar_mime, "default.png"
    db.session.commit()
    return jsonify({"success": True, "user": _user(viewer, viewer)})


@mobile_parity_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@mobile_api_required
def mark_notification_read(notification_id):
    row = Notification.query.filter_by(id=notification_id, user_id=g.mobile_user.id).first()
    if row is None:
        return _error("الإشعار غير موجود.", 404)
    row.is_read = True
    db.session.commit()
    return jsonify({"success": True})


@mobile_parity_bp.route("/notifications/<int:notification_id>", methods=["DELETE"])
@mobile_api_required
def delete_notification(notification_id):
    row = Notification.query.filter_by(id=notification_id, user_id=g.mobile_user.id).first()
    if row is None:
        return _error("الإشعار غير موجود.", 404)
    db.session.delete(row)
    db.session.commit()
    return jsonify({"success": True})


@mobile_parity_bp.route("/stories/<int:story_id>", methods=["DELETE"])
@mobile_api_required
def delete_mobile_story(story_id):
    story = Story.query.filter_by(id=story_id, user_id=g.mobile_user.id).first()
    if story is None:
        return _error("القصة غير موجودة أو لا تملك صلاحية حذفها.", 404)
    db.session.delete(story)
    db.session.commit()
    return jsonify({"success": True, "deleted": True})


@mobile_parity_bp.route("/stories/<int:story_id>/viewers", methods=["GET"])
@mobile_api_required
def mobile_story_viewers(story_id):
    story = Story.query.filter_by(id=story_id, user_id=g.mobile_user.id).first()
    if story is None:
        return _error("قائمة المشاهدين متاحة لصاحب القصة فقط.", 403)
    return jsonify({"storyId": story.id, "viewCount": story.views.count(),
                    "viewers": story.to_dict(g.mobile_user.id).get("viewers", [])})


@mobile_parity_bp.route("/creator/dashboard", methods=["GET"])
@mobile_api_required
def creator_dashboard():
    viewer = g.mobile_user
    from sqlalchemy import func
    post_count = Post.query.filter_by(author_id=viewer.id).count()
    video_count = Video.query.filter_by(author_id=viewer.id).count()
    likes = db.session.query(func.count(Like.id)).join(Post, Like.post_id == Post.id).filter(Post.author_id == viewer.id).scalar() or 0
    comments = db.session.query(func.count(Comment.id)).join(Post, Comment.post_id == Post.id).filter(Post.author_id == viewer.id).scalar() or 0
    return jsonify({"posts": post_count, "videos": video_count, "likes": likes,
                    "comments": comments, "followers": viewer.follower_count(),
                    "following": viewer.following_count()})


@mobile_parity_bp.route("/verification/request", methods=["POST"])
@mobile_api_required
def request_verification():
    viewer = g.mobile_user
    existing = Report.query.filter_by(reporter_id=viewer.id, reason="verification:account", status="pending").first()
    if existing:
        return jsonify({"success": True, "alreadyPending": True})
    data = request.get_json(silent=True) or {}
    details = str(data.get("details", "")).strip()[:1000]
    db.session.add(Report(reporter_id=viewer.id, reason="verification:account",
                          details=details or "طلب توثيق الحساب من تطبيق ANTER.", status="pending"))
    db.session.commit()
    return jsonify({"success": True, "message": "تم تسجيل طلب التوثيق لدى إدارة ANTER."}), 201


@mobile_parity_bp.route("/users/<string:username>/videos", methods=["GET"])
@mobile_api_required
def user_videos(username):
    from sqlalchemy.orm import defer
    viewer = g.mobile_user
    target = User.query.filter_by(username=username).first()
    if target is None or not can_view_profile(viewer, target):
        return _error("الملف الشخصي غير متاح.", 403 if target else 404)
    page = max(1, request.args.get("page", 1, type=int))
    limit = min(30, max(1, request.args.get("limit", 15, type=int)))
    rows = (Video.query.options(defer(Video.video_data), defer(Video.thumbnail_data))
            .filter_by(author_id=target.id).order_by(Video.created_at.desc(), Video.id.desc())
            .offset((page-1)*limit).limit(limit+1).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    return jsonify({"videos": [_video(row, viewer) for row in rows], "page": page, "hasMore": has_more})


@mobile_parity_bp.route("/users/<string:username>/wall", methods=["POST"])
@mobile_api_required
def post_on_user_wall(username):
    from app.models import Notification
    viewer = g.mobile_user
    owner = User.query.filter_by(username=username).first()
    if owner is None or owner.is_deleted:
        return _error("المستخدم غير موجود.", 404)
    if not can_post_on_wall(viewer, owner):
        return _error("لا يمكنك الكتابة على حائط هذا المستخدم.", 403)
    data = request.get_json(silent=True) or {}
    content = str(data.get("content", "")).strip()
    if not content or len(content) > 3000:
        return _error("نص المنشور يجب أن يكون بين حرف واحد و3000 حرف.")
    post = Post(content=content, author_id=viewer.id, wall_owner_id=owner.id, visibility="public")
    db.session.add(post)
    db.session.flush()
    if owner.id != viewer.id:
        db.session.add(Notification(user_id=owner.id, actor_id=viewer.id, action="wall_post", post_id=post.id))
    db.session.commit()
    return jsonify({"success": True, "post": _post(post, viewer)}), 201
