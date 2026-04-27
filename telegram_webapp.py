import hashlib
import hmac
import json
import os
import random
from datetime import datetime
from urllib.parse import parse_qsl

from flask import jsonify, render_template, request

from config import BOT_TOKEN, BOT_USERNAME, HELP_USERNAME
from core import (
    ADMIN_ID,
    assign_redeem_code_atomic,
    bot,
    can_user_access_withdraw,
    create_user,
    db_execute,
    db_lastrowid,
    generate_code,
    generate_txn_id,
    get_redeem_code_by_id,
    get_redeem_gst_cut,
    get_redeem_min_withdraw,
    get_redeem_multiple_of,
    get_setting,
    get_user,
    get_withdrawal_tax_breakdown,
    is_admin,
    mark_user_active,
    update_user,
    withdraw_limit,
)


def _json_error(message, status=400):
    return jsonify({"ok": False, "error": message}), status


def verify_init_data(init_data: str):
    """Validate Telegram WebApp initData and return the decoded user dict."""
    init_data = (init_data or "").strip()
    dev_uid = request.args.get("uid") or request.headers.get("X-Dev-User-Id")
    if not init_data and os.environ.get("ALLOW_WEBAPP_DEV_LOGIN", "").lower() in {"1", "true", "yes", "on"} and dev_uid:
        return {"id": int(dev_uid), "first_name": "Dev User", "username": ""}

    if not init_data:
        return None

    pairs = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = pairs.pop("hash", None)
    if not received_hash or not BOT_TOKEN:
        return None

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated_hash, received_hash):
        return None

    try:
        return json.loads(pairs.get("user", "{}"))
    except Exception:
        return None


def web_user_required():
    init_data = request.headers.get("X-Telegram-Init-Data", "") or request.args.get("tgWebAppData", "")
    tg_user = verify_init_data(init_data)
    if not tg_user or not tg_user.get("id"):
        return None, _json_error("Open this page from the Telegram bot Web App button.", 401)

    user_id = int(tg_user["id"])
    username = tg_user.get("username") or ""
    first_name = tg_user.get("first_name") or "User"
    create_user(user_id, username, first_name, 0)
    update_user(user_id, username=username, first_name=first_name)
    mark_user_active(user_id)
    return get_user(user_id), None


def register_telegram_webapp(app):
    @app.route("/")
    @app.route("/app")
    def telegram_web_app_home():
        return render_template(
            "telegram_webapp.html",
            bot_username=BOT_USERNAME,
            help_username=HELP_USERNAME,
        )

    @app.route("/api/webapp/me")
    def webapp_me():
        user, err = web_user_required()
        if err:
            return err
        referral_link = f"https://t.me/{BOT_USERNAME}?start={user['user_id']}"
        pending_withdrawals = db_execute(
            "SELECT COUNT(*) as c FROM withdrawals WHERE user_id=? AND status='pending'",
            (user["user_id"],), fetchone=True
        ) or {"c": 0}
        total_refs = int(user["referral_count"] or 0)
        return jsonify({
            "ok": True,
            "user": {
                "id": user["user_id"],
                "name": user["first_name"],
                "username": user["username"],
                "balance": float(user["balance"] or 0),
                "bonus_balance": float(user["bonus_balance"] or 0),
                "total_earned": float(user["total_earned"] or 0),
                "total_withdrawn": float(user["total_withdrawn"] or 0),
                "referral_count": total_refs,
                "upi_id": user["upi_id"] or "",
                "banned": bool(user["banned"]),
                "is_admin": is_admin(user["user_id"]),
            },
            "settings": {
                "per_refer": get_setting("per_refer"),
                "min_withdraw": get_setting("min_withdraw"),
                "daily_bonus": get_setting("daily_bonus"),
                "withdraw_enabled": get_setting("withdraw_enabled"),
                "refer_enabled": get_setting("refer_enabled"),
            },
            "referral_link": referral_link,
            "pending_withdrawals": int(pending_withdrawals["c"] or 0),
        })

    @app.route("/api/webapp/daily-bonus", methods=["POST"])
    def webapp_daily_bonus():
        user, err = web_user_required()
        if err:
            return err
        if user["banned"]:
            return _json_error("Your account is banned.", 403)
        if not bool(get_setting("daily_bonus_enabled")):
            return _json_error("Daily bonus is disabled right now.")
        today = datetime.now().strftime("%Y-%m-%d")
        if (user["last_daily"] or "") == today:
            return _json_error("Already claimed today.")
        min_refs = int(get_setting("referral_min_activity_for_bonus") or 0)
        if int(user["referral_count"] or 0) < min_refs:
            return _json_error(f"Need at least {min_refs} referral(s) to claim daily bonus.")
        if bool(get_setting("random_daily_bonus_enabled")):
            bonus = round(random.uniform(float(get_setting("random_daily_bonus_min") or 0.5), float(get_setting("random_daily_bonus_max") or 2.0)), 2)
        else:
            bonus = float(get_setting("daily_bonus") or 0)
        update_user(
            user["user_id"],
            balance=float(user["balance"] or 0) + bonus,
            total_earned=float(user["total_earned"] or 0) + bonus,
            last_daily=today,
            bonus_balance=float(user["bonus_balance"] or 0) + bonus,
        )
        db_execute(
            "INSERT INTO bonus_history (user_id, amount, bonus_type, created_at) VALUES (?,?,?,?)",
            (user["user_id"], bonus, "daily_bonus", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        )
        return jsonify({"ok": True, "message": f"Daily bonus ₹{bonus} claimed!", "bonus": bonus})

    @app.route("/api/webapp/gift/claim", methods=["POST"])
    def webapp_claim_gift():
        user, err = web_user_required()
        if err:
            return err
        code = (request.json or {}).get("code", "").strip().upper()
        if not code:
            return _json_error("Enter a gift code.")
        gift = db_execute("SELECT * FROM gift_codes WHERE code=?", (code,), fetchone=True)
        if not gift or int(gift["is_active"] or 0) != 1:
            return _json_error("Invalid or inactive gift code.")
        already = db_execute("SELECT id FROM gift_claims WHERE code=? AND user_id=?", (code, user["user_id"]), fetchone=True)
        if already:
            return _json_error("You already claimed this code.")
        if int(gift["total_claims"] or 0) >= int(gift["max_claims"] or 1):
            return _json_error("This gift code is fully claimed.")
        amount = float(gift["amount"] or 0)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        update_user(user["user_id"], balance=float(user["balance"] or 0) + amount, total_earned=float(user["total_earned"] or 0) + amount)
        db_execute("INSERT INTO gift_claims (code, user_id, claimed_at) VALUES (?,?,?)", (code, user["user_id"], now))
        db_execute("UPDATE gift_codes SET total_claims=total_claims+1, claimed_by=?, claimed_at=? WHERE code=?", (user["user_id"], now, code))
        return jsonify({"ok": True, "message": f"Gift claimed: ₹{amount}", "amount": amount})

    @app.route("/api/webapp/gift/create", methods=["POST"])
    def webapp_create_gift():
        user, err = web_user_required()
        if err:
            return err
        data = request.json or {}
        try:
            amount = float(data.get("amount", 0))
            max_claims = max(1, int(data.get("max_claims", 1)))
        except Exception:
            return _json_error("Invalid gift amount.")
        min_gift = float(get_setting("min_gift_amount") or 3)
        max_gift = float(get_setting("max_gift_create") or 100)
        total_cost = amount * max_claims
        if amount < min_gift or total_cost > max_gift:
            return _json_error(f"Gift amount must be at least ₹{min_gift} and total max ₹{max_gift}.")
        if float(user["balance"] or 0) < total_cost:
            return _json_error("Insufficient balance.")
        code = "GIFT" + generate_code(8)
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        update_user(user["user_id"], balance=float(user["balance"] or 0) - total_cost)
        db_execute(
            "INSERT INTO gift_codes (code, amount, created_by, created_at, gift_type, max_claims, total_claims, is_active) VALUES (?,?,?,?,?,?,?,1)",
            (code, amount, user["user_id"], now, "user", max_claims, 0)
        )
        return jsonify({"ok": True, "message": "Gift code created.", "code": code, "total_cost": total_cost})

    @app.route("/api/webapp/withdraw/upi", methods=["POST"])
    def webapp_upi_withdraw():
        user, err = web_user_required()
        if err:
            return err
        if user["banned"]:
            return _json_error("Your account is banned.", 403)
        if not bool(get_setting("withdraw_enabled")):
            return _json_error("Withdrawals are disabled right now.")
        allowed_withdraw, reason = can_user_access_withdraw(user)
        if not allowed_withdraw:
            return _json_error(reason)
        allowed, reason = withdraw_limit.can_user_withdraw(user["user_id"])
        if not allowed:
            return _json_error(reason)
        data = request.json or {}
        upi_id = (data.get("upi_id") or user["upi_id"] or "").strip()
        try:
            amount = float(data.get("amount", 0))
        except Exception:
            return _json_error("Invalid amount.")
        min_w = float(get_setting("min_withdraw") or 5)
        max_w = float(get_setting("max_single_withdraw_amount") or get_setting("max_withdraw_per_day") or 100)
        if not upi_id or "@" not in upi_id:
            return _json_error("Enter a valid UPI ID.")
        if amount < min_w or amount > max_w:
            return _json_error(f"Amount must be between ₹{min_w:.0f} and ₹{max_w:.0f}.")
        tax = get_withdrawal_tax_breakdown(user, amount)
        total_debit = float(tax.get("total_debit", amount))
        if float(user["balance"] or 0) < total_debit:
            return _json_error(f"Insufficient balance. Need ₹{total_debit:.2f}.")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        txn = generate_txn_id()
        update_user(user["user_id"], balance=float(user["balance"] or 0) - total_debit, upi_id=upi_id)
        w_id = db_lastrowid(
            "INSERT INTO withdrawals (user_id, amount, upi_id, status, created_at, txn_id, method, gst_amount, net_amount) VALUES (?,?,?,?,?,?,?,?,?)",
            (user["user_id"], amount, upi_id, "pending", now, txn, "upi", float(tax.get("total_tax", 0)), amount)
        )
        try:
            bot.send_message(ADMIN_ID, f"🏧 New Web App withdrawal\nUser: {user['first_name']} ({user['user_id']})\nAmount: ₹{amount}\nUPI: {upi_id}\nID: #{w_id}")
        except Exception:
            pass
        return jsonify({"ok": True, "message": "Withdrawal submitted for admin approval.", "txn": txn})

    @app.route("/api/webapp/redeem/options")
    def webapp_redeem_options():
        user, err = web_user_required()
        if err:
            return err
        rows = db_execute(
            "SELECT id, platform, amount, gst_cut FROM redeem_codes WHERE is_active=1 AND assigned_to=0 ORDER BY amount ASC, platform ASC LIMIT 50",
            fetch=True
        ) or []
        return jsonify({
            "ok": True,
            "min": get_redeem_min_withdraw(),
            "multiple_of": get_redeem_multiple_of(),
            "default_fee": get_redeem_gst_cut(),
            "codes": [dict(r) for r in rows],
        })

    @app.route("/api/webapp/redeem/claim", methods=["POST"])
    def webapp_redeem_claim():
        user, err = web_user_required()
        if err:
            return err
        try:
            code_id = int((request.json or {}).get("code_id", 0))
        except Exception:
            return _json_error("Invalid code selection.")
        code_row = get_redeem_code_by_id(code_id)
        if not code_row or int(code_row["is_active"] or 0) != 1 or int(code_row["assigned_to"] or 0) != 0:
            return _json_error("This code is no longer available.")
        amount = float(code_row["amount"] or 0)
        fee = max(get_redeem_gst_cut(), float(code_row["gst_cut"] or 0))
        total = amount + fee
        if amount < get_redeem_min_withdraw() or int(amount) % get_redeem_multiple_of() != 0:
            return _json_error("This code does not match withdrawal rules.")
        if float(user["balance"] or 0) < total:
            return _json_error(f"Need ₹{total:.0f} balance.")
        assigned = assign_redeem_code_atomic(code_id, user["user_id"])
        if not assigned:
            return _json_error("This code was just taken. Choose another one.")
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        txn = generate_txn_id()
        update_user(user["user_id"], balance=float(user["balance"] or 0) - total, total_withdrawn=float(user["total_withdrawn"] or 0) + amount)
        db_lastrowid(
            "INSERT INTO withdrawals (user_id, amount, upi_id, status, created_at, processed_at, txn_id, method, redeem_code_id, redeem_product, gst_amount, net_amount, payout_code) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["user_id"], amount, assigned["platform"], "approved", now, now, txn, "redeem_code", code_id, assigned["platform"], fee, total, assigned["code"])
        )
        return jsonify({"ok": True, "message": "Redeem code assigned.", "brand": assigned["platform"], "code": assigned["code"], "txn": txn})

    @app.route("/api/webapp/tasks")
    def webapp_tasks():
        user, err = web_user_required()
        if err:
            return err
        rows = db_execute(
            "SELECT id, title, description, reward, task_type, task_url, required_action, image_url FROM tasks WHERE status='active' ORDER BY order_num ASC, id DESC LIMIT 50",
            fetch=True
        ) or []
        done = db_execute("SELECT task_id FROM task_completions WHERE user_id=?", (user["user_id"],), fetch=True) or []
        done_ids = {int(r["task_id"]) for r in done}
        return jsonify({"ok": True, "tasks": [{**dict(r), "completed": int(r["id"]) in done_ids} for r in rows]})

    @app.route("/api/webapp/tasks/submit", methods=["POST"])
    def webapp_submit_task():
        user, err = web_user_required()
        if err:
            return err
        data = request.json or {}
        try:
            task_id = int(data.get("task_id", 0))
        except Exception:
            return _json_error("Invalid task.")
        proof_text = (data.get("proof_text") or "Submitted from Web App").strip()[:1000]
        task = db_execute("SELECT * FROM tasks WHERE id=? AND status='active'", (task_id,), fetchone=True)
        if not task:
            return _json_error("Task not found.")
        existing = db_execute("SELECT id FROM task_submissions WHERE task_id=? AND user_id=? AND status IN ('pending','approved')", (task_id, user["user_id"]), fetchone=True)
        if existing:
            return _json_error("Task already submitted.")
        db_execute(
            "INSERT INTO task_submissions (task_id, user_id, status, submitted_at, proof_text) VALUES (?,?,?,?,?)",
            (task_id, user["user_id"], "pending", datetime.now().strftime("%Y-%m-%d %H:%M:%S"), proof_text)
        )
        return jsonify({"ok": True, "message": "Task submitted for admin review."})
