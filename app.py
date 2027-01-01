import os
import json
from functools import wraps
from werkzeug.security import generate_password_hash, check_password_hash
from google.oauth2 import service_account
from googleapiclient.discovery import build

from flask import (
    Flask, request, abort, redirect, url_for,
    session, jsonify, render_template,
)

from models import db, Member, Reading, PointTransaction, Reward, Redemption, LibraryArticle, RecommendedBook, tw_now
from parser import parse_chat_export, compute_content_hash

# ── Flask 初始化 ──────────────────────────────────────────────
app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET_KEY"]

database_url = os.environ["DATABASE_URL"]
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)
# 2026-11-24：新版 SQLAlchemy 的 postgresql:// 預設改用 psycopg 3，我們裝的是 psycopg2-binary → 明確指定
if database_url.startswith("postgresql://"):
    database_url = database_url.replace("postgresql://", "postgresql+psycopg2://", 1)
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

db.init_app(app)


@app.cli.command("init-db")
def init_db():
    """建立資料表（部署後首次執行）。"""
    with app.app_context():
        db.create_all()
        print("資料表建立完成。")


with app.app_context():
    db.create_all()
    # create_all 不會幫既有資料表加欄位，新欄位在這裡補（Postgres / SQLite 都試一下，已存在就略過）
    try:
        db.session.execute(db.text("ALTER TABLE members ADD COLUMN IF NOT EXISTS name_self_edited BOOLEAN DEFAULT FALSE"))
        db.session.commit()
    except Exception:
        db.session.rollback()
        try:
            db.session.execute(db.text("ALTER TABLE members ADD COLUMN name_self_edited BOOLEAN DEFAULT 0"))
            db.session.commit()
        except Exception:
            db.session.rollback()
    try:
        db.session.execute(db.text("ALTER TABLE rewards ADD COLUMN IF NOT EXISTS pinned_at TIMESTAMP WITH TIME ZONE"))
        db.session.commit()
    except Exception:
        db.session.rollback()
        try:
            db.session.execute(db.text("ALTER TABLE rewards ADD COLUMN pinned_at TIMESTAMP"))
            db.session.commit()
        except Exception:
            db.session.rollback()


def _reward_order():
    """獎品排序：置頂的在最前（越晚置頂越前面），其餘照所需點數。"""
    return (Reward.pinned_at.is_(None), Reward.pinned_at.desc(), Reward.points_required)


# ── 管理員驗證（admin authentication / 管理員驗證）────────────────
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
SHEETS_ID = "1a3OiKsBxSJt-YXkvNcnoTfP39ySL1aCG8Wk6Xh3dSGY"

def get_drive_service():
    sa_json = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    scopes = [
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/spreadsheets",   # 會員自改名字要回寫名單，讀寫都要
    ]
    if sa_json:
        info = json.loads(sa_json)
        creds = service_account.Credentials.from_service_account_info(info, scopes=scopes)
    else:
        creds = service_account.Credentials.from_service_account_file(
            os.path.expanduser("~/Downloads/monya-492013-4490bf83f33c.json"), scopes=scopes
        )
    return creds


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("admin_authenticated"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "未登入"}), 401
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return decorated


@app.route("/admin/login", methods=["GET"])
def admin_login():
    error = request.args.get("error")
    return render_template("admin_login.html", error=error)


@app.route("/admin/login", methods=["POST"])
def admin_login_post():
    pwd = request.form.get("password", "")
    if pwd == ADMIN_PASSWORD and ADMIN_PASSWORD:
        session["admin_authenticated"] = True
        return redirect(url_for("admin_panel"))
    return redirect(url_for("admin_login") + "?error=1")


@app.route("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


# ── 管理員頁面 ────────────────────────────────────────────────
@app.route("/admin")
@admin_required
def admin_panel():
    return render_template("admin.html")


# ── 聊天記錄匯入 ───────────────────────────────────────────────────
def import_records(records: list) -> dict:
    """逐筆去重後插入，不自動給點數（點數由 LINE Bot 手動發放）。"""
    inserted = 0
    skipped_duplicate = 0

    for rec in records:
        h = compute_content_hash(rec)

        if Reading.query.filter_by(content_hash=h).first():
            skipped_duplicate += 1
            continue

        member_number = rec.get("member_number")
        member = None
        if member_number is not None:
            member = Member.query.filter_by(member_number=member_number).first()
            if member is None:
                member = Member(
                    member_number=member_number,
                    display_name=rec.get("sender_name", ""),
                )
                db.session.add(member)
                db.session.flush()
            elif rec.get("sender_name") and member.display_name != rec["sender_name"]:
                member.display_name = rec["sender_name"]

        reading = Reading(
            sent_at=rec.get("sent_at"),
            month=rec["month"],
            book_title=rec.get("book_title", ""),
            content=rec.get("content", ""),
            sender_name=rec.get("sender_name", ""),
            member_number=member_number,
            member_id=member.id if member else None,
            content_hash=h,
        )
        db.session.add(reading)
        inserted += 1

    db.session.commit()
    return {
        "total_parsed": len(records),
        "inserted": inserted,
        "skipped_duplicate": skipped_duplicate,
    }


@app.route("/api/admin/import", methods=["POST"])
@admin_required
def api_admin_import():
    if "file" not in request.files:
        return jsonify({"error": "請上傳檔案"}), 400

    f = request.files["file"]
    if not f.filename.lower().endswith(".txt"):
        return jsonify({"error": "請上傳 .txt 格式的 LINE 聊天記錄"}), 400

    # raw file not persisted — 只在記憶體處理
    text = f.read().decode("utf-8", errors="replace")
    records = parse_chat_export(text)
    result = import_records(records)
    return jsonify(result)


# ── 搜尋 API（Keyword search across reading records）─────────────
@app.route("/api/search")
def api_search():
    q = request.args.get("q", "").strip()
    month = request.args.get("month", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    per_page = 20

    query = Reading.query

    if month:
        query = query.filter(Reading.month == month)

    if q:
        like = f"%{q}%"
        query = query.filter(
            db.or_(
                Reading.book_title.ilike(like),
                Reading.content.ilike(like),
            )
        )

    total = query.count()
    readings = (
        query.order_by(Reading.sent_at.desc().nullslast(), Reading.created_at.desc())
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    return jsonify({
        "total": total,
        "page": page,
        "results": [r.to_dict() for r in readings],
    })


# ── 成員點數 API（Member point balance query）────────────────────
@app.route("/api/member/<int:member_number>/points")
def api_member_points(member_number: int):
    # 只允許本人查詢
    if session.get("member_number") != member_number:
        return jsonify({"error": "請先登入"}), 401
    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    txs = (
        PointTransaction.query
        .filter_by(member_id=member.id)
        .order_by(PointTransaction.created_at.desc())
        .limit(50)
        .all()
    )
    redemptions = (
        Redemption.query
        .filter_by(member_id=member.id)
        .order_by(Redemption.created_at.desc())
        .limit(20)
        .all()
    )

    return jsonify({
        "member_number": member.member_number,
        "display_name": member.display_name,
        "points": member.points,
        "transactions": [t.to_dict() for t in txs],
        "redemptions": [r.to_dict() for r in redemptions],
    })


# ── 獎品 API（list available rewards）────────────────────────────
@app.route("/api/rewards")
def api_rewards():
    rewards = (
        Reward.query
        .filter_by(is_active=True)
        .order_by(*_reward_order())
        .all()
    )
    return jsonify([r.to_dict() for r in rewards])


# ── 兌換 API（self-service redemption）───────────────────────────
@app.route("/api/redeem/<int:reward_id>", methods=["POST"])
def api_redeem(reward_id: int):
    data = request.get_json(force=True) or {}
    member_number = data.get("member_number")
    if member_number is None:
        return jsonify({"error": "請提供 member_number"}), 400
    if session.get("member_number") != int(member_number):
        return jsonify({"error": "請先登入"}), 401

    member = Member.query.filter_by(member_number=int(member_number)).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    # SELECT ... FOR UPDATE 防止 race condition on last unit
    reward = (
        db.session.query(Reward)
        .filter_by(id=reward_id)
        .with_for_update()
        .first()
    )
    if not reward:
        abort(404)

    if not reward.is_active:
        return jsonify({"error": "此獎品已下架"}), 400

    if reward.stock >= 0 and reward.remaining <= 0:
        return jsonify({"error": "此獎品已兌換完畢"}), 400

    if member.points < reward.points_required:
        return jsonify({
            "error": f"點數不足（需要 {reward.points_required} 點，目前 {member.points} 點）"
        }), 400

    tx = PointTransaction(
        member_id=member.id,
        delta=-reward.points_required,
        reason=f"兌換《{reward.name}》",
    )
    db.session.add(tx)

    redemption = Redemption(
        member_id=member.id,
        reward_id=reward.id,
        points_used=reward.points_required,
        redemption_url=reward.redemption_url or "",
    )
    db.session.add(redemption)
    db.session.commit()

    return jsonify({
        "ok": True,
        "message": "兌換成功！",
        "redemption_url": reward.redemption_url or "",
    })


# ── 管理員 API ────────────────────────────────────────────────
@app.route("/api/admin/users")
@admin_required
def api_admin_users():
    members = Member.query.order_by(Member.member_number).all()
    return jsonify([m.to_dict() for m in members])


@app.route("/api/admin/point", methods=["POST"])
@admin_required
def api_admin_point():
    data = request.get_json(force=True) or {}
    member_number = data.get("member_number")
    delta = data.get("delta")
    note = data.get("note", "")

    if member_number is None or delta is None:
        return jsonify({"error": "缺少 member_number 或 delta"}), 400
    try:
        delta = int(delta)
    except (ValueError, TypeError):
        return jsonify({"error": "delta 必須為整數"}), 400
    if delta == 0:
        return jsonify({"error": "delta 不可為 0"}), 400

    member = Member.query.filter_by(member_number=int(member_number)).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    tx = PointTransaction(
        member_id=member.id,
        delta=delta,
        reason="管理員手動調整",
        admin_note=note,
    )
    db.session.add(tx)
    db.session.commit()
    return jsonify({"ok": True, "new_points": member.points})


@app.route("/api/admin/rewards", methods=["GET"])
@admin_required
def api_admin_rewards_list():
    rewards = Reward.query.order_by(*_reward_order()).all()
    return jsonify([r.to_dict() for r in rewards])


@app.route("/api/admin/rewards", methods=["POST"])
@admin_required
def api_admin_reward_create():
    data = request.get_json(force=True) or {}
    name = data.get("name", "").strip()
    pts = data.get("points_required")
    if not name:
        return jsonify({"error": "請填寫獎品名稱"}), 400
    try:
        pts = int(pts)
    except (ValueError, TypeError):
        return jsonify({"error": "points_required 必須為正整數"}), 400
    if pts <= 0:
        return jsonify({"error": "points_required 必須為正整數"}), 400

    reward = Reward(
        name=name,
        description=data.get("description", ""),
        points_required=pts,
        stock=int(data.get("stock", -1)),
        is_active=bool(data.get("is_active", True)),
        redemption_url=data.get("redemption_url", ""),
    )
    db.session.add(reward)
    db.session.commit()
    return jsonify(reward.to_dict())


@app.route("/api/admin/rewards/<int:reward_id>", methods=["PATCH"])
@admin_required
def api_admin_reward_update(reward_id: int):
    reward = db.session.get(Reward, reward_id)
    if not reward:
        abort(404)
    data = request.get_json(force=True) or {}
    if "name" in data:
        reward.name = data["name"]
    if "description" in data:
        reward.description = data["description"]
    if "points_required" in data:
        pts = int(data["points_required"])
        if pts <= 0:
            return jsonify({"error": "points_required 必須為正整數"}), 400
        reward.points_required = pts
    if "stock" in data:
        reward.stock = int(data["stock"])
    if "is_active" in data:
        reward.is_active = bool(data["is_active"])
    if "redemption_url" in data:
        reward.redemption_url = data["redemption_url"]
    if "pinned" in data:
        reward.pinned_at = tw_now() if data["pinned"] else None
    db.session.commit()
    return jsonify(reward.to_dict())


@app.route("/api/admin/rewards/<int:reward_id>", methods=["DELETE"])
@admin_required
def api_admin_reward_delete(reward_id: int):
    """後台：刪除獎品。有兌換記錄的預設擋下來，要帶 force 才連兌換記錄一起刪。"""
    reward = db.session.get(Reward, reward_id)
    if not reward:
        return jsonify({"error": "找不到此獎品"}), 404
    rd_count = reward.redemptions.count()
    data = request.get_json(silent=True) or {}
    if rd_count and not data.get("force"):
        return jsonify({
            "error": "此獎品有兌換記錄",
            "need_confirm": True,
            "name": reward.name,
            "redemptions": rd_count,
        }), 409
    if rd_count:
        Redemption.query.filter_by(reward_id=reward.id).delete()
    db.session.delete(reward)
    db.session.commit()
    return jsonify({"ok": True})


@app.route("/api/admin/redemptions")
@admin_required
def api_admin_redemptions():
    redemptions = (
        Redemption.query
        .order_by(Redemption.created_at.desc())
        .limit(100)
        .all()
    )
    return jsonify([r.to_dict() for r in redemptions])


@app.route("/api/admin/batch-point", methods=["POST"])
@admin_required
def api_admin_batch_point():
    """批次加點：給指定 M 編號名單加點。"""
    data = request.get_json(force=True) or {}
    raw = data.get("member_numbers", "")
    delta = data.get("delta")
    note = data.get("note", "")
    try:
        delta = int(delta)
    except (ValueError, TypeError):
        return jsonify({"error": "delta 必須為整數"}), 400
    if delta == 0:
        return jsonify({"error": "delta 不可為 0"}), 400

    # 解析 M 編號（逗號、空白、換行分隔）
    import re as _re
    mnos = [int(x) for x in _re.split(r"[\s,，]+", str(raw).strip()) if x.strip().isdigit()]
    if not mnos:
        return jsonify({"error": "請輸入至少一個 M 編號"}), 400

    ok, missing = [], []
    for mno in mnos:
        member = Member.query.filter_by(member_number=mno).first()
        if not member:
            missing.append(mno)
            continue
        db.session.add(PointTransaction(member_id=member.id, delta=delta, reason=note or "批次加點"))
        ok.append(mno)
    db.session.commit()
    return jsonify({"ok": True, "success": len(ok), "missing": missing})


@app.route("/api/bot/award-point", methods=["POST"])
def api_bot_award_point():
    """LINE Bot 呼叫：幫指定 M 編號加點（用 API Secret 驗證）。"""
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    auth = request.headers.get("X-Bot-Secret", "")
    if auth != secret:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(force=True) or {}
    member_number = data.get("member_number")
    delta = data.get("delta", 1)
    reason = data.get("reason", "LINE Bot 活動")

    if member_number is None:
        return jsonify({"error": "缺少 member_number"}), 400
    try:
        delta = int(delta)
        member_number = int(member_number)
    except (ValueError, TypeError):
        return jsonify({"error": "參數格式錯誤"}), 400

    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    tx = PointTransaction(member_id=member.id, delta=delta, reason=reason)
    db.session.add(tx)
    db.session.commit()
    return jsonify({"ok": True, "member_number": member_number, "new_points": member.points})


@app.route("/api/bot/ensure-member", methods=["POST"])
def api_bot_ensure_member():
    """LINE Bot 呼叫：確保 Member 記錄存在（審核通過時建立，讓客人能去網站註冊）。"""
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    auth = request.headers.get("X-Bot-Secret", "")
    if auth != secret:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(force=True) or {}
    member_number = data.get("member_number")
    display_name = data.get("display_name", "")
    try:
        member_number = int(member_number)
    except (ValueError, TypeError):
        return jsonify({"error": "參數格式錯誤"}), 400

    member = Member.query.filter_by(member_number=member_number).first()
    if member:
        return jsonify({"ok": True, "created": False, "member_number": member_number})

    member = Member(member_number=member_number, display_name=display_name)
    db.session.add(member)
    db.session.commit()
    return jsonify({"ok": True, "created": True, "member_number": member_number})


@app.route("/api/bot/member-points", methods=["GET"])
def api_bot_member_points():
    """LINE Bot 呼叫：查詢 M 編號的點數（用 API Secret 驗證）。"""
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    auth = request.headers.get("X-Bot-Secret", "")
    if auth != secret:
        return jsonify({"error": "unauthorized"}), 401

    try:
        member_number = int(request.args.get("member_number", 0))
    except (ValueError, TypeError):
        return jsonify({"error": "參數格式錯誤"}), 400

    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    return jsonify({"member_number": member_number, "display_name": member.display_name, "points": member.points})


@app.route("/api/bot/member-by-gmail", methods=["GET"])
def api_bot_member_by_gmail():
    """LINE Bot 呼叫：用會員留的 Gmail 查 M 編號（大V 2026-11-24：綁定 LINE 時自動送點）。
    只回 M 編號；一個 Gmail 對到好幾位（兄弟姊妹）就全部列出，由 bot 決定。"""
    import hmac
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    if not hmac.compare_digest(request.headers.get("X-Bot-Secret", ""), secret):
        return jsonify({"error": "unauthorized"}), 401
    gmail = (request.args.get("gmail") or "").strip().lower()
    if "@" not in gmail:
        return jsonify({"error": "參數格式錯誤"}), 400
    rows = Member.query.filter(db.func.lower(db.func.trim(Member.gmail)) == gmail).all()
    return jsonify({"member_numbers": sorted(m.member_number for m in rows)})


@app.route("/api/bot/reset-password", methods=["POST"])
def api_bot_reset_password():
    """LINE Bot 呼叫：清除指定 M 編號的密碼，讓會員重新到網站設定（用 API Secret 驗證）。"""
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    auth = request.headers.get("X-Bot-Secret", "")
    if auth != secret:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(force=True) or {}
    try:
        member_number = int(data.get("member_number"))
    except (ValueError, TypeError):
        return jsonify({"error": "參數格式錯誤"}), 400

    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    member.password_hash = None
    db.session.commit()
    return jsonify({"ok": True, "member_number": member_number})


@app.route("/api/admin/member/<int:member_number>/reset-password", methods=["POST"])
@admin_required
def api_admin_reset_password(member_number):
    """後台：清除會員密碼，讓會員重新到網站設定。"""
    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404
    member.password_hash = None
    db.session.commit()
    return jsonify({"ok": True, "member_number": member_number})


@app.route("/api/admin/all-point", methods=["POST"])
@admin_required
def api_admin_all_point():
    """全體加點：給所有成員加點。"""
    data = request.get_json(force=True) or {}
    delta = data.get("delta")
    note = data.get("note", "")
    try:
        delta = int(delta)
    except (ValueError, TypeError):
        return jsonify({"error": "delta 必須為整數"}), 400
    if delta == 0:
        return jsonify({"error": "delta 不可為 0"}), 400

    members = Member.query.all()
    for member in members:
        db.session.add(PointTransaction(member_id=member.id, delta=delta, reason=note or "全體加點"))
    db.session.commit()
    return jsonify({"ok": True, "count": len(members)})


@app.route("/api/admin/member/create", methods=["POST"])
@admin_required
def api_admin_member_create():
    data = request.get_json(force=True) or {}
    mno = data.get("member_number")
    name = str(data.get("display_name") or "").strip()
    if not mno or int(mno) <= 0:
        return jsonify({"error": "請填有效的 M 編號"}), 400
    mno = int(mno)
    existing = Member.query.filter_by(member_number=mno).first()
    if existing:
        return jsonify({"ok": True, "already_exists": True, "display_name": existing.display_name})
    member = Member(member_number=mno, display_name=name)
    db.session.add(member)
    db.session.commit()
    return jsonify({"ok": True, "already_exists": False, "display_name": name})


@app.route("/api/admin/member/<int:member_number>/delete", methods=["POST"])
@admin_required
def api_admin_member_delete(member_number):
    """後台：刪除會員。有點數或兌換記錄的預設擋下來，要帶 force 才真的刪。
    刪掉就找不回來了，點數歷史也會一起消失，所以預設先問清楚。"""
    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404

    tx_count = PointTransaction.query.filter_by(member_id=member.id).count()
    rd_count = Redemption.query.filter_by(member_id=member.id).count()
    reading_count = Reading.query.filter_by(member_id=member.id).count()

    data = request.get_json(silent=True) or {}
    if (tx_count or rd_count) and not data.get("force"):
        return jsonify({
            "error": "此會員有點數或兌換記錄",
            "need_confirm": True,
            "member_number": member_number,
            "display_name": member.display_name or "",
            "points": member.points,
            "transactions": tx_count,
            "redemptions": rd_count,
            "readings": reading_count,
        }), 409

    # 共讀記錄留著（是社群的共同回憶），只解掉跟這個會員的關聯
    Reading.query.filter_by(member_id=member.id).update({"member_id": None})
    PointTransaction.query.filter_by(member_id=member.id).delete()
    Redemption.query.filter_by(member_id=member.id).delete()
    db.session.delete(member)
    db.session.commit()
    return jsonify({"ok": True, "member_number": member_number,
                    "deleted": {"transactions": tx_count, "redemptions": rd_count},
                    "readings_kept": reading_count})


@app.route("/api/admin/sync-members", methods=["POST"])
@admin_required
def api_admin_sync_members():
    """從 Google Sheets 同步成員名單（欄A=顯示名稱, 欄B=M編號）。"""
    try:
        creds = get_drive_service()
        sheets = build("sheets", "v4", credentials=creds)
        result = sheets.spreadsheets().values().get(
            spreadsheetId=SHEETS_ID,
            range="工作表1!A2:B",  # 跳過標題列
        ).execute()
        rows = result.get("values", [])
    except Exception as e:
        return jsonify({"error": f"讀取 Google Sheets 失敗：{e}"}), 500

    created = 0
    updated = 0
    skipped = 0

    for row in rows:
        if len(row) < 2:
            continue
        display_name = str(row[0]).strip()
        try:
            mno = int(str(row[1]).strip())
        except ValueError:
            continue
        if not display_name or mno <= 0:
            continue

        member = Member.query.filter_by(member_number=mno).first()
        if member is None:
            member = Member(member_number=mno, display_name=display_name)
            db.session.add(member)
            created += 1
        elif member.display_name != display_name:
            if member.name_self_edited:
                skipped += 1   # 會員在網站自己改過名字，以會員為準（名單那邊改名時也已回寫）
            else:
                member.display_name = display_name
                updated += 1
        else:
            skipped += 1

    db.session.commit()
    return jsonify({"ok": True, "created": created, "updated": updated, "skipped": skipped})


@app.route("/api/admin/member/<int:member_number>/gmail", methods=["POST"])
@admin_required
def api_admin_update_gmail(member_number: int):
    """後台修改指定成員的 Gmail。"""
    data = request.get_json(force=True) or {}
    gmail = data.get("gmail", "").strip()
    if gmail and "@" not in gmail:
        return jsonify({"error": "Gmail 格式不正確"}), 400
    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404
    member.gmail = gmail or None
    db.session.commit()
    return jsonify({"ok": True, "gmail": member.gmail or ""})


@app.route("/api/admin/member/<int:member_number>/transactions", methods=["GET"])
@admin_required
def api_admin_member_transactions(member_number: int):
    """後台查詢指定成員的點數明細。"""
    member = Member.query.filter_by(member_number=member_number).first()
    if not member:
        return jsonify({"error": "找不到此 M 編號"}), 404
    txs = (PointTransaction.query
           .filter_by(member_id=member.id)
           .order_by(PointTransaction.created_at.desc())
           .limit(100)
           .all())
    return jsonify([{
        "id": t.id,
        "delta": t.delta,
        "reason": t.reason,
        "admin_note": t.admin_note or "",
        "created_at": t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
    } for t in txs])


@app.route("/api/admin/redemptions/<int:redemption_id>/fulfill", methods=["POST"])
@admin_required
def api_admin_fulfill(redemption_id: int):
    redemption = db.session.get(Redemption, redemption_id)
    if not redemption:
        abort(404)
    redemption.fulfilled = True   # 冪等：已 fulfilled 也直接設定
    db.session.commit()
    return jsonify({"ok": True})


# ── 共讀抽獎 ───────────────────────────────────────────────────
@app.route("/api/admin/monthly-participants")
@admin_required
def api_admin_monthly_participants():
    """回傳指定月份有發共讀的成員清單（去重）。"""
    import random
    month = request.args.get("month", "")
    if not month:
        return jsonify({"error": "缺少 month 參數"}), 400

    rows = (
        db.session.query(Member.member_number, Member.display_name)
        .join(Reading, Reading.member_id == Member.id)
        .filter(Reading.month == month)
        .distinct()
        .order_by(Member.member_number)
        .all()
    )
    participants = [{"member_number": r.member_number, "display_name": r.display_name or ""} for r in rows]
    return jsonify({"month": month, "participants": participants, "count": len(participants)})


@app.route("/api/admin/monthly-draw", methods=["POST"])
@admin_required
def api_admin_monthly_draw():
    """從指定月份的共讀名單中隨機抽出 1–3 位得獎者（不重複）。"""
    import random
    data = request.get_json(force=True) or {}
    month = str(data.get("month", ""))
    count = min(max(int(data.get("count", 1)), 1), 3)
    if not month:
        return jsonify({"error": "缺少 month"}), 400

    rows = (
        db.session.query(Member.member_number, Member.display_name)
        .join(Reading, Reading.member_id == Member.id)
        .filter(Reading.month == month)
        .distinct()
        .all()
    )
    if not rows:
        return jsonify({"error": f"{month}月沒有共讀紀錄"}), 404

    winners = random.sample(rows, min(count, len(rows)))
    return jsonify({
        "month": month,
        "winners": [{"member_number": w.member_number, "display_name": w.display_name or ""} for w in winners],
        "pool_size": len(rows),
    })


@app.route("/api/admin/clear-reading-points", methods=["POST"])
@admin_required
def api_admin_clear_reading_points():
    """一次性清除所有因匯入共讀記錄而自動發放的點數（reason 格式：X月共讀）。"""
    txs = PointTransaction.query.filter(
        PointTransaction.reason.like("%月共讀")
    ).all()
    count = len(txs)
    for tx in txs:
        db.session.delete(tx)
    db.session.commit()
    return jsonify({"ok": True, "deleted": count})


# ── 網頁路由 ──────────────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")


# ── 申請蒙芽雲端的分享連結（2027-01-01）──────────────────────────
# monya.bigv.com.tw/cloud：貼到 LINE 的預覽顯示蒙芽標題和圖；手機點了跳到官方帳號聊天室，
# 輸入框預填「我要申請雲端」（客人按傳送）。LINE 連結格式：/R/oaMessage/%40帳號/?文字（不能加 text=）。
@app.route("/cloud")
def apply_cloud_page():
    from urllib.parse import quote
    from flask import make_response
    oa_id = "@" + os.environ.get("LINE_OA_ID", "@monya").lstrip("@")
    # 信件連結會帶 ?o=訂單編號（14 碼數字）：帶進預填訊息，機器人直接查單，客人不用打姓名電話
    import re as _re
    order_no = (request.args.get("o") or "").strip()
    msg = "我要申請雲端" + (f" {order_no}" if _re.fullmatch(r"\d{14}", order_no) else "")
    link = f"https://line.me/R/oaMessage/{quote(oa_id, safe='')}/?{quote(msg, safe='')}"
    cover = url_for("static", filename="apply_cloud_cover.jpg", _external=True, _scheme="https")
    html = f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>申請蒙芽雲端教材</title>
<meta property="og:title" content="申請蒙芽雲端教材">
<meta property="og:description" content="康軒學習雜誌訂戶專屬。點一下，在 LINE 按傳送就開始申請。">
<meta property="og:image" content="{cover}">
<meta property="og:image:width" content="1200"><meta property="og:image:height" content="630">
<meta property="og:type" content="website"><meta property="og:site_name" content="蒙芽">
<meta name="robots" content="noindex">
<style>body{{margin:0;background:#FFF7E8;color:#3B2A1F;font-family:-apple-system,"PingFang TC","Noto Sans TC",sans-serif;line-height:1.7}}
.w{{max-width:440px;margin:0 auto;padding:28px 20px}}img{{width:100%;border-radius:16px;display:block}}
h1{{font-size:24px;margin:22px 0 8px}}p{{margin:8px 0;color:#6B5A4E}}
a.b{{display:block;margin:20px 0 14px;padding:16px;border-radius:16px;background:#3B2A1F;color:#FFF7E8;text-align:center;font-size:18px;font-weight:700;text-decoration:none}}
.pc{{border:1px solid #E8DCC6;border-radius:16px;padding:14px 16px;background:#fff}}b{{color:#3B2A1F}}</style></head>
<body><div class="w"><img src="{cover}" alt="申請蒙芽雲端教材" width="1200" height="630">
<h1>申請蒙芽雲端教材</h1>
<p>按下面的按鈕會開啟蒙芽 LINE，輸入框已經填好「我要申請雲端」，按傳送就開始。</p>
<a class="b" href="{link}">開啟 LINE 申請</a>
<div class="pc"><p>用電腦開的話，請用手機 LINE 加好友 <b>{oa_id}</b>，輸入 <b>我要申請雲端</b>。</p></div>
</div><script>if(/iPhone|iPad|Android/i.test(navigator.userAgent)){{location.replace({json.dumps(link)});}}</script></body></html>"""
    resp = make_response(html)
    resp.headers["Cache-Control"] = "public, max-age=600"
    return resp


@app.route("/member")
def member_page():
    mno = session.get("member_number")
    if not mno:
        return redirect(url_for("member_login"))
    member = Member.query.filter_by(member_number=mno).first()
    if not member:
        session.pop("member_number", None)
        return redirect(url_for("member_login"))
    return render_template("member.html", member=member)


@app.route("/member/login", methods=["GET", "POST"])
def member_login():
    error = None
    if request.method == "POST":
        try:
            mno = int(request.form.get("member_number", 0))
        except ValueError:
            mno = 0
        pwd = request.form.get("password", "")
        member = Member.query.filter_by(member_number=mno).first()
        if member and member.password_hash and check_password_hash(member.password_hash, pwd):
            session["member_number"] = mno
            return redirect(url_for("member_page"))
        error = "M 編號或密碼錯誤"
    return render_template("member_login.html", error=error)


@app.route("/member/register", methods=["GET", "POST"])
def member_register():
    error = None
    if request.method == "POST":
        try:
            mno = int(request.form.get("member_number", 0))
        except ValueError:
            mno = 0
        pwd = request.form.get("password", "")
        pwd2 = request.form.get("password2", "")
        if not mno or mno <= 0:
            error = "請輸入有效的 M 編號"
        elif len(pwd) < 4:
            error = "密碼至少 4 個字"
        elif pwd != pwd2:
            error = "兩次密碼不一致"
        else:
            member = Member.query.filter_by(member_number=mno).first()
            if not member:
                error = "找不到此 M 編號，請確認後再試"
            elif member.password_hash:
                error = "此 M 編號已設定過密碼，請直接登入"
            else:
                member.password_hash = generate_password_hash(pwd)
                gmail = request.form.get("gmail", "").strip()
                if gmail:
                    member.gmail = gmail
                db.session.commit()
                session["member_number"] = mno
                return redirect(url_for("member_page"))
    return render_template("member_register.html", error=error)


@app.route("/api/member/gmail", methods=["POST"])
def api_member_update_gmail():
    mno = session.get("member_number")
    if not mno:
        return jsonify({"error": "請先登入"}), 401
    data = request.get_json(force=True) or {}
    gmail = data.get("gmail", "").strip()
    if gmail and "@" not in gmail:
        return jsonify({"error": "Gmail 格式不正確"}), 400
    member = Member.query.filter_by(member_number=mno).first()
    if not member:
        return jsonify({"error": "找不到成員"}), 404
    member.gmail = gmail or None
    db.session.commit()
    return jsonify({"ok": True, "gmail": member.gmail or ""})


def _writeback_member_name_to_sheet(member_number: int, new_name: str) -> bool:
    """把會員改的名字回寫到 Google Sheets 名單（欄A=名稱, 欄B=M編號），讓老師名單與 LINE bot 查名字一致。
    找不到列或沒權限就回 False，不影響網站端的更新。"""
    try:
        creds = get_drive_service()
        sheets = build("sheets", "v4", credentials=creds)
        rows = sheets.spreadsheets().values().get(
            spreadsheetId=SHEETS_ID, range="工作表1!A2:B").execute().get("values", [])
        for i, row in enumerate(rows, start=2):
            if len(row) >= 2 and str(row[1]).strip() == str(member_number):
                sheets.spreadsheets().values().update(
                    spreadsheetId=SHEETS_ID, range=f"工作表1!A{i}",
                    valueInputOption="RAW", body={"values": [[new_name]]}).execute()
                return True
    except Exception as e:
        app.logger.warning(f"名字回寫名單失敗 M{member_number}: {e}")
    return False


@app.route("/api/member/name", methods=["POST"])
def api_member_update_name():
    """會員自己改顯示名稱（1～20 字）。同步回寫 Google Sheets 名單，並標記自改過、後台同步不覆蓋。"""
    mno = session.get("member_number")
    if not mno:
        return jsonify({"error": "請先登入"}), 401
    data = request.get_json(force=True) or {}
    name = " ".join((data.get("name") or "").split())   # 去頭尾與重複空白
    if not name:
        return jsonify({"error": "名字不能空白"}), 400
    if len(name) > 20:
        return jsonify({"error": "名字最多 20 個字"}), 400
    member = Member.query.filter_by(member_number=mno).first()
    if not member:
        return jsonify({"error": "找不到成員"}), 404
    if name == (member.display_name or ""):
        return jsonify({"ok": True, "name": name, "unchanged": True})
    member.display_name = name
    member.name_self_edited = True
    db.session.commit()
    synced = _writeback_member_name_to_sheet(member.member_number, name)
    return jsonify({"ok": True, "name": name, "sheet_synced": synced})


@app.route("/member/logout")
def member_logout():
    session.pop("member_number", None)
    return redirect(url_for("member_login"))


# ── 蒙芽圖書館 ────────────────────────────────────────────────
@app.route("/library")
def library_page():
    return render_template("library.html")


def _parse_reward_issue(name: str):
    """從獎品名稱解析版本和期數，例：康軒初階版 497期 主題延伸 → (初階版, 497)"""
    import re as _re
    m = _re.search(r"(學前版|初階版|進階版)\s*(\d+)期?", name)
    if m:
        return m.group(1), int(m.group(2))
    return None, None


def _parse_query_issue(q: str):
    """
    解析搜尋詞中的版本/期數。
    '497' → (None, 497)
    '初階版497' or '初階版 497' → ('初階版', 497)
    其他 → (None, None)
    """
    import re as _re
    if q.isdigit():
        return None, int(q)
    m = _re.match(r"^(學前版|初階版|進階版)\s*(\d+)$", q)
    if m:
        return m.group(1), int(m.group(2))
    return None, None


def _monya_rewards_to_dict(reward, linked_articles=None):
    version, issue = _parse_reward_issue(reward.name)
    return {
        "id": reward.id,
        "name": reward.name,
        "description": reward.description or "",
        "points_required": reward.points_required,
        "version": version or "",
        "issue": issue,
        "linked_articles": linked_articles or [],
    }


@app.route("/api/library/search")
def api_library_search():
    import re as _re
    q = request.args.get("q", "").strip()
    version_filter = request.args.get("version", "").strip()
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    per_page = 30

    cat_filter = request.args.get("cat", "").strip()  # "monya" | "books" | ""

    if not q and not version_filter and not cat_filter:
        return jsonify({"kangxuan": [], "monya": [], "books": [], "total_kangxuan": 0, "total_monya": 0, "total_books": 0})

    # 解析期數輸入
    q_version, q_issue = _parse_query_issue(q)
    is_issue_search = q_issue is not None

    # ── 康軒搜尋 ──────────────────────────────────────────────────
    kq = LibraryArticle.query
    if version_filter:
        kq = kq.filter(LibraryArticle.version == version_filter)
    elif q_version:
        kq = kq.filter(LibraryArticle.version == q_version)

    if is_issue_search:
        kq = kq.filter(LibraryArticle.issue == q_issue)
    elif q:
        like = f"%{q}%"
        kq = kq.filter(db.or_(
            LibraryArticle.title.ilike(like),
            LibraryArticle.unit.ilike(like),
            LibraryArticle.keywords.ilike(like),
        ))

    total_k = kq.count()
    articles = (
        kq.order_by(LibraryArticle.version, LibraryArticle.issue)
        .offset((page - 1) * per_page)
        .limit(per_page)
        .all()
    )

    # 為每篇康軒文章附帶同期蒙芽教材
    def find_monya_for_issue(version, issue):
        candidates = Reward.query.filter(
            Reward.is_active == True,
            Reward.name.ilike(f"%{version}%{issue}期%"),
        ).all()
        return [{"id": r.id, "name": r.name, "description": r.description or "", "points_required": r.points_required} for r in candidates]

    kangxuan_results = []
    for a in articles:
        d = a.to_dict()
        d["monya_materials"] = find_monya_for_issue(a.version, a.issue)
        kangxuan_results.append(d)

    # ── 蒙芽教材搜尋 ──────────────────────────────────────────────
    monya_q = Reward.query.filter(Reward.is_active == True)
    if version_filter:
        monya_q = monya_q.filter(Reward.name.ilike(f"%{version_filter}%"))
    elif q_version:
        monya_q = monya_q.filter(Reward.name.ilike(f"%{q_version}%"))

    if is_issue_search:
        monya_q = monya_q.filter(Reward.name.ilike(f"%{q_issue}期%"))
    elif q:
        like = f"%{q}%"
        monya_q = monya_q.filter(db.or_(
            Reward.name.ilike(like),
            Reward.description.ilike(like),
        ))
    elif cat_filter != 'monya' and not version_filter:
        # 非蒙芽教材 tab 且沒有搜尋詞時不顯示蒙芽教材
        monya_q = monya_q.filter(False)

    total_m = monya_q.count()
    monya_rewards = monya_q.order_by(Reward.name).limit(per_page).all()

    # 為每個蒙芽教材附帶同期康軒文章
    monya_results = []
    for r in monya_rewards:
        rv, ri = _parse_reward_issue(r.name)
        linked = []
        if rv and ri:
            linked_arts = LibraryArticle.query.filter_by(version=rv, issue=ri).all()
            linked = [{"title": a.title, "unit": a.unit, "keywords": json.loads(a.keywords) if a.keywords else []} for a in linked_arts]
        monya_results.append(_monya_rewards_to_dict(r, linked))

    # ── 大V推薦書單搜尋 ───────────────────────────────────────────
    book_results = []
    total_books = 0
    if (q or cat_filter == 'books') and not is_issue_search:
        bq = RecommendedBook.query.filter(RecommendedBook.is_active == True)
        if q:
            like = f"%{q}%"
            bq = bq.filter(db.or_(
                RecommendedBook.book_name.ilike(like),
                RecommendedBook.topics.ilike(like),
                RecommendedBook.description.ilike(like),
            ))
        bq = bq.order_by(RecommendedBook.id.desc())
        total_books = bq.count()
        book_results = [b.to_dict() for b in bq.limit(10).all()]

    return jsonify({
        "kangxuan": kangxuan_results,
        "monya": monya_results,
        "books": book_results,
        "total_kangxuan": total_k,
        "total_monya": total_m,
        "total_books": total_books,
        "page": page,
    })


@app.route("/api/bot/library/sync", methods=["POST"])
def api_library_sync():
    """本機 sync_library.py 呼叫：批次新增/更新圖書館文章（用 API Secret 驗證）。"""
    secret = os.environ.get("BOT_API_SECRET", "")
    if not secret:
        return jsonify({"error": "未設定 BOT_API_SECRET"}), 500
    auth = request.headers.get("X-Bot-Secret", "")
    if auth != secret:
        return jsonify({"error": "unauthorized"}), 401

    data = request.get_json(force=True) or {}
    articles = data.get("articles", [])
    if not isinstance(articles, list):
        return jsonify({"error": "articles 必須為陣列"}), 400

    inserted = 0
    updated = 0
    for a in articles:
        version = str(a.get("version", "")).strip()
        issue = a.get("issue")
        title = str(a.get("title", "")).strip()
        if not version or not issue or not title:
            continue
        keywords = a.get("keywords", [])
        if isinstance(keywords, list):
            import json as _json
            keywords_json = _json.dumps(keywords, ensure_ascii=False)
        else:
            keywords_json = "[]"

        existing = LibraryArticle.query.filter_by(
            version=version, issue=int(issue), title=title
        ).first()
        if existing:
            existing.unit = a.get("unit", existing.unit) or ""
            existing.keywords = keywords_json
            updated += 1
        else:
            db.session.add(LibraryArticle(
                version=version,
                issue=int(issue),
                unit=a.get("unit", "") or "",
                title=title,
                keywords=keywords_json,
            ))
            inserted += 1

    db.session.commit()
    return jsonify({"ok": True, "inserted": inserted, "updated": updated})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port)
