"""
backfill_purchases.py
======================
Разовый скрипт для добавления в users.db покупок, которые были сделаны
ДО того, как в боте появилась база данных (видны только в списке Stars
Transactions в Telegram, но не в users.db).

КАК ПОЛЬЗОВАТЬСЯ:
1. Ниже в списке ENTRIES для каждой покупки укажи настоящий telegram_id
   покупателя (замени None на число). Взять ID можно из истории
   уведомлений, которые бот шлёт тебе в админ-чат при каждой покупке —
   там есть строка вида "ID: `123456789`".
2. Один и тот же человек (например "$ir cartier" — 3 покупки) должен
   иметь ОДИНАКОВЫЙ telegram_id во всех своих записях.
3. Запусти: python backfill_purchases.py
   Скрипт можно запускать только один раз (проверяет дубликаты, но
   лучше не запускать повторно без необходимости).
4. Положи файл рядом с users.db (или поменяй db.DB_PATH).
"""

import sqlite3
from datetime import datetime

import db  # тот самый db.py, который уже используется в script.py

# Год не указан на скриншоте Stars Transactions — Telegram показывает его
# только для транзакций старше года. Проверь по факту и поменяй при
# необходимости.
YEAR = 2026

ENTRIES = [
    # (telegram_id, username_без_@,     full_name, item_key,   title,                          price_stars, "MM-DD HH:MM")
    (5784549535, "sasha_17919",          "Саша",         "prog_beg_1", "Программа: Fullbody Новичок", 49, "08-14 19:08"),
    (1857041337, "sir_cartier",  "Mart",           "prog_beg_1", "Программа: Fullbody Новичок", 49, "08-13 12:38"),
    (1857041337, "sir_cartier",  "Mart",           "ex_back",    "Гайд: Спина V формы",         25, "08-11 14:15"),
    (1857041337, "sir_cartier",  "Mart",           "ex_shoulders","Гайд: 3D Плечи",             25, "08-11 14:11"),
    (1857041337, "sir_cartier",  "Mart",           "ex_arms",    "Гайд: Руки",                  25, "08-11 14:06"),
    (5461192114, "pavlenoks7",          "Саша",         "ex_shoulders","Гайд: 3D Плечи",              1,  "08-10 22:55"),
    (1111111111, "aniwux",          "нюта",         "prog_beg_1", "Программа: Fullbody Новичок", 30, "08-08 01:13"),
]


def backfill():
    db.init_db()  # на случай, если таблиц ещё нет
    conn = sqlite3.connect(db.DB_PATH)

    added_users = 0
    added_purchases = 0
    skipped = []

    for telegram_id, username, full_name, item_key, title, price, dt_str in ENTRIES:
        if telegram_id is None:
            skipped.append((username or full_name, item_key, dt_str))
            continue

        purchased_at = datetime.strptime(f"{YEAR}-{dt_str}", "%Y-%m-%d %H:%M").strftime("%Y-%m-%d %H:%M:%S")

        # --- users: создаём, если ещё нет; first_seen/last_seen = дата этой покупки,
        #     если запись новая (реальный первый визит мог быть раньше — это лучшее,
        #     что можно восстановить задним числом).
        row = conn.execute(
            "SELECT telegram_id FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO users (telegram_id, username, full_name, first_seen, last_seen) "
                "VALUES (?, ?, ?, ?, ?)",
                (telegram_id, username, full_name, purchased_at, purchased_at),
            )
            added_users += 1

        # --- purchases: не дублируем одну и ту же покупку, если скрипт запустят дважды.
        dup = conn.execute(
            "SELECT 1 FROM purchases WHERE telegram_id = ? AND item_key = ? AND purchased_at = ?",
            (telegram_id, item_key, purchased_at),
        ).fetchone()
        if dup is None:
            conn.execute(
                "INSERT INTO purchases (telegram_id, item_key, title, price_stars, purchased_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (telegram_id, item_key, title, price, purchased_at),
            )
            added_purchases += 1

    conn.commit()
    conn.close()

    print(f"✅ Добавлено пользователей: {added_users}")
    print(f"✅ Добавлено покупок: {added_purchases}")
    if skipped:
        print("\n⚠️ Пропущено (не указан telegram_id):")
        for name, item_key, dt_str in skipped:
            print(f"   - {name} | {item_key} | {dt_str}")
        print("Заполни telegram_id в ENTRIES и запусти скрипт ещё раз — уже добавленные записи не задублируются.")


if __name__ == "__main__":
    backfill()