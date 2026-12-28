"""Comment interaction endpoints for the ANTER native client."""
from datetime import datetime
from flask import Blueprint, g, jsonify, request
from app.extensions import csrf, db
from app.models import Comment, CommentLike, Post, VideoComment, VideoCommentLike, Video
from app.services.mobile_api_auth import mobile_api_required
from app.services.privacy import can_view_post

mobile_interactions_bp = Blueprint("mobile_interactions", __name__, url_prefix="/api/mobile/v1")
csrf.exempt(mobile_interactions_bp)


def _error(message, status=400):
    return jsonify({"error": message}), status


@mobile_interactions_bp.route("/comments/<int:comment_id>", methods=["PATCH", "DELETE"])
@mobile_api_required
def update_post_comment(comment_id):
    viewer = g.mobile_user
    comment = Comment.query.get_or_404(comment_id)
    if not can_view_post(viewer, comment.post):
        return _error("هذا التعليق غير متاح.", 403)
    if request.method == "DELETE":
        if comment.author_id != viewer.id and comment.post.author_id != viewer.id and not viewer.is_admin:
            return _error("لا تملك صلاحية حذف هذا التعليق.", 403)
        db.session.delete(comment)
        db.session.commit()
        return jsonify({"success": True, "deleted": True})
    if comment.author_id != viewer.id:
        return _error("يمكنك تعديل تعليقاتك فقط.", 403)
    content = str((request.get_json(silent=True) or {}).get("content", "")).strip()
    if not content or len(content) > 1000:
        return _error("التعليق يجب أن يكون بين حرف واحد و1000 حرف.")
    comment.content = content
    comment.edited_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "comment": {"id": comment.id, "content": comment.content,
                    "editedAt": comment.edited_at.isoformat() + "Z"}})


@mobile_interactions_bp.route("/comments/<int:comment_id>/like", methods=["POST"])
@mobile_api_required
def like_post_comment(comment_id):
    viewer = g.mobile_user
    comment = Comment.query.get_or_404(comment_id)
    if not can_view_post(viewer, comment.post):
        return _error("هذا التعليق غير متاح.", 403)
    row = CommentLike.query.filter_by(comment_id=comment.id, user_id=viewer.id).first()
    if row:
        db.session.delete(row)
        liked = False
    else:
        db.session.add(CommentLike(comment_id=comment.id, user_id=viewer.id))
        liked = True
    db.session.commit()
    return jsonify({"liked": liked, "count": comment.likes.count()})


@mobile_interactions_bp.route("/videos/comments/<int:comment_id>", methods=["PATCH", "DELETE"])
@mobile_api_required
def update_video_comment(comment_id):
    viewer = g.mobile_user
    comment = VideoComment.query.get_or_404(comment_id)
    video = Video.query.get(comment.video_id)
    if request.method == "DELETE":
        if comment.author_id != viewer.id and (not video or video.author_id != viewer.id) and not viewer.is_admin:
            return _error("لا تملك صلاحية حذف هذا التعليق.", 403)
        db.session.delete(comment)
        db.session.commit()
        return jsonify({"success": True, "deleted": True})
    if comment.author_id != viewer.id:
        return _error("يمكنك تعديل تعليقاتك فقط.", 403)
    content = str((request.get_json(silent=True) or {}).get("content", "")).strip()
    if not content or len(content) > 2000:
        return _error("التعليق يجب أن يكون بين حرف واحد و2000 حرف.")
    comment.content = content
    comment.edited_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "comment": {"id": comment.id, "content": comment.content,
                    "editedAt": comment.edited_at.isoformat() + "Z"}})


@mobile_interactions_bp.route("/videos/comments/<int:comment_id>/like", methods=["POST"])
@mobile_api_required
def like_video_comment(comment_id):
    viewer = g.mobile_user
    comment = VideoComment.query.get_or_404(comment_id)
    row = VideoCommentLike.query.filter_by(comment_id=comment.id, user_id=viewer.id).first()
    if row:
        db.session.delete(row)
        liked = False
    else:
        db.session.add(VideoCommentLike(comment_id=comment.id, user_id=viewer.id))
        liked = True
    db.session.commit()
    return jsonify({"liked": liked, "count": comment.like_count()})
