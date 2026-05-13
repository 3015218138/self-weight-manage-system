#!/usr/bin/env python3
"""Seed the two fixed user accounts on cloud deployment.

Reads USER1_EMAIL / USER1_PASSWORD and USER2_EMAIL / USER2_PASSWORD
from environment variables. Runs before gunicorn starts.
"""
import os
import sqlite3

from werkzeug.security import generate_password_hash

from daycheck import init_db


def seed():
    conn = init_db()
    cur = conn.cursor()

    for i in (1, 2):
        email = os.environ.get(f"USER{i}_EMAIL", "").strip()
        password = os.environ.get(f"USER{i}_PASSWORD", "").strip()
        if not email or not password:
            print(f"[seed] USER{i}_EMAIL or USER{i}_PASSWORD not set — skipping")
            continue

        cur.execute("SELECT id FROM users WHERE lower(email) = lower(?)", (email,))
        row = cur.fetchone()
        password_hash = generate_password_hash(password)

        if row:
            cur.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (password_hash, row[0]),
            )
            print(f"[seed] Updated password for existing user: {email}")
        else:
            cur.execute(
                "INSERT INTO users (email, password_hash) VALUES (?, ?)",
                (email.lower(), password_hash),
            )
            print(f"[seed] Created user: {email}")

    conn.commit()
    conn.close()
    print("[seed] Done")


if __name__ == "__main__":
    seed()
