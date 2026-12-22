import asyncio
import json
import logging
import os
import secrets
from datetime import datetime, timedelta
from aiogram.filters import Command, CommandObject
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import CommandStart
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    LabeledPrice,
    PreCheckoutQuery,
    ErrorEvent,
)

import config
import db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("bot.log", encoding="utf-8"),
    ],
)

bot = Bot(token=config.BOT_TOKEN)
dp = Dispatcher()
router = Router()


@router.errors()
async def global_error_handler(event: ErrorEvent) -> bool:
    """
    Ловит любое необработанное исключение из хэндлеров этого роутера, чтобы
    оно не улетало молча в консоль, а пользователь не оставался без ответа.
    Логирует полный traceback и пытается вежливо ответить пользователю —
    в чат (для сообщений) или всплывающим алертом (для нажатий на кнопки).

    TelegramForbiddenError (пользователь заблокировал бота) обрабатывается
    отдельно и тихо: нет смысла логировать полный traceback и уж тем более
    пытаться отправить ЕМУ ЖЕ сообщение об ошибке — это гарантированно
    упадёт с той же самой ошибкой и просто задвоит лог. Вместо этого мы
    один раз коротко логируем факт и помечаем пользователя в БД — это
    пригодится, например, для будущей рассылки /broadcast, чтобы не тратить
    на него запросы.
    """
    if isinstance(event.exception, TelegramForbiddenError):
        user = None
        if event.update.message:
            user = event.update.message.from_user
        elif event.update.callback_query:
            user = event.update.callback_query.from_user

        if user is not None:
            await db.mark_user_blocked(user.id)
            logging.warning(f"Пользователь {user.id} заблокировал бота (Forbidden)")
        else:
            logging.warning("Получен Forbidden, но не удалось определить пользователя из апдейта")

        return True

    logging.exception(
        "Необработанное исключение при обработке апдейта: %r",
        event.update,
        exc_info=event.exception,
    )

    error_text_ru = "⚠️ Что-то пошло не так. Попробуйте ещё раз через пару секунд."

    try:
        if event.update.message:
            await event.update.message.answer(error_text_ru)
        elif event.update.callback_query:
            await event.update.callback_query.answer(error_text_ru, show_alert=True)
    except Exception:
        # Если даже сообщить об ошибке не получилось (например, чат недоступен) —
        # это не должно уронить сам обработчик ошибок.
        logging.exception("Не удалось отправить пользователю сообщение об ошибке")

    return True

USER_LANG = {}
PENDING_INVOICES = {}

# Промежуточные ответы квиза "Подбор программы", пока пользователь проходит
# 3 шага (см. process_quiz_*). Ключ — telegram_id, значение — dict с ответами.
# Хранится только в памяти: это не критичные данные, ничего страшного, если
# при перезапуске бота недопройденный квиз обнулится.
QUIZ_ANSWERS = {}

# Заполняется в main() через bot.get_me() — нужен для ссылок-приглашений на
# подарки вида t.me/<username>?start=redeem_<код>.
BOT_USERNAME = None

# ---------------------------------------------------------------------------
# ДОГРЕВ И НАПОМИНАНИЯ (маркетинг)
#
# Через сколько времени после получения бесплатного гайда прислать
# follow-up с апсейлом, и через сколько после открытия неоплаченного счёта
# напомнить о нём. Фактическая рассылка происходит в фоновом воркере
# scheduled_messages_worker() — см. main().
# ---------------------------------------------------------------------------
FREE_FOLLOWUP_DELAY_SECONDS = 24 * 60 * 60       # 1 день
ABANDONED_INVOICE_DELAY_SECONDS = 2 * 60 * 60    # 2 часа
SCHEDULED_WORKER_INTERVAL_SECONDS = 60           # как часто воркер проверяет БД

# Что предложить купить в догревающем сообщении после каждого бесплатного
# товара — ключ словаря соответствует item_key, который передаётся в
# db.schedule_message(..., kind="free_followup", item_key=...) в момент
# выдачи бесплатного гайда.
FREE_FOLLOWUP_CONTENT = {
    "ex_forearms": {
        "suggest_key": "bundle_all_muscles",
        "text_ru": (
            "👋 Как тебе бесплатный гайд по предплечьям?\n\n"
            "Если зашло — там ещё 7 групп мышц с таким же разбором техники, "
            "а полный комплект выходит дешевле, чем гайды по отдельности 👇"
        ),
        "text_en": (
            "👋 How did you like the free forearms guide?\n\n"
            "If it clicked — there are 7 more muscle groups with the same "
            "level of detail, and the full bundle is cheaper than buying "
            "them one by one 👇"
        ),
    },
    "sleep_guide": {
        "suggest_key": "prog_beg_1",
        "text_ru": (
            "😴 Как сон после гайда — получилось применить советы?\n\n"
            "Кстати, если ещё нет системной программы тренировок — "
            "вот с чего можно начать 👇"
        ),
        "text_en": (
            "😴 How's your sleep been since the guide — did any of the tips help?\n\n"
            "By the way, if you don't have a structured training program "
            "yet, here's a good place to start 👇"
        ),
    },
    "drying_day": {
        "suggest_key": "guide_kbzhu",
        "text_ru": (
            "🥗 Как тебе пример рациона на сушке?\n\n"
            "Если хочешь считать макросы под свою цель — вот гайд с полным "
            "расчётом КБЖУ 👇"
        ),
        "text_en": (
            "🥗 How did you like the sample cutting-diet day?\n\n"
            "If you want to calculate your own macros for your goal — "
            "here's the full nutrition & macro guide 👇"
        ),
    },
    # Догрев после прохождения квиза "Подбор программы" (см. process_quiz_days) —
    # ключ зависит от того, какую программу порекомендовал квиз этому человеку.
    "quiz_prog_beg_1": {
        "suggest_key": "prog_beg_1",
        "text_ru": (
            "🎯 Помнишь квиз по подбору программы? По твоим ответам мы "
            "рекомендовали Fullbody для новичка — она всё ещё ждёт тебя 👇"
        ),
        "text_en": (
            "🎯 Remember the program-finder quiz? Based on your answers we "
            "recommended the Beginner Fullbody program — it's still there "
            "waiting for you 👇"
        ),
    },
    "quiz_prog_exp_1": {
        "suggest_key": "prog_exp_1",
        "text_ru": (
            "🎯 Помнишь квиз по подбору программы? По твоим ответам мы "
            "рекомендовали сплит для опытных — она всё ещё ждёт тебя 👇"
        ),
        "text_en": (
            "🎯 Remember the program-finder quiz? Based on your answers we "
            "recommended the intermediate split program — it's still there "
            "waiting for you 👇"
        ),
    },
}

# Несоответствие "опыт ↔ дни в неделю" в квизе подбора программы: для каких
# комбинаций стоит сперва показать предупреждение, прежде чем выдать
# рекомендацию (см. process_quiz_days). Значение — какой текст показать:
# для новичка, выбравшего слишком много дней, или для опытного, выбравшего
# слишком мало. Комбинации, которых здесь нет, считаются нормальными и ведут
# сразу к результату.
QUIZ_MISMATCH_TEXT_KEY = {
    ("beginner", "mid"): "quiz_mismatch_beginner",
    ("beginner", "high"): "quiz_mismatch_beginner",
    ("experienced", "low"): "quiz_mismatch_experienced",
}

# ---------------------------------------------------------------------------
# ПАМЯТЬ О ПОЛЬЗОВАТЕЛЯХ И ПОКУПКАХ
#
#   Пользователь → оплачивает Stars
#         ↓
#   successful_payment
#         ↓
#     users.db (SQLite)
#         ↓
#     таблица purchases
#
# Вся логика хранения переехала в отдельный модуль db.py (таблицы users и
# purchases в users.db). has_purchased используется и как флаг "уже куплено"
# (чтобы при повторном нажатии "Купить" не выставлять счёт повторно, а сразу
# присылать уже оплаченный файл бесплатно), и одновременно каждая покупка
# лежит в purchases как полноценная запись в БД.
# ---------------------------------------------------------------------------
has_purchased = db.has_purchased

# ---------------------------------------------------------------------------
# АВТОМАТИЧЕСКОЕ ХРАНЕНИЕ FILE_ID ГАЙДОВ (RU + EN)
#
# Все PDF-гайды (сон + все группы мышц), в двух языковых версиях, хранятся в
# одном текстовом JSON-файле. Как только админ присылает боту PDF с
# "правильным" именем файла (см. словарь GUIDE_FILENAME_MAP ниже), его
# file_id автоматически дописывается в этот файл и подставляется в каталог
# товаров PRODUCTS — руками ничего менять не нужно.
#
# Имя файла БЕЗ суффикса "_eng" → русская версия.
# Имя файла С суффиксом "_eng" (перед .pdf) → английская версия.
# Если для какого-то языка версия ещё не загружена, бот отправит ту версию,
# что есть — это лучше, чем отправить пустой файл.
# ---------------------------------------------------------------------------
GUIDE_FILE_IDS_PATH = "guide_file_ids.json"

# Какое имя файла соответствует какому товару в каталоге PRODUCTS и какому языку.
# Ключ словаря — имя файла (нижний регистр), значение — (product_key, lang).
GUIDE_FILENAME_MAP = {
    "bzhu_guide.pdf": ("guide_kbzhu", "ru"),
    "bzhu_guide_eng.pdf": ("guide_kbzhu", "en"),

    "son_vosstanovlenie_i_trenirovki.pdf": ("guide_sleep", "ru"),
    "son_vosstanovlenie_i_trenirovki_eng.pdf": ("guide_sleep", "en"),

    "predplechya.pdf": ("ex_forearms", "ru"),
    "predplechya_eng.pdf": ("ex_forearms", "en"),

    "plechi.pdf": ("ex_shoulders", "ru"),
    "plechi_eng.pdf": ("ex_shoulders", "en"),

    "grud.pdf": ("ex_chest", "ru"),
    "grud_eng.pdf": ("ex_chest", "en"),

    "ruki.pdf": ("ex_arms", "ru"),
    "ruki_eng.pdf": ("ex_arms", "en"),

    "nogi.pdf": ("ex_legs", "ru"),
    "nogi_eng.pdf": ("ex_legs", "en"),

    "press.pdf": ("ex_abs", "ru"),
    "press_eng.pdf": ("ex_abs", "en"),

    "spina.pdf": ("ex_back", "ru"),
    "spina_eng.pdf": ("ex_back", "en"),

    "bundle_all_muscles.pdf": ("bundle_all_muscles", "ru"),
    "bundle_all_muscles_eng.pdf": ("bundle_all_muscles", "en"),

    "prog_beginner.pdf": ("prog_beg_1", "ru"),
    "prog_beginner_eng.pdf": ("prog_beg_1", "en"),

    "prog_experienced.pdf": ("prog_exp_1", "ru"),
    "prog_experienced_eng.pdf": ("prog_exp_1", "en"),

    "bundle_all_programs.pdf": ("bundle_all_programs", "ru"),
    "bundle_all_programs_eng.pdf": ("bundle_all_programs", "en"),

    # Видео-разборы техники — по той же схеме, что и PDF: если отправить видео
    # БОТУ КАК ФАЙЛ (📎 → «Файл», а не через галерею/видеокружок) с одним из
    # этих имён, оно ловится тем же catch_doc_id() и мгновенно подключается —
    # Telegram сохраняет оригинальное имя файла только при отправке именно как
    # файл, поэтому это важно. Видео для платных групп мышц — это бонус: если
    # для конкретной группы видео не подключено, гайд всё равно продаётся и
    # доставляется, просто без видео-довеска (см. send_video_bonus_if_available).
    "predplechya_video.mp4": ("ex_forearms_video", "ru"),
    "predplechya_video_eng.mp4": ("ex_forearms_video", "en"),

    "plechi_video.mp4": ("ex_shoulders_video", "ru"),
    "plechi_video_eng.mp4": ("ex_shoulders_video", "en"),

    "grud_video.mp4": ("ex_chest_video", "ru"),
    "grud_video_eng.mp4": ("ex_chest_video", "en"),

    "ruki_video.mp4": ("ex_arms_video", "ru"),
    "ruki_video_eng.mp4": ("ex_arms_video", "en"),

    "nogi_video.mp4": ("ex_legs_video", "ru"),
    "nogi_video_eng.mp4": ("ex_legs_video", "en"),

    "press_video.mp4": ("ex_abs_video", "ru"),
    "press_video_eng.mp4": ("ex_abs_video", "en"),

    "spina_video.mp4": ("ex_back_video", "ru"),
    "spina_video_eng.mp4": ("ex_back_video", "en"),
}

# Человекочитаемые названия для сообщений в чате.
# Старые товары, объединённые с другими: ключ -> актуальный товар.
# Нужно для старых кнопок, счетов, напоминаний и подарочных ссылок.
ITEM_ALIASES = {"guide_top_foods": "guide_kbzhu"}

GUIDE_TITLES = {
    "guide_kbzhu": "КБЖУ и питание",
    "guide_sleep": "Сон",
    "ex_forearms": "Предплечья",
    "ex_forearms_video": "Предплечья (видео)",
    "ex_shoulders": "Плечи",
    "ex_shoulders_video": "Плечи (видео)",
    "ex_chest": "Грудь",
    "ex_chest_video": "Грудь (видео)",
    "ex_arms": "Руки",
    "ex_arms_video": "Руки (видео)",
    "ex_legs": "Ноги",
    "ex_legs_video": "Ноги (видео)",
    "ex_abs": "Пресс",
    "ex_abs_video": "Пресс (видео)",
    "ex_back": "Спина",
    "ex_back_video": "Спина (видео)",
    "bundle_all_muscles": "Все гайды (комплект)",
    "prog_beg_1": "Программа: Новичок",
    "prog_exp_1": "Программа: Опытный",
    "bundle_all_programs": "Все программы (комплект)",
}


def _guide_id_key(product_key: str, lang: str) -> str:
    return f"{product_key}:{lang}"


def _load_guide_file_ids() -> dict:
    """Загружает словарь {"product_key:lang": file_id} из JSON-файла на диске."""
    if not os.path.exists(GUIDE_FILE_IDS_PATH):
        data = {}
    else:
        try:
            with open(GUIDE_FILE_IDS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            data = {}

    # Разовая миграция со старых форматов, если они остались с прошлых версий
    # бота и новый формат "product_key:lang" ещё не создавался.
    changed = False

    # 1) Совсем старые отдельные .txt файлы (до общего JSON).
    legacy_txt_files = {
        "guide_sleep": "sleep_guide_file_id.txt",
        "ex_forearms": "forearms_guide_file_id.txt",
    }
    for key, legacy_path in legacy_txt_files.items():
        ru_key = _guide_id_key(key, "ru")
        if ru_key not in data and os.path.exists(legacy_path):
            with open(legacy_path, "r", encoding="utf-8") as f:
                legacy_id = f.read().strip()
            if legacy_id:
                data[ru_key] = legacy_id
                changed = True

    # 2) Промежуточный формат общего JSON без языкового суффикса
    #    (просто {"product_key": file_id}) — считаем это русской версией.
    for key in list(data.keys()):
        if ":" not in key:
            ru_key = _guide_id_key(key, "ru")
            if ru_key not in data:
                data[ru_key] = data[key]
                changed = True
            del data[key]
            changed = True

    if changed:
        _save_guide_file_ids(data)

    return data


def _save_guide_file_ids(data: dict) -> None:
    with open(GUIDE_FILE_IDS_PATH, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


GUIDE_FILE_IDS = _load_guide_file_ids()


def get_guide_file_id(product_key: str, lang: str) -> str:
    """
    Возвращает file_id гайда под нужный язык. Если версии под этот язык ещё
    нет, но есть под другой — отдаёт её, чтобы пользователь не остался без
    файла вовсе, пока не загружена вторая языковая версия.
    """
    primary = GUIDE_FILE_IDS.get(_guide_id_key(product_key, lang), "")
    if primary:
        return primary
    other_lang = "en" if lang == "ru" else "ru"
    return GUIDE_FILE_IDS.get(_guide_id_key(product_key, other_lang), "")


def resolve_file_id(item_key: str, lang: str) -> str:
    """
    Универсальный способ получить file_id для отправки пользователю.
    Для гайдов из GUIDE_FILENAME_MAP (сон + группы мышц + программы + оба
    бандла) id зависит от языка и хранится в GUIDE_FILE_IDS. Для остальных
    товаров (КБЖУ, топ-продукты) — это статичный "file_id" прямо в каталоге
    PRODUCTS.
    """
    item_key = ITEM_ALIASES.get(item_key, item_key)
    if item_key in GUIDE_TITLES:
        return get_guide_file_id(item_key, lang)
    return PRODUCTS.get(item_key, {}).get("file_id", "")


# Из каких отдельных гайдов состоит бандл "Все гайды" (bundle_all_muscles).
# При покупке этого бандла пользователю приходят все эти файлы ПО ОТДЕЛЬНОСТИ
# (каждый своим сообщением-документом), а не один общий объединённый PDF —
# так удобнее ориентироваться и переключаться между мышечными группами.
BUNDLE_MUSCLE_ITEM_KEYS = ["ex_forearms", "ex_shoulders", "ex_chest", "ex_arms", "ex_legs", "ex_abs", "ex_back"]


async def send_muscle_bundle(chat_id: int, lang: str) -> list:
    """
    Отправляет отдельным сообщением файл каждой мышечной группы вместо одного
    объединённого PDF для bundle_all_muscles. Возвращает список item_key, для
    которых не нашёлся file_id или отправка не удалась — вызывающий код
    использует это, чтобы предупредить админа и дать ему выслать недостающее
    вручную. Если для какой-то группы подключён видео-разбор — он идёт
    следом за PDF этой же группы бонусом (см. send_video_bonus_if_available).
    """
    missing = []
    for key in BUNDLE_MUSCLE_ITEM_KEYS:
        file_id = resolve_file_id(key, lang)
        if not file_id:
            missing.append(key)
            continue
        try:
            await bot.send_document(chat_id=chat_id, document=file_id, caption=GUIDE_TITLES[key])
        except Exception:
            logging.exception(f"Failed to deliver bundle file {key} to chat_id={chat_id}")
            missing.append(key)
            continue
        await send_video_bonus_if_available(chat_id, key, lang)
    return missing


async def send_video_bonus_if_available(chat_id: int, item_key: str, lang: str) -> None:
    """
    Если для этой мышечной группы подключён видео-разбор техники (см.
    GUIDE_FILENAME_MAP, ключи вида "<item_key>_video"), отправляет его следом
    за PDF-гайдом как бонус. Видео — это ДОВЕСОК, а не отдельный обязательный
    товар: если для какой-то группы видео ещё не загружено, функция просто
    тихо ничего не делает — гайд всё равно уже доставлен, ничего не сломано.
    """
    video_key = f"{item_key}_video"
    if video_key not in GUIDE_TITLES:
        return

    video_file_id = get_guide_file_id(video_key, lang)
    if not video_file_id:
        return

    try:
        await bot.send_document(
            chat_id=chat_id,
            document=video_file_id,
            caption="🎥 Видео-разбор техники в довесок к гайду 💪" if lang == "ru"
            else "🎥 Bonus technique video breakdown 💪"
        )
    except Exception:
        logging.exception(f"Failed to deliver bonus video {video_key} to chat_id={chat_id}")

# 1. ТЕКСТЫ И ИНТЕРФЕЙС
TEXTS = {
    "ru": {
        "welcome_lang": "👋 Выберите язык / Choose language:",
        "main_menu": "🏋️ **Главное меню**. Выберите раздел:",
        "btn_guides": "📚 Гайды",
        "btn_lang": "🌐 Сменить язык",
        "btn_contact_author": "👤 Связаться с автором",
        "guides_menu": "🎯 Выберите интересующий раздел гайдов:",

        "cat_exercises": "💪 Упражнения",
        "cat_kbzhu": "🥗 КБЖУ и Питание",
        "cat_programs": "📋 Программы",
        "cat_sleep": "😴 Гайд на сон",

        "exercises_desc": (
            "💪 **База знаний: Пошаговый разбор техники упражнений**\n\n"
            "Я собрал для тебя видео-гайды с идеальной биомеханикой, чтобы каждое "
            "повторение шло прямо в целевую мышцу, а не в суставы.\n\n"
            "🎁 **Начни прямо сейчас:** Забирай гайд на **Предплечья абсолютно бесплатно** — "
            "оцени формат, подачу и качество разбора!\n\n"
            "📌 **Что внутри каждого гайда:**\n"
            "• Видео с четкой траекторией движения без «воды»\n"
            "• Разбор 3 главных ошибок, убивающих прогресс\n"
            "• Фишки для максимальной гипертрофии и эстетики\n\n"
            "🏆 **Полный комплект (все гайды)** — всего 194⭐, экономия 15%\n\n"
            "Жми на кнопку ниже, чтобы забрать бесплатный гайд или открыть доступ к остальным группам мышц 👇\n\n"
            "**💪 Выбери интересующую группу мышц:**\n\n"
            "💡 Стоимость каждого гайда определена индивидуально с учётом его ценности и содержания."
        ),

        "programs_desc": (
            "📋 **Полные программы тренировок**\n\n"
            "Грамотно структурированные тренировочные планы под любой стаж. "
            "Каждая программа — это готовая система «бери и делай», созданная для "
            "максимальной гипертрофии без перетренированности.\n\n"
            "📌 **Что внутри каждой программы:**\n"
            "• Четкая структура подходов, повторений и отдыха\n"
            "• Алгоритм прогрессии нагрузок для постоянного роста\n"
            "• Пошаговая замена упражнений под оборудование твоего зала\n"
            "• Видео-разборы техники к каждому упражнению\n\n"
            "🟢 **Новичок** — Fullbody на 3 дня в неделю\n"
            "🟡 **Опытный** — Верх/Низ либо Тяни/Толкай/Ноги\n"
            "🏆 **Все программы сразу** — с экономией 32%\n\n"
            "Выбери свой уровень и забирай готовый план 👇"
        ),

        "btn_quiz": "🎯 Подобрать программу",
        "quiz_q1_title": "🎯 **Подбор программы**\n\nШаг 1/3. Какая у тебя сейчас цель?",
        "quiz_goal_bulk": "💪 Набор массы",
        "quiz_goal_cut": "🔥 Похудение / сушка",
        "quiz_goal_maintain": "⚖️ Поддержание формы",

        "quiz_q2_title": "Шаг 2/3. Какой у тебя опыт тренировок?",
        "quiz_exp_beginner": "🟢 Новичок (меньше 1 года)",
        "quiz_exp_experienced": "🟡 Есть опыт (1+ год)",

        "quiz_q3_title": "Шаг 3/3. Сколько дней в неделю реально можешь тренироваться?",
        "quiz_days_low": "2–3 дня",
        "quiz_days_mid": "4–5 дней",
        "quiz_days_high": "6+ дней",

        "quiz_result_title": "🎯 **Твоя программа готова!**\n\n{program_note}",
        "quiz_program_note_beginner": "Fullbody 3 раза в неделю — оптимальный старт для новичка: достаточно нагрузки и времени на восстановление.",
        "quiz_program_note_experienced": "Сплит (Верх/Низ либо Тяни/Толкай/Ноги) — то, что подойдёт под твой уровень опыта и позволит прогрессировать быстрее.",
        "quiz_addon_note": "А под твою цель — вот гайд по питанию, который закроет вопрос с рационом:",
        "btn_quiz_restart": "🔄 Пройти квиз заново",

        "quiz_mismatch_beginner": (
            "⚠️ **Небольшая корректировка**\n\n"
            "При опыте меньше года частые тренировки — это риск перетренированности "
            "и травм, а не более быстрый результат. Для новичка эффективнее и "
            "безопаснее 2–3 тренировки в неделю."
        ),
        "quiz_mismatch_experienced": (
            "⚠️ **Небольшая корректировка**\n\n"
            "С опытом от 1 года ты, скорее всего, недополучаешь результат при "
            "2–3 тренировках в неделю — сплит на 4–5 дней даст заметно больше прогресса."
        ),
        "btn_quiz_confirm_anyway": "✅ Всё равно показать программу",

        "nutrition_desc": (
            "🥗 **Раздел: Питание, КБЖУ и Трансформация**\n\n"
            "Питание — это 70% успеха в построении качественного, сухого и рельефного тела. "
            "Забудь про жесткие диеты и голодание: здесь только рабочие инструменты для построения "
            "гибкого рациона под твои цели.\n\n"
            "🎁 **Оцени мой подход:** Забирай полный разбор моего личного рациона на сушке бесплатно!\n\n"
            "Выбери интересующий материал ниже 👇"
        ),

        "sleep_desc": (
            "😴 **Гайд на сон и восстановление**\n\n"
            "Сон — одна из ключевых частей восстановления после тренировок. Пока ты спишь, организм "
            "восстанавливается, а тело и нервная система получают время для отдыха и адаптации к нагрузке.\n\n"
            "💤 Если ты регулярно тренируешься, хороший сон помогает лучше восстанавливаться, "
            "сохранять работоспособность и стабильнее прогрессировать.\n\n"
            "🎁 **Полный гайд на сон абсолютно бесплатный.** Никаких оплат и скрытых условий — "
            "просто забери его и используй в своей тренировочной рутине.\n\n"
            "Внутри — подробный разбор сна, восстановления, признаков перегрузки, вечерних тренировок "
            "и питания перед сном. Нажми кнопку ниже 👇"
        ),

        "back": "⬅️ Назад",
        "success_pay": "✅ **Оплата прошла успешно!** Ваш файл загружается...",
        "already_purchased": "✅ Ты уже покупал «{title}» — вот файл ещё раз, платить повторно не нужно:",

        "abandoned_invoice_reminder": (
            "👋 Похоже, оплата «{title}» не завершилась.\n\n"
            "Если передумал(а) — ничего страшного. Если были технические "
            "проблемы или вопрос по оплате — просто напиши сюда, помогу 👇"
        ),
        "abandoned_gift_reminder": (
            "🎁 Похоже, оплата подарка «{title}» не завершилась.\n\n"
            "Если передумал(а) — ничего страшного. Если были проблемы с "
            "оплатой — просто напиши сюда 👇"
        ),

        "btn_gift": "🎁 Подарить другу",
        "gift_catalog_title": "🎁 Выбери, что хочешь подарить другу — ссылку для получения пришлём после оплаты:",
        "gift_link_message": (
            "🎁 **Готово!** Перешли эту ссылку другу в любом мессенджере — "
            "как только он нажмёт в ней /start, гайд «{title}» придёт ему "
            "бесплатно:\n\n{link}"
        ),
        "gift_redeemed_for_recipient": "🎁 Тебе подарили «{title}»! Забирай файл:",
        "gift_already_used": "⚠️ Эта подарочная ссылка уже была использована или недействительна.",
        "gift_redeemed_notify_gifter": "🎉 Твой подарок «{title}» получен другом!",

        "free_forearms_title": "🎁 **Бесплатный гайд: Мощные предплечья**\n\nВыбери удобный формат изучения техники:",
        "btn_download_pdf": "📄 Скачать PDF-гайд",
        "btn_watch_video": "🎥 Смотреть видео-разбор",
        "back_to_muscles": "⬅️ Назад в меню мышц",
        "back_to_nutrition": "⬅️ Назад в меню питания",
        "video_not_connected": "⚠️ Видео-разбор для этого раздела пока не подключён.",

        "btn_drying_day_free": "🎁 Один день моего рациона на сушке (Бесплатно)",
        "drying_day_text": (
            "🔥 **Один день моего рациона на сушке (Разбор КБЖУ)**\n\n"
            "🎯 **Цель:** Сохранение мышечной массы и точечное сжигание жира.\n"
            "📊 **Итоговые макросы дня:** ~2200 ккал | Б: 180g | Ж: 60g | У: 235g\n\n"
            "🥣 **Прием 1 (Завтрак):**\n"
            "• Овсянка (70g сухой) + 1 скуп протеина\n"
            "• Яйца (2 целых + 2 белка)\n"
            "• Ягоды (100g)\n\n"
            "🍗 **Прием 2 (Обед):**\n"
            "• Куриное филе или индейка (180g)\n"
            "• Гречка или рис (60g сухой)\n"
            "• Свежие огурцы/томаты + 1 ч.л. оливкового масла\n\n"
            "🥑 **Прием 3 (Перекус перед тренировкой):**\n"
            "• Рисовые хлебцы (3 шт) + арахисовая паста (15g)\n"
            "• Изолят белка / Творог 0.1% (200g)\n\n"
            "🥩 **Прием 4 (Ужин):**\n"
            "• Нежирная рыба (треска/минтай) или тунец (200g)\n"
            "• Большой микс зеленых овощей / брокколи\n\n"
            "💡 **Главная фишка:** Никаких резких ограничений — держим объемы за счет клетчатки и "
            "нежирного белка!"
        )
    },
    "en": {
        "welcome_lang": "👋 Choose your language:",
        "main_menu": "🏋️ **Main Menu**. Choose a category:",
        "btn_guides": "📚 Guides",
        "btn_lang": "🌐 Change Language",
        "btn_contact_author": "👤 Contact the Author",
        "guides_menu": "🎯 Select a guide category:",

        "cat_exercises": "💪 Exercises",
        "cat_kbzhu": "🥗 Nutrition & Macros",
        "cat_programs": "📋 Programs",
        "cat_sleep": "😴 Sleep Guide",

        "exercises_desc": (
            "💪 **Knowledge Base: Step-by-Step Exercise Technique**\n\n"
            "I've put together video guides with optimal biomechanics so every rep hits "
            "the target muscle, not your joints.\n\n"
            "🎁 **Start right now:** Grab the **Forearms guide completely free** — check "
            "out the format, delivery, and quality of the breakdown!\n\n"
            "📌 **What's inside every guide:**\n"
            "• Video with a clear movement path, no filler\n"
            "• Breakdown of the 3 biggest mistakes killing your progress\n"
            "• Tips for maximum hypertrophy and aesthetics\n\n"
            "🏆 **All Guides bundle** — only 194⭐, save 15%\n\n"
            "Click below to get your free guide or unlock the remaining muscle groups 👇\n\n"
            "**💪 Pick the muscle group you're interested in:**\n\n"
            "💡 Each guide's price is set individually based on its value and content."
        ),

        "programs_desc": (
            "📋 **Full Workout Programs**\n\n"
            "Step-by-step training plans tailored to your experience level. "
            "Designed for maximum hypertrophy without overtraining.\n\n"
            "🟢 **Beginner** — Fullbody, 3 days a week\n"
            "🟡 **Intermediate** — Upper/Lower or Push/Pull/Legs\n"
            "🏆 **All Bundle** — every program, save 32%\n\n"
            "Select your level below 👇"
        ),

        "btn_quiz": "🎯 Find My Program",
        "quiz_q1_title": "🎯 **Program Finder**\n\nStep 1/3. What's your current goal?",
        "quiz_goal_bulk": "💪 Build muscle",
        "quiz_goal_cut": "🔥 Lose fat / cutting",
        "quiz_goal_maintain": "⚖️ Maintain my current shape",

        "quiz_q2_title": "Step 2/3. What's your training experience?",
        "quiz_exp_beginner": "🟢 Beginner (less than 1 year)",
        "quiz_exp_experienced": "🟡 Experienced (1+ years)",

        "quiz_q3_title": "Step 3/3. How many days a week can you realistically train?",
        "quiz_days_low": "2–3 days",
        "quiz_days_mid": "4–5 days",
        "quiz_days_high": "6+ days",

        "quiz_result_title": "🎯 **Your program is ready!**\n\n{program_note}",
        "quiz_program_note_beginner": "Fullbody 3x a week is the optimal start for a beginner — enough stimulus with proper recovery time.",
        "quiz_program_note_experienced": "A split (Upper/Lower or Push/Pull/Legs) fits your experience level and will help you progress faster.",
        "quiz_addon_note": "And for your goal, here's a nutrition guide to round it out:",
        "btn_quiz_restart": "🔄 Retake the Quiz",

        "quiz_mismatch_beginner": (
            "⚠️ **A quick adjustment**\n\n"
            "With less than a year of experience, training too often raises the "
            "risk of overtraining and injury rather than speeding up progress. "
            "2–3 sessions a week is more effective and safer for a beginner."
        ),
        "quiz_mismatch_experienced": (
            "⚠️ **A quick adjustment**\n\n"
            "With 1+ years of experience, 2–3 sessions a week likely leaves "
            "progress on the table — a 4–5 day split will get you noticeably "
            "better results."
        ),
        "btn_quiz_confirm_anyway": "✅ Show the program anyway",

        "nutrition_desc": (
            "🥗 **Nutrition & Macro Section**\n\n"
            "Nutrition is 70% of building a lean and aesthetic physique. "
            "Learn how to calculate your macros and stick to a flexible diet.\n\n"
            "Select an option below 👇"
        ),

        "sleep_desc": (
            "😴 **Sleep & Recovery Guide**\n\n"
            "Sleep is one of the key parts of recovery after training. While you sleep, your body and "
            "nervous system get time to recover and adapt to training stress.\n\n"
            "💤 If you train regularly, quality sleep can help you recover better, stay productive and "
            "progress more consistently.\n\n"
            "🎁 **The full sleep guide is absolutely free.** No payment and no hidden conditions — "
            "just take it and use it in your training routine.\n\n"
            "Inside: sleep and recovery, signs of overload, evening training and nutrition before bed. "
            "Tap the button below 👇"
        ),

        "back": "⬅️ Back",
        "success_pay": "✅ **Payment successful!** Downloading your file...",
        "already_purchased": "✅ You already purchased «{title}» — here's the file again, no need to pay twice:",

        "abandoned_invoice_reminder": (
            "👋 Looks like the payment for «{title}» didn't go through.\n\n"
            "No worries if you changed your mind. If there was a technical "
            "issue or a question about payment — just message me here 👇"
        ),
        "abandoned_gift_reminder": (
            "🎁 Looks like the payment for the gift «{title}» didn't go through.\n\n"
            "No worries if you changed your mind. If there was an issue with "
            "the payment — just message me here 👇"
        ),

        "btn_gift": "🎁 Gift to a Friend",
        "gift_catalog_title": "🎁 Choose what to gift a friend — we'll send you a link to share after payment:",
        "gift_link_message": (
            "🎁 **All set!** Forward this link to your friend in any messenger — "
            "as soon as they tap /start on it, the «{title}» guide will land in "
            "their chat for free:\n\n{link}"
        ),
        "gift_redeemed_for_recipient": "🎁 You've been gifted «{title}»! Here's your file:",
        "gift_already_used": "⚠️ This gift link has already been used or is invalid.",
        "gift_redeemed_notify_gifter": "🎉 Your gift «{title}» has been claimed by your friend!",

        "free_forearms_title": "🎁 **Free Guide: Powerful Forearms**\n\nChoose your preferred way to learn the technique:",
        "btn_download_pdf": "📄 Download PDF Guide",
        "btn_watch_video": "🎥 Watch Video Breakdown",
        "back_to_muscles": "⬅️ Back to Muscles Menu",
        "back_to_nutrition": "⬅️ Back to Nutrition Menu",
        "video_not_connected": "⚠️ The video breakdown for this section isn't connected yet.",

        "btn_drying_day_free": "🎁 A Day of My Cutting Diet (Free)",
        "drying_day_text": (
            "🔥 **A Full Day of My Cutting Diet (Macros Breakdown)**\n\n"
            "🎯 **Goal:** Preserving muscle mass while targeting fat loss.\n"
            "📊 **Total daily macros:** ~2200 kcal | P: 180g | F: 60g | C: 235g\n\n"
            "🥣 **Meal 1 (Breakfast):**\n"
            "• Oats (70g dry) + 1 scoop of protein\n"
            "• Eggs (2 whole + 2 whites)\n"
            "• Berries (100g)\n\n"
            "🍗 **Meal 2 (Lunch):**\n"
            "• Chicken breast or turkey (180g)\n"
            "• Buckwheat or rice (60g dry)\n"
            "• Fresh cucumbers/tomatoes + 1 tsp olive oil\n\n"
            "🥑 **Meal 3 (Pre-workout snack):**\n"
            "• Rice cakes (3 pcs) + peanut butter (15g)\n"
            "• Whey isolate / 0.1% cottage cheese (200g)\n\n"
            "🥩 **Meal 4 (Dinner):**\n"
            "• Lean fish (cod/pollock) or tuna (200g)\n"
            "• A big mix of green vegetables / broccoli\n\n"
            "💡 **Main trick:** No harsh restrictions — we keep the volume high through fiber and lean "
            "protein!"
        )
    }
}

# 2. КАТАЛОГ ТОВАРОВ
#
# label_ru / label_en — иконка + короткое название для кнопки (БЕЗ цены).
# badge_ru / badge_en — необязательная приписка после цены (например, про скидку).
# Сама цена в кнопке НИГДЕ не хардкодится — она берётся из "price" функцией
# product_button_text() ниже. Если поменять "price" здесь — кнопка и реальный
# счёт на оплату автоматически останутся синхронными.
PRODUCTS = {
    # Гайды по питанию
    "guide_kbzhu": {"title_ru": "Гайд по КБЖУ и питанию", "title_en": "Nutrition & Macro Guide", "price": 58,
                    "label_ru": "📘 КБЖУ, питание и топ продуктов", "label_en": "📘 Macros, Nutrition & Top Foods"},
    # Объединён с guide_kbzhu и скрыт из меню. Не удалять: на ключ ссылаются
    # старые покупки, счета и подарочные ссылки.
    "guide_top_foods": {"title_ru": "Гайд: Топ блюд и продуктов для добора БЖУ",
                        "title_en": "Top Foods for Macros Guide", "price": 46, "file_id": "FILE_ID_TOP_FOODS",
                        "label_ru": "🍳 Лучшие блюда и продукты для добора БЖУ",
                        "label_en": "🍳 Best Foods & Meals to Hit Your Macros"},

    "guide_sleep": {"title_ru": "Полный гайд на сон", "title_en": "Full Sleep Guide", "price": 0},

    # Мышечные группы (file_id подставляется динамически под язык пользователя
    # через get_guide_file_id() — см. GUIDE_FILENAME_MAP выше)
    "ex_forearms": {"title_ru": "Гайд: Предплечья", "title_en": "Forearms Guide", "price": 0,
                    "label_ru": "🎁 Предплечья", "label_en": "🎁 Forearms"},
    "ex_shoulders": {"title_ru": "Гайд: 3D Плечи", "title_en": "3D Shoulders Guide", "price": 51,
                     "label_ru": "💪 3D Плечи", "label_en": "💪 3D Shoulders"},
    "ex_chest": {"title_ru": "Гайд: Грудь", "title_en": "Chest Guide", "price": 39,
                "label_ru": "💥 Грудь", "label_en": "💥 Chest"},
    "ex_arms": {"title_ru": "Гайд: Руки", "title_en": "Arms Guide", "price": 39,
               "label_ru": "💪 Руки", "label_en": "💪 Arms"},
    "ex_legs": {"title_ru": "Гайд: Ноги", "title_en": "Legs Guide", "price": 22,
               "label_ru": "🦵 Ноги", "label_en": "🦵 Legs"},
    "ex_abs": {"title_ru": "Гайд: Пресс", "title_en": "Abs Guide", "price": 33,
              "label_ru": "🔥 Пресс", "label_en": "🔥 Abs"},
    "ex_back": {"title_ru": "Гайд: Спина V формы", "title_en": "V-Shape Back Guide", "price": 45,
               "label_ru": "🏔️ Спина V", "label_en": "🏔️ V-Back"},
    "bundle_all_muscles": {"title_ru": "Все гайды (Полный комплект)", "title_en": "Full Bundle (All Guides)",
                           "price": 194,
                           "label_ru": "🏆 Все сразу", "label_en": "🏆 All Bundle",
                           "badge_ru": "[Экономия 15%]", "badge_en": "[Save 15%]"},

    # Программы тренировок (file_id тоже подставляется динамически под язык
    # пользователя — см. GUIDE_FILENAME_MAP выше)
    "prog_beg_1": {"title_ru": "Программа: Fullbody Новичок", "title_en": "Program: Fullbody Beginner", "price": 79,
                   "label_ru": "🟢 Новичок: Fullbody (3 дня)", "label_en": "🟢 Beginner: Fullbody (3 Days)"},
    "prog_exp_1": {"title_ru": "Программа: Опытный (Верх/Низ или Тяни/Толкай/Ноги)",
                   "title_en": "Program: Intermediate (Upper/Lower or PPL)", "price": 139,
                   "label_ru": "🟡 Опытный: Верх/Низ либо Тяни/Толкай/Ноги", "label_en": "🟡 Pro: Upper/Lower or PPL"},
    "bundle_all_programs": {"title_ru": "Комплект: Все программы тренировок", "title_en": "All Workout Programs Bundle",
                            "price": 148,
                            "label_ru": "🏆 Всё сразу", "label_en": "🏆 All Bundle"}
}


def product_button_text(item_key: str, lang: str) -> str:
    """
    Собирает подпись кнопки для товара из PRODUCTS: label + цена.
    Цена берётся из PRODUCTS[item_key]["price"] — единственного места, где
    она хранится, поэтому кнопка и реальный счёт на оплату (LabeledPrice в
    process_buy_item) никогда не могут разъехаться.
    """
    product = PRODUCTS[item_key]
    label = product.get(f"label_{lang}", product[f"title_{lang}"])
    price = product["price"]

    if price == 0:
        price_text = "БЕСПЛАТНО" if lang == "ru" else "FREE"
    else:
        price_text = f"{price}⭐️"

    text = f"{label} — {price_text}"

    badge = product.get(f"badge_{lang}")
    if badge:
        text += f" {badge}"

    return text


def get_lang(user_id: int) -> str:
    return USER_LANG.get(user_id, "ru")


async def clear_previous_invoice(user_id: int):
    if user_id in PENDING_INVOICES:
        msg_id = PENDING_INVOICES.pop(user_id)
        try:
            await bot.delete_message(chat_id=user_id, message_id=msg_id)
        except Exception:
            pass


# --- КЛАВИАТУРЫ ---

def kb_language_select():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🇷🇺 Русский", callback_data="set_lang:ru")],
        [InlineKeyboardButton(text="🇬🇧 English", callback_data="set_lang:en")]
    ])


def kb_main_menu(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["btn_guides"], callback_data="menu:guides")],
        [InlineKeyboardButton(text=t["btn_quiz"], callback_data="quiz:start")],
        [InlineKeyboardButton(text=t["btn_gift"], callback_data="menu:gift")],
        [InlineKeyboardButton(
            text=t["btn_contact_author"],
            url=f"tg://user?id={config.ADMIN_ID}"
        )],
        [InlineKeyboardButton(text=t["btn_lang"], callback_data="menu:select_lang")]
    ])


def kb_gift_catalog(lang: str):
    """
    Плоский список всех платных товаров для раздела "Подарить другу".
    Бесплатные товары (price == 0) дарить бессмысленно — их и так можно
    просто взять самому, поэтому в список не попадают.
    """
    t = TEXTS[lang]
    rows = [
        [InlineKeyboardButton(text=product_button_text(key, lang), callback_data=f"gift_item:{key}")]
        for key, product in PRODUCTS.items()
        if product["price"] > 0 and key not in ITEM_ALIASES
    ]
    rows.append([InlineKeyboardButton(text=t["back"], callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def kb_quiz_q1(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["quiz_goal_bulk"], callback_data="quiz:goal:bulk")],
        [InlineKeyboardButton(text=t["quiz_goal_cut"], callback_data="quiz:goal:cut")],
        [InlineKeyboardButton(text=t["quiz_goal_maintain"], callback_data="quiz:goal:maintain")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:main")]
    ])


def kb_quiz_q2(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["quiz_exp_beginner"], callback_data="quiz:exp:beginner")],
        [InlineKeyboardButton(text=t["quiz_exp_experienced"], callback_data="quiz:exp:experienced")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:main")]
    ])


def kb_quiz_q3(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["quiz_days_low"], callback_data="quiz:days:low")],
        [InlineKeyboardButton(text=t["quiz_days_mid"], callback_data="quiz:days:mid")],
        [InlineKeyboardButton(text=t["quiz_days_high"], callback_data="quiz:days:high")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:main")]
    ])


def kb_guides_menu(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["cat_exercises"], callback_data="menu:muscles")],
        [InlineKeyboardButton(text=t["cat_kbzhu"], callback_data="menu:nutrition")],
        [InlineKeyboardButton(text=t["cat_programs"], callback_data="menu:programs")],
        [InlineKeyboardButton(text=t["cat_sleep"], callback_data="menu:sleep")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:main")]
    ])


def kb_nutrition_menu(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=t["btn_drying_day_free"],
            callback_data="get_free:drying_day"
        )],
        [InlineKeyboardButton(
            text=product_button_text("guide_kbzhu", lang),
            callback_data="buy_item:guide_kbzhu"
        )],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:guides")]
    ])


def kb_muscles_menu(lang: str):
    t = TEXTS[lang]

    def get_btn(key: str):
        item = PRODUCTS[key]
        text = product_button_text(key, lang)
        if item["price"] == 0:
            return InlineKeyboardButton(text=text, callback_data="get_free:ex_forearms")
        else:
            return InlineKeyboardButton(text=text, callback_data=f"buy_item:{key}")

    return InlineKeyboardMarkup(inline_keyboard=[
        [get_btn("ex_forearms")],
        [get_btn("ex_shoulders"), get_btn("ex_chest")],
        [get_btn("ex_arms"), get_btn("ex_legs")],
        [get_btn("ex_abs"), get_btn("ex_back")],
        [InlineKeyboardButton(text=product_button_text("bundle_all_muscles", lang), callback_data="buy_item:bundle_all_muscles")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:guides")]
    ])


def kb_programs_menu(lang: str):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=product_button_text("prog_beg_1", lang), callback_data="buy_item:prog_beg_1")],
        [InlineKeyboardButton(text=product_button_text("prog_exp_1", lang), callback_data="buy_item:prog_exp_1")],
        [InlineKeyboardButton(text=product_button_text("bundle_all_programs", lang), callback_data="buy_item:bundle_all_programs")],
        [InlineKeyboardButton(text=t["back"], callback_data="menu:guides")]
    ])

def kb_sleep_menu(lang: str):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text="😴 Полный гайд на сон — БЕСПЛАТНО" if lang == "ru" else "😴 Full Sleep Guide — FREE",
            callback_data="get_free:sleep_guide"
        )],
        [InlineKeyboardButton(text=TEXTS[lang]["back"], callback_data="menu:guides")]
    ])



def kb_free_forearms_options(lang):
    t = TEXTS[lang]
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t["btn_download_pdf"], callback_data="send_free_doc")],
        [InlineKeyboardButton(text=t["btn_watch_video"], callback_data="send_free_video")],
        [InlineKeyboardButton(text=t["back_to_muscles"], callback_data="menu:muscles")]
    ])


# --- АВТОМАТИЧЕСКАЯ ЗАГРУЗКА PDF-ГАЙДОВ (СОН + ВСЕ ГРУППЫ МЫШЦ) ---

@router.message(F.document)
async def catch_doc_id(message: Message):
    # Только администратор может назначать PDF для гайдов.
    if message.from_user.id != config.ADMIN_ID:
        return

    filename = (message.document.file_name or "").lower()
    mapping = GUIDE_FILENAME_MAP.get(filename)

    if mapping is None:
        expected = "\n".join(
            f"• `{name}` → {GUIDE_TITLES[key]} ({'RU' if lg == 'ru' else 'EN'})"
            for name, (key, lg) in GUIDE_FILENAME_MAP.items()
        )
        await message.answer(
            "📄 Документ получен, но я не узнал его по имени файла.\n\n"
            "Переименуй PDF в одно из следующих названий перед отправкой:\n"
            f"{expected}",
            parse_mode="Markdown"
        )
        return

    product_key, guide_lang = mapping
    file_id = message.document.file_id

    # Сохраняем id в общий JSON-файл на диске (отдельно для RU и EN).
    GUIDE_FILE_IDS[_guide_id_key(product_key, guide_lang)] = file_id
    _save_guide_file_ids(GUIDE_FILE_IDS)

    lang_label = "русская 🇷🇺" if guide_lang == "ru" else "английская 🇬🇧"
    await message.answer(
        f"✅ Гайд «{GUIDE_TITLES[product_key]}» ({lang_label}) успешно подключён!\n\n"
        f"📄 Файл: `{message.document.file_name}`\n"
        f"🆔 File ID: `{file_id}`\n\n"
        f"Все id гайдов сохранены в `{GUIDE_FILE_IDS_PATH}`.",
        parse_mode="Markdown"
    )


@router.message(F.video)
async def catch_video_id(message: Message):
    """
    Срабатывает, когда видео отправлено боту КАК ВИДЕО (через галерею/кружок),
    а не как файл. В этом случае Telegram обычно НЕ сохраняет оригинальное имя
    файла (message.video.file_name чаще всего None), поэтому автоматически
    сопоставить его с товаром через GUIDE_FILENAME_MAP нельзя — в отличие от
    PDF-гайдов и видео, отправленных как файл (см. catch_doc_id, который как
    раз и обрабатывает такой сценарий по имени файла).

    Поэтому здесь просто отдаём admin'у сырой file_id, чтобы при желании
    вписать его в guide_file_ids.json вручную под ключом "ex_forearms_video:ru"
    (или "...:en"), но в первую очередь подсказываем более простой путь —
    прислать видео заново как ФАЙЛ.
    """
    if message.from_user.id != config.ADMIN_ID:
        return

    await message.answer(
        "🎥 Видео получено, но как видео-сообщение — Telegram обычно не "
        "сохраняет имя файла в таком виде, поэтому автоматически подключить "
        "его не получится.\n\n"
        "**Самый простой способ:** пришли это же видео ещё раз через "
        "📎 → «Файл» (не через галерею!) под именем `predplechya_video.mp4` "
        "(RU) или `predplechya_video_eng.mp4` (EN) — тогда оно подключится "
        "автоматически, как и PDF-гайды.\n\n"
        f"Если всё же нужно вручную — вот file_id этого видео:\n`{message.video.file_id}`",
        parse_mode="Markdown"
    )


# --- НАВИГАЦИЯ ---

@router.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    user = message.from_user
    username = f"@{user.username}" if user.username else "без username"

    # Создаёт пользователя в users.db, если его ещё нет, либо обновляет
    # last_seen (и username/имя на случай, если он их сменил).
    await db.upsert_user(
        telegram_id=user.id,
        username=user.username,
        full_name=user.full_name,
    )

    logging.info(
        "Пользователь зашёл в бота: id=%s username=%s full_name=%r",
        user.id, username, user.full_name,
    )

    await clear_previous_invoice(message.from_user.id)

    # Диплинк-параметр вида /start redeem_<код> — переход по ссылке-подарку
    # (см. process_gift_payment): друг дарителя жмёт эту ссылку в мессенджере,
    # бот узнаёт его telegram_id именно в момент /start и сразу выдаёт файл.
    args = command.args
    if args and args.startswith("redeem_"):
        code = args[len("redeem_"):]
        lang = get_lang(user.id)
        gift = await db.redeem_gift_code(code, redeemed_by=user.id)

        if gift is None:
            await message.answer(TEXTS[lang]["gift_already_used"])
        else:
            item_key = gift["item_key"]
            title = gift["title"]

            # Получатель теперь тоже "владелец" этого товара — записываем как
            # обычную (не подарочную) покупку с ценой 0, чтобы он мог свободно
            # получать файл повторно через has_purchased(), а выручка не
            # задваивалась (её уже учли в момент оплаты дарителем).
            await db.record_purchase(
                telegram_id=user.id,
                item_key=item_key,
                title=title,
                price_stars=0,
                charge_id=f"gift:{code}",
                is_gift=False,
            )

            await message.answer(
                TEXTS[lang]["gift_redeemed_for_recipient"].format(title=title),
                parse_mode="Markdown"
            )
            if item_key == "bundle_all_muscles":
                await send_muscle_bundle(user.id, lang)
            else:
                await message.answer_document(document=resolve_file_id(item_key, lang), caption=title)
                await send_video_bonus_if_available(user.id, item_key, lang)

            try:
                await bot.send_message(
                    chat_id=gift["gifted_by"],
                    text=TEXTS[get_lang(gift["gifted_by"])]["gift_redeemed_notify_gifter"].format(title=title),
                )
            except Exception:
                logging.warning(f"Could not notify gifter {gift['gifted_by']} about redeemed gift code={code}")

    await message.answer(TEXTS["ru"]["welcome_lang"], reply_markup=kb_language_select())


@router.callback_query(F.data.startswith("set_lang:"))
async def process_set_lang(callback: CallbackQuery):
    await clear_previous_invoice(callback.from_user.id)
    lang = callback.data.split(":")[1]
    USER_LANG[callback.from_user.id] = lang
    await callback.answer()
    await callback.message.edit_text(TEXTS[lang]["main_menu"], reply_markup=kb_main_menu(lang), parse_mode="Markdown")


@router.callback_query(F.data.startswith("menu:"))
async def process_menu_navigation(callback: CallbackQuery):
    await clear_previous_invoice(callback.from_user.id)
    await callback.answer()
    target = callback.data.split(":")[1]
    lang = get_lang(callback.from_user.id)

    if target == "main":
        await callback.message.edit_text(TEXTS[lang]["main_menu"], reply_markup=kb_main_menu(lang),
                                         parse_mode="Markdown")
    elif target == "select_lang":
        await callback.message.edit_text(TEXTS[lang]["welcome_lang"], reply_markup=kb_language_select())
    elif target == "guides":
        await callback.message.edit_text(TEXTS[lang]["guides_menu"], reply_markup=kb_guides_menu(lang))
    elif target == "nutrition":
        await callback.message.edit_text(TEXTS[lang]["nutrition_desc"], reply_markup=kb_nutrition_menu(lang),
                                         parse_mode="Markdown")
    elif target == "muscles":
        await callback.message.edit_text(TEXTS[lang]["exercises_desc"], reply_markup=kb_muscles_menu(lang),
                                         parse_mode="Markdown")
    elif target == "programs":
        await callback.message.edit_text(TEXTS[lang]["programs_desc"], reply_markup=kb_programs_menu(lang),
                                         parse_mode="Markdown")
    elif target == "sleep":
        await callback.message.edit_text(TEXTS[lang]["sleep_desc"], reply_markup=kb_sleep_menu(lang),
                                         parse_mode="Markdown")
    elif target == "gift":
        await callback.message.edit_text(TEXTS[lang]["gift_catalog_title"], reply_markup=kb_gift_catalog(lang),
                                         parse_mode="Markdown")


# --- БЕСПЛАТНЫЙ РАЗДЕЛ: ДЕНЬ НА СУШКЕ ---

async def schedule_free_followup(telegram_id: int, item_key: str) -> None:
    """
    Планирует догревающее сообщение через FREE_FOLLOWUP_DELAY_SECONDS после
    того, как пользователь получил бесплатный гайд. Сначала отменяет уже
    запланированный follow-up по этому же товару (если человек, например,
    повторно открыл бесплатный гайд), чтобы не задваивать сообщения.
    """
    await db.cancel_scheduled(telegram_id, item_key=item_key, kind="free_followup")
    await db.schedule_message(
        telegram_id,
        kind="free_followup",
        item_key=item_key,
        delay_seconds=FREE_FOLLOWUP_DELAY_SECONDS,
    )


@router.callback_query(F.data == "get_free:drying_day")
async def process_free_drying_day(callback: CallbackQuery):
    await clear_previous_invoice(callback.from_user.id)
    await callback.answer()
    lang = get_lang(callback.from_user.id)

    # Кнопка возврата в меню питания
    back_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=TEXTS[lang]["back_to_nutrition"], callback_data="menu:nutrition")]
    ])

    await callback.message.edit_text(TEXTS[lang]["drying_day_text"], reply_markup=back_kb, parse_mode="Markdown")
    await schedule_free_followup(callback.from_user.id, "drying_day")


# --- БЕСПЛАТНЫЙ РАЗДЕЛ: ПРЕДПЛЕЧЬЯ ---

@router.callback_query(F.data == "get_free:ex_forearms")
async def process_free_forearms(callback: CallbackQuery):
    await clear_previous_invoice(callback.from_user.id)
    await callback.answer()
    lang = get_lang(callback.from_user.id)
    await callback.message.edit_text(
        TEXTS[lang]["free_forearms_title"],
        reply_markup=kb_free_forearms_options(lang),
        parse_mode="Markdown"
    )


@router.callback_query(F.data == "send_free_doc")
async def send_free_doc(callback: CallbackQuery):
    await callback.answer()
    lang = get_lang(callback.from_user.id)
    await callback.message.answer_document(
        document=get_guide_file_id("ex_forearms", lang),
        caption="📄 **Твой бесплатный PDF-гайд на предплечья готов!**\n\nПрименяй технику на тренировке 💪"
    )
    await schedule_free_followup(callback.from_user.id, "ex_forearms")


@router.callback_query(F.data == "send_free_video")
async def send_free_video(callback: CallbackQuery):
    await callback.answer()
    user_id = callback.from_user.id
    lang = get_lang(user_id)

    video_file_id = get_guide_file_id("ex_forearms_video", lang)
    if not video_file_id:
        await callback.message.answer(TEXTS[lang]["video_not_connected"])
        return

    await callback.message.answer_document(
        document=video_file_id,
        caption="🎥 **Твой бесплатный видео-разбор техники на предплечья готов!**\n\nСмотри и применяй на тренировке 💪"
        if lang == "ru" else
        "🎥 **Your free forearms technique video breakdown is ready!**\n\nWatch it and apply it in your next workout 💪"
    )
    await schedule_free_followup(user_id, "ex_forearms")


# --- БЕСПЛАТНЫЙ РАЗДЕЛ: ГАЙД НА СОН ---

@router.callback_query(F.data == "get_free:sleep_guide")
async def process_free_sleep_guide(callback: CallbackQuery):
    await clear_previous_invoice(callback.from_user.id)
    await callback.answer()

    lang = get_lang(callback.from_user.id)
    caption = (
        "😴 **Полный гайд на сон готов!**\n\n"
        "Сохрани его и используй как практическую базу для восстановления и тренировок 💪"
        if lang == "ru" else
        "😴 **Your full sleep guide is ready!**\n\n"
        "Save it and use it as a practical recovery and training reference 💪"
    )

    sleep_file_id = get_guide_file_id("guide_sleep", lang)

    if not sleep_file_id:
        await callback.message.answer(
            "⚠️ Гайд на сон пока не подключён. Попробуй немного позже."
            if lang == "ru" else
            "⚠️ The sleep guide is not connected yet. Please try again later."
        )
        return

    await callback.message.answer_document(
        document=sleep_file_id,
        caption=caption,
        parse_mode="Markdown"
    )
    await schedule_free_followup(callback.from_user.id, "sleep_guide")


# --- КВИЗ "ПОДБОР ПРОГРАММЫ" ---
#
# Бесплатный лид-магнит: вместо голого каталога программ — 3 коротких вопроса
# (цель / опыт / дни в неделю), по которым бот рекомендует конкретный товар.
# Ответы копятся в QUIZ_ANSWERS (in-memory) по шагам, а рекомендация строится
# в process_quiz_days() на основе опыта (программа) и цели (гайд по питанию).

@router.callback_query(F.data == "quiz:start")
async def process_quiz_start(callback: CallbackQuery):
    user_id = callback.from_user.id
    await clear_previous_invoice(user_id)
    await callback.answer()
    lang = get_lang(user_id)

    QUIZ_ANSWERS[user_id] = {}
    await callback.message.edit_text(TEXTS[lang]["quiz_q1_title"], reply_markup=kb_quiz_q1(lang), parse_mode="Markdown")


@router.callback_query(F.data.startswith("quiz:goal:"))
async def process_quiz_goal(callback: CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    lang = get_lang(user_id)

    goal = callback.data.split(":")[2]
    QUIZ_ANSWERS.setdefault(user_id, {})["goal"] = goal

    await callback.message.edit_text(TEXTS[lang]["quiz_q2_title"], reply_markup=kb_quiz_q2(lang), parse_mode="Markdown")


@router.callback_query(F.data.startswith("quiz:exp:"))
async def process_quiz_exp(callback: CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    lang = get_lang(user_id)

    experience = callback.data.split(":")[2]
    QUIZ_ANSWERS.setdefault(user_id, {})["exp"] = experience

    await callback.message.edit_text(TEXTS[lang]["quiz_q3_title"], reply_markup=kb_quiz_q3(lang), parse_mode="Markdown")


@router.callback_query(F.data.startswith("quiz:days:"))
async def process_quiz_days(callback: CallbackQuery):
    user_id = callback.from_user.id
    await callback.answer()
    lang = get_lang(user_id)

    days = callback.data.split(":")[2]
    answers = QUIZ_ANSWERS.get(user_id, {})
    goal = answers.get("goal", "maintain")
    experience = answers.get("exp", "beginner")

    mismatch_text_key = QUIZ_MISMATCH_TEXT_KEY.get((experience, days))

    if mismatch_text_key is not None:
        # Комбинация "опыт ↔ дни" неоптимальна — сперва показываем короткое
        # предупреждение вместо готовой рекомендации. QUIZ_ANSWERS специально
        # НЕ очищаем: если человек нажмёт "Назад", он вернётся к тому же
        # шагу с уже сохранёнными целью и опытом, и это предупреждение просто
        # исчезнет, заменившись вопросом заново.
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=TEXTS[lang]["btn_quiz_confirm_anyway"],
                callback_data=f"quiz:confirm_days:{days}"
            )],
            [InlineKeyboardButton(text=TEXTS[lang]["back"], callback_data="quiz:back_to_days")],
        ])
        await callback.message.edit_text(TEXTS[lang][mismatch_text_key], reply_markup=kb, parse_mode="Markdown")
        return

    QUIZ_ANSWERS.pop(user_id, None)
    await finalize_quiz(callback.message, user_id, lang, goal, experience, days)


@router.callback_query(F.data == "quiz:back_to_days")
async def process_quiz_back_to_days(callback: CallbackQuery):
    """
    Пользователь нажал "Назад" на экране предупреждения о несоответствии
    опыта и частоты тренировок — просто перерисовываем вопрос про дни заново,
    цель и опыт из QUIZ_ANSWERS никуда не делись.
    """
    user_id = callback.from_user.id
    await callback.answer()
    lang = get_lang(user_id)
    await callback.message.edit_text(TEXTS[lang]["quiz_q3_title"], reply_markup=kb_quiz_q3(lang), parse_mode="Markdown")


@router.callback_query(F.data.startswith("quiz:confirm_days:"))
async def process_quiz_confirm_days(callback: CallbackQuery):
    """
    Пользователь всё равно решил оставить неоптимальную частоту тренировок
    после предупреждения — показываем рекомендацию как обычно (программа
    всё равно подбирается по опыту, а не по факту "переспоренных" дней).
    """
    user_id = callback.from_user.id
    await callback.answer()
    lang = get_lang(user_id)

    days = callback.data.split(":")[2]
    answers = QUIZ_ANSWERS.pop(user_id, {})
    goal = answers.get("goal", "maintain")
    experience = answers.get("exp", "beginner")

    await finalize_quiz(callback.message, user_id, lang, goal, experience, days)


async def finalize_quiz(message: Message, user_id: int, lang: str, goal: str, experience: str, days: str) -> None:
    """
    Показывает итоговую рекомендацию квиза: программу (по опыту) + гайд по
    питанию (по цели), и планирует догревающее сообщение, если не купят сразу.
    days на сам выбор товара не влияет (различий в частоте у текущих программ
    нет) — он уже был учтён на предыдущем шаге через предупреждение о
    несоответствии, если оно было нужно.
    """
    program_key = "prog_beg_1" if experience == "beginner" else "prog_exp_1"

    addon_key = {
        "bulk": "guide_kbzhu",
        "cut": "guide_kbzhu",
        "maintain": "guide_kbzhu",
    }.get(goal, "guide_kbzhu")

    program_note_key = "quiz_program_note_beginner" if experience == "beginner" else "quiz_program_note_experienced"

    text = (
        TEXTS[lang]["quiz_result_title"].format(program_note=TEXTS[lang][program_note_key])
        + "\n\n" + TEXTS[lang]["quiz_addon_note"]
    )

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=product_button_text(program_key, lang), callback_data=f"buy_item:{program_key}")],
        [InlineKeyboardButton(text=product_button_text(addon_key, lang), callback_data=f"buy_item:{addon_key}")],
        [InlineKeyboardButton(text=TEXTS[lang]["btn_quiz_restart"], callback_data="quiz:start")],
        [InlineKeyboardButton(text=TEXTS[lang]["back"], callback_data="menu:main")],
    ])

    await message.edit_text(text, reply_markup=kb, parse_mode="Markdown")

    # Если после квиза не купят сразу — через FREE_FOLLOWUP_DELAY_SECONDS
    # напомним именно про рекомендованную по квизу программу (см.
    # FREE_FOLLOWUP_CONTENT["quiz_prog_beg_1"/"quiz_prog_exp_1"]).
    await schedule_free_followup(user_id, f"quiz_{program_key}")


# --- ОПЛАТА В TELEGRAM STARS ---

@router.callback_query(F.data.startswith("buy_item:"))
async def process_buy_item(callback: CallbackQuery):
    user_id = callback.from_user.id
    await clear_previous_invoice(user_id)
    await callback.answer()

    item_key = callback.data.split(":")[1]
    item_key = ITEM_ALIASES.get(item_key, item_key)
    product = PRODUCTS[item_key]
    lang = get_lang(user_id)

    title = product["title_ru"] if lang == "ru" else product["title_en"]

    # Товар уже куплен этим пользователем ранее — не заставляем платить снова,
    # а сразу присылаем файл бесплатно.
    already_bought = await has_purchased(user_id, item_key)
    # Купившие старый гайд по продуктам получают объединённый без доплаты.
    for old_key, new_key in ITEM_ALIASES.items():
        if new_key == item_key and not already_bought:
            already_bought = await has_purchased(user_id, old_key)
    if already_bought:
        await callback.message.answer(
            TEXTS[lang]["already_purchased"].format(title=title),
            parse_mode="Markdown"
        )
        if item_key == "bundle_all_muscles":
            await send_muscle_bundle(user_id, lang)
        else:
            await callback.message.answer_document(
                document=resolve_file_id(item_key, lang),
                caption=title
            )
            await send_video_bonus_if_available(user_id, item_key, lang)
        return

    prices = [LabeledPrice(label=title, amount=product["price"])]

    invoice_msg = await callback.message.answer_invoice(
        title=title,
        description=f"Access to {title}",
        payload=item_key,
        currency="XTR",
        prices=prices,
        provider_token=""
    )

    PENDING_INVOICES[user_id] = invoice_msg.message_id

    # Напоминание о брошенном счёте: если через ABANDONED_INVOICE_DELAY_SECONDS
    # оплата так и не пройдёт, мягко напомним. cancel_scheduled() сначала убирает
    # более раннее напоминание по этому же товару (если человек открывал счёт
    # на него уже не в первый раз), чтобы не задваивать сообщения.
    await db.cancel_scheduled(user_id, item_key=item_key, kind="abandoned_invoice")
    await db.schedule_message(
        user_id, kind="abandoned_invoice", item_key=item_key,
        delay_seconds=ABANDONED_INVOICE_DELAY_SECONDS,
    )


@router.callback_query(F.data.startswith("gift_item:"))
async def process_gift_item(callback: CallbackQuery):
    """
    Аналог process_buy_item, но для покупки "в подарок другу". Payload счёта
    помечается префиксом "gift:" — по нему process_successful_payment поймёт,
    что после оплаты нужно не выдавать файл самому плательщику, а сгенерировать
    одноразовую ссылку-приглашение (см. db.create_gift_code).
    """
    user_id = callback.from_user.id
    await clear_previous_invoice(user_id)
    await callback.answer()

    item_key = callback.data.split(":", 1)[1]
    item_key = ITEM_ALIASES.get(item_key, item_key)
    product = PRODUCTS[item_key]
    lang = get_lang(user_id)

    title = product["title_ru"] if lang == "ru" else product["title_en"]
    prices = [LabeledPrice(label=title, amount=product["price"])]

    invoice_msg = await callback.message.answer_invoice(
        title=f"🎁 {title}",
        description=(f"Подарок другу: {title}" if lang == "ru" else f"Gift for a friend: {title}"),
        payload=f"gift:{item_key}",
        currency="XTR",
        prices=prices,
        provider_token=""
    )

    PENDING_INVOICES[user_id] = invoice_msg.message_id

    await db.cancel_scheduled(user_id, item_key=item_key, kind="abandoned_gift_invoice")
    await db.schedule_message(
        user_id, kind="abandoned_gift_invoice", item_key=item_key,
        delay_seconds=ABANDONED_INVOICE_DELAY_SECONDS,
    )


@router.pre_checkout_query()
async def process_pre_checkout(pre_checkout_query: PreCheckoutQuery):
    await pre_checkout_query.answer(ok=True)


@router.message(F.successful_payment)
async def process_successful_payment(message: Message):
    user_id = message.from_user.id
    PENDING_INVOICES.pop(user_id, None)

    payload = message.successful_payment.invoice_payload
    is_gift_purchase = payload.startswith("gift:")
    item_key = payload.split(":", 1)[1] if is_gift_purchase else payload

    product = PRODUCTS[item_key]
    lang = get_lang(user_id)
    charge_id = message.successful_payment.telegram_payment_charge_id

    is_new = await db.record_purchase(
        telegram_id=user_id,
        item_key=item_key,
        title=product["title_ru"],
        price_stars=message.successful_payment.total_amount,
        charge_id=charge_id,
        is_gift=is_gift_purchase,
    )

    if not is_new:
        # Telegram уже присылал этот платёж раньше (повторная доставка апдейта) —
        # запись в purchases не дублируем, файл повторно не шлём и админа не спамим.
        logging.warning(f"Duplicate successful_payment ignored: charge_id={charge_id}, user={user_id}")
        return

    # Платёж прошёл — напоминание о "брошенном счёте" по этому товару больше не
    # актуально (отменяем оба вида: и обычный, и подарочный, на случай если
    # человек одновременно держал открытыми два счёта на один и тот же товар).
    await db.cancel_scheduled(user_id, item_key=item_key)

    if is_gift_purchase:
        await process_gift_payment(message, item_key, product, charge_id)
        return

    await message.answer(TEXTS[lang]["success_pay"], parse_mode="Markdown")

    if item_key == "bundle_all_muscles":
        # Бандл "Все гайды" присылаем не одним объединённым PDF, а каждой
        # мышечной группой отдельным сообщением — см. send_muscle_bundle().
        missing = await send_muscle_bundle(user_id, lang)
        if missing:
            missing_titles = ", ".join(GUIDE_TITLES[k] for k in missing)
            await message.answer(
                f"⚠️ Не все файлы удалось отправить сразу: {missing_titles}. "
                f"Мы уже знаем о проблеме и вышлем их вручную в ближайшее время."
                if lang == "ru" else
                f"⚠️ Not all files could be sent right away: {missing_titles}. "
                f"We're aware of the issue and will send them to you manually shortly."
            )
            await bot.send_message(
                chat_id=config.ADMIN_ID,
                text=(
                    f"🚨 **Не все файлы бандла отправлены!**\n"
                    f"Продукт: {product['title_ru']} (`{item_key}`)\n"
                    f"Пользователь ID: `{user_id}`\n"
                    f"charge_id: `{charge_id}`\n"
                    f"Отсутствуют: {missing_titles}\n"
                    f"Нужно выслать вручную."
                ),
                parse_mode="Markdown"
            )
    else:
        try:
            await message.answer_document(
                document=resolve_file_id(item_key, lang),
                caption=product["title_ru"] if lang == "ru" else product["title_en"]
            )
            await send_video_bonus_if_available(user_id, item_key, lang)
        except Exception:
            # Деньги уже списаны и покупка уже записана в БД — пользователь не должен
            # остаться без файла и без объяснений. Сообщаем ему и шлём алерт админу,
            # чтобы файл выдали руками (например, если file_id оказался невалидным).
            logging.exception(f"Failed to deliver file for item_key={item_key}, user={user_id}")

            await message.answer(
                "⚠️ Оплата прошла успешно, но при отправке файла произошла ошибка. "
                "Мы уже знаем о проблеме и вышлем файл вручную в ближайшее время."
                if lang == "ru" else
                "⚠️ Your payment went through, but something went wrong while sending the file. "
                "We're aware of the issue and will send it to you manually shortly."
            )

            await bot.send_message(
                chat_id=config.ADMIN_ID,
                text=(
                    f"🚨 **Ошибка выдачи файла после оплаты!**\n"
                    f"Продукт: {product['title_ru']} (`{item_key}`)\n"
                    f"Пользователь ID: `{user_id}`\n"
                    f"charge_id: `{charge_id}`\n"
                    f"Нужно выслать файл вручную."
                ),
                parse_mode="Markdown"
            )
            return

    username = message.from_user.username
    username_display = f"@{username}" if username else "(без юзернейма)"

    await bot.send_message(
        chat_id=config.ADMIN_ID,
        text=(
            f"🎉 **Новая покупка!**\n"
            f"Продукт: {product['title_ru']}\n"
            f"Пользователь: `{username_display}` (ID: `{user_id}`)"
        ),
        parse_mode="Markdown"
    )


async def process_gift_payment(message: Message, item_key: str, product: dict, charge_id: str) -> None:
    """
    Довершает оплату "в подарок": генерирует одноразовый код, сохраняет его
    в gift_codes и присылает плательщику ссылку-приглашение, которую он
    перешлёт другу. Сам файл в этот момент никому ещё не выдаётся — это
    произойдёт, когда получатель погасит код через /start (см. cmd_start).
    """
    user_id = message.from_user.id
    lang = get_lang(user_id)
    title = product["title_ru"] if lang == "ru" else product["title_en"]

    code = secrets.token_urlsafe(6)
    await db.create_gift_code(
        code=code,
        item_key=item_key,
        title=product["title_ru"],
        price_stars=message.successful_payment.total_amount,
        gifted_by=user_id,
        gifted_by_username=message.from_user.username,
    )

    link = f"https://t.me/{BOT_USERNAME}?start=redeem_{code}"
    await message.answer(
        TEXTS[lang]["gift_link_message"].format(title=title, link=link),
        parse_mode="Markdown"
    )

    username = message.from_user.username
    username_display = f"@{username}" if username else "(без юзернейма)"
    await bot.send_message(
        chat_id=config.ADMIN_ID,
        text=(
            f"🎁 **Куплен подарок!**\n"
            f"Продукт: {product['title_ru']}\n"
            f"Даритель: `{username_display}` (ID: `{user_id}`)\n"
            f"Код: `{code}` (пока не погашен)"
        ),
        parse_mode="Markdown"
    )


@router.message(F.refunded_payment)
async def process_refunded_payment(message: Message):
    """
    Срабатывает, когда Stars-платёж был возвращён (например, ты вызвал
    bot.refund_star_payment(...) вручную, или это сделал Telegram/пользователь).
    Помечает покупку как возвращённую в БД — после этого has_purchased() для
    неё снова вернёт False, и при повторном заходе в этот товар бот выставит
    счёт заново, а не выдаст файл бесплатно.
    """
    charge_id = message.refunded_payment.telegram_payment_charge_id
    refunded = await db.mark_refunded(charge_id)

    if refunded is None:
        # Либо покупки с таким charge_id нет в базе, либо она уже была
        # помечена как возвращённая раньше.
        logging.warning(f"refunded_payment for unknown/already-refunded charge_id={charge_id}")
        return

    user_id = refunded["telegram_id"]
    lang = get_lang(user_id)

    await message.answer(
        f"💸 Возврат за «{refunded['title']}» ({refunded['price_stars']}⭐) выполнен."
        if lang == "ru" else
        f"💸 Refund for «{refunded['title']}» ({refunded['price_stars']}⭐) has been processed."
    )

    await bot.send_message(
        chat_id=config.ADMIN_ID,
        text=(
            f"💸 **Возврат оформлен**\n"
            f"Продукт: {refunded['title']}\n"
            f"Пользователь ID: `{user_id}`\n"
            f"Сумма: {refunded['price_stars']}⭐\n"
            f"charge_id: `{charge_id}`"
        ),
        parse_mode="Markdown"
    )


@router.message(Command("stats"))
async def check_stats(message: Message):
    # Только для владельца бота
    if message.from_user.id != config.ADMIN_ID:
        return

    s = await db.get_stats()

    top_lines = "\n".join(
        f"   {i}. {title} — {cnt} шт. ({revenue}⭐)"
        for i, (title, cnt, revenue) in enumerate(s["top_products"], start=1)
    ) or "   пока нет продаж"

    text = (
        f"📊 **Статистика бота**\n\n"
        f"👥 Всего пользователей: {s['total_users']}\n"
        f"🆕 Новых сегодня: {s['new_users_today']}\n\n"
        f"💰 Сегодня: {s['purchases_today']} покупок, {s['revenue_today']}⭐\n"
        f"💰 За 7 дней: {s['purchases_week']} покупок, {s['revenue_week']}⭐\n"
        f"💰 За всё время: {s['purchases_total']} покупок, {s['revenue_total']}⭐\n\n"
        f"🏆 **Топ товаров:**\n{top_lines}"
    )

    await message.answer(text, parse_mode="Markdown")


@router.message(Command("pdf"))
async def check_pdf_status(message: Message):
    """
    Показывает тот же список ожидаемых имён файлов, что и подсказка при
    неопознанном документе (см. catch_doc_id), но с пометкой напротив
    каждого: ✅ уже загружен (file_id есть в GUIDE_FILE_IDS) или ❌ ещё нет.
    """
    if message.from_user.id != config.ADMIN_ID:
        return

    lines = []
    loaded_count = 0
    for filename, (product_key, guide_lang) in GUIDE_FILENAME_MAP.items():
        is_loaded = bool(GUIDE_FILE_IDS.get(_guide_id_key(product_key, guide_lang)))
        if is_loaded:
            loaded_count += 1
        mark = "✅" if is_loaded else "❌"
        lang_label = "RU" if guide_lang == "ru" else "EN"
        lines.append(f"{mark} `{filename}` → {GUIDE_TITLES[product_key]} ({lang_label})")

    total = len(GUIDE_FILENAME_MAP)

    text = (
        f"📄 **Статус файлов гайдов** ({loaded_count}/{total} загружено)\n\n"
        + "\n".join(lines)
    )

    await message.answer(text, parse_mode="Markdown")


@router.message(Command("stars"))
async def check_stars(message: Message):
    # Только для владельца бота
    if message.from_user.id != config.ADMIN_ID:
        return

    # Текущий баланс
    balance = await bot.get_my_star_balance()

    # Последние транзакции
    transactions = await bot.get_star_transactions(limit=20)

    text = (
        f"⭐ Баланс бота: {balance.amount} Stars\n\n"
        f"📊 Последние операции:\n"
    )

    if not transactions.transactions:
        text += "\nОпераций пока нет."
    else:
        for tx in transactions.transactions:
            sign = "+" if tx.amount > 0 else ""
            text += f"\n{sign}{tx.amount} ⭐ | {tx.date}\nID: {tx.id}"

    await message.answer(text)


# ---------------------------------------------------------------------------
# ФОНОВЫЙ ВОРКЕР ОТЛОЖЕННЫХ СООБЩЕНИЙ
#
# Раз в SCHEDULED_WORKER_INTERVAL_SECONDS секунд забирает из БД назревшие
# записи (см. db.pop_due_scheduled_messages) и рассылает их: догрев после
# бесплатного гайда и напоминания о брошенном (в т.ч. подарочном) счёте.
# ---------------------------------------------------------------------------

async def send_free_followup(telegram_id: int, item_key: str) -> None:
    content = FREE_FOLLOWUP_CONTENT.get(item_key)
    if content is None:
        return

    lang = get_lang(telegram_id)
    suggest_key = content["suggest_key"]

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=product_button_text(suggest_key, lang),
            callback_data=f"buy_item:{suggest_key}"
        )]
    ])

    await bot.send_message(
        chat_id=telegram_id,
        text=content[f"text_{lang}"],
        reply_markup=kb,
        parse_mode="Markdown",
    )


async def send_abandoned_invoice_reminder(telegram_id: int, item_key: str, is_gift: bool) -> None:
    item_key = ITEM_ALIASES.get(item_key, item_key)
    product = PRODUCTS.get(item_key)
    if product is None:
        return

    lang = get_lang(telegram_id)
    title = product["title_ru"] if lang == "ru" else product["title_en"]

    if is_gift:
        text_key, callback_prefix = "abandoned_gift_reminder", "gift_item"
    else:
        text_key, callback_prefix = "abandoned_invoice_reminder", "buy_item"

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=product_button_text(item_key, lang),
            callback_data=f"{callback_prefix}:{item_key}"
        )]
    ])

    await bot.send_message(
        chat_id=telegram_id,
        text=TEXTS[lang][text_key].format(title=title),
        reply_markup=kb,
        parse_mode="Markdown",
    )


async def deliver_scheduled_message(row: dict) -> None:
    telegram_id, kind, item_key = row["telegram_id"], row["kind"], row["item_key"]
    try:
        if kind == "free_followup":
            await send_free_followup(telegram_id, item_key)
        elif kind == "abandoned_invoice":
            await send_abandoned_invoice_reminder(telegram_id, item_key, is_gift=False)
        elif kind == "abandoned_gift_invoice":
            await send_abandoned_invoice_reminder(telegram_id, item_key, is_gift=True)
        else:
            logging.warning(f"Unknown scheduled message kind={kind}")
    except TelegramForbiddenError:
        # Пользователь заблокировал бота — помечаем в БД (пригодится для
        # будущих рассылок) и логируем коротко, без полного traceback.
        await db.mark_user_blocked(telegram_id)
        logging.warning(
            f"Scheduled message kind={kind} user={telegram_id} item={item_key}: "
            f"пользователь заблокировал бота"
        )
    except Exception:
        # Другая, менее ожидаемая причина сбоя — не должно ронять весь воркер
        # и не должно мешать доставке остальных сообщений.
        logging.exception(
            f"Failed to deliver scheduled message kind={kind} user={telegram_id} item={item_key}"
        )


async def scheduled_messages_worker() -> None:
    while True:
        try:
            due = await db.pop_due_scheduled_messages()
            for row in due:
                await deliver_scheduled_message(row)
        except Exception:
            logging.exception("scheduled_messages_worker: ошибка в основном цикле")

        await asyncio.sleep(SCHEDULED_WORKER_INTERVAL_SECONDS)


async def main():
    global BOT_USERNAME

    # Подключение к PostgreSQL — обязательно ДО любых обращений к БД.
    # init_pool() сам бросит понятную RuntimeError, если DATABASE_URL не задан
    # или база недоступна (см. db.py) — тогда __main__ ниже покажет её и
    # завершит процесс, а не даст боту молча стартовать без рабочей БД.
    await db.init_pool(config.DATABASE_URL)
    logging.info("Подключение к PostgreSQL установлено")

    await db.init_db()

    me = await bot.get_me()
    BOT_USERNAME = me.username

    dp.include_router(router)
    worker_task = asyncio.create_task(scheduled_messages_worker())

    try:
        await dp.start_polling(bot)
    finally:
        worker_task.cancel()
        await db.close_pool()
        logging.info("Соединение с PostgreSQL закрыто, бот остановлен")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as e:
        # init_pool() поднимает RuntimeError с понятным текстом, если
        # DATABASE_URL не задан или PostgreSQL недоступен — показываем это
        # явно и завершаем процесс с ненулевым кодом (важно для Railway:
        # так деплой будет виден как упавший, а не тихо "работающий" без БД).
        logging.error(f"Не удалось запустить бота: {e}")
        raise SystemExit(1)
    except KeyboardInterrupt:
        logging.info("Остановлено вручную (Ctrl+C)")