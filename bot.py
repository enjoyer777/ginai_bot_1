import os
import csv
import logging
import tempfile
from decimal import Decimal, InvalidOperation
from collections import defaultdict

from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import ReplyKeyboardMarkup, KeyboardButton

# --- Config ---
BOT_TOKEN = os.getenv("BOT_TOKEN")
MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "18"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()

EXPECTED_COLUMNS = [
    "дата",
    "номер_заказа",
    "товар",
    "категория",
    "количество",
    "цена_за_единицу",
    "сумма_продажи",
]

# --- Logging ---
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)

# --- Bot & Dispatcher ---
bot = Bot(token=BOT_TOKEN)
dp = Dispatcher()

# --- Reply Keyboard ---
KEYBOARD = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="ℹ️ Помощь"), KeyboardButton(text="📄 Какой нужен файл")],
    ],
    resize_keyboard=True,
)


# --- Start / Help ---
@dp.message(Command("start"))
async def cmd_start(message: types.Message):
    await message.answer(
        "Привет! Я бот-суммаризатор продаж.\n\n"
        "Отправь мне CSV-файл с отчётом о продажах, и я посчитаю:\n"
        "• общую сумму продаж\n"
        "• общее количество проданных товаров\n"
        "• топ-5 товаров по выручке\n"
        "• топ-5 категорий по выручке\n\n"
        "Принимаю только CSV в строго заданном формате (разделитель `;`).\n"
        "Максимальный размер файла: **18 MB**.\n\n"
        "Нажми `ℹ️ Помощь` или набери `/help` для подробностей.",
        reply_markup=KEYBOARD,
        parse_mode="Markdown",
    )


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await _send_help(message)


@dp.message(lambda m: m.text in ("ℹ️ Помощь", "📄 Какой нужен файл"))
async def btn_help(message: types.Message):
    await _send_help(message)


async def _send_help(message: types.Message):
    await message.answer(
        "Ожидаемый формат файла:\n"
        "• Формат: CSV с разделителем `;`\n"
        "• Кодировка: UTF-8\n"
        "• Максимальный размер: 18 MB\n\n"
        "Обязательные колонки (ровно в таком порядке):\n"
        "1. дата\n"
        "2. номер_заказа\n"
        "3. товар\n"
        "4. категория\n"
        "5. количество\n"
        "6. цена_за_единицу\n"
        "7. сумма_продажи\n\n"
        "После обработки я верну:\n"
        "• общую сумму продаж\n"
        "• общее количество проданных товаров\n"
        "• топ-5 товаров по выручке\n"
        "• топ-5 категорий по выручке",
        reply_markup=KEYBOARD,
    )


# --- File handler ---
@dp.message(lambda m: m.document is not None)
async def handle_document(message: types.Message):
    # Album check
    if message.media_group_id is not None:
        await message.answer("воу, полегче, отправь только один файл")
        return

    doc = message.document

    # Extension check
    filename = doc.file_name or ""
    if not filename.lower().endswith(".csv"):
        await message.answer(
            f"неверный формат файла: ожидался CSV с расширением .csv, получено: {filename}"
        )
        return

    # Size check
    file_size = doc.file_size or 0
    max_bytes = MAX_FILE_SIZE_MB * 1024 * 1024
    if file_size > max_bytes:
        await message.answer(f"файл слишком большой: максимум {MAX_FILE_SIZE_MB} MB")
        return

    # Download and process
    progress_msg = await message.answer("получил файл, обрабатываю...")
    tmp_path = None
    try:
        file_obj = await bot.get_file(doc.file_id)
        fd, tmp_path = tempfile.mkstemp(prefix="sales_", suffix=".csv")
        os.close(fd)
        await bot.download_file(file_obj.file_path, tmp_path)

        total_revenue, total_quantity, top_products, top_categories = process_csv(tmp_path)

        if total_revenue == 0:
            await message.answer("ничего не заработали:(")
        else:
            result = format_results(total_revenue, total_quantity,
                                    top_products, top_categories)
            await message.answer(result, reply_markup=KEYBOARD,
                                 parse_mode="Markdown")

    except csv.Error as e:
        logger.error("CSV structural error: %s", e)
        await message.answer(f"не удалось обработать файл: {e}")
    except Exception as e:
        logger.error("Unexpected error: %s", e)
        await message.answer("не удалось обработать файл")
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    # Remove intermediate message
    try:
        await bot.delete_message(message.chat.id, progress_msg.message_id)
    except Exception:
        pass


def process_csv(file_path):
    """
    Validate CSV structure and compute aggregations.

    Returns (total_revenue, total_quantity, top_products, top_categories).
    Raises csv.Error for structural problems.
    Skips individual rows with bad numeric values.
    """
    product_revenue = defaultdict(Decimal)
    category_revenue = defaultdict(Decimal)
    total_revenue = Decimal("0")
    total_quantity = Decimal("0")

    with open(file_path, "r", encoding="utf-8-sig", newline="") as f:
        # --- Structural validation: header ---
        raw_header = f.readline()
        if not raw_header.strip():
            raise csv.Error("файл пустой: отсутствует заголовок")

        header_line = raw_header.strip()
        # Detect wrong separator
        if ";" not in header_line:
            raise csv.Error(
                f"неверный формат файла: ожидался CSV с разделителем `;`"
            )
        actual_columns = header_line.split(";")

        if len(actual_columns) != len(EXPECTED_COLUMNS):
            raise csv.Error(
                f"неверные колонки: файл должен содержать строго "
                f"{len(EXPECTED_COLUMNS)} колонок {EXPECTED_COLUMNS}, "
                f"получено {len(actual_columns)}: {actual_columns}"
            )

        if actual_columns != EXPECTED_COLUMNS:
            raise csv.Error(
                f"неверные колонки: ожидалось строго {EXPECTED_COLUMNS}, "
                f"получено: {actual_columns}"
            )

        # --- Parse data rows ---
        for line in f:
            line = line.strip()
            if not line:
                continue

            parts = line.split(";")
            if len(parts) != len(EXPECTED_COLUMNS):
                continue  # malformed row structure, skip

            product = parts[2]
            category = parts[3]

            # Parse numeric fields (comma as decimal separator)
            try:
                quantity = _parse_decimal(parts[4])
            except (ValueError, InvalidOperation):
                continue  # skip invalid row

            try:
                _parse_decimal(parts[5])  # validate price
            except (ValueError, InvalidOperation):
                continue  # skip invalid row

            try:
                sale_sum = _parse_decimal(parts[6])
            except (ValueError, InvalidOperation):
                continue  # skip invalid row

            total_revenue += sale_sum
            total_quantity += quantity
            product_revenue[product] += sale_sum
            category_revenue[category] += sale_sum

    top_products = sorted(
        product_revenue.items(), key=lambda x: x[1], reverse=True
    )[:5]
    top_categories = sorted(
        category_revenue.items(), key=lambda x: x[1], reverse=True
    )[:5]

    return total_revenue, total_quantity, top_products, top_categories


def _parse_decimal(value_str: str) -> Decimal:
    """Parse a number string with comma as decimal separator."""
    return Decimal(value_str.strip().replace(",", "."))


def _fmt(d: Decimal) -> str:
    """Format Decimal with spaces as thousands separator, comma as decimal."""
    sign = ""
    if d < 0:
        sign = "-"
        d = -d

    # Quantize to 2 decimal places
    d = d.quantize(Decimal("0.01"))
    parts = str(d).split(".")
    int_part = parts[0]
    dec_part = parts[1] if len(parts) > 1 else "00"

    # Thousands separator (space)
    groups = []
    while len(int_part) > 3:
        groups.append(int_part[-3:])
        int_part = int_part[:-3]
    groups.append(int_part)
    formatted_int = " ".join(reversed(groups))

    return f"{sign}{formatted_int},{dec_part}"


def _fmt_quantity(d: Decimal) -> str:
    """Format quantity: integer if whole, otherwise decimal."""
    if d == d.to_integral_value():
        return str(int(d))
    return str(d)


def format_results(total_revenue, total_quantity,
                   top_products, top_categories):
    """Build the results message."""
    lines = [
        "Готово \u2705\n",
        f"Общая сумма продаж: {_fmt(total_revenue)}",
        f"Общее количество проданных товаров: {_fmt_quantity(total_quantity)}",
        "",
        "Топ-5 товаров по выручке:",
    ]
    if not top_products:
        lines.append("(нет данных)")
    else:
        for i, (product, revenue) in enumerate(top_products, 1):
            lines.append(f"{i}. {product} \u2014 {_fmt(revenue)}")

    lines.append("")
    lines.append("Топ-5 категорий по выручке:")
    if not top_categories:
        lines.append("(нет данных)")
    else:
        for i, (cat, revenue) in enumerate(top_categories, 1):
            lines.append(f"{i}. {cat} \u2014 {_fmt(revenue)}")

    return "\n".join(lines)


# --- Catch-all for non-document messages ---
@dp.message()
async def catch_unknown(message: types.Message):
    await message.answer(
        "брат, мне нужен файл в формате csv, набери /help, если не понял"
    )


# --- Main ---
async def main():
    if not BOT_TOKEN:
        logger.error("BOT_TOKEN is not set in environment")
        return
    logger.info("Starting bot...")
    await dp.start_polling(bot)


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
