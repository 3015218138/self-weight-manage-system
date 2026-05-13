#!/usr/bin/env python3
"""
daycheck — 每日减肥/健身打卡系统
数据存储在 ~/.daycheck/ 目录下
"""

import sqlite3
import os
import sys
import argparse
import json
from datetime import date, datetime, timedelta
from pathlib import Path
from collections import defaultdict

# ── 常量 ──────────────────────────────────────────────
DEFAULT_DATA_DIR = Path.home() / ".daycheck"
DB_PATH = Path(os.environ.get("DAYCHECK_DB_PATH", str(DEFAULT_DATA_DIR / "daycheck.db"))).expanduser()
DATA_DIR = DB_PATH.parent
DEFAULT_CALORIE_TARGET = 2000  # 默认每日热量目标（减肥）
CLI_USER_ID = 0

# 终端颜色
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
CYAN = "\033[36m"
MAGENTA = "\033[35m"
RESET = "\033[0m"

# 默认训练计划
DEFAULT_PLAN = {
    0: {"focus": "胸 + 三头", "exercises": ["平板卧推", "上斜哑铃卧推", "绳索飞鸟", "绳索下压", "哑铃臂屈伸"]},
    1: {"focus": "背 + 二头", "exercises": ["引体向上", "杠铃划船", "高位下拉", "哑铃弯举", "锤式弯举"]},
    2: {"focus": "腿 + 肩", "exercises": ["深蹲", "硬拉", "腿举", "哑铃推举", "侧平举"]},
    3: {"focus": "有氧 + 核心", "exercises": ["跑步30分钟", "平板支撑", "卷腹", "俄罗斯转体", "悬垂举腿"]},
    4: {"focus": "全身 / 自由训练", "exercises": ["自由安排"]},
    5: {"focus": "有氧", "exercises": ["跑步/游泳/骑行 45分钟"]},
    6: {"focus": "休息日", "exercises": []},
}

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


# ── 数据库 ────────────────────────────────────────────
def init_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    cur = conn.cursor()

    cur.executescript("""
        CREATE TABLE IF NOT EXISTS daily_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            log_date DATE NOT NULL,
            weight REAL,
            morning_weight REAL,
            night_weight REAL,
            calories_target INTEGER DEFAULT 2000,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, log_date)
        );

        CREATE TABLE IF NOT EXISTS meals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            log_date DATE NOT NULL,
            meal_type TEXT NOT NULL,
            description TEXT,
            calories INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS training (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            log_date DATE NOT NULL,
            exercise TEXT NOT NULL,
            sets INTEGER,
            reps INTEGER,
            weight_kg REAL,
            calories_burned INTEGER,
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS supplement_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            log_date DATE NOT NULL,
            creatine BOOLEAN DEFAULT 0,
            coffee BOOLEAN DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(user_id, log_date)
        );

        CREATE TABLE IF NOT EXISTS training_plan (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            day_of_week INTEGER NOT NULL UNIQUE,
            focus TEXT NOT NULL,
            exercises TEXT NOT NULL DEFAULT '[]'
        );

        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS user_profile (
            user_id INTEGER PRIMARY KEY,
            sex TEXT,
            age INTEGER,
            height_cm REAL,
            activity_factor REAL DEFAULT 1.2,
            goal_weight_kg REAL,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    def cols(table_name):
        cur.execute(f"PRAGMA table_info({table_name})")
        return {row[1] for row in cur.fetchall()}

    def sql_for(table_name):
        cur.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table_name,))
        row = cur.fetchone()
        return row[0] if row else ""

    def rebuild_daily_log_if_needed():
        table_sql = sql_for("daily_log")
        daily_cols = cols("daily_log")
        if "user_id" in daily_cols and "UNIQUE(user_id, log_date)" in table_sql:
            return

        cur.execute("ALTER TABLE daily_log RENAME TO daily_log_legacy")
        cur.execute("""
            CREATE TABLE daily_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                log_date DATE NOT NULL,
                weight REAL,
                morning_weight REAL,
                night_weight REAL,
                calories_target INTEGER DEFAULT 2000,
                notes TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, log_date)
            )
        """)
        legacy_cols = cols("daily_log_legacy")
        copy_cols = [c for c in ("id", "user_id", "log_date", "weight", "morning_weight", "night_weight", "calories_target", "notes", "created_at") if c in legacy_cols]
        cur.execute(
            f"INSERT INTO daily_log ({', '.join(copy_cols)}) "
            f"SELECT {', '.join(copy_cols)} FROM daily_log_legacy"
        )
        cur.execute("DROP TABLE daily_log_legacy")

    def rebuild_supplement_log_if_needed():
        table_sql = sql_for("supplement_log")
        sup_cols = cols("supplement_log")
        if "user_id" in sup_cols and "UNIQUE(user_id, log_date)" in table_sql:
            return

        cur.execute("ALTER TABLE supplement_log RENAME TO supplement_log_legacy")
        cur.execute("""
            CREATE TABLE supplement_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                log_date DATE NOT NULL,
                creatine BOOLEAN DEFAULT 0,
                coffee BOOLEAN DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(user_id, log_date)
            )
        """)
        legacy_cols = cols("supplement_log_legacy")
        copy_cols = [c for c in ("id", "log_date", "creatine", "coffee", "created_at") if c in legacy_cols]
        cur.execute(
            f"INSERT INTO supplement_log ({', '.join(copy_cols)}) "
            f"SELECT {', '.join(copy_cols)} FROM supplement_log_legacy"
        )
        cur.execute("DROP TABLE supplement_log_legacy")

    rebuild_daily_log_if_needed()
    rebuild_supplement_log_if_needed()

    daily_cols = cols("daily_log")
    if "morning_weight" not in daily_cols:
        cur.execute("ALTER TABLE daily_log ADD COLUMN morning_weight REAL")
    if "night_weight" not in daily_cols:
        cur.execute("ALTER TABLE daily_log ADD COLUMN night_weight REAL")

    for table, column_type in {
        "meals": "INTEGER",
        "training": "INTEGER",
    }.items():
        table_cols = cols(table)
        if "user_id" not in table_cols:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN user_id {column_type}")

    training_cols = cols("training")
    if "calories_burned" not in training_cols:
        cur.execute("ALTER TABLE training ADD COLUMN calories_burned INTEGER")

    # 插入默认训练计划（如果为空）
    cur.execute("SELECT COUNT(*) FROM training_plan")
    if cur.fetchone()[0] == 0:
        for dow, plan in DEFAULT_PLAN.items():
            cur.execute(
                "INSERT INTO training_plan (day_of_week, focus, exercises) VALUES (?, ?, ?)",
                (dow, plan["focus"], json.dumps(plan["exercises"], ensure_ascii=False)),
            )

    conn.commit()
    return conn


def get_conn():
    return sqlite3.connect(str(DB_PATH))


# ── 工具函数 ──────────────────────────────────────────
def today() -> str:
    return date.today().isoformat()


def fmt_date(d: str) -> str:
    dt = datetime.strptime(d, "%Y-%m-%d")
    w = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"][dt.weekday()]
    return f"{d} {w}"


def color_val(val, unit="", low_good=True):
    """根据值大小着色（减肥视角：越低越好）"""
    s = f"{val}{unit}"
    if val is None:
        return s
    return s  # 简化，不做颜色判断


def table(headers, rows, aligns=None):
    """打印 ASCII 表格"""
    if not rows:
        print(f"{DIM}  (无数据){RESET}")
        return

    all_rows = [headers] + [[str(c) if c is not None else "-" for c in r] for r in rows]
    col_widths = [max(len(row[i]) for row in all_rows) for i in range(len(headers))]

    def fmt_row(row):
        parts = []
        for i, cell in enumerate(row):
            if aligns and i < len(aligns) and aligns[i] == "R":
                parts.append(cell.rjust(col_widths[i]))
            else:
                parts.append(cell.ljust(col_widths[i]))
        return "  " + "  ".join(parts)

    sep = "  " + "  ".join("─" * w for w in col_widths)
    print(sep)
    print(f"{BOLD}{fmt_row(headers)}{RESET}")
    print(sep)
    for row in rows:
        print(fmt_row([str(c) if c is not None else "-" for c in row]))
    print(sep)


# ── 工具：解析 args.date ──────────────────────────────
def get_date(args):
    """优先使用 --date，否则今天"""
    if hasattr(args, "date") and args.date:
        datetime.strptime(args.date, "%Y-%m-%d")  # 验证格式
        return args.date
    return today()


def get_dow(args):
    return datetime.strptime(get_date(args), "%Y-%m-%d").weekday()


# ── 命令：today（今日总览） ─────────────────────────────
def cmd_today(conn, args=None):
    t = get_date(args)
    dow = get_dow(args)
    cur = conn.cursor()

    print(f"\n{BOLD}{'='*50}{RESET}")
    print(f"{BOLD}  {fmt_date(t)} — 今日打卡{RESET}")
    print(f"{BOLD}{'='*50}{RESET}\n")

    # ── 训练计划 ──
    cur.execute("SELECT focus, exercises FROM training_plan WHERE day_of_week = ?", (dow,))
    plan = cur.fetchone()
    if plan:
        focus, exercises_json = plan
        exercises = json.loads(exercises_json)
        print(f"{CYAN}🏋 今日训练：{BOLD}{focus}{RESET}")
        if exercises:
            for ex in exercises:
                print(f"   • {ex}")
        else:
            print(f"   {GREEN}休息，好好恢复！{RESET}")
        print()

    # ── 补剂提醒 ──
    cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    sup = cur.fetchone()
    creatine_done = sup and sup[0]
    coffee_done = sup and sup[1]

    print(f"{YELLOW}💊 补剂提醒：{RESET}")
    c_status = f"{GREEN}✅ 已喝{RESET}" if creatine_done else f"{RED}❌ 还没喝{RESET}"
    cf_status = f"{GREEN}✅ 已喝{RESET}" if coffee_done else f"{RED}❌ 还没喝{RESET}"
    print(f"   肌酸 (5g)：{c_status}")
    print(f"   咖啡：{cf_status}")
    print()

    # ── 今日体重 ──
    cur.execute("SELECT weight FROM daily_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    w = cur.fetchone()
    if w and w[0]:
        # 查最近体重变化
        cur.execute("SELECT log_date, weight FROM daily_log WHERE user_id = ? AND weight IS NOT NULL ORDER BY log_date DESC LIMIT 2", (CLI_USER_ID,))
        weights = cur.fetchall()
        if len(weights) >= 2:
            diff = weights[0][1] - weights[1][1]
            arrow = "↑" if diff > 0 else "↓" if diff < 0 else "→"
            color = RED if diff > 0 else GREEN
            print(f"⚖️  今日体重：{BOLD}{w[0]} kg{RESET}  较上次 {color}{arrow} {abs(diff):.1f} kg{RESET}")
        else:
            print(f"⚖️  今日体重：{BOLD}{w[0]} kg{RESET}")
    else:
        print(f"{DIM}⚖️  今日体重：未记录 (daycheck weight <kg>){RESET}")
    print()

    # ── 今日饮食 ──
    cur.execute("SELECT meal_type, description, calories FROM meals WHERE user_id = ? AND log_date = ? ORDER BY id", (CLI_USER_ID, t))
    meals = cur.fetchall()
    cur.execute("SELECT calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    target_row = cur.fetchone()
    calorie_target = target_row[0] if target_row else DEFAULT_CALORIE_TARGET

    total_cal = sum(m[2] for m in meals)
    print(f"🍽️  今日饮食（{total_cal} / {calorie_target} 千卡）：")
    if meals:
        for mt, desc, cal in meals:
            print(f"   {mt}：{desc} — {cal} 千卡")
    else:
        print(f"   {DIM}还没记录 (daycheck eat <餐别> <描述> <热量>){RESET}")
    if total_cal > 0:
        remaining = calorie_target - total_cal
        color = GREEN if remaining > 0 else RED
        print(f"   剩余：{color}{remaining} 千卡{RESET}")
    print()

    # ── 今日训练 ──
    cur.execute("SELECT exercise, sets, reps, weight_kg FROM training WHERE user_id = ? AND log_date = ? ORDER BY id", (CLI_USER_ID, t))
    trains = cur.fetchall()
    print(f"💪 今日训练记录：")
    if trains:
        for ex, s, r, wkg in trains:
            detail = f"{s}×{r}"
            if wkg:
                detail += f" @{wkg}kg"
            print(f"   • {ex}：{detail}")
    else:
        print(f"   {DIM}还没记录 (daycheck train <动作> <组数> <次数> [重量]){RESET}")
    print()


# ── 命令：weight ─────────────────────────────────────
def cmd_weight(conn, args):
    t = get_date(args)
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO daily_log (user_id, log_date, weight) VALUES (?, ?, ?) "
        "ON CONFLICT(user_id, log_date) DO UPDATE SET weight = excluded.weight",
        (CLI_USER_ID, t, args.kg),
    )
    conn.commit()

    # 查历史对比
    cur.execute("SELECT log_date, weight FROM daily_log WHERE user_id = ? AND weight IS NOT NULL ORDER BY log_date DESC LIMIT 7", (CLI_USER_ID,))
    rows = cur.fetchall()
    label = "今日体重" if t == today() else f"{t} 体重"
    print(f"\n{GREEN}✅ {label}：{args.kg} kg 已记录{RESET}\n")

    if len(rows) >= 2:
        print("📊 最近体重变化：")
        headers = ["日期", "体重", "变化"]
        data = []
        prev = None
        for d_str, w in reversed(rows):
            diff_str = "-"
            if prev is not None:
                d = w - prev
                arrow = "↑" if d > 0 else "↓" if d < 0 else "→"
                diff_str = f"{arrow} {abs(d):.1f}"
            data.append([fmt_date(d_str), f"{w} kg", diff_str])
            prev = w
        data.reverse()
        table(headers, data, aligns=["L", "R", "R"])
    print()


# ── 命令：eat ────────────────────────────────────────
def cmd_eat(conn, args):
    t = get_date(args)
    cur = conn.cursor()
    # 确保当天有 daily_log
    cur.execute("INSERT OR IGNORE INTO daily_log (user_id, log_date) VALUES (?, ?)", (CLI_USER_ID, t))
    cur.execute(
        "INSERT INTO meals (user_id, log_date, meal_type, description, calories) VALUES (?, ?, ?, ?, ?)",
        (CLI_USER_ID, t, args.meal_type, args.desc, args.calories),
    )
    conn.commit()

    # 汇总今日热量
    cur.execute("SELECT COALESCE(SUM(calories), 0) FROM meals WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    total = cur.fetchone()[0]
    cur.execute("SELECT calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    target = cur.fetchone()[0] or DEFAULT_CALORIE_TARGET

    print(f"\n{GREEN}✅ 已记录：{args.meal_type} — {args.desc} ({args.calories} 千卡){RESET}")
    label = "今日累计" if t == today() else f"{t} 累计"
    print(f"   {label}：{total} / {target} 千卡  (剩余 {target - total} 千卡)\n")


# ── 命令：train ──────────────────────────────────────
def cmd_train(conn, args):
    t = get_date(args)
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO daily_log (user_id, log_date) VALUES (?, ?)", (CLI_USER_ID, t))
    cur.execute(
        "INSERT INTO training (user_id, log_date, exercise, sets, reps, weight_kg, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (CLI_USER_ID, t, args.exercise, args.sets, args.reps, args.weight, args.note),
    )
    conn.commit()

    detail = f"{args.sets}组×{args.reps}次"
    if args.weight:
        detail += f" @{args.weight}kg"
    print(f"\n{GREEN}✅ 已记录训练：{args.exercise} — {detail}{RESET}\n")


# ── 命令：sup（补剂打卡） ──────────────────────────────
def cmd_sup(conn, args):
    t = get_date(args)
    cur = conn.cursor()
    cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
    row = cur.fetchone()
    cur_creatine = bool(row[0]) if row else False
    cur_coffee = bool(row[1]) if row else False

    item = args.item

    if item in ("肌酸", "creatine"):
        # 切换肌酸
        new_val = 0 if cur_creatine else 1
        if row:
            cur.execute("UPDATE supplement_log SET creatine = ? WHERE user_id = ? AND log_date = ?", (new_val, CLI_USER_ID, t))
        else:
            cur.execute("INSERT INTO supplement_log (user_id, log_date, creatine, coffee) VALUES (?, ?, ?, ?)", (CLI_USER_ID, t, new_val, 0))
        conn.commit()
        status = "✅ 已打卡" if new_val else "❌ 已取消"
        print(f"\n{GREEN}{status}：肌酸{RESET}\n")

    elif item in ("咖啡", "coffee"):
        # 切换咖啡
        new_val = 0 if cur_coffee else 1
        if row:
            cur.execute("UPDATE supplement_log SET coffee = ? WHERE user_id = ? AND log_date = ?", (new_val, CLI_USER_ID, t))
        else:
            cur.execute("INSERT INTO supplement_log (user_id, log_date, creatine, coffee) VALUES (?, ?, ?, ?)", (CLI_USER_ID, t, 0, new_val))
        conn.commit()
        status = "✅ 已打卡" if new_val else "❌ 已取消"
        print(f"\n{GREEN}{status}：咖啡{RESET}\n")

    elif item == "both":
        # 一键打卡两个，不做切换
        if row:
            cur.execute("UPDATE supplement_log SET creatine = 1, coffee = 1 WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
        else:
            cur.execute("INSERT INTO supplement_log (user_id, log_date, creatine, coffee) VALUES (?, ?, 1, 1)", (CLI_USER_ID, t))
        conn.commit()
        print(f"\n{GREEN}✅ 已打卡：肌酸 + 咖啡{RESET}\n")

    else:
        print(f"\n{RED}用法：daycheck sup <肌酸|咖啡|both>{RESET}\n")


# ── 命令：history ────────────────────────────────────
def cmd_history(conn, args):
    days = args.days or 7
    cur = conn.cursor()

    print(f"\n{BOLD}📋 最近 {days} 天记录{RESET}\n")

    for i in range(days - 1, -1, -1):
        d = (date.today() - timedelta(days=i)).isoformat()
        dow = (date.today() - timedelta(days=i)).weekday()

        cur.execute("SELECT weight FROM daily_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, d))
        w = cur.fetchone()
        cur.execute("SELECT COALESCE(SUM(calories), 0) FROM meals WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, d))
        cal = cur.fetchone()[0]
        cur.execute("SELECT COUNT(*) FROM training WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, d))
        train_count = cur.fetchone()[0]
        cur.execute("SELECT creatine, coffee FROM supplement_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, d))
        sup = cur.fetchone()

        weight_str = f"{w[0]}kg" if w and w[0] else "-"
        cal_str = f"{cal}千卡" if cal else "-"
        train_str = f"{train_count}个动作" if train_count else "-"
        creatine_str = "✅" if sup and sup[0] else "❌"
        coffee_str = "✅" if sup and sup[1] else "❌"
        sup_str = f"肌酸{creatine_str} 咖啡{coffee_str}"

        marker = f"{BOLD}" if i == 0 else ""
        reset_marker = f"{RESET}" if i == 0 else ""
        print(f"  {marker}{fmt_date(d):<16}  体重:{weight_str:<8}  热量:{cal_str:<10}  训练:{train_str:<12}  {sup_str}{reset_marker}")
    print()


# ── 命令：stats ──────────────────────────────────────
def cmd_stats(conn, args):
    cur = conn.cursor()

    print(f"\n{BOLD}{'='*50}{RESET}")
    print(f"{BOLD}  📊 数据统计{RESET}")
    print(f"{BOLD}{'='*50}{RESET}\n")

    # 体重趋势（最近30天）
    cur.execute(
        "SELECT log_date, weight FROM daily_log WHERE user_id = ? AND weight IS NOT NULL ORDER BY log_date DESC LIMIT 30",
        (CLI_USER_ID,),
    )
    weights = cur.fetchall()
    weights.reverse()

    if weights:
        print(f"{CYAN}⚖️  体重趋势（最近 {len(weights)} 天有记录）：{RESET}\n")
        min_w = min(w[1] for w in weights)
        max_w = max(w[1] for w in weights)
        span = max_w - min_w or 1
        chart_width = 40

        for d_str, w in weights:
            bar_len = int((w - min_w) / span * chart_width)
            bar = "█" * bar_len + "░" * (chart_width - bar_len)
            print(f"  {fmt_date(d_str):<16} {bar} {w} kg")
        print()

        # 汇总
        first_w = weights[0][1]
        last_w = weights[-1][1]
        diff = last_w - first_w
        arrow = "↑" if diff > 0 else "↓"
        print(f"  起始：{first_w} kg → 最新：{last_w} kg  ({arrow} {abs(diff):.1f} kg)")
        if len(weights) >= 7:
            week_avg = sum(w[1] for w in weights[-7:]) / 7
            print(f"  近7天平均：{week_avg:.1f} kg")
        print()

    # 热量统计
    cur.execute(
        "SELECT log_date, SUM(calories) FROM meals WHERE user_id = ? GROUP BY log_date ORDER BY log_date DESC LIMIT 14",
        (CLI_USER_ID,),
    )
    cal_rows = cur.fetchall()
    cal_rows.reverse()

    if cal_rows:
        print(f"{CYAN}🍽️  热量摄入（最近 {len(cal_rows)} 天有记录）：{RESET}\n")
        avg_cal = sum(r[1] for r in cal_rows) / len(cal_rows)
        print(f"  日均摄入：{avg_cal:.0f} 千卡")
        print(f"  最高：{max(r[1] for r in cal_rows)} 千卡")
        print(f"  最低：{min(r[1] for r in cal_rows)} 千卡")
        print()

    # 训练统计
    cur.execute("SELECT COUNT(DISTINCT log_date) FROM training WHERE user_id = ?", (CLI_USER_ID,))
    train_days = cur.fetchone()[0]
    cur.execute("SELECT COUNT(*) FROM training WHERE user_id = ?", (CLI_USER_ID,))
    train_total = cur.fetchone()[0]
    cur.execute("SELECT log_date, COUNT(*) FROM training WHERE user_id = ? GROUP BY log_date ORDER BY log_date DESC LIMIT 14", (CLI_USER_ID,))
    recent_train = cur.fetchall()

    print(f"{CYAN}💪 训练统计：{RESET}\n")
    print(f"  总训练天数：{train_days}")
    print(f"  总训练组数：{train_total}")
    if recent_train:
        recent_days = len(recent_train)
        print(f"  近14天训练了 {recent_days} 天")
    print()

    # 补剂
    cur.execute("SELECT COUNT(*), SUM(creatine), SUM(coffee) FROM supplement_log WHERE user_id = ?", (CLI_USER_ID,))
    sup_total, creatine_days, coffee_days = cur.fetchone()
    if sup_total:
        print(f"{CYAN}💊 补剂打卡：{RESET}\n")
        print(f"  肌酸打卡率：{creatine_days}/{sup_total} ({creatine_days*100//sup_total}%)")
        print(f"  咖啡打卡率：{coffee_days}/{sup_total} ({coffee_days*100//sup_total}%)")
        print()


# ── 命令：plan ───────────────────────────────────────
def cmd_plan(conn, args):
    cur = conn.cursor()

    if args.set_focus is not None:
        dow = args.day
        cur.execute(
            "INSERT INTO training_plan (day_of_week, focus, exercises) VALUES (?, ?, '[]') "
            "ON CONFLICT(day_of_week) DO UPDATE SET focus = excluded.focus",
            (dow, args.set_focus),
        )
        conn.commit()
        print(f"\n{GREEN}✅ {WEEKDAY_NAMES[dow]} 训练计划已更新为：{args.set_focus}{RESET}\n")
        return

    if args.add_exercise is not None:
        dow = args.day
        cur.execute("SELECT exercises FROM training_plan WHERE day_of_week = ?", (dow,))
        row = cur.fetchone()
        if row:
            exercises = json.loads(row[0])
            exercises.append(args.add_exercise)
            cur.execute(
                "UPDATE training_plan SET exercises = ? WHERE day_of_week = ?",
                (json.dumps(exercises, ensure_ascii=False), dow),
            )
            conn.commit()
            print(f"\n{GREEN}✅ 已添加「{args.add_exercise}」到 {WEEKDAY_NAMES[dow]} 的训练计划{RESET}\n")
        return

    if args.remove_exercise is not None:
        dow = args.day
        cur.execute("SELECT exercises FROM training_plan WHERE day_of_week = ?", (dow,))
        row = cur.fetchone()
        if row:
            exercises = json.loads(row[0])
            if args.remove_exercise in exercises:
                exercises.remove(args.remove_exercise)
                cur.execute(
                    "UPDATE training_plan SET exercises = ? WHERE day_of_week = ?",
                    (json.dumps(exercises, ensure_ascii=False), dow),
                )
                conn.commit()
                print(f"\n{GREEN}✅ 已从 {WEEKDAY_NAMES[dow]} 移除「{args.remove_exercise}」{RESET}\n")
            else:
                print(f"\n{RED}未找到该动作{RESET}\n")
        return

    # 默认：显示计划
    cur.execute("SELECT day_of_week, focus, exercises FROM training_plan ORDER BY day_of_week")
    rows = cur.fetchall()

    print(f"\n{BOLD}📅 每周训练计划{RESET}\n")
    for dow, focus, exercises_json in rows:
        exercises = json.loads(exercises_json)
        marker = f"{BOLD}{YELLOW}" if dow == date.today().weekday() else ""
        reset = RESET if marker else ""
        print(f"  {marker}{WEEKDAY_NAMES[dow]}：{focus}{reset}")
        for ex in exercises:
            print(f"    • {ex}")
    print()

    # 图例
    print(f"{DIM}  修改计划：daycheck plan --set-focus <0-6> <重点>       (0=周一...6=周日){RESET}")
    print(f"{DIM}  添加动作：daycheck plan --add-exercise <0-6> <动作名>{RESET}")
    print(f"{DIM}  删除动作：daycheck plan --remove-exercise <0-6> <动作名>{RESET}")
    print()


# ── 命令：config ─────────────────────────────────────
def cmd_config(conn, args):
    t = get_date(args)
    if args.calorie_target:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO daily_log (user_id, log_date, calories_target) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, log_date) DO UPDATE SET calories_target = excluded.calories_target",
            (CLI_USER_ID, t, args.calorie_target),
        )
        conn.commit()
        print(f"\n{GREEN}✅ {t} 热量目标已设为 {args.calorie_target} 千卡{RESET}\n")
    else:
        cur = conn.cursor()
        cur.execute("SELECT calories_target FROM daily_log WHERE user_id = ? AND log_date = ?", (CLI_USER_ID, t))
        row = cur.fetchone()
        target = row[0] if row else DEFAULT_CALORIE_TARGET
        print(f"\n   今日热量目标：{target} 千卡")
        print(f"   全局默认：{DEFAULT_CALORIE_TARGET} 千卡")
        print(f"   修改：daycheck config --calorie-target <数值>\n")


# ── 主入口 ──────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        prog="daycheck",
        description="每日减肥/健身打卡系统",
    )
    sub = parser.add_subparsers(dest="command", help="可用命令")

    # today
    sp = sub.add_parser("today", aliases=["t"], help="查看今日概览（计划、提醒、记录）")
    sp.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    # weight
    p = sub.add_parser("weight", aliases=["w"], help="记录体重")
    p.add_argument("kg", type=float, help="体重（kg）")
    p.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    # eat
    p = sub.add_parser("eat", aliases=["e"], help="记录饮食")
    p.add_argument("meal_type", help="餐别（早餐/午餐/晚餐/加餐）")
    p.add_argument("desc", help="食物描述")
    p.add_argument("calories", type=int, help="热量（千卡）")
    p.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    # train
    p = sub.add_parser("train", aliases=["tr"], help="记录训练")
    p.add_argument("exercise", help="动作名称")
    p.add_argument("sets", type=int, help="组数")
    p.add_argument("reps", type=int, help="次数")
    p.add_argument("weight", nargs="?", type=float, default=None, help="重量（kg，可选）")
    p.add_argument("--note", "-n", default=None, help="备注")
    p.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    # sup
    p = sub.add_parser("sup", aliases=["s"], help="补剂打卡（肌酸/咖啡/both）")
    p.add_argument("item", help="creatine/咖啡, coffee/咖啡, both, 肌酸")
    p.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    # history
    p = sub.add_parser("history", aliases=["h"], help="查看历史记录")
    p.add_argument("days", nargs="?", type=int, default=7, help="查看天数（默认7）")

    # stats
    sub.add_parser("stats", aliases=["st"], help="查看统计数据")

    # plan
    p = sub.add_parser("plan", aliases=["p"], help="查看/修改训练计划")
    p.add_argument("--set-focus", type=str, default=None, help="设置当天训练重点")
    p.add_argument("--add-exercise", type=str, default=None, help="添加训练动作")
    p.add_argument("--remove-exercise", type=str, default=None, help="删除训练动作")
    p.add_argument("--day", type=int, default=None, help="星期几（0=周一...6=周日，默认今天）")

    # config
    p = sub.add_parser("config", aliases=["cfg"], help="查看/修改配置")
    p.add_argument("--calorie-target", type=int, default=None, help="设置每日热量目标")
    p.add_argument("--date", "-d", default=None, help="指定日期 (YYYY-MM-DD)")

    args = parser.parse_args()

    if args.command is None:
        parser.print_help()
        print(f"\n{BOLD}快速开始：{RESET}")
        print(f"  daycheck today          查看今日概览")
        print(f"  daycheck weight 85.5    记录体重")
        print(f"  daycheck eat 早餐 \"两个鸡蛋+牛奶\" 350")
        print(f"  daycheck train \"卧推\" 4 10 60")
        print(f"  daycheck sup 肌酸       补剂打卡")
        print(f"  daycheck history 7      查看最近7天")
        print(f"  daycheck stats          查看统计")
        print(f"  daycheck plan           查看训练计划")
        sys.exit(0)

    # 处理 --day 默认值
    if hasattr(args, "day") and args.day is None:
        args.day = date.today().weekday()

    conn = get_conn()

    commands = {
        "today": cmd_today,
        "t": cmd_today,
        "weight": cmd_weight,
        "w": cmd_weight,
        "eat": cmd_eat,
        "e": cmd_eat,
        "train": cmd_train,
        "tr": cmd_train,
        "sup": cmd_sup,
        "s": cmd_sup,
        "history": cmd_history,
        "h": cmd_history,
        "stats": cmd_stats,
        "st": cmd_stats,
        "plan": cmd_plan,
        "p": cmd_plan,
        "config": cmd_config,
        "cfg": cmd_config,
    }

    func = commands.get(args.command)
    if func:
        func(conn, args)

    conn.close()


if __name__ == "__main__":
    init_db()
    main()
