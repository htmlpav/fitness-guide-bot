"""
db.py — работа с базой данных PostgreSQL (через asyncpg + connection pool).

Раньше это был SQLite-файл users.db; при переезде на облачный хостинг
(Railway и подобные) локальный файл не переживает деплой/перезапуск
контейнера, поэтому хранилище перенесено на управляемый PostgreSQL.
Публичный интерфейс модуля (имена и поведение функций) сохранён — script.py
меняется по минимуму, только добавлением await перед каждым вызовом db.*.

Подключение настраивается через переменную окружения DATABASE_URL (см.
..env) и НИКОГДА не хардкодится в коде.

Таблицы:

users
    telegram_id  BIGINT PRIMARY KEY    — Telegram ID пользователя
    username     TEXT                  — @username (может быть NULL)
    full_name    TEXT                  — имя пользователя в Telegram
    first_seen   TIMESTAMP             — дата и время первого /start
    last_seen    TIMESTAMP             — дата и время последнего /start
    blocked_at   TIMESTAMP             — когда бот получил Forbidden от этого
                                          пользователя (NULL, если не блокировал
                                          или разблокировал заново — см.
                                          mark_user_blocked() / upsert_user())

purchases
    id            SERIAL PRIMARY KEY
    telegram_id   BIGINT                — кто оплатил (ссылка на users)
    item_key      TEXT                  — ключ товара из PRODUCTS
    title         TEXT                  — человекочитаемое название товара
    price_stars   INTEGER               — стоимость в Telegram Stars
    purchased_at  TIMESTAMP             — дата и время покупки
    charge_id     TEXT UNIQUE           — telegram_payment_charge_id, чтобы не
                                          записать одну и ту же оплату дважды,
                                          если Telegram повторно доставит апдейт
    refunded_at   TIMESTAMP             — когда покупку вернули (NULL, если не
                                          возвращали); проставляется через
                                          refund_star_payment + событие
                                          refunded_payment
    is_gift       BOOLEAN NOT NULL      — True, если это оплата "подарка другу":
                                          деньги списаны с этого telegram_id,
                                          но доступ к файлу получает НЕ он, а
                                          тот, кто погасит gift-код (см. ниже).
                                          has_purchased() такие записи не
                                          учитывает — покупатель подарка сам
                                          не получает бесплатный повторный
                                          доступ к товару через них.

scheduled_messages
    id           SERIAL PRIMARY KEY
    telegram_id  BIGINT                — кому отправить
    kind         TEXT                  — тип: "free_followup" (догрев после
                                          бесплатного гайда) / "abandoned_invoice"
                                          (напоминание о неоплаченном счёте) /
                                          "abandoned_gift_invoice" (то же самое,
                                          но для счёта на подарок)
    item_key     TEXT                  — какой товар/гайд это касается
    due_at       TIMESTAMP             — когда отправить
    created_at   TIMESTAMP             — когда запланировано
    sent_at      TIMESTAMP             — когда фактически отправлено (NULL — ещё нет)
    cancelled_at TIMESTAMP             — когда отменено, например если пользователь
                                          уже оплатил (NULL — не отменено)

gift_codes
    id                  SERIAL PRIMARY KEY
    code                TEXT UNIQUE    — случайный код в ссылке-приглашении
    item_key            TEXT           — что дарят
    title               TEXT           — название на момент покупки
    price_stars         INTEGER        — сколько заплатил даритель
    gifted_by           BIGINT         — telegram_id того, кто подарил и оплатил
    gifted_by_username  TEXT
    created_at          TIMESTAMP
    redeemed_by         BIGINT         — telegram_id того, кто получил подарок (NULL — ещё не забрали)
    redeemed_at         TIMESTAMP
"""

import asyncpg
from datetime import datetime, timedelta
from typing import Optional
import os

DB_PATH = os.getenv("DB_PATH", "users.db")
# Пул соединений создаётся один раз при старте бота через init_pool() и живёт
# всё время работы процесса. Все функции модуля берут соединение из него —
# ни одна не открывает соединение напрямую, это и даёт неблокирующий доступ
# к БД из асинхронных хэндлеров aiogram.
_pool: Optional[asyncpg.Pool] = None


async def init_pool(database_url: Optional[str]) -> None:
    """
    Создаёт пул соединений с PostgreSQL и сохраняет его в модуле. Обязательно
    вызвать один раз при старте бота, до init_db() и любых других обращений
    к БД (см. main() в script.py).

    Бросает понятную RuntimeError, если DATABASE_URL не задан или база
    недоступна — бот не должен молча продолжать работу без рабочего
    подключения к БД (тогда ошибки полезли бы из каждого хэндлера по одной).
    """
    global _pool

    if not database_url:
        raise RuntimeError(
            "DATABASE_URL не задан. Добавь его в .env (см. ..env), например:\n"
            "DATABASE_URL=postgresql://user:password@host:5432/dbname"
        )

    try:
        _pool = await asyncpg.create_pool(dsn=database_url, min_size=1, max_size=10)
        # create_pool сам по себе не всегда сразу проверяет реальную доступность
        # базы — делаем контрольный запрос, чтобы упасть здесь с понятной
        # причиной, а не потом на первом случайном обращении из хэндлера.
        async with _pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as e:
        _pool = None
        raise RuntimeError(
            f"Не удалось подключиться к PostgreSQL по DATABASE_URL: {e}\n"
            f"Проверь, что база запущена, доступна из этой сети и строка "
            f"подключения указана верно."
        ) from e


async def close_pool() -> None:
    """Аккуратно закрывает пул соединений. Вызывать при остановке бота."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def _get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError(
            "Пул соединений с PostgreSQL не инициализирован — "
            "вызови await db.init_pool(config.DATABASE_URL) перед обращениями к БД."
        )
    return _pool


async def init_db() -> None:
    """
    Создаёт таблицы, если их ещё нет, и докатывает недостающие колонки на уже
    существующих таблицах. Вызывать один раз при старте бота, сразу после
    init_pool(). Идемпотентна — безопасно вызывать при каждом запуске.
    """
    pool = _get_pool()

    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY,
            username    TEXT,
            full_name   TEXT,
            first_seen  TIMESTAMP NOT NULL,
            last_seen   TIMESTAMP NOT NULL,
            blocked_at  TIMESTAMP
        )
        """
    )
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS purchases (
            id           SERIAL PRIMARY KEY,
            telegram_id  BIGINT NOT NULL REFERENCES users (telegram_id),
            item_key     TEXT NOT NULL,
            title        TEXT NOT NULL,
            price_stars  INTEGER NOT NULL,
            purchased_at TIMESTAMP NOT NULL,
            charge_id    TEXT UNIQUE,
            refunded_at  TIMESTAMP,
            is_gift      BOOLEAN NOT NULL DEFAULT FALSE
        )
        """
    )
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS scheduled_messages (
            id           SERIAL PRIMARY KEY,
            telegram_id  BIGINT NOT NULL,
            kind         TEXT NOT NULL,
            item_key     TEXT NOT NULL,
            due_at       TIMESTAMP NOT NULL,
            created_at   TIMESTAMP NOT NULL,
            sent_at      TIMESTAMP,
            cancelled_at TIMESTAMP
        )
        """
    )
    await pool.execute(
        "CREATE INDEX IF NOT EXISTS idx_scheduled_due ON scheduled_messages (due_at) "
        "WHERE sent_at IS NULL AND cancelled_at IS NULL"
    )
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS gift_codes (
            id                 SERIAL PRIMARY KEY,
            code               TEXT UNIQUE NOT NULL,
            item_key           TEXT NOT NULL,
            title              TEXT NOT NULL,
            price_stars        INTEGER NOT NULL,
            gifted_by          BIGINT NOT NULL,
            gifted_by_username TEXT,
            created_at         TIMESTAMP NOT NULL,
            redeemed_by        BIGINT,
            redeemed_at        TIMESTAMP
        )
        """
    )

    # Миграции для баз, созданных до появления этих колонок. В отличие от
    # SQLite (где для этого нужно было вручную читать PRAGMA table_info и
    # решать, добавлять колонку или нет), в PostgreSQL ADD COLUMN IF NOT
    # EXISTS сам по себе идемпотентен — можно просто гонять эти команды при
    # каждом старте бота.
    await pool.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS blocked_at TIMESTAMP")
    await pool.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS charge_id TEXT UNIQUE")
    await pool.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS refunded_at TIMESTAMP")
    await pool.execute("ALTER TABLE purchases ADD COLUMN IF NOT EXISTS is_gift BOOLEAN NOT NULL DEFAULT FALSE")


async def upsert_user(telegram_id: int, username: Optional[str], full_name: str) -> None:
    """
    Вызывается на каждый /start.
    Если пользователя ещё нет — создаёт запись (first_seen = last_seen = сейчас).
    Если пользователь уже есть — обновляет username/full_name и last_seen, а
    также СНИМАЕТ пометку blocked_at: раз человек только что сам написал /start,
    значит бота он уже разблокировал, каким бы ни было прошлое состояние.
    first_seen у уже существующего пользователя НЕ трогается — единственный
    статeмент ON CONFLICT ниже атомарно решает обе ветки (INSERT/UPDATE).
    """
    pool = _get_pool()
    now = datetime.now()
    await pool.execute(
        """
        INSERT INTO users (telegram_id, username, full_name, first_seen, last_seen, blocked_at)
        VALUES ($1, $2, $3, $4, $4, NULL)
        ON CONFLICT (telegram_id) DO UPDATE
        SET username = EXCLUDED.username,
            full_name = EXCLUDED.full_name,
            last_seen = EXCLUDED.last_seen,
            blocked_at = NULL
        """,
        telegram_id, username, full_name, now,
    )


async def mark_user_blocked(telegram_id: int) -> None:
    """
    Отмечает, что бот получил Forbidden при попытке написать этому
    пользователю (он заблокировал бота). Используется, чтобы в будущем
    рассылки (/broadcast) и напоминания не тратили запросы на заведомо
    недоступных людей. Снимается автоматически при следующем /start
    (см. upsert_user выше).
    """
    pool = _get_pool()
    await pool.execute(
        "UPDATE users SET blocked_at = $1 WHERE telegram_id = $2",
        datetime.now(), telegram_id,
    )


async def has_purchased(telegram_id: int, item_key: str) -> bool:
    """
    Покупал ли пользователь этот товар лично (не как подарок кому-то другому)
    и не было ли возврата. Возвращённые покупки (refunded_at не NULL) и оплаты
    "подарка другу" (is_gift = TRUE) не считаются личной активной покупкой —
    иначе после возврата бот продолжил бы выдавать файл бесплатно, а даритель
    получал бы себе доступ к товару, который он купил для другого человека.
    """
    pool = _get_pool()
    row = await pool.fetchrow(
        "SELECT 1 FROM purchases "
        "WHERE telegram_id = $1 AND item_key = $2 AND refunded_at IS NULL AND is_gift = FALSE "
        "LIMIT 1",
        telegram_id, item_key,
    )
    return row is not None


async def record_purchase(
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
    вдруг повторно доставит событие successful_payment. ON CONFLICT делает
    эту проверку атомарно (без гонки между SELECT и INSERT).

    is_gift=True — эта оплата сделана в подарок другому человеку (см.
    has_purchased(): такие записи не дают самому плательщику личный доступ).

    Возвращает True, если запись была реально добавлена.
    """
    pool = _get_pool()
    now = datetime.now()
    row = await pool.fetchrow(
        """
        INSERT INTO purchases (telegram_id, item_key, title, price_stars, purchased_at, charge_id, is_gift)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (charge_id) DO NOTHING
        RETURNING id
        """,
        telegram_id, item_key, title, price_stars, now, charge_id, is_gift,
    )
    return row is not None


async def mark_refunded(charge_id: str) -> Optional[dict]:
    """
    Помечает покупку с данным charge_id как возвращённую (refunded_at = сейчас).
    Возвращает словарь с данными покупки (telegram_id, item_key, title,
    price_stars), если запись была найдена и обновлена, иначе None. UPDATE ...
    RETURNING делает поиск и обновление одним атомарным запросом.
    """
    pool = _get_pool()
    row = await pool.fetchrow(
        """
        UPDATE purchases
        SET refunded_at = $1
        WHERE charge_id = $2 AND refunded_at IS NULL
        RETURNING telegram_id, item_key, title, price_stars
        """,
        datetime.now(), charge_id,
    )
    return dict(row) if row is not None else None


async def get_stats() -> dict:
    """
    Собирает агрегированную статистику для команды /stats:
    всего пользователей, новых пользователей сегодня, покупок и выручки за
    сегодня/за 7 дней/за всё время (без учёта возвратов; подарочные покупки
    в выручку и топ товаров ВХОДЯТ — это реальные деньги), топ-5 товаров по
    количеству продаж.
    """
    pool = _get_pool()
    now = datetime.now()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=6)

    total_users = await pool.fetchval("SELECT COUNT(*) FROM users")
    new_users_today = await pool.fetchval(
        "SELECT COUNT(*) FROM users WHERE first_seen >= $1", today_start
    )

    async def purchases_and_revenue(since: Optional[datetime]) -> tuple:
        if since is None:
            row = await pool.fetchrow(
                "SELECT COUNT(*), COALESCE(SUM(price_stars), 0) FROM purchases WHERE refunded_at IS NULL"
            )
        else:
            row = await pool.fetchrow(
                "SELECT COUNT(*), COALESCE(SUM(price_stars), 0) FROM purchases "
                "WHERE refunded_at IS NULL AND purchased_at >= $1",
                since,
            )
        return row[0], row[1]

    purchases_today, revenue_today = await purchases_and_revenue(today_start)
    purchases_week, revenue_week = await purchases_and_revenue(week_start)
    purchases_total, revenue_total = await purchases_and_revenue(None)

    # ВАЖНО при переносе с SQLite: SQLite позволяет SELECT title без него же в
    # GROUP BY, если группировка идёт по item_key (берёт "любое" значение).
    # PostgreSQL это запрещает — group by должен включать все выбираемые
    # неагрегированные колонки, поэтому title добавлен в GROUP BY. Отличие
    # проявится только если у одного item_key исторически менялось title.
    top_rows = await pool.fetch(
        """
        SELECT title, COUNT(*) as cnt, SUM(price_stars) as revenue
        FROM purchases
        WHERE refunded_at IS NULL
        GROUP BY item_key, title
        ORDER BY cnt DESC
        LIMIT 5
        """
    )
    top_products = [(r["title"], r["cnt"], r["revenue"]) for r in top_rows]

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

async def schedule_message(telegram_id: int, kind: str, item_key: str, delay_seconds: int) -> None:
    """Планирует отправку сообщения через delay_seconds секунд от текущего момента."""
    pool = _get_pool()
    now = datetime.now()
    due_at = now + timedelta(seconds=delay_seconds)
    await pool.execute(
        "INSERT INTO scheduled_messages (telegram_id, kind, item_key, due_at, created_at) "
        "VALUES ($1, $2, $3, $4, $5)",
        telegram_id, kind, item_key, due_at, now,
    )


async def cancel_scheduled(telegram_id: int, item_key: str, kind: Optional[str] = None) -> int:
    """
    Отменяет ещё не отправленные запланированные сообщения для этого
    пользователя и товара (например, когда пользователь уже оплатил счёт —
    напоминание о "брошенном счёте" больше не нужно). Если kind не указан —
    отменяет сразу все виды для этой пары telegram_id/item_key.
    Возвращает количество отменённых записей.
    """
    pool = _get_pool()
    now = datetime.now()
    if kind is None:
        rows = await pool.fetch(
            "UPDATE scheduled_messages SET cancelled_at = $1 "
            "WHERE telegram_id = $2 AND item_key = $3 AND sent_at IS NULL AND cancelled_at IS NULL "
            "RETURNING id",
            now, telegram_id, item_key,
        )
    else:
        rows = await pool.fetch(
            "UPDATE scheduled_messages SET cancelled_at = $1 "
            "WHERE telegram_id = $2 AND item_key = $3 AND kind = $4 AND sent_at IS NULL AND cancelled_at IS NULL "
            "RETURNING id",
            now, telegram_id, item_key, kind,
        )
    return len(rows)


async def pop_due_scheduled_messages(limit: int = 50) -> list:
    """
    Забирает уже назревшие (due_at <= сейчас), ещё не отправленные и не
    отменённые запланированные сообщения — и СРАЗУ помечает их как
    отправленные (sent_at = сейчас) ОДНИМ атомарным запросом (UPDATE ...
    WHERE id IN (SELECT ... с тем же условием) ... RETURNING), прежде чем
    вернуть их вызывающему коду. Это нужно, чтобы два подряд идущих тика
    фонового воркера не отправили одно и то же сообщение дважды. Если сама
    отправка потом не удастся (например, пользователь заблокировал бота) —
    запись просто останется помеченной как "отправленная" и не будет
    повторяться, что осознанный компромисс: лучше пропустить одно сообщение,
    чем зациклиться на нём.
    """
    pool = _get_pool()
    now = datetime.now()
    rows = await pool.fetch(
        """
        UPDATE scheduled_messages
        SET sent_at = $1
        WHERE id IN (
            SELECT id FROM scheduled_messages
            WHERE due_at <= $1 AND sent_at IS NULL AND cancelled_at IS NULL
            ORDER BY due_at
            LIMIT $2
        )
        RETURNING id, telegram_id, kind, item_key
        """,
        now, limit,
    )
    return [
        {"id": r["id"], "telegram_id": r["telegram_id"], "kind": r["kind"], "item_key": r["item_key"]}
        for r in rows
    ]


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

async def create_gift_code(
    code: str,
    item_key: str,
    title: str,
    price_stars: int,
    gifted_by: int,
    gifted_by_username: Optional[str],
) -> None:
    pool = _get_pool()
    await pool.execute(
        """
        INSERT INTO gift_codes (code, item_key, title, price_stars, gifted_by, gifted_by_username, created_at)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
        code, item_key, title, price_stars, gifted_by, gifted_by_username, datetime.now(),
    )


async def redeem_gift_code(code: str, redeemed_by: int) -> Optional[dict]:
    """
    Погашает подарочный код: если код существует и ещё не был погашен —
    атомарно (UPDATE ... RETURNING) отмечает его использованным этим
    пользователем и возвращает данные о товаре и дарителе. Если код не найден
    или уже погашен — возвращает None. Условие "redeemed_by IS NULL" прямо в
    самом запросе защищает от гонки, если два человека попытаются погасить
    один код одновременно — сработает только для одного из них.
    """
    pool = _get_pool()
    row = await pool.fetchrow(
        """
        UPDATE gift_codes
        SET redeemed_by = $1, redeemed_at = $2
        WHERE code = $3 AND redeemed_by IS NULL
        RETURNING item_key, title, price_stars, gifted_by
        """,
        redeemed_by, datetime.now(), code,
    )
    return dict(row) if row is not None else None