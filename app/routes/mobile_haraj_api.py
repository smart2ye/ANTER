"""Bearer-authenticated mobile API for the ANTER Haraj marketplace."""
from datetime import datetime, timedelta
from flask import Blueprint, g, jsonify, request, url_for
from sqlalchemy import or_, func
from app.extensions import csrf, db
from app.models import (
    User, Listing, ListingImage, HarajMessage, ListingReaction, ListingComment,
    ListingReport, SellerRating, Notification,
)
from app.models.listing import (
    LISTING_CATEGORIES, LISTING_SUBCATEGORIES, LISTING_TYPES, LISTING_CONDITIONS,
    default_expires_at,
)
from app.models.listing_report import LISTING_REPORT_REASONS
from app.constants.saudi_locations import all_regions, cities_for_region, SAUDI_REGIONS, YEMEN_REGIONS
from app.services.mobile_api_auth import mobile_api_required
from app.utils.image_storage import prepare_image_data

mobile_haraj_bp = Blueprint("mobile_haraj", __name__, url_prefix="/api/mobile/v1/haraj")
csrf.exempt(mobile_haraj_bp)


def _error(message, status=400):
    return jsonify({"error": message}), status


def _guard_haraj():
    return g.mobile_user.id == 4


def _listing(item, viewer):
    from app.utils.media_urls import avatar_url
    images = [{
        "id": image.id,
        "url": url_for("haraj.listing_image", image_id=image.id),
        "mimeType": image.image_mime,
        "position": image.position,
    } for image in item.images.order_by(ListingImage.position).all()]
    liked = ListingReaction.query.filter_by(listing_id=item.id, user_id=viewer.id, reaction_type="like").first() is not None
    saved = ListingReaction.query.filter_by(listing_id=item.id, user_id=viewer.id, reaction_type="save").first() is not None
    seller = item.seller
    avg, rating_count = __import__("app.models.seller_rating", fromlist=["seller_rating_stats"]).seller_rating_stats(item.user_id)
    return {
        "id": item.id, "publicId": item.public_id, "title": item.title,
        "description": item.description or "", "category": item.category,
        "categoryLabel": LISTING_CATEGORIES.get(item.category, item.category),
        "subcategory": item.subcategory, "listingType": item.listing_type,
        "condition": item.condition, "price": item.price, "currency": item.currency_symbol,
        "currencyLabel": item.currency_label, "negotiable": bool(item.negotiable),
        "region": item.region, "city": item.city, "status": item.status,
        "showWhatsapp": bool(item.show_whatsapp),
        "whatsappNumber": item.whatsapp_number if item.show_whatsapp else None,
        "createdAt": item.created_at.isoformat() + "Z" if item.created_at else None,
        "expiresAt": item.expires_at.isoformat() + "Z" if item.expires_at else None,
        "viewsCount": int(item.views_count or 0), "likeCount": ListingReaction.query.filter_by(listing_id=item.id, reaction_type="like").count(),
        "saveCount": ListingReaction.query.filter_by(listing_id=item.id, reaction_type="save").count(),
        "liked": liked, "saved": saved, "images": images,
        "seller": {"id": seller.id, "username": seller.username, "name": seller.name or seller.username,
                   "avatar": avatar_url(seller), "isVerified": bool(seller.is_verified),
                   "isFounder": bool(seller.is_founder), "isEarlyMember": bool(seller.is_early_member),
                   "ratingAverage": avg, "ratingCount": rating_count},
        "isOwner": item.user_id == viewer.id,
    }


def _comment(comment, viewer):
    from app.utils.media_urls import avatar_url
    author = comment.author
    return {
        "id": comment.id, "content": "[تم حذف هذا التعليق]" if comment.is_deleted else comment.content,
        "createdAt": comment.created_at.isoformat() + "Z" if comment.created_at else None,
        "parentId": comment.parent_id, "isDeleted": bool(comment.is_deleted),
        "author": {"id": author.id, "username": author.username, "name": author.name or author.username,
                   "avatar": avatar_url(author), "isVerified": bool(author.is_verified),
                   "isFounder": bool(author.is_founder), "isEarlyMember": bool(author.is_early_member)},
        "replies": [_comment(reply, viewer) for reply in comment.replies.order_by(ListingComment.created_at.asc()).all()],
    }


@mobile_haraj_bp.route("/cities", methods=["GET"])
@mobile_api_required
def cities():
    region = str(request.args.get("region", "")).strip()
    return jsonify({"regions": all_regions(), "cities": cities_for_region(region) if region else []})


@mobile_haraj_bp.route("/listings", methods=["GET", "POST"])
@mobile_api_required
def listings():
    viewer = g.mobile_user
    if request.method == "GET":
        query = Listing.query.filter(Listing.status == "active", Listing.expires_at > datetime.utcnow())
        country = str(request.args.get("country", "")).upper()
        if country == "SA":
            query = query.filter(Listing.region.in_(list(SAUDI_REGIONS.keys())))
        elif country == "YE":
            query = query.filter(Listing.region.in_(list(YEMEN_REGIONS.keys())))
        for key, allowed in (("category", LISTING_CATEGORIES), ("type", LISTING_TYPES)):
            value = str(request.args.get(key, "")).strip()
            if value in allowed:
                query = query.filter((Listing.category if key == "category" else Listing.listing_type) == value)
        region = str(request.args.get("region", "")).strip()
        city = str(request.args.get("city", "")).strip()
        if region in all_regions():
            query = query.filter(Listing.region == region)
        if city and region:
            query = query.filter(Listing.city == city)
        term = str(request.args.get("q", "")).strip()[:100]
        if term:
            pattern = f"%{term}%"
            query = query.filter(or_(Listing.title.ilike(pattern), Listing.description.ilike(pattern)))
        page = max(1, request.args.get("page", 1, type=int))
        limit = min(30, max(1, request.args.get("limit", 20, type=int)))
        rows = query.order_by(Listing.created_at.desc()).offset((page-1)*limit).limit(limit+1).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        return jsonify({"listings": [_listing(item, viewer) for item in rows], "page": page, "hasMore": has_more,
                        "categories": LISTING_CATEGORIES, "types": LISTING_TYPES, "conditions": LISTING_CONDITIONS})
    if _guard_haraj():
        return _error("هذا الحساب غير مسموح له باستخدام الحراج.", 403)
    data = request.form
    category = str(data.get("category", "")).strip()
    subcategory = str(data.get("subcategory", "")).strip()
    listing_type = str(data.get("listingType", "sell")).strip()
    condition = str(data.get("condition", "used")).strip()
    title = str(data.get("title", "")).strip()
    description = str(data.get("description", "")).strip()
    region = str(data.get("region", "")).strip()
    city = str(data.get("city", "")).strip()
    if category not in LISTING_CATEGORIES or listing_type not in LISTING_TYPES or condition not in LISTING_CONDITIONS:
        return _error("الفئة أو نوع الإعلان أو الحالة غير صالحة.")
    if subcategory and subcategory not in LISTING_SUBCATEGORIES.get(category, {}):
        return _error("الفئة الفرعية غير صالحة.")
    if region not in all_regions() or city not in cities_for_region(region):
        return _error("اختر المنطقة والمدينة من القوائم المعتمدة.")
    if len(title) < 3 or len(title) > 120 or len(description) > 5000:
        return _error("العنوان يجب أن يكون 3–120 حرفاً والوصف لا يتجاوز 5000 حرف.")
    if data.get("termsAccepted") not in {"true", "1", "on"} or data.get("pledgeAccepted") not in {"true", "1", "on"}:
        return _error("يجب الموافقة على شروط الحراج والتعهد قبل النشر.")
    active = Listing.query.filter(Listing.user_id == viewer.id, Listing.status == "active",
                                  Listing.expires_at > datetime.utcnow()).first()
    if active:
        return _error("لديك إعلان نشط بالفعل. أنهِ إعلانك الحالي أو انتظر انتهاءه.", 409)
    uploads = [file for file in request.files.getlist("images") if file and file.filename]
    if not uploads or len(uploads) > 3:
        return _error("أرفق صورة واحدة إلى ثلاث صور للإعلان.")
    prepared = []
    for file in uploads:
        image_data, image_mime = prepare_image_data(file)
        if not image_data:
            return _error("إحدى الصور غير صالحة أو تجاوزت الحجم المسموح.")
        prepared.append((image_data, image_mime))
    price_raw = str(data.get("price", "")).strip()
    try:
        price = int(price_raw) if price_raw else None
    except ValueError:
        return _error("السعر يجب أن يكون رقماً صحيحاً.")
    if price is not None and price < 0:
        return _error("السعر لا يمكن أن يكون سالباً.")
    item = Listing(user_id=viewer.id, category=category, subcategory=subcategory or None,
                   listing_type=listing_type, condition=condition, title=title,
                   description=description, price=price, negotiable=str(data.get("negotiable", "")).lower() in {"true", "1", "on"},
                   region=region, city=city, show_whatsapp=str(data.get("showWhatsapp", "")).lower() in {"true", "1", "on"},
                   whatsapp_number=(viewer.haraj_whatsapp_number or "").strip() or None,
                   pledge_accepted=True, pledge_at=datetime.utcnow(), status="active", expires_at=default_expires_at())
    db.session.add(item)
    db.session.flush()
    for position, (image_data, image_mime) in enumerate(prepared, 1):
        db.session.add(ListingImage(listing_id=item.id, image_data=image_data, image_mime=image_mime, position=position))
    db.session.commit()
    return jsonify({"success": True, "listing": _listing(item, viewer)}), 201


@mobile_haraj_bp.route("/listings/<string:public_id>", methods=["GET", "PATCH", "DELETE"])
@mobile_api_required
def listing_detail(public_id):
    viewer = g.mobile_user
    item = Listing.query.filter_by(public_id=public_id).first()
    if item is None or item.status == "expired":
        return _error("الإعلان غير موجود.", 404)
    if request.method == "GET":
        item.views_count = (item.views_count or 0) + 1
        db.session.commit()
        comments = ListingComment.query.filter_by(listing_id=item.id, parent_id=None).order_by(ListingComment.created_at.desc()).limit(100).all()
        avg, count = __import__("app.models.seller_rating", fromlist=["seller_rating_stats"]).seller_rating_stats(item.user_id)
        return jsonify({"listing": _listing(item, viewer), "comments": [_comment(row, viewer) for row in comments],
                        "sellerRating": {"average": avg, "count": count}})
    if item.user_id != viewer.id and not viewer.is_admin:
        return _error("لا تملك صلاحية تعديل أو حذف هذا الإعلان.", 403)
    if request.method == "DELETE":
        db.session.delete(item)
        db.session.commit()
        return jsonify({"success": True, "deleted": True})
    is_multipart = request.mimetype == "multipart/form-data"
    data = request.form if is_multipart else (request.get_json(silent=True) or {})
    if data.get("title") is not None:
        title = str(data.get("title", "")).strip()
        if len(title) < 3 or len(title) > 120:
            return _error("العنوان يجب أن يكون بين 3 و120 حرفاً.")
        item.title = title
    if data.get("description") is not None:
        description = str(data.get("description", "")).strip()
        if len(description) > 5000:
            return _error("الوصف طويل جداً.")
        item.description = description
    for field, allowed in (("category", LISTING_CATEGORIES), ("listingType", LISTING_TYPES), ("condition", LISTING_CONDITIONS)):
        if data.get(field):
            if data[field] not in allowed:
                return _error("قيمة حقل الإعلان غير صالحة.")
            setattr(item, {"listingType": "listing_type"}.get(field, field), data[field])
    if data.get("subcategory") is not None:
        subcategory = str(data.get("subcategory") or "").strip()
        if subcategory and subcategory not in LISTING_SUBCATEGORIES.get(item.category, {}):
            return _error("الفئة الفرعية غير صالحة.")
        item.subcategory = subcategory or None
    if data.get("region"):
        region = str(data["region"]).strip()
        city = str(data.get("city", item.city)).strip()
        if region not in all_regions() or city not in cities_for_region(region):
            return _error("المنطقة أو المدينة غير صالحة.")
        item.region, item.city = region, city
    if data.get("price") is not None:
        try:
            price = int(data.get("price")) if str(data.get("price")).strip() else None
        except (TypeError, ValueError):
            return _error("السعر يجب أن يكون رقماً صحيحاً.")
        if price is not None and price < 0:
            return _error("السعر لا يمكن أن يكون سالباً.")
        item.price = price
    if data.get("negotiable") is not None:
        item.negotiable = str(data.get("negotiable")).lower() in {"true", "1", "on"}
    if data.get("showWhatsapp") is not None:
        item.show_whatsapp = str(data.get("showWhatsapp")).lower() in {"true", "1", "on"}
    uploads = [file for file in request.files.getlist("images") if file and file.filename] if is_multipart else []
    if uploads:
        if len(uploads) > 3:
            return _error("3 صور كحد أقصى.")
        prepared = []
        for file in uploads:
            image_data, image_mime = prepare_image_data(file)
            if not image_data:
                return _error("إحدى الصور غير صالحة.")
            prepared.append((image_data, image_mime))
        for old in item.images.all():
            db.session.delete(old)
        db.session.flush()
        for position, (image_data, image_mime) in enumerate(prepared, 1):
            db.session.add(ListingImage(listing_id=item.id, image_data=image_data, image_mime=image_mime, position=position))
    item.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"success": True, "listing": _listing(item, viewer)})


@mobile_haraj_bp.route("/listings/<string:public_id>/sold", methods=["POST"])
@mobile_api_required
def mark_sold(public_id):
    item = Listing.query.filter_by(public_id=public_id, user_id=g.mobile_user.id).first()
    if item is None:
        return _error("الإعلان غير موجود أو لا تملك صلاحية تعديله.", 404)
    item.status = "sold"
    db.session.commit()
    return jsonify({"success": True, "listing": _listing(item, g.mobile_user)})


@mobile_haraj_bp.route("/listings/<string:public_id>/renew", methods=["POST"])
@mobile_api_required
def renew_listing(public_id):
    item = Listing.query.filter_by(public_id=public_id, user_id=g.mobile_user.id).first()
    if item is None:
        return _error("الإعلان غير موجود أو لا تملك صلاحية تعديله.", 404)
    if item.status not in {"active", "expired"}:
        return _error("لا يمكن تجديد الإعلان في حالته الحالية.", 409)
    item.status = "active"
    item.expires_at = datetime.utcnow() + timedelta(days=30)
    db.session.commit()
    return jsonify({"success": True, "listing": _listing(item, g.mobile_user)})


@mobile_haraj_bp.route("/listings/<string:public_id>/react", methods=["POST"])
@mobile_api_required
def react_listing(public_id):
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    item = Listing.query.filter_by(public_id=public_id).first()
    if item is None:
        return _error("الإعلان غير موجود.", 404)
    kind = str((request.get_json(silent=True) or {}).get("type", "")).lower()
    if kind not in {"like", "save"}:
        return _error("نوع التفاعل غير صالح.")
    row = ListingReaction.query.filter_by(listing_id=item.id, user_id=g.mobile_user.id, reaction_type=kind).first()
    if row:
        db.session.delete(row)
        active = False
    else:
        db.session.add(ListingReaction(listing_id=item.id, user_id=g.mobile_user.id, reaction_type=kind))
        active = True
    db.session.commit()
    return jsonify({"active": active, "count": ListingReaction.query.filter_by(listing_id=item.id, reaction_type=kind).count()})


@mobile_haraj_bp.route("/listings/<string:public_id>/comments", methods=["GET", "POST"])
@mobile_api_required
def listing_comments(public_id):
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    item = Listing.query.filter_by(public_id=public_id).first()
    if item is None:
        return _error("الإعلان غير موجود.", 404)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        content = str(data.get("content", "")).strip()
        parent_id = data.get("parentId")
        if not content or len(content) > 1000:
            return _error("التعليق يجب أن يكون بين حرف واحد و1000 حرف.")
        parent = None
        if parent_id is not None:
            parent = ListingComment.query.filter_by(id=parent_id, listing_id=item.id, parent_id=None, is_deleted=False).first()
            if parent is None:
                return _error("التعليق الأصلي غير موجود.", 404)
        row = ListingComment(listing_id=item.id, author_id=g.mobile_user.id,
                             parent_id=parent.id if parent else None, content=content)
        db.session.add(row)
        recipient_id = parent.author_id if parent and parent.author_id != g.mobile_user.id else item.user_id
        if recipient_id != g.mobile_user.id:
            db.session.add(Notification(user_id=recipient_id, actor_id=g.mobile_user.id,
                                        action="haraj_comment", listing_id=item.id))
        db.session.commit()
    rows = ListingComment.query.filter_by(listing_id=item.id, parent_id=None).order_by(ListingComment.created_at.desc()).limit(100).all()
    return jsonify({"comments": [_comment(row, g.mobile_user) for row in rows if not row.is_deleted],
                    "count": ListingComment.query.filter_by(listing_id=item.id, is_deleted=False).count()})


@mobile_haraj_bp.route("/comments/<int:comment_id>", methods=["DELETE"])
@mobile_api_required
def delete_listing_comment(comment_id):
    row = ListingComment.query.get(comment_id)
    if row is None:
        return _error("التعليق غير موجود.", 404)
    if row.author_id != g.mobile_user.id and row.listing.user_id != g.mobile_user.id and not g.mobile_user.is_admin:
        return _error("لا تملك صلاحية حذف هذا التعليق.", 403)
    row.is_deleted = True
    db.session.commit()
    return jsonify({"success": True})


@mobile_haraj_bp.route("/listings/<string:public_id>/report", methods=["POST"])
@mobile_api_required
def report_listing(public_id):
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    item = Listing.query.filter_by(public_id=public_id).first()
    if item is None:
        return _error("الإعلان غير موجود.", 404)
    if item.user_id == g.mobile_user.id:
        return _error("لا يمكنك الإبلاغ عن إعلانك.", 400)
    data = request.get_json(silent=True) or {}
    reason = str(data.get("reason", "")).strip()
    details = str(data.get("details", "")).strip()[:1000]
    if reason not in LISTING_REPORT_REASONS:
        return _error("سبب البلاغ غير صالح.")
    existing = ListingReport.query.filter_by(listing_id=item.id, reporter_id=g.mobile_user.id, status="pending").first()
    if existing:
        return _error("لديك بلاغ معلّق بالفعل عن هذا الإعلان.", 409)
    db.session.add(ListingReport(listing_id=item.id, reporter_id=g.mobile_user.id, reason=reason, details=details or None))
    item.reports_count = (item.reports_count or 0) + 1
    db.session.commit()
    return jsonify({"success": True}), 201


@mobile_haraj_bp.route("/listings/<string:public_id>/rate", methods=["POST"])
@mobile_api_required
def rate_seller(public_id):
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    item = Listing.query.filter_by(public_id=public_id).first()
    if item is None:
        return _error("الإعلان غير موجود.", 404)
    if item.user_id == g.mobile_user.id or item.status != "sold":
        return _error("يمكن تقييم البائع بعد البيع فقط، ولا يمكنك تقييم نفسك.", 400)
    if SellerRating.query.filter_by(listing_id=item.id, rater_id=g.mobile_user.id).first():
        return _error("سبق أن قيّمت هذا البائع على هذا الإعلان.", 409)
    data = request.get_json(silent=True) or {}
    try:
        rating = int(data.get("rating", 0))
    except (TypeError, ValueError):
        rating = 0
    comment = str(data.get("comment", "")).strip()[:1000] or None
    if not 1 <= rating <= 5:
        return _error("التقييم يجب أن يكون من 1 إلى 5.")
    db.session.add(SellerRating(listing_id=item.id, rater_id=g.mobile_user.id,
                                seller_id=item.user_id, rating=rating, comment=comment))
    db.session.add(Notification(user_id=item.user_id, actor_id=g.mobile_user.id,
                                action="haraj_rating", listing_id=item.id))
    db.session.commit()
    return jsonify({"success": True}), 201


@mobile_haraj_bp.route("/seller/<string:username>", methods=["GET"])
@mobile_api_required
def seller_profile(username):
    from app.models.seller_rating import seller_rating_stats
    seller = User.query.filter_by(username=username, is_deleted=False).first()
    if seller is None:
        return _error("البائع غير موجود.", 404)
    rows = Listing.query.filter_by(user_id=seller.id, status="active").order_by(Listing.created_at.desc()).limit(50).all()
    ratings = SellerRating.query.filter_by(seller_id=seller.id).order_by(SellerRating.created_at.desc()).limit(30).all()
    average, count = seller_rating_stats(seller.id)
    return jsonify({"seller": {"id": seller.id, "username": seller.username, "name": seller.name,
                               "ratingAverage": average, "ratingCount": count},
                    "listings": [_listing(row, g.mobile_user) for row in rows],
                    "ratings": [{"rating": row.rating, "comment": row.comment,
                                 "createdAt": row.created_at.isoformat() + "Z",
                                 "rater": row.rater.username} for row in ratings]})


@mobile_haraj_bp.route("/settings", methods=["GET", "POST"])
@mobile_api_required
def haraj_settings():
    user = g.mobile_user
    if request.method == "GET":
        return jsonify({"whatsappNumber": user.haraj_whatsapp_number or "",
                        "showWhatsapp": bool(user.haraj_show_whatsapp)})
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    import re
    data = request.get_json(silent=True) or {}
    number = re.sub(r"[^0-9+]", "", str(data.get("whatsappNumber", "")).strip())
    if number and not 6 <= len(number) <= 20:
        return _error("رقم واتساب غير صالح.")
    user.haraj_whatsapp_number = number or None
    user.haraj_show_whatsapp = bool(data.get("showWhatsapp"))
    db.session.commit()
    return jsonify({"success": True})


@mobile_haraj_bp.route("/conversations", methods=["GET"])
@mobile_api_required
def haraj_conversations():
    user = g.mobile_user
    rows = HarajMessage.query.filter(or_(HarajMessage.sender_id == user.id, HarajMessage.receiver_id == user.id)).order_by(HarajMessage.created_at.desc()).limit(500).all()
    latest = {}
    for row in rows:
        other_id = row.receiver_id if row.sender_id == user.id else row.sender_id
        latest.setdefault((row.listing_id, other_id), row)
    result = []
    for (listing_id, other_id), last in latest.items():
        listing = db.session.get(Listing, listing_id)
        other = db.session.get(User, other_id)
        if not listing or not other:
            continue
        unread = HarajMessage.query.filter_by(listing_id=listing_id, sender_id=other_id,
                                              receiver_id=user.id, is_read=False).count()
        result.append({"listing": {"publicId": listing.public_id, "title": listing.title},
                       "user": {"username": other.username, "name": other.name, "avatar": other.avatar},
                       "latestMessage": {"id": last.id, "content": last.content, "createdAt": last.created_at.isoformat() + "Z"},
                       "unreadCount": unread})
    result.sort(key=lambda item: item["latestMessage"]["createdAt"], reverse=True)
    return jsonify({"conversations": result})


@mobile_haraj_bp.route("/listings/<string:public_id>/messages/<string:other_username>", methods=["GET", "POST"])
@mobile_api_required
def haraj_chat(public_id, other_username):
    user = g.mobile_user
    item = Listing.query.filter_by(public_id=public_id).first()
    other = User.query.filter_by(username=other_username).first()
    if not item or not other:
        return _error("الإعلان أو المستخدم غير موجود.", 404)
    if user.id == other.id or not ((user.id == item.user_id and other.id != item.user_id) or
                                  (user.id != item.user_id and other.id == item.user_id)):
        return _error("هذه المحادثة غير مرتبطة بصاحب الإعلان.", 403)
    if _guard_haraj():
        return _error("غير مسموح.", 403)
    if request.method == "POST":
        content = str((request.get_json(silent=True) or {}).get("content", "")).strip()
        if not content or len(content) > 2000:
            return _error("الرسالة يجب أن تكون بين حرف واحد و2000 حرف.")
        row = HarajMessage(listing_id=item.id, sender_id=user.id, receiver_id=other.id, content=content)
        db.session.add(row)
        db.session.add(Notification(user_id=other.id, actor_id=user.id, action="haraj_message",
                                    listing_id=item.id, extra_text=f"رسالة بخصوص «{item.title[:60]}»"))
        db.session.commit()
    rows = HarajMessage.query.filter_by(listing_id=item.id).filter(or_(
        (HarajMessage.sender_id == user.id) & (HarajMessage.receiver_id == other.id),
        (HarajMessage.sender_id == other.id) & (HarajMessage.receiver_id == user.id),
    )).order_by(HarajMessage.created_at.asc()).limit(200).all()
    HarajMessage.query.filter_by(listing_id=item.id, sender_id=other.id, receiver_id=user.id, is_read=False).update(
        {"is_read": True}, synchronize_session=False)
    db.session.commit()
    return jsonify({"listing": {"publicId": item.public_id, "title": item.title},
                    "otherUser": {"username": other.username, "name": other.name},
                    "messages": [{"id": row.id, "content": row.content, "senderId": row.sender_id,
                                  "receiverId": row.receiver_id, "isRead": bool(row.is_read),
                                  "createdAt": row.created_at.isoformat() + "Z"} for row in rows]})
