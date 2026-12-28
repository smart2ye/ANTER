"""Mobile API adapters for ANTER moments, annual review and writing assistant."""
from datetime import datetime
from io import BytesIO
from flask import Blueprint, g, jsonify, request, send_file
from app.extensions import csrf
from app.models import Moment, MomentPost, Post
from app.services.mobile_api_auth import mobile_api_required
from app.services.privacy import can_view_post

mobile_extras_bp = Blueprint("mobile_extras", __name__, url_prefix="/api/mobile/v1")
csrf.exempt(mobile_extras_bp)


def _post_item(post, viewer):
    from app.utils.media_urls import avatar_url, post_image_url
    from app.models import Like, Repost
    author = post.author
    like = Like.query.filter_by(post_id=post.id, user_id=viewer.id).first()
    return {
        "id": post.id, "publicId": post.public_id, "content": post.content or "",
        "createdAt": post.created_at.isoformat() + "Z" if post.created_at else None,
        "imageUrl": post_image_url(post),
        "author": {
            "id": author.id, "username": author.username, "name": author.name or author.username,
            "avatar": avatar_url(author), "isVerified": bool(author.is_verified),
            "isFounder": bool(author.is_founder), "isEarlyMember": bool(author.is_early_member),
        },
        "likeCount": post.likes.count(), "commentCount": post.comments.count(),
        "repostCount": Repost.query.filter_by(post_id=post.id).count(),
        "liked": like is not None, "reaction": like.reaction_type if like else None,
    }


@mobile_extras_bp.route("/moments", methods=["GET"])
@mobile_api_required
def list_moments():
    viewer = g.mobile_user
    rows = Moment.query.filter_by(status="active").order_by(Moment.updated_at.desc()).limit(30).all()
    result = []
    for moment in rows:
        linked = MomentPost.query.filter_by(moment_id=moment.id).order_by(MomentPost.created_at.desc()).all()
        posts = [link.post for link in linked if link.post and can_view_post(viewer, link.post)]
        result.append({
            "id": moment.id, "title": moment.title, "description": moment.description or "",
            "coverMedia": moment.cover_media,
            "createdAt": moment.created_at.isoformat() + "Z" if moment.created_at else None,
            "updatedAt": moment.updated_at.isoformat() + "Z" if moment.updated_at else None,
            "postCount": len(posts),
            "posts": [_post_item(post, viewer) for post in posts[:6]],
        })
    return jsonify({"moments": result})


@mobile_extras_bp.route("/moments/<int:moment_id>", methods=["GET"])
@mobile_api_required
def get_moment(moment_id):
    viewer = g.mobile_user
    moment = Moment.query.filter_by(id=moment_id, status="active").first()
    if moment is None:
        return jsonify({"error": "اللحظة غير موجودة."}), 404
    links = MomentPost.query.filter_by(moment_id=moment.id).order_by(MomentPost.created_at.desc()).all()
    posts = [link.post for link in links if link.post and can_view_post(viewer, link.post)]
    return jsonify({
        "moment": {"id": moment.id, "title": moment.title, "description": moment.description or "",
                   "coverMedia": moment.cover_media, "postCount": len(posts)},
        "posts": [_post_item(post, viewer) for post in posts],
    })


@mobile_extras_bp.route("/year-in-review", defaults={"year": None}, methods=["GET"])
@mobile_extras_bp.route("/year-in-review/<int:year>", methods=["GET"])
@mobile_api_required
def year_in_review(year):
    from app.services.year_in_review import collect
    current_year = datetime.utcnow().year
    selected = current_year if year is None else year
    if selected < 2020 or selected > current_year:
        return jsonify({"error": "السنة المطلوبة غير متاحة."}), 404
    return jsonify({"year": selected, "summary": collect(g.mobile_user.id, selected)})


@mobile_extras_bp.route("/year-in-review/<int:year>/card.png", methods=["GET"])
@mobile_api_required
def year_in_review_card(year):
    from app.services.year_in_review import collect
    from app.services.year_card import render
    current_year = datetime.utcnow().year
    if year < 2020 or year > current_year:
        return jsonify({"error": "السنة المطلوبة غير متاحة."}), 404
    png = render(collect(g.mobile_user.id, year))
    return send_file(BytesIO(png), mimetype="image/png", as_attachment=False,
                     download_name=f"anter-{g.mobile_user.username}-{year}.png", max_age=300)


@mobile_extras_bp.route("/ai/assist", methods=["POST"])
@mobile_api_required
def assist_writing():
    from app.services.ai_service import AIService
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "أرسل طلباً صالحاً بصيغة JSON."}), 400
    action = str(data.get("action") or "").strip()
    if action not in {"suggest_comment", "suggest_post", "improve_text"}:
        return jsonify({"error": "نوع المساعدة المطلوب غير مدعوم."}), 400
    service = AIService()
    if action == "suggest_comment":
        try:
            post_id = int(data.get("postId"))
        except (TypeError, ValueError):
            return jsonify({"error": "معرّف المنشور مطلوب."}), 400
        post = Post.query.get_or_404(post_id)
        if not can_view_post(g.mobile_user, post):
            return jsonify({"error": "هذا المنشور غير متاح."}), 403
        result, error = service.suggest_comment(post.content)
    else:
        source = str(data.get("text") or "").strip()
        if not source or len(source) > 2000:
            return jsonify({"error": "النص يجب أن يكون بين حرف واحد و2000 حرف."}), 400
        result, error = service.suggest_post(source) if action == "suggest_post" else service.improve_text(source)
    if error:
        return jsonify({"error": error}), 503
    return jsonify({"success": True, "action": action, "text": result,
                    "engine": AIService.DISPLAY_NAME})


@mobile_extras_bp.route("/ai/summarize/<int:post_id>", methods=["GET"])
@mobile_api_required
def summarize_post(post_id):
    from app.services.ai_service import AIService
    post = Post.query.get_or_404(post_id)
    if not can_view_post(g.mobile_user, post):
        return jsonify({"error": "هذا المنشور غير متاح."}), 403
    summary, error = AIService().summarize_text(post.content)
    if error:
        return jsonify({"error": error}), 503
    return jsonify({"success": True, "summary": summary, "engine": AIService.DISPLAY_NAME})
