"""
db.py — работа с базой данных SQLite (users.db).

Таблицы:

users
    telegram_id  INTEGER PRIMARY KEY   — Telegram ID пользователя
    username     TEXT                  — @username (может быть NULL)
    full_name    TEXT                  — имя пользователя в Telegram
    first_seen   TEXT                  — дата и время первого /start
    last_seen    TEXT                  — дата и время последнего /start
    blocked_at   TEXT                  — когда бот получил Forbidden от этого
                                          пользователя (NULL, если не блокировал
                                          или разблокировал заново — см.
                                          mark_user_blocked() / mark_user_unblocked())

purchases
    id            INTEGER PRIMARY KEY AUTOINCREMENT
    telegram_id   INTEGER               — кто оплатил (ссылка на users)
    item_key      TEXT                  — ключ товара из PRODUCTS
    title         TEXT                  — человекочитаемое название товара
    price_stars   INTEGER               — стоимость в Telegram Stars
    purchased_at  TEXT                  — дата и время покупки
    charge_id     TEXT UNIQUE           — telegram_payment_charge_id, чтобы не
                                          записать одну и ту же оплату дважды,
                                          если Telegram повторно доставит апдейт
    refunded_at   TEXT                  — когда покупку вернули (NULL, если не
                                          возвращали); проставляется через
                                          refund_star_payment + событие
                                          refunded_payment
    is_gift       INTEGER NOT NULL      — 1, если это оплата "подарка другу":
                                          деньги списаны с этого telegram_id,
                                          но доступ к файлу получает НЕ он, а
                                          тот, кто погасит gift-код (см. ниже).
                                          has_purchased() такие строки не
                                          учитывает — покупатель подарка сам
                                          не получает бесплатный повторный
                                          доступ к товару через них.

scheduled_messages
    id           INTEGER PRIMARY KEY AUTOINCREMENT
    telegram_id  INTEGER               — кому отправить
    kind         TEXT                  — тип: "free_followup" (догрев после
                                          бесплатного гайда) / "abandoned_invoice"
                                          (напоминание о неоплаченном счёте) /
                                          "abandoned_gift_invoice" (то же самое,
                                          но для счёта на подарок)
    item_key     TEXT                  — какой товар/гайд это касается
    due_at       TEXT                  — когда отправить
    created_at   TEXT                  — когда запланировано
    sent_at      TEXT                  — когда фактически отправлено (NULL — ещё нет)
    cancelled_at TEXT                  — когда отменено, например если пользователь
                                          уже оплатил (NULL — не отменено)

gift_codes
    id                  INTEGER PRIMARY KEY AUTOINCREMENT
    code                TEXT UNIQUE    — случайный код в ссылке-приглашении
    item_key            TEXT           — что дарят
    title               TEXT           — название на момент покупки
    price_stars         INTEGER        — сколько заплатил даритель
    gifted_by           INTEGER        — telegram_id того, кто подарил и оплатил
    gifted_by_username  TEXT
    created_at          TEXT
    redeemed_by         INTEGER        — telegram_id того, кто получил подарок (NULL — ещё не забрали)
    redeemed_at         TEXT

SQLite выбран потому, что это отдельный файл на диске (не нужен сервер БД),
что отлично подходит для одного Telegram-бота на одном хосте.
"""

import sqlite3
from datetime import datetime, timedelta
from typing import Optional

DB_PATH = "users.db"


def _connect() -> sqlite3.Connection:
    # check_same_thread=False — aiogram может дёргать это из разных задач asyncio
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_db() -> None:
    """Создаёт таблицы, если их ещё нет. Вызывать один раз при старте бота."""
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                telegram_id INTEGER PRIMARY KEY,
                username    TEXT,
                full_name   TEXT,
                first_seen  TEXT NOT NULL,
                last_seen   TEXT NOT NULL,
                blocked_at  TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS purchases (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id  INTEGER NOT NULL,
                item_key     TEXT NOT NULL,
                title        TEXT NOT NULL,
                price_stars  INTEGER NOT NULL,
                purchased_at TEXT NOT NULL,
                charge_id    TEXT UNIQUE,
                refunded_at  TEXT,
                is_gift      INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (telegram_id) REFERENCES users (telegram_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scheduled_messages (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id  INTEGER NOT NULL,
                kind         TEXT NOT NULL,
                item_key     TEXT NOT NULL,
                due_at       TEXT NOT NULL,
                created_at   TEXT NOT NULL,
                sent_at      TEXT,
                cancelled_at TEXT
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_messages (due_at) "
            "WHERE sent_at IS NULL AND cancelled_at IS NULL"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS gift_codes (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                code               TEXT UNIQUE NOT NULL,
                item_key           TEXT NOT NULL,
                title              TEXT NOT NULL,
                price_stars        INTEGER NOT NULL,
                gifted_by          INTEGER NOT NULL,
                gifted_by_username TEXT,
                created_at         TEXT NOT NULL,
                redeemed_by        INTEGER,
                redeemed_at        TEXT
            )
            """
        )

        # Миграция: если users уже существовала до этого изменения (без
        # колонки blocked_at), добавляем её отдельно.
        existing_user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "blocked_at" not in existing_user_cols:
            conn.execute("ALTER TABLE users ADD COLUMN blocked_at TEXT")

        # Миграция: если purchases уже существовала до этих изменений (без
        # колонки charge_id / refunded_at / is_gift), добавляем недостающие
        # колонки — CREATE TABLE IF NOT EXISTS не трогает уже существующую
        # таблицу со старой структурой.
        existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(purchases)")}
        if "charge_id" not in existing_cols:
            conn.execute("ALTER TABLE purchases ADD COLUMN charge_id TEXT")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_purchases_charge_id "
                "ON purchases (charge_id) WHERE charge_id IS NOT NULL"
            )
        if "refunded_at" not in existing_cols:
            conn.execute("ALTER TABLE purchases ADD COLUMN refunded_at TEXT")
        if "is_gift" not in existing_cols:
            conn.execute("ALTER TABLE purchases ADD COLUMN is_gift INTEGER NOT NULL DEFAULT 0")

        conn.commit()


def upsert_user(telegram_id: int, username: Optional[str], full_name: str) -> None:
    """
    Вызывается на каждый /start.
    Если пользователя ещё нет — создаёт запись (first_seen = last_seen = сейчас).
    Если пользователь уже есть — обновляет username/full_name и last_seen, а
    также СНИМАЕТ пометку blocked_at: раз человек только что сам написал /start,
    значит бота он уже разблокировал, каким бы ни было прошлое состояние.
    """
    now = _now_str()
    with _connect() as conn:
        row = conn.execute(
            "SELECT telegram_id FROM users WHERE telegram_id = ?",
            (telegram_id,),
        ).fetchone()

        if row is None:
            conn.execute(
                """
                INSERT INTO users (telegram_id, username, full_name, first_seen, last_seen, blocked_at)
                VALUES (?, ?, ?, ?, ?, NULL)
                """,
                (telegram_id, username, full_name, now, now),
            )
        else:
            conn.execute(
                """
                UPDATE users
                SET username = ?, full_name = ?, last_seen = ?, blocked_at = NULL
                WHERE telegram_id = ?
                """,
                (username, full_name, now, telegram_id),
            )
        conn.commit()


def mark_user_blocked(telegram_id: int) -> None:
    """
    Отмечает, что бот получил Forbidden при попытке написать этому
    пользователю (он заблокировал бота). Используется, чтобы в будущем
    рассылки (/broadcast) и напоминания не тратили запросы на заведомо
    недоступных людей. Снимается автоматически при следующем /start
    (см. upsert_user выше).
    """
    with _connect() as conn:
        conn.execute(
            "UPDATE users SET blocked_at = ? WHERE telegram_id = ?",
            (_now_str(), telegram_id),
        )
        conn.commit()
        conn.commit()


def has_purchased(telegram_id: int, item_key: str) -> bool:
    """
    Покупал ли пользователь этот товар лично (не как подарок кому-то другому)
    и не было ли возврата. Возвращённые покупки (refunded_at не NULL) и оплаты
    "подарка другу" (is_gift = 1) не считаются личной активной покупкой —
    иначе после возврата бот продолжил бы выдавать файл бесплатно, а даритель
    получал бы себе доступ к товару, который он купил для другого человека.
    """
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM purchases "
            "WHERE telegram_id = ? AND item_key = ? AND refunded_at IS NULL AND is_gift = 0 LIMIT 1",
            (telegram_id, item_key),
        ).fetchone()
    return row is not None


def record_purchase(
    telegram_id: int,
    item_key: str,
    title: str,
    price_stars: int,
    charge_id: Optional[str] = None,
    is_gift: bool = False,
) -> bool:
    """
    Сохраняет факт покупки в таблицу purchases.

    Если передан charge_id (telegram_payment_charge_id) и покупка с таким
    charge_id уже есть в базе — ничего не вставляет и возвращает False.
    Это защищает от повторной записи одной и той же оплаты, если Telegram
    вдруг повторно доставит событие successful_payment.

    is_gift=True — эта оплата сделана в подарок другому человеку (см.
    has_purchased(): такие записи не дают самому плательщику личный доступ).

    Возвращает True, если запись была реально добавлена.
    """
    now = _now_str()
    with _connect() as conn:
        if charge_id is not None:
            dup = conn.execute(
                "SELECT 1 FROM purchases WHERE charge_id = ? LIMIT 1",
                (charge_id,),
            ).fetchone()
            if dup is not None:
                return False

        conn.execute(
            """
            INSERT INTO purchases (telegram_id, item_key, title, price_stars, purchased_at, charge_id, is_gift)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (telegram_id, item_key, title, price_stars, now, charge_id, int(is_gift)),
        )
        conn.commit()
    return True


def mark_refunded(charge_id: str) -> Optional[dict]:
    """
    Помечает покупку с данным charge_id как возвращённую (refunded_at = сейчас).
    Возвращает словарь с данными покупки (telegram_id, item_key, title,
    price_stars), если запись была найдена и обновлена, иначе None.
    """
    now = _now_str()
    with _connect() as conn:
        row = conn.execute(
            "SELECT telegram_id, item_key, title, price_stars FROM purchases "
            "WHERE charge_id = ? AND refunded_at IS NULL",
            (charge_id,),
        ).fetchone()
        if row is None:
            return None

        conn.execute(
            "UPDATE purchases SET refunded_at = ? WHERE charge_id = ?",
            (now, charge_id),
        )
        conn.commit()

    return {
        "telegram_id": row[0],
        "item_key": row[1],
        "title": row[2],
        "price_stars": row[3],
    }


def get_stats() -> dict:
    """
    Собирает агрегированную статистику для команды /stats:
    всего пользователей, новых пользователей сегодня, покупок и выручки за
    сегодня/за 7 дней/за всё время (без учёта возвратов; подарочные покупки
    в выручку и топ товаров ВХОДЯТ — это реальные деньги), топ-5 товаров по
    количеству продаж.
    """
    with _connect() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]

        new_users_today = conn.execute(
            "SELECT COUNT(*) FROM users WHERE date(first_seen) = date('now', 'localtime')"
        ).fetchone()[0]

        def purchases_and_revenue(since_clause: str) -> tuple:
            row = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(price_stars), 0) FROM purchases "
                f"WHERE refunded_at IS NULL AND {since_clause}"
            ).fetchone()
            return row[0], row[1]

        purchases_today, revenue_today = purchases_and_revenue(
            "date(purchased_at) = date('now', 'localtime')"
        )
        purchases_week, revenue_week = purchases_and_revenue(
            "date(purchased_at) >= date('now', 'localtime', '-6 days')"
        )
        purchases_total, revenue_total = purchases_and_revenue("1 = 1")

        top_products = conn.execute(
            """
            SELECT title, COUNT(*) as cnt, SUM(price_stars) as revenue
            FROM purchases
            WHERE refunded_at IS NULL
            GROUP BY item_key
            ORDER BY cnt DESC
            LIMIT 5
            """
        ).fetchall()

    return {
        "total_users": total_users,
        "new_users_today": new_users_today,
        "purchases_today": purchases_today,
        "revenue_today": revenue_today,
        "purchases_week": purchases_week,
        "revenue_week": revenue_week,
        "purchases_total": purchases_total,
        "revenue_total": revenue_total,
        "top_products": top_products,  # список (title, count, revenue)
    }


# ---------------------------------------------------------------------------
# ОТЛОЖЕННЫЕ СООБЩЕНИЯ (догрев после бесплатного гайда, напоминание о
# брошенном счёте). Хранятся в БД, а не просто в asyncio.sleep(...) в памяти,
# чтобы пережить перезапуск бота — отдельный фоновый воркер в script.py
# каждую минуту забирает "назревшие" записи и рассылает их.
# ---------------------------------------------------------------------------

def schedule_message(telegram_id: int, kind: str, item_key: str, delay_seconds: int) -> None:
    """Планирует отправку сообщения через delay_seconds секунд от текущего момента."""
    now = datetime.now()
    due_at = (now + timedelta(seconds=delay_seconds)).strftime("%Y-%m-%d %H:%M:%S")
    with _connect() as conn:
        conn.execute(
            "INSERT INTO scheduled_messages (telegram_id, kind, item_key, due_at, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (telegram_id, kind, item_key, due_at, now.strftime("%Y-%m-%d %H:%M:%S")),
        )
        conn.commit()


def cancel_scheduled(telegram_id: int, item_key: str, kind: Optional[str] = None) -> int:
    """
    Отменяет ещё не отправленные запланированные сообщения для этого
    пользователя и товара (например, когда пользователь уже оплатил счёт —
    напоминание о "брошенном счёте" больше не нужно). Если kind не указан —
    отменяет сразу все виды для этой пары telegram_id/item_key.
    Возвращает количество отменённых записей.
    """
    now = _now_str()
    with _connect() as conn:
        if kind is None:
            cur = conn.execute(
                "UPDATE scheduled_messages SET cancelled_at = ? "
                "WHERE telegram_id = ? AND item_key = ? AND sent_at IS NULL AND cancelled_at IS NULL",
                (now, telegram_id, item_key),
            )
        else:
            cur = conn.execute(
                "UPDATE scheduled_messages SET cancelled_at = ? "
                "WHERE telegram_id = ? AND item_key = ? AND kind = ? AND sent_at IS NULL AND cancelled_at IS NULL",
                (now, telegram_id, item_key, kind),
            )
        conn.commit()
        return cur.rowcount


def pop_due_scheduled_messages(limit: int = 50) -> list:
    """
    Забирает уже назревшие (due_at <= сейчас), ещё не отправленные и не
    отменённые запланированные сообщения — и СРАЗУ помечает их как
    отправленные (sent_at = сейчас), прежде чем вернуть вызывающему коду.
    Это нужно, чтобы два подряд идущих тика фонового воркера не отправили
    одно и то же сообщение дважды. Если сама отправка потом не удастся
    (например, пользователь заблокировал бота) — запись просто останется
    помеченной как "отправленная" и не будет повторяться, что осознанный
    компромисс: лучше пропустить одно сообщение, чем зациклиться на нём.
    """
    now = _now_str()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, telegram_id, kind, item_key FROM scheduled_messages "
            "WHERE due_at <= ? AND sent_at IS NULL AND cancelled_at IS NULL "
            "ORDER BY due_at LIMIT ?",
            (now, limit),
        ).fetchall()

        ids = [r[0] for r in rows]
        if ids:
            placeholders = ",".join("?" * len(ids))
            conn.execute(
                f"UPDATE scheduled_messages SET sent_at = ? WHERE id IN ({placeholders})",
                (now, *ids),
            )
            conn.commit()

    return [{"id": r[0], "telegram_id": r[1], "kind": r[2], "item_key": r[3]} for r in rows]


# ---------------------------------------------------------------------------
# ПОДАРКИ ДРУГУ
#
# Telegram не позволяет боту написать первым произвольному @username — можно
# писать только тем, кто хотя бы раз сам нажал /start у бота. Поэтому подарок
# устроен так: даритель оплачивает товар, бот генерирует одноразовую ссылку
# вида t.me/<bot>?start=redeem_<код>, даритель пересылает её другу в любом
# мессенджере, а друг сам нажимает /start — и уже в этот момент бот узнаёт
# его telegram_id и выдаёт файл.
# ---------------------------------------------------------------------------

def create_gift_code(
    code: str,
    item_key: str,
    title: str,
    price_stars: int,
    gifted_by: int,
    gifted_by_username: Optional[str],
) -> None:
    now = _now_str()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO gift_codes (code, item_key, title, price_stars, gifted_by, gifted_by_username, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (code, item_key, title, price_stars, gifted_by, gifted_by_username, now),
        )
        conn.commit()


def redeem_gift_code(code: str, redeemed_by: int) -> Optional[dict]:
    """
    Погашает подарочный код: если код существует и ещё не был погашен —
    отмечает его использованным этим пользователем и возвращает данные о
    товаре и дарителе. Если код не найден или уже погашен — возвращает None.
    UPDATE с условием "redeemed_by IS NULL" в самом запросе защищает от гонки,
    если два человека попытаются погасить один код одновременно.
    """
    now = _now_str()
    with _connect() as conn:
        row = conn.execute(
            "SELECT item_key, title, price_stars, gifted_by FROM gift_codes "
            "WHERE code = ? AND redeemed_by IS NULL",
            (code,),
        ).fetchone()
        if row is None:
            return None

        cur = conn.execute(
            "UPDATE gift_codes SET redeemed_by = ?, redeemed_at = ? WHERE code = ? AND redeemed_by IS NULL",
            (redeemed_by, now, code),
        )
        conn.commit()

        if cur.rowcount == 0:
            # Кто-то другой успел погасить этот код в тот же момент между
            # SELECT и UPDATE — считаем, что код уже использован.
            return None

    return {
        "item_key": row[0],
        "title": row[1],
        "price_stars": row[2],
        "gifted_by": row[3],
    }