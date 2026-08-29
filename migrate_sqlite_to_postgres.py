"""
migrate_sqlite_to_postgres.py
================================
Разовый скрипт переноса данных из локального users.db (SQLite) в PostgreSQL.

БЕЗОПАСНОСТЬ:
- users.db НЕ удаляется и не изменяется — скрипт только читает из него.
- Скрипт можно запускать повторно: уже перенесённые записи не дублируются
  (используется ON CONFLICT DO NOTHING по тем же ключам, что и в самом боте:
  telegram_id для users, charge_id для purchases, code для gift_codes).
- Оригинальные даты (first_seen, last_seen, purchased_at и т.д.) переносятся
  как есть — в отличие от db.upsert_user()/db.record_purchase() в самом боте,
  этот скрипт НЕ подставляет текущее время, а сохраняет историю.

ЧТО НЕ ПЕРЕНОСИТСЯ И ПОЧЕМУ:
- scheduled_messages (запланированные напоминания) сознательно НЕ переносятся.
  Это отложенные уведомления с конкретным временем отправки (due_at) —
  после переноса на новый хостинг эти тайминги уже не имеют смысла: часть
  "брошенных счетов" могла быть давно оплачена или просрочена, а слать
  устаревшее "напоминание об оплате" через недели после миграции — плохой UX.
  Фоновый воркер бота начнёт планировать их заново с нуля по мере обычной
  работы (открыл счёт / получил бесплатный гайд).

КАК ЗАПУСТИТЬ:
    python migrate_sqlite_to_postgres.py

Требует переменную окружения DATABASE_URL (берётся из .env через тот же
config.py, что использует сам бот) и наличия файла users.db рядом со
скриптом (или укажи путь через SQLITE_DB_PATH ниже).
"""

import asyncio
import sqlite3
from datetime import datetime
from typing import Optional

import asyncpg

import config
import db  # переиспользуем init_pool/init_db из самого бота — схема гарантированно та же

SQLITE_DB_PATH = "users.db"


def parse_dt(value: Optional[str]) -> Optional[datetime]:
    """Старые записи хранили даты строками 'YYYY-MM-DD HH:MM:SS' — парсим в datetime."""
    if value is None:
        return None
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")


async def migrate_users(sqlite_conn: sqlite3.Connection, pool: asyncpg.Pool) -> tuple:
    rows = sqlite_conn.execute(
        "SELECT telegram_id, username, full_name, first_seen, last_seen, blocked_at FROM users"
    ).fetchall()

    migrated = 0
    for telegram_id, username, full_name, first_seen, last_seen, blocked_at in rows:
        result = await pool.fetchrow(
            """
            INSERT INTO users (telegram_id, username, full_name, first_seen, last_seen, blocked_at)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (telegram_id) DO NOTHING
            RETURNING telegram_id
            """,
            telegram_id, username, full_name,
            parse_dt(first_seen), parse_dt(last_seen), parse_dt(blocked_at),
        )
        if result is not None:
            migrated += 1

    return len(rows), migrated


async def migrate_purchases(sqlite_conn: sqlite3.Connection, pool: asyncpg.Pool) -> tuple:
    # Колонки charge_id/refunded_at/is_gift могли отсутствовать в очень старых
    # базах — PRAGMA-проверка на всякий случай, хотя db.py (SQLite-версия)
    # уже давно докатывала их через ALTER TABLE при каждом старте бота.
    existing_cols = {row[1] for row in sqlite_conn.execute("PRAGMA table_info(purchases)")}
    has_charge_id = "charge_id" in existing_cols
    has_refunded_at = "refunded_at" in existing_cols
    has_is_gift = "is_gift" in existing_cols

    select_cols = ["telegram_id", "item_key", "title", "price_stars", "purchased_at"]
    select_cols.append("charge_id" if has_charge_id else "NULL as charge_id")
    select_cols.append("refunded_at" if has_refunded_at else "NULL as refunded_at")
    select_cols.append("is_gift" if has_is_gift else "0 as is_gift")

    rows = sqlite_conn.execute(f"SELECT {', '.join(select_cols)} FROM purchases").fetchall()

    migrated = 0
    skipped_null_charge_dupes = 0

    for telegram_id, item_key, title, price_stars, purchased_at, charge_id, refunded_at, is_gift in rows:
        purchased_at_dt = parse_dt(purchased_at)
        refunded_at_dt = parse_dt(refunded_at)

        if charge_id is None:
            # У записей без charge_id ON CONFLICT (charge_id) не сработает —
            # в PostgreSQL несколько NULL в UNIQUE-колонке не считаются
            # конфликтующими друг с другом (как и в SQLite), поэтому при
            # повторном запуске скрипта такие строки задублировались бы.
            # Подстраховываемся отдельной проверкой по (telegram_id, item_key,
            # purchased_at) — для реальных данных этого достаточно, т.к. один
            # и тот же человек не покупает один и тот же товар дважды в одну
            # и ту же секунду.
            dup = await pool.fetchrow(
                "SELECT 1 FROM purchases WHERE telegram_id = $1 AND item_key = $2 AND purchased_at = $3",
                telegram_id, item_key, purchased_at_dt,
            )
            if dup is not None:
                skipped_null_charge_dupes += 1
                continue

        result = await pool.fetchrow(
            """
            INSERT INTO purchases (telegram_id, item_key, title, price_stars, purchased_at, charge_id, refunded_at, is_gift)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            ON CONFLICT (charge_id) DO NOTHING
            RETURNING id
            """,
            telegram_id, item_key, title, price_stars, purchased_at_dt,
            charge_id, refunded_at_dt, bool(is_gift),
        )
        if result is not None:
            migrated += 1

    return len(rows), migrated, skipped_null_charge_dupes


async def migrate_gift_codes(sqlite_conn: sqlite3.Connection, pool: asyncpg.Pool) -> tuple:
    # Таблицы gift_codes могло не быть в самых старых версиях базы — проверяем.
    table_exists = sqlite_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='gift_codes'"
    ).fetchone()
    if not table_exists:
        return 0, 0

    rows = sqlite_conn.execute(
        "SELECT code, item_key, title, price_stars, gifted_by, gifted_by_username, "
        "created_at, redeemed_by, redeemed_at FROM gift_codes"
    ).fetchall()

    migrated = 0
    for code, item_key, title, price_stars, gifted_by, gifted_by_username, created_at, redeemed_by, redeemed_at in rows:
        result = await pool.fetchrow(
            """
            INSERT INTO gift_codes (code, item_key, title, price_stars, gifted_by, gifted_by_username,
                                     created_at, redeemed_by, redeemed_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (code) DO NOTHING
            RETURNING id
            """,
            code, item_key, title, price_stars, gifted_by, gifted_by_username,
            parse_dt(created_at), redeemed_by, parse_dt(redeemed_at),
        )
        if result is not None:
            migrated += 1

    return len(rows), migrated


async def main():
    print(f"Открываю SQLite-базу: {SQLITE_DB_PATH}")
    sqlite_conn = sqlite3.connect(SQLITE_DB_PATH)

    print("Подключаюсь к PostgreSQL...")
    await db.init_pool(config.DATABASE_URL)
    await db.init_db()  # создаёт таблицы в Postgres, если их ещё нет
    pool = db._get_pool()

    print("\n--- Перенос users ---")
    total_users, migrated_users = await migrate_users(sqlite_conn, pool)
    print(f"users: найдено в SQLite {total_users}, перенесено новых {migrated_users}, "
          f"уже было в Postgres {total_users - migrated_users}")

    print("\n--- Перенос purchases ---")
    total_purchases, migrated_purchases, skipped_dupes = await migrate_purchases(sqlite_conn, pool)
    print(f"purchases: найдено в SQLite {total_purchases}, перенесено новых {migrated_purchases}, "
          f"уже было в Postgres {total_purchases - migrated_purchases - skipped_dupes}, "
          f"пропущено как дубли без charge_id {skipped_dupes}")

    print("\n--- Перенос gift_codes ---")
    total_gifts, migrated_gifts = await migrate_gift_codes(sqlite_conn, pool)
    print(f"gift_codes: найдено в SQLite {total_gifts}, перенесено новых {migrated_gifts}, "
          f"уже было в Postgres {total_gifts - migrated_gifts}")

    print("\nscheduled_messages: НЕ переносились (см. комментарий в начале файла)")

    await db.close_pool()
    sqlite_conn.close()

    print(
        f"\n✅ Готово. users.db НЕ изменён и НЕ удалён — можно запускать этот "
        f"скрипт повторно в любой момент, дубли не появятся."
    )


if __name__ == "__main__":
    asyncio.run(main())
