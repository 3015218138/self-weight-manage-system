#!/usr/bin/env python3
"""daycheck Web 服务器 — 每日打卡系统可视化界面"""

import sqlite3
import json
import csv
import io
import os
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from flask import Flask, render_template, request, jsonify, Response, session
from werkzeug.security import check_password_hash, generate_password_hash

PROJECT_DIR = Path(__file__).resolve().parent


def load_project_env():
    env_path = PROJECT_DIR / ".env"
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


load_project_env()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "daycheck-dev-secret-change-before-deploy")
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "").lower() in ("1", "true", "yes"),
)
DB_PATH = Path(os.environ.get("DAYCHECK_DB_PATH", str(Path.home() / ".daycheck" / "daycheck.db"))).expanduser()
_DB_READY = False
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.environ.get("DEEPSEEK_MODEL", "deepseek-v4-flash")

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def ensure_db():
    global _DB_READY
    if _DB_READY and DB_PATH.exists():
        return

    from daycheck import init_db

    conn = init_db()
    conn.close()
    _DB_READY = True


def get_db():
    ensure_db()
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def today_str():
    return date.today().isoformat()


def parse_date_or_today(value):
    t = value or today_str()
    try:
        datetime.strptime(t, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None
    return t


def json_error(message, status=400):
    return jsonify({"error": message}), status


def login_required_api(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not current_user_id():
            return json_error("请先登录", 401)
        return func(*args, **kwargs)

    return wrapper


def current_user_id():
    return session.get("user_id")


def current_user():
    user_id = current_user_id()
    if not user_id:
        return None
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, email, created_at FROM users WHERE id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return dict(row) if row else None


def normalize_email(value):
    return str(value or "").strip().lower()


def claim_legacy_data(user_id):
    conn = get_db()
    for table in ("daily_log", "meals", "training", "supplement_log"):
        conn.execute(f"UPDATE {table} SET user_id = ? WHERE user_id IS NULL", (user_id,))
    conn.commit()
    conn.close()


def request_json():
    return request.get_json(silent=True) or {}


def parse_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def clamp(value, low, high):
    return max(low, min(high, value))


def activity_label(factor):
    labels = {
        1.2: "久坐/低活动",
        1.35: "轻度活动",
        1.5: "中等活动",
        1.7: "高活动",
        1.9: "极高活动",
    }
    return labels.get(round(float(factor or 1.2), 2), "自定义")


def calc_bmr(profile, weight_kg):
    if not profile or weight_kg is None:
        return None
    sex = profile.get("sex")
    age = profile.get("age")
    height_cm = profile.get("height_cm")
    if sex not in ("male", "female") or age is None or height_cm is None:
        return None
    if age <= 0 or height_cm <= 0 or weight_kg <= 0:
        return None

    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    return round(base + 5 if sex == "male" else base - 161)


def profile_complete(profile):
    return bool(
        profile
        and profile.get("sex") in ("male", "female")
        and profile.get("age")
        and profile.get("height_cm")
        and profile.get("activity_factor")
    )


def predicted_weight_change_kg(deficit):
    if deficit is None:
        return None
    return round(-deficit / 7700, 3)


def row_to_profile(row):
    if not row:
        return {
            "sex": "",
            "age": None,
            "height_cm": None,
            "activity_factor": 1.2,
            "activity_label": activity_label(1.2),
            "goal_weight_kg": None,
            "updated_at": None,
        }
    data = dict(row)
    data["activity_label"] = activity_label(data.get("activity_factor") or 1.2)
    return data


def get_user_profile(user_id):
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT sex, age, height_cm, activity_factor, goal_weight_kg, updated_at FROM user_profile WHERE user_id = ?",
        (user_id,),
    )
    row = cur.fetchone()
    conn.close()
    return row_to_profile(row)


DEEPSEEK_TIMEOUT = parse_int(os.environ.get("DEEPSEEK_TIMEOUT")) or 60


def deepseek_api_key():
    return os.environ.get("DEEPSEEK_API_KEY", "").strip()


def call_deepseek(messages, max_tokens=1200, temperature=0.4, response_format=None):
    api_key = deepseek_api_key()
    if not api_key:
        raise RuntimeError("未配置 DEEPSEEK_API_KEY")

    payload = {
        "model": DEEPSEEK_MODEL,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if response_format is not None:
        payload["response_format"] = response_format

    started_at = time.time()
    print(
        f"[AI] DeepSeek request start model={DEEPSEEK_MODEL} "
        f"messages={len(messages)} max_tokens={max_tokens} timeout={DEEPSEEK_TIMEOUT}s",
        flush=True,
    )

    req = urllib.request.Request(
        f"{DEEPSEEK_BASE_URL.rstrip('/')}/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=DEEPSEEK_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        elapsed = time.time() - started_at
        body = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(body)
            message = payload.get("error", {}).get("message") or body
        except json.JSONDecodeError:
            message = body or str(exc)
        print(f"[AI] DeepSeek request failed status={exc.code} elapsed={elapsed:.1f}s error={message}", flush=True)
        raise RuntimeError(f"DeepSeek 请求失败：{message}") from exc
    except urllib.error.URLError as exc:
        elapsed = time.time() - started_at
        print(f"[AI] DeepSeek connection failed elapsed={elapsed:.1f}s error={exc.reason}", flush=True)
        raise RuntimeError(f"无法连接 DeepSeek：{exc.reason}") from exc
    except TimeoutError as exc:
        elapsed = time.time() - started_at
        print(f"[AI] DeepSeek request timeout elapsed={elapsed:.1f}s", flush=True)
        raise RuntimeError("DeepSeek 请求超时") from exc

    try:
        content = data["choices"][0]["message"]["content"].strip()
        elapsed = time.time() - started_at
        print(f"[AI] DeepSeek request done elapsed={elapsed:.1f}s chars={len(content)}", flush=True)
        return content
    except (KeyError, IndexError, TypeError) as exc:
        elapsed = time.time() - started_at
        print(f"[AI] DeepSeek bad response elapsed={elapsed:.1f}s", flush=True)
        raise RuntimeError("DeepSeek 返回格式异常") from exc


def parse_json_object(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            return json.loads(text[start:end + 1])
        raise


def build_recent_context(days=7):
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()
    lines = []

    for i in range(days - 1, -1, -1):
        d = (date.today() - timedelta(days=i)).isoformat()
        weekday = WEEKDAY_NAMES[(date.today() - timedelta(days=i)).weekday()]

        cur.execute("SELECT weight, morning_weight, night_weight, calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (user_id, d))
        daily = cur.fetchone()

        cur.execute(
            "SELECT meal_type, description, calories FROM meals WHERE user_id = ? AND log_date = ? ORDER BY id",
            (user_id, d),
        )
        meals = cur.fetchall()

        cur.execute(
            "SELECT exercise, calories_burned, sets, reps, weight_kg FROM training WHERE user_id = ? AND log_date = ? ORDER BY id",
            (user_id, d),
        )
        training = cur.fetchall()

        cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (user_id, d))
        sup = cur.fetchone()

        meal_total = sum(row["calories"] for row in meals)
        training_total = sum((row["calories_burned"] or 0) for row in training)
        meal_text = "；".join(
            f"{row['meal_type']}：{row['description']}({row['calories']}千卡)"
            for row in meals
        ) or "无"
        training_text = "；".join(
            f"{row['exercise']}({row['calories_burned']}千卡)" if row["calories_burned"] is not None
            else f"{row['exercise']}({row['sets'] or '-'}组x{row['reps'] or '-'}次)"
            for row in training
        ) or "无"
        display_weight = None
        if daily:
            display_weight = daily["morning_weight"] or daily["weight"]
        weight = f"{display_weight}kg" if display_weight else "未记录"
        night_weight = f"，睡前{daily['night_weight']}kg" if daily and daily["night_weight"] else ""
        target = daily["calories_target"] if daily else 2000
        supplements = (
            f"肌酸{'已' if sup and sup['creatine'] else '未'}，咖啡{'已' if sup and sup['coffee'] else '未'}"
        )

        lines.append(
            f"{d} {weekday}｜醒来体重：{weight}{night_weight}｜摄入：{meal_total}/{target}千卡｜"
            f"运动消耗：{training_total}千卡｜饮食：{meal_text}｜运动：{training_text}｜补剂：{supplements}"
        )

    conn.close()
    return "\n".join(lines)


def clean_chat_messages(messages):
    cleaned = []
    for item in messages[-12:]:
        role = item.get("role")
        content = str(item.get("content", "")).strip()
        if role in ("user", "assistant") and content:
            cleaned.append({"role": role, "content": content[:4000]})
    return cleaned


# ── 页面路由 ──────────────────────────────────────────
@app.route("/")
def index():
    return render_template("index.html")


# ── API：登录状态 ─────────────────────────────────────
@app.route("/api/auth/me")
def api_auth_me():
    user = current_user()
    return jsonify({
        "authenticated": bool(user),
        "user": user,
    })


# ── API：注册 ───────────────────────────────────────
@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    return json_error("暂不开放注册，请联系管理员创建账号", 403)


# ── API：登录 ───────────────────────────────────────
@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    data = request_json()
    email = normalize_email(data.get("email"))
    password = str(data.get("password") or "")

    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, email, password_hash, created_at FROM users WHERE email = ?", (email,))
    row = cur.fetchone()
    conn.close()

    if not row or not check_password_hash(row["password_hash"], password):
        return json_error("邮箱或密码不正确", 401)

    session.clear()
    session["user_id"] = row["id"]
    return jsonify({"ok": True, "user": {"id": row["id"], "email": row["email"], "created_at": row["created_at"]}})


# ── API：退出登录 ───────────────────────────────────
@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.clear()
    return jsonify({"ok": True})


# ── API：获取今日数据 ─────────────────────────────────
@app.route("/api/today")
@login_required_api
def api_today():
    user_id = current_user_id()
    t = parse_date_or_today(request.args.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")
    dow = datetime.strptime(t, "%Y-%m-%d").weekday()
    conn = get_db()
    cur = conn.cursor()

    # 体重
    cur.execute("SELECT weight, morning_weight, night_weight, notes FROM daily_log WHERE user_id = ? AND log_date = ?", (user_id, t))
    weight_row = cur.fetchone()

    # 补剂
    cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (user_id, t))
    sup_row = cur.fetchone()

    # 饮食
    cur.execute(
        "SELECT id, meal_type, description, calories FROM meals WHERE user_id = ? AND log_date = ? ORDER BY id",
        (user_id, t),
    )
    meals = [dict(r) for r in cur.fetchall()]

    # 热量目标
    cur.execute("SELECT calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (user_id, t))
    target_row = cur.fetchone()
    calorie_target = target_row["calories_target"] if target_row else 2000

    total_cal = sum(m["calories"] for m in meals)

    # 训练
    cur.execute(
        "SELECT id, exercise, sets, reps, weight_kg, calories_burned, notes FROM training WHERE user_id = ? AND log_date = ? ORDER BY id",
        (user_id, t),
    )
    training = [dict(r) for r in cur.fetchall()]
    total_training_calories = sum((r["calories_burned"] or 0) for r in training)

    # 训练计划
    cur.execute(
        "SELECT focus, exercises FROM training_plan WHERE day_of_week = ?", (dow,)
    )
    plan_row = cur.fetchone()
    plan = None
    if plan_row:
        plan = {
            "focus": plan_row["focus"],
            "exercises": json.loads(plan_row["exercises"]),
        }

    conn.close()

    return jsonify({
        "date": t,
        "weekday": WEEKDAY_NAMES[dow],
        "weight": (weight_row["morning_weight"] or weight_row["weight"]) if weight_row else None,
        "morning_weight": weight_row["morning_weight"] if weight_row else None,
        "night_weight": weight_row["night_weight"] if weight_row else None,
        "calorie_target": calorie_target,
        "total_calories": total_cal,
        "total_training_calories": total_training_calories,
        "meals": meals,
        "training": training,
        "supplements": {
            "creatine": bool(sup_row["creatine"]) if sup_row else False,
            "coffee": bool(sup_row["coffee"]) if sup_row else False,
        },
        "plan": plan,
    })


# ── API：体重历史 ─────────────────────────────────────
@app.route("/api/weights")
@login_required_api
def api_weights():
    user_id = current_user_id()
    days = request.args.get("days", 30, type=int)
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "SELECT log_date, COALESCE(morning_weight, weight) AS weight FROM daily_log WHERE user_id = ? AND COALESCE(morning_weight, weight) IS NOT NULL ORDER BY log_date ASC",
        (user_id,),
    )
    rows = cur.fetchall()
    conn.close()

    # 限制天数
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    data = [
        {"date": r["log_date"], "weight": r["weight"]}
        for r in rows
        if r["log_date"] >= cutoff
    ]
    return jsonify(data)


# ── API：热量历史 ─────────────────────────────────────
@app.route("/api/calories")
@login_required_api
def api_calories():
    user_id = current_user_id()
    days = request.args.get("days", 14, type=int)
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        """SELECT log_date, COALESCE(SUM(calories), 0) as total
           FROM meals WHERE user_id = ? GROUP BY log_date ORDER BY log_date ASC""",
        (user_id,),
    )
    rows = cur.fetchall()
    conn.close()

    cutoff = (date.today() - timedelta(days=days)).isoformat()
    data = [
        {"date": r["log_date"], "calories": r["total"]}
        for r in rows
        if r["log_date"] >= cutoff
    ]
    return jsonify(data)


# ── API：历史记录 ─────────────────────────────────────
@app.route("/api/history")
@login_required_api
def api_history():
    user_id = current_user_id()
    days = request.args.get("days", 14, type=int)
    conn = get_db()
    cur = conn.cursor()

    result = []
    for i in range(days - 1, -1, -1):
        d = (date.today() - timedelta(days=i)).isoformat()

        cur.execute("SELECT weight, morning_weight, night_weight FROM daily_log WHERE user_id = ? AND log_date = ?", (user_id, d))
        w = cur.fetchone()

        cur.execute(
            "SELECT COUNT(*) AS meal_count, COALESCE(SUM(calories), 0) AS calories FROM meals WHERE user_id = ? AND log_date = ?",
            (user_id, d),
        )
        meal_row = cur.fetchone()
        cal = meal_row["calories"]
        meal_count = meal_row["meal_count"]

        cur.execute("SELECT COUNT(*) FROM training WHERE user_id = ? AND log_date = ?", (user_id, d))
        train_count = cur.fetchone()[0]
        cur.execute("SELECT COALESCE(SUM(calories_burned), 0) FROM training WHERE user_id = ? AND log_date = ?", (user_id, d))
        training_calories = cur.fetchone()[0]

        cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (user_id, d))
        sup = cur.fetchone()

        result.append({
            "date": d,
            "weekday": WEEKDAY_NAMES[(date.today() - timedelta(days=i)).weekday()],
            "weight": (w["morning_weight"] or w["weight"]) if w else None,
            "morning_weight": w["morning_weight"] if w else None,
            "night_weight": w["night_weight"] if w else None,
            "meal_count": meal_count,
            "calories": cal,
            "training_count": train_count,
            "training_calories": training_calories,
            "creatine": bool(sup["creatine"]) if sup else False,
            "coffee": bool(sup["coffee"]) if sup else False,
        })

    conn.close()
    return jsonify(result)


# ── API：训练计划 ─────────────────────────────────────
@app.route("/api/plan")
@login_required_api
def api_plan():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT day_of_week, focus, exercises FROM training_plan ORDER BY day_of_week")
    rows = cur.fetchall()
    conn.close()

    plan = []
    for r in rows:
        plan.append({
            "day": r["day_of_week"],
            "weekday": WEEKDAY_NAMES[r["day_of_week"]],
            "focus": r["focus"],
            "exercises": json.loads(r["exercises"]),
        })
    return jsonify(plan)


# ── API：记录体重 ─────────────────────────────────────
@app.route("/api/weight", methods=["POST"])
@login_required_api
def api_weight():
    user_id = current_user_id()
    data = request_json()
    kg = parse_float(data.get("kg"))
    if kg is None or kg <= 0:
        return json_error("请输入有效体重")

    t = parse_date_or_today(data.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")
    conn = get_db()
    conn.execute(
        "INSERT INTO daily_log (user_id, log_date, weight, morning_weight) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(user_id, log_date) DO UPDATE SET weight = excluded.weight, morning_weight = excluded.morning_weight",
        (user_id, t, kg, kg),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "weight": kg, "date": t})


# ── API：个人基础信息 ─────────────────────────────────
@app.route("/api/profile", methods=["GET", "POST"])
@login_required_api
def api_profile():
    user_id = current_user_id()
    if request.method == "GET":
        return jsonify({"ok": True, "profile": get_user_profile(user_id)})

    data = request_json()
    sex = str(data.get("sex") or "").strip()
    age = parse_int(data.get("age"))
    height_cm = parse_float(data.get("height_cm"))
    activity_factor = parse_float(data.get("activity_factor"))
    goal_weight_kg = parse_float(data.get("goal_weight_kg")) if data.get("goal_weight_kg") not in (None, "") else None

    if sex not in ("male", "female"):
        return json_error("请选择性别")
    if age is None or age < 10 or age > 100:
        return json_error("年龄需要在 10-100 之间")
    if height_cm is None or height_cm < 80 or height_cm > 250:
        return json_error("身高需要在 80-250 cm 之间")
    if activity_factor is None:
        return json_error("请选择日常活动系数")
    activity_factor = round(clamp(activity_factor, 1.1, 2.2), 2)
    if goal_weight_kg is not None and (goal_weight_kg < 30 or goal_weight_kg > 300):
        return json_error("目标体重需要在 30-300 kg 之间")

    conn = get_db()
    conn.execute(
        """INSERT INTO user_profile (user_id, sex, age, height_cm, activity_factor, goal_weight_kg, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
           ON CONFLICT(user_id) DO UPDATE SET
             sex = excluded.sex,
             age = excluded.age,
             height_cm = excluded.height_cm,
             activity_factor = excluded.activity_factor,
             goal_weight_kg = excluded.goal_weight_kg,
             updated_at = CURRENT_TIMESTAMP""",
        (user_id, sex, age, height_cm, activity_factor, goal_weight_kg),
    )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "profile": get_user_profile(user_id)})


# ── API：记录醒来/睡前体重 ───────────────────────────
@app.route("/api/body-weight", methods=["POST"])
@login_required_api
def api_body_weight():
    user_id = current_user_id()
    data = request_json()
    t = parse_date_or_today(data.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")

    morning_weight = parse_float(data.get("morning_weight")) if data.get("morning_weight") not in (None, "") else None
    night_weight = parse_float(data.get("night_weight")) if data.get("night_weight") not in (None, "") else None
    if morning_weight is None and night_weight is None:
        return json_error("请至少填写醒来体重或睡前体重")
    for value in (morning_weight, night_weight):
        if value is not None and (value < 30 or value > 300):
            return json_error("体重需要在 30-300 kg 之间")

    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO daily_log (user_id, log_date) VALUES (?, ?)", (user_id, t))
    if morning_weight is not None:
        conn.execute(
            "UPDATE daily_log SET morning_weight = ?, weight = ? WHERE user_id = ? AND log_date = ?",
            (morning_weight, morning_weight, user_id, t),
        )
    if night_weight is not None:
        conn.execute(
            "UPDATE daily_log SET night_weight = ? WHERE user_id = ? AND log_date = ?",
            (night_weight, user_id, t),
        )
    conn.commit()
    cur = conn.cursor()
    cur.execute(
        "SELECT weight, morning_weight, night_weight FROM daily_log WHERE user_id = ? AND log_date = ?",
        (user_id, t),
    )
    row = dict(cur.fetchone())
    conn.close()
    return jsonify({"ok": True, "date": t, **row})


def build_energy_report(user_id, days):
    days = max(7, min(days, 60))
    profile = get_user_profile(user_id)
    complete = profile_complete(profile)
    end = date.today()
    start = end - timedelta(days=days - 1)
    start_str = start.isoformat()
    end_str = end.isoformat()

    conn = get_db()
    cur = conn.cursor()

    cur.execute(
        """SELECT log_date, weight, morning_weight, night_weight, calories_target
           FROM daily_log
           WHERE user_id = ? AND log_date <= ?
           ORDER BY log_date ASC""",
        (user_id, end_str),
    )
    all_daily = [dict(r) for r in cur.fetchall()]
    daily_map = {r["log_date"]: r for r in all_daily if r["log_date"] >= start_str}

    cur.execute(
        """SELECT log_date, COALESCE(SUM(calories), 0) AS intake
           FROM meals WHERE user_id = ? AND log_date BETWEEN ? AND ?
           GROUP BY log_date""",
        (user_id, start_str, end_str),
    )
    intake_map = {r["log_date"]: r["intake"] for r in cur.fetchall()}

    cur.execute(
        """SELECT log_date, COALESCE(SUM(calories_burned), 0) AS exercise
           FROM training WHERE user_id = ? AND log_date BETWEEN ? AND ?
           GROUP BY log_date""",
        (user_id, start_str, end_str),
    )
    exercise_map = {r["log_date"]: r["exercise"] for r in cur.fetchall()}
    conn.close()

    rows = []
    last_known_weight = None
    previous_night_weight = None
    trend_points = []

    for d in (start + timedelta(days=i) for i in range(days)):
        d_str = d.isoformat()

        for r in all_daily:
            if r["log_date"] <= d_str:
                known = r["morning_weight"] or r["weight"]
                if known:
                    last_known_weight = known

        daily = daily_map.get(d_str) or {}
        morning = daily.get("morning_weight") or daily.get("weight")
        night = daily.get("night_weight")
        if morning:
            trend_points.append((d, morning))
            last_known_weight = morning

        intake = intake_map.get(d_str, 0)
        exercise = exercise_map.get(d_str, 0)
        bmr = calc_bmr(profile, last_known_weight) if complete else None
        base_burn = round(bmr * (profile.get("activity_factor") or 1.2)) if bmr is not None else None
        total_burn = base_burn + exercise if base_burn is not None else None
        deficit = total_burn - intake if total_burn is not None else None

        rows.append({
            "date": d_str,
            "weekday": WEEKDAY_NAMES[d.weekday()],
            "morning_weight": morning,
            "night_weight": night,
            "daytime_weight_change": round(night - morning, 2) if morning and night else None,
            "overnight_weight_change": round(morning - previous_night_weight, 2) if morning and previous_night_weight else None,
            "intake": intake,
            "exercise": exercise,
            "bmr": bmr,
            "base_burn": base_burn,
            "total_burn": total_burn,
            "deficit": deficit,
            "predicted_weight_change_kg": predicted_weight_change_kg(deficit),
        })
        if night:
            previous_night_weight = night

    deficits = [r["deficit"] for r in rows if r["deficit"] is not None]
    total_deficit = round(sum(deficits)) if deficits else None
    avg_deficit = round(sum(deficits) / len(deficits)) if deficits else None
    observed = None
    if len(trend_points) >= 2:
        first_date, first_weight = trend_points[0]
        last_date, last_weight = trend_points[-1]
        day_span = max((last_date - first_date).days, 1)
        change = last_weight - first_weight
        observed = {
            "days": day_span,
            "start_weight": first_weight,
            "end_weight": last_weight,
            "weight_change_kg": round(change, 2),
            "estimated_daily_deficit": round((-change * 7700) / day_span),
        }

    summary = {
        "days": days,
        "profile_complete": complete,
        "activity_label": profile.get("activity_label"),
        "avg_intake": round(sum(r["intake"] for r in rows) / len(rows)),
        "avg_exercise": round(sum(r["exercise"] for r in rows) / len(rows)),
        "avg_deficit": avg_deficit,
        "total_deficit": total_deficit,
        "predicted_weight_change_kg": predicted_weight_change_kg(total_deficit),
        "observed": observed,
    }

    return {
        "profile": profile,
        "summary": summary,
        "rows": rows,
        "method": {
            "bmr": "Mifflin-St Jeor",
            "tdee": "BMR × 日常活动系数 + 已记录运动消耗",
            "weight_prediction": "约 7700 千卡 ≈ 1 kg 体重变化，仅作趋势估算",
        },
    }


# ── API：热量缺口工具 ───────────────────────────────
@app.route("/api/energy")
@login_required_api
def api_energy():
    user_id = current_user_id()
    days = request.args.get("days", 14, type=int)
    return jsonify(build_energy_report(user_id, days))


# ── API：记录饮食 ─────────────────────────────────────
@app.route("/api/meal", methods=["POST"])
@login_required_api
def api_meal():
    user_id = current_user_id()
    data = request_json()
    meal_type = data.get("meal_type", "").strip()
    desc = data.get("desc", "").strip()
    calories = parse_int(data.get("calories"))

    if not meal_type or not desc or calories is None or calories < 0:
        return json_error("请填写完整信息")

    t = parse_date_or_today(data.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO daily_log (user_id, log_date) VALUES (?, ?)", (user_id, t))
    conn.execute(
        "INSERT INTO meals (user_id, log_date, meal_type, description, calories) VALUES (?, ?, ?, ?, ?)",
        (user_id, t, meal_type, desc, calories),
    )
    conn.commit()

    # 返回指定日期汇总
    cur = conn.cursor()
    cur.execute("SELECT COALESCE(SUM(calories), 0) FROM meals WHERE user_id = ? AND log_date = ?", (user_id, t))
    total = cur.fetchone()[0]
    cur.execute("SELECT calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (user_id, t))
    target_row = cur.fetchone()
    target = target_row[0] if target_row else 2000
    conn.close()

    return jsonify({"ok": True, "total_calories": total, "calorie_target": target, "date": t})


# ── API：记录训练 ─────────────────────────────────────
@app.route("/api/training", methods=["POST"])
@login_required_api
def api_training():
    user_id = current_user_id()
    data = request_json()
    exercise = data.get("exercise", "").strip()
    sets = parse_int(data.get("sets"))
    reps = parse_int(data.get("reps"))
    weight = parse_float(data.get("weight")) if data.get("weight") not in (None, "") else None
    calories_burned = parse_int(data.get("calories_burned"))

    if not exercise:
        return json_error("请填写运动项目")
    if calories_burned is None:
        if sets is None or reps is None or sets <= 0 or reps <= 0:
            return json_error("请输入消耗千卡")
    elif calories_burned < 0:
        return json_error("消耗千卡不能为负数")
    if weight is not None and weight < 0:
        return json_error("重量不能为负数")

    t = parse_date_or_today(data.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")
    conn = get_db()
    conn.execute("INSERT OR IGNORE INTO daily_log (user_id, log_date) VALUES (?, ?)", (user_id, t))
    conn.execute(
        "INSERT INTO training (user_id, log_date, exercise, sets, reps, weight_kg, calories_burned) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (user_id, t, exercise, sets, reps, weight if weight else None, calories_burned),
    )
    
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "date": t, "calories_burned": calories_burned})


# ── API：补剂打卡（支持切换） ───────────────────────────
@app.route("/api/supplement", methods=["POST"])
@login_required_api
def api_supplement():
    user_id = current_user_id()
    data = request_json()
    item = data.get("item")  # "creatine" or "coffee"
    value = data.get("value")  # true=打卡, false=取消, 不传则自动切换

    if item not in ("creatine", "coffee"):
        return json_error("无效的补剂类型")

    t = parse_date_or_today(data.get("date"))
    if t is None:
        return json_error("日期格式应为 YYYY-MM-DD")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (user_id, t))
    row = cur.fetchone()

    if value is None:
        # 自动切换：当前是 1 就设为 0，是 0 就设为 1
        if row:
            current = row["creatine"] if item == "creatine" else row["coffee"]
            value = 0 if current else 1
        else:
            value = 1

    value = 1 if value else 0

    if row:
        col = "creatine" if item == "creatine" else "coffee"
        conn.execute(f"UPDATE supplement_log SET {col} = ? WHERE user_id = ? AND log_date = ?", (value, user_id, t))
    else:
        conn.execute(
            "INSERT INTO supplement_log (user_id, log_date, creatine, coffee) VALUES (?, ?, ?, ?)",
            (user_id, t, value if item == "creatine" else 0, value if item == "coffee" else 0),
        )
    conn.commit()
    conn.close()
    return jsonify({"ok": True, "item": item, "value": bool(value), "date": t})


# ── API：AI 状态 ─────────────────────────────────────
@app.route("/api/ai/status")
@login_required_api
def api_ai_status():
    return jsonify({
        "configured": bool(deepseek_api_key()),
        "model": DEEPSEEK_MODEL,
        "base_url": DEEPSEEK_BASE_URL,
    })


# ── API：AI 对话 ─────────────────────────────────────
@app.route("/api/ai/chat", methods=["POST"])
@login_required_api
def api_ai_chat():
    data = request_json()
    messages = clean_chat_messages(data.get("messages") or [])
    if not messages or messages[-1]["role"] != "user":
        return json_error("请输入要咨询的问题")

    context_days = parse_int(data.get("days")) or 7
    context_days = max(3, min(context_days, 14))
    context = build_recent_context(context_days)

    system = (
        "你是 daycheck 的健身和饮食建议助手。你只能基于用户近几天记录做一般性训练、饮食和习惯建议，"
        "不要做医疗诊断，不要建议极端节食、危险训练或药物方案。回答用中文，直接、具体、可执行。"
        "如果记录不足，要说明缺口并给出保守建议。用户目标默认是减脂、维持肌肉、可持续执行。"
    )
    context_message = (
        f"以下是用户最近 {context_days} 天记录，格式包含体重、摄入、运动消耗、饮食、运动和补剂：\n"
        f"{context}"
    )

    try:
        reply = call_deepseek(
            [
                {"role": "system", "content": system},
                {"role": "system", "content": context_message},
                *messages,
            ],
            max_tokens=1400,
            temperature=0.45,
        )
    except RuntimeError as exc:
        return json_error(str(exc), 503)

    return jsonify({"ok": True, "reply": reply, "model": DEEPSEEK_MODEL})


# ── API：AI 估算饮食热量 ─────────────────────────────
@app.route("/api/ai/estimate-calories", methods=["POST"])
@login_required_api
def api_ai_estimate_calories():
    data = request_json()
    desc = str(data.get("desc", "")).strip()
    meal_type = str(data.get("meal_type", "")).strip() or "未指定"
    if not desc:
        return json_error("请先输入食物描述")

    messages = [
        {
            "role": "system",
            "content": (
                "你是饮食热量估算助手。根据用户给出的中文食物描述估算总热量。"
                "如果份量不明确，按常见一人份估算，并在 assumptions 里说明。"
                "只返回 json，不要 Markdown。json 示例："
                "{\"calories\":350,\"confidence\":\"medium\",\"assumptions\":[\"常见一人份\"],\"explanation\":\"按常见份量估算\"}。"
                "json 字段："
                "calories 整数千卡，confidence 为 low/medium/high，"
                "assumptions 字符串数组，explanation 不超过60个中文字符。"
            ),
        },
        {
            "role": "user",
            "content": f"餐别：{meal_type}\n食物描述：{desc}",
        },
    ]

    try:
        content = call_deepseek(
            messages,
            max_tokens=320,
            temperature=0.2,
            response_format={"type": "json_object"},
        )
        parsed = parse_json_object(content)
    except RuntimeError as exc:
        return json_error(str(exc), 503)
    except (json.JSONDecodeError, TypeError, ValueError):
        return json_error("模型没有返回可解析的热量结果，请补充份量后重试", 502)

    calories = parse_int(parsed.get("calories"))
    if calories is None or calories < 0:
        return json_error("模型返回的热量无效，请补充份量后重试", 502)

    confidence = parsed.get("confidence")
    if confidence not in ("low", "medium", "high"):
        confidence = "medium"
    assumptions = parsed.get("assumptions")
    if not isinstance(assumptions, list):
        assumptions = []
    assumptions = [str(item) for item in assumptions[:5]]
    explanation = str(parsed.get("explanation", "")).strip()

    return jsonify({
        "ok": True,
        "calories": calories,
        "confidence": confidence,
        "assumptions": assumptions,
        "explanation": explanation,
        "model": DEEPSEEK_MODEL,
    })


# ── API：删除记录 ─────────────────────────────────────
@app.route("/api/delete/<table>/<int:record_id>", methods=["DELETE"])
@login_required_api
def api_delete(table, record_id):
    user_id = current_user_id()
    allowed = {"meals": "meals", "training": "training"}
    if table not in allowed:
        return jsonify({"error": "不支持的表"}), 400

    conn = get_db()
    conn.execute(f"DELETE FROM {allowed[table]} WHERE user_id = ? AND id = ?", (user_id, record_id))
    conn.commit()
    conn.close()
    return jsonify({"ok": True})


# ── 导出 CSV ──────────────────────────────────────────
@app.route("/export/csv")
@login_required_api
def export_csv():
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()

    output = io.StringIO()
    writer = csv.writer(output)

    # 体重
    writer.writerow(["=== 体重记录 ==="])
    writer.writerow(["日期", "体重(kg)", "醒来体重(kg)", "睡前体重(kg)", "备注"])
    cur.execute(
        "SELECT log_date, weight, morning_weight, night_weight, notes FROM daily_log WHERE user_id = ? AND COALESCE(weight, morning_weight, night_weight) IS NOT NULL ORDER BY log_date",
        (user_id,),
    )
    for r in cur.fetchall():
        writer.writerow([r["log_date"], r["weight"] or "", r["morning_weight"] or "", r["night_weight"] or "", r["notes"] or ""])
    writer.writerow([])

    # 饮食
    writer.writerow(["=== 饮食记录 ==="])
    writer.writerow(["日期", "餐别", "描述", "热量(千卡)"])
    cur.execute("SELECT log_date, meal_type, description, calories FROM meals WHERE user_id = ? ORDER BY log_date, id", (user_id,))
    for r in cur.fetchall():
        writer.writerow([r["log_date"], r["meal_type"], r["description"], r["calories"]])
    writer.writerow([])

    # 训练
    writer.writerow(["=== 训练记录 ==="])
    writer.writerow(["日期", "运动项目", "消耗(千卡)", "组数", "次数", "重量(kg)", "备注"])
    cur.execute("SELECT log_date, exercise, calories_burned, sets, reps, weight_kg, notes FROM training WHERE user_id = ? ORDER BY log_date, id", (user_id,))
    for r in cur.fetchall():
        writer.writerow([r["log_date"], r["exercise"], r["calories_burned"] or "", r["sets"] or "", r["reps"] or "", r["weight_kg"] or "", r["notes"] or ""])
    writer.writerow([])

    # 补剂
    writer.writerow(["=== 补剂打卡 ==="])
    writer.writerow(["日期", "肌酸", "咖啡"])
    cur.execute("SELECT log_date, creatine, coffee FROM supplement_log WHERE user_id = ? ORDER BY log_date", (user_id,))
    for r in cur.fetchall():
        writer.writerow([r["log_date"], "是" if r["creatine"] else "否", "是" if r["coffee"] else "否"])

    conn.close()

    output.seek(0)
    filename = f"daycheck_export_{today_str()}.csv"
    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8-sig",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ── 导出 JSON ─────────────────────────────────────────
@app.route("/export/json")
@login_required_api
def export_json():
    user_id = current_user_id()
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT * FROM daily_log WHERE user_id = ? ORDER BY log_date", (user_id,))
    daily_logs = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM meals WHERE user_id = ? ORDER BY log_date, id", (user_id,))
    meals = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM training WHERE user_id = ? ORDER BY log_date, id", (user_id,))
    training = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM supplement_log WHERE user_id = ? ORDER BY log_date", (user_id,))
    supplements = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT * FROM user_profile WHERE user_id = ?", (user_id,))
    profile_row = cur.fetchone()
    profile = dict(profile_row) if profile_row else None

    cur.execute("SELECT * FROM training_plan ORDER BY day_of_week")
    plan = []
    for r in cur.fetchall():
        d = dict(r)
        d["exercises"] = json.loads(d["exercises"])
        plan.append(d)

    conn.close()

    data = {
        "exported_at": today_str(),
        "daily_logs": daily_logs,
        "meals": meals,
        "training": training,
        "supplements": supplements,
        "profile": profile,
        "training_plan": plan,
    }

    filename = f"daycheck_export_{today_str()}.json"
    return Response(
        json.dumps(data, ensure_ascii=False, indent=2),
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ── 主入口 ──────────────────────────────────────────
if __name__ == "__main__":
    ensure_db()

    print(f"\n{'='*50}")
    print(f"  💪 daycheck Web 界面已启动")
    print(f"  打开浏览器访问：http://127.0.0.1:2000")
    print(f"  按 Ctrl+C 停止服务器")
    print(f"{'='*50}\n")
    app.run(debug=True, host="127.0.0.1", port=2000)
