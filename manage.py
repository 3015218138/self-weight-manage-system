#!/usr/bin/env python3
"""Admin utilities for daycheck."""

import argparse
import sqlite3

from werkzeug.security import generate_password_hash

from daycheck import DB_PATH, init_db


def create_user(email, password):
    if "@" not in email:
        raise SystemExit("请输入有效邮箱")
    if len(password) < 6:
        raise SystemExit("密码至少 6 位")

    conn = init_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE lower(email) = lower(?)", (email,))
    row = cur.fetchone()
    password_hash = generate_password_hash(password)

    if row:
        cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, row[0]))
        user_id = row[0]
        action = "updated"
    else:
        cur.execute(
            "INSERT INTO users (email, password_hash) VALUES (?, ?)",
            (email.lower(), password_hash),
        )
        user_id = cur.lastrowid
        action = "created"

    conn.commit()
    conn.close()
    print(f"{action}: id={user_id} email={email.lower()} db={DB_PATH}")


def list_users():
    conn = init_db()
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    cur.execute("SELECT id, email, created_at FROM users ORDER BY id")
    rows = cur.fetchall()
    conn.close()
    for row in rows:
        print(f"{row['id']}\t{row['email']}\t{row['created_at']}")


def main():
    parser = argparse.ArgumentParser(description="daycheck admin utilities")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-user", help="Create a user or reset an existing user's password")
    p.add_argument("email")
    p.add_argument("password")

    sub.add_parser("list-users", help="List users")

    args = parser.parse_args()
    if args.command == "create-user":
        create_user(args.email, args.password)
    elif args.command == "list-users":
        list_users()


if __name__ == "__main__":
    main()
