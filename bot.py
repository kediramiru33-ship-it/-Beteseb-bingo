import os
import random
import re
import sqlite3
import threading
import time
import requests
import telebot
from flask import Flask, jsonify, render_template, request, send_from_directory
from telebot import types

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "7211055290").strip())
PAYMENT_PHONE = os.environ.get("PAYMENT_PHONE", "0916508131").strip()
_raw_webapp = os.environ.get("WEBAPP_URL", "https://beteseb-bingo-e3nl.onrender.com").strip().rstrip("/")
if _raw_webapp and not _raw_webapp.startswith("http"):
    _raw_webapp = "https://" + _raw_webapp
WEBAPP_URL = _raw_webapp
PROMO_IMAGE = os.environ.get("PROMO_IMAGE", "").strip()
RECEIPT_VERIFY_URL = os.environ.get("RECEIPT_VERIFY_URL", "").strip()
RECEIPT_API_KEY = os.environ.get("RECEIPT_API_KEY", "").strip()
ENTRY_FEE = 10
MIN_DEPOSIT = 10
HOUSE_CUT = 0.20

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing! Set BOT_TOKEN in Render Environment Variables.")

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

deposit_states = {}


def init_db():
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    name TEXT,
                    balance REAL DEFAULT 0.0
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS used_receipts (
                    ref_code TEXT PRIMARY KEY,
                    user_id INTEGER,
                    amount REAL,
                    provider TEXT,
                    verified_at TEXT
                )""")
    conn.commit()
    conn.close()


def get_balance(user_id, name=""):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if row is None:
        c.execute("INSERT INTO users (user_id, name, balance) VALUES (?, ?, ?)", (user_id, name, 20.0))
        conn.commit()
        bal = 20.0
    else:
        bal = row[0]
    conn.close()
    return bal


def update_balance(user_id, amount):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, name, balance) VALUES (?, ?, 0.0)", (user_id, ""))
    c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    conn.commit()
    conn.close()


def is_receipt_used(ref_code):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT 1 FROM used_receipts WHERE ref_code = ?", (ref_code,))
    found = c.fetchone() is not None
    conn.close()
    return found


def record_receipt(ref_code, user_id, amount, provider):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute(
        "INSERT INTO used_receipts (ref_code, user_id, amount, provider, verified_at) VALUES (?, ?, ?, ?, datetime('now'))",
        (ref_code, user_id, amount, provider),
    )
    conn.commit()
    conn.close()


init_db()


def setup_bot_commands():
    commands = [
        types.BotCommand("start", "Start bot"),
        types.BotCommand("register", "Register account"),
        types.BotCommand("play", "Play bingo"),
        types.BotCommand("deposit", "Deposit birr"),
        types.BotCommand("balance", "Check balance"),
        types.BotCommand("withdraw", "Withdraw birr"),
        types.BotCommand("transfer", "Transfer balance"),
        types.BotCommand("invite", "Invite friends"),
        types.BotCommand("instruction", "How to play"),
        types.BotCommand("support", "Contact support"),
    ]
    try:
        bot.delete_my_commands()
    except Exception:
        pass
    for scope in (None, types.BotCommandScopeAllPrivateChats(), types.BotCommandScopeDefault()):
        try:
            if scope is None:
                bot.set_my_commands(commands)
            else:
                bot.set_my_commands(commands, scope=scope)
        except Exception:
            pass
    try:
        # Show the /commands list when Menu is tapped (like the screenshot)
        bot.set_chat_menu_button(menu_button=types.MenuButtonCommands())
    except Exception:
        pass


def extract_receipt_info(text):
    clean = text.strip()
    ref_match = re.search(r"\b([A-Z]{2,4}\d{6,14}|FT\d{8,14}|\d{10,16})\b", clean, re.IGNORECASE)
    ref_code = ref_match.group(1).upper() if ref_match else None

    amt_match = re.search(r"(?:ETB|ብር|Birr)\s*[:\-]?\s*([0-9]+(?:\.[0-9]{1,2})?)", clean, re.IGNORECASE)
    if not amt_match:
        amt_match = re.search(r"([0-9]+(?:\.[0-9]{1,2})?)\s*(?:ETB|ብር|Birr)", clean, re.IGNORECASE)
    amount = float(amt_match.group(1)) if amt_match else None

    provider = "CBE" if "CBE" in clean.upper() or (ref_code and ref_code.startswith("FT")) else "TELEBIRR"
    return ref_code, amount, provider


def verify_receipt_external(ref_code, raw_text):
    if not RECEIPT_VERIFY_URL:
        return None
    headers = {"Content-Type": "application/json"}
    if RECEIPT_API_KEY:
        headers["Authorization"] = f"Bearer {RECEIPT_API_KEY}"
    resp = requests.post(
        RECEIPT_VERIFY_URL,
        json={"ref_code": ref_code, "raw_text": raw_text, "receiver_phone": PAYMENT_PHONE},
        headers=headers,
        timeout=12,
    )
    resp.raise_for_status()
    return resp.json()


def create_400_cards():
    cards = {}
    ranges = {
        'B': range(1, 16),
        'I': range(16, 31),
        'N': range(31, 46),
        'G': range(46, 61),
        'O': range(61, 76),
    }
    for card_num in range(1, 401):
        random.seed(card_num)
        card = {letter: random.sample(num_range, 5) for letter, num_range in ranges.items()}
        card['N'][2] = "FREE"
        cards[card_num] = card
    random.seed()
    return cards


ALL_CARDS = create_400_cards()

room_lock = threading.Lock()
room = {
    "status": "waiting",
    "players": {},
    "taken_cards": {},
    "pot": 0.0,
    "called": [],
    "pool": [],
    "last_winner": None,
}


def num_label(n):
    letter = "B" if n <= 15 else "I" if n <= 30 else "N" if n <= 45 else "G" if n <= 60 else "O"
    return f"{letter}-{n}"


def check_winner(card, called):
    cols = ['B', 'I', 'N', 'G', 'O']
    grid = [[(card[c][r] == "FREE" or card[c][r] in called) for c in cols] for r in range(5)]
    for i in range(5):
        if all(grid[i]) or all(grid[r][i] for r in range(5)):
            return True
    if all(grid[i][i] for i in range(5)) or all(grid[i][4 - i] for i in range(5)):
        return True
    return False


def auto_draw_numbers():
    while True:
        with room_lock:
            if room["status"] != "playing" or not room["pool"]:
                break
            drawn = room["pool"].pop()
            room["called"].append(drawn)
        time.sleep(4)

    with room_lock:
        if room["status"] == "playing":
            room["status"] = "waiting"
            for pid in list(room["players"].keys()):
                update_balance(pid, ENTRY_FEE)
                try:
                    bot.send_message(pid, f"⚠️ ያለ አሸናፊ ስላለቀ የመመዝገቢያ {ENTRY_FEE} ብርዎ ተመልሶልዎታል።")
                except Exception:
                    pass
            room["players"].clear()
            room["taken_cards"].clear()
            room["pot"] = 0.0


@app.route('/')
def home():
    # Support both common layouts:
    # 1) index.html beside bot.py (the layout in the uploaded files)
    # 2) templates/index.html (Flask's default template layout)
    root_index = os.path.join(app.root_path, "index.html")
    if os.path.isfile(root_index):
        return send_from_directory(app.root_path, "index.html")
    return render_template("index.html")


@app.route('/api/state')
def api_state():
    user_id = int(request.args.get("user_id", 0))
    name = request.args.get("name", "")
    bal = get_balance(user_id, name) if user_id else 0.0

    with room_lock:
        my_player = room["players"].get(user_id)
        my_card_num = my_player["card_num"] if my_player else None
        my_card = ALL_CARDS[my_card_num] if my_card_num else None
        last_drawn = room["called"][-1] if room["called"] else None
        return jsonify({
            "status": room["status"],
            "balance": bal,
            "entry_fee": ENTRY_FEE,
            "players_count": len(room["players"]),
            "prize": room["pot"] * (1 - HOUSE_CUT),
            "taken_cards": list(room["taken_cards"].keys()),
            "my_card_num": my_card_num,
            "my_card": my_card,
            "called": room["called"],
            "called_labels": [num_label(n) for n in room["called"]],
            "last_drawn_label": num_label(last_drawn) if last_drawn else None,
            "last_winner": room["last_winner"],
        })


@app.route('/api/pick', methods=['POST'])
def api_pick():
    data = request.get_json(force=True)
    user_id = int(data["user_id"])
    name = data.get("name", "Player")
    card_num = int(data["card_num"])

    with room_lock:
        if room["status"] == "playing":
            return jsonify({"ok": False, "message": "⏳ ጨዋታው ተጀምሯል!"})
        if card_num < 1 or card_num > 400 or card_num in room["taken_cards"]:
            return jsonify({"ok": False, "message": "⚠️ ይህ ካርቴላ ተይዟል!"})

        if user_id not in room["players"]:
            bal = get_balance(user_id, name)
            if bal < ENTRY_FEE:
                return jsonify({"ok": False, "message": f"❌ በቂ ባላንስ የለዎትም! ({ENTRY_FEE} ብር ያስፈልጋል)"})
            update_balance(user_id, -ENTRY_FEE)
            room["pot"] += ENTRY_FEE
        else:
            old_card = room["players"][user_id]["card_num"]
            del room["taken_cards"][old_card]

        room["taken_cards"][card_num] = user_id
        room["players"][user_id] = {"name": name, "card_num": card_num}
        return jsonify({"ok": True, "message": f"✅ ካርቴላ #{card_num} ተመዝግቧል!"})


@app.route('/api/start', methods=['POST'])
def api_start():
    with room_lock:
        if room["status"] == "playing":
            return jsonify({"ok": False, "message": "ጨዋታው ቀድሞ ተጀምሯል!"})
        if len(room["players"]) < 1:
            return jsonify({"ok": False, "message": "⚠️ መጀመሪያ ካርቴላ (1–100) ይምረጡ!"})
        room["status"] = "playing"
        room["called"] = []
        room["pool"] = list(range(1, 76))
        room["last_winner"] = None
        random.shuffle(room["pool"])
        threading.Thread(target=auto_draw_numbers, daemon=True).start()
        return jsonify({"ok": True, "message": "🚀 ጨዋታው ተጀምሯል!"})


@app.route('/api/claim', methods=['POST'])
def api_claim():
    data = request.get_json(force=True)
    user_id = int(data["user_id"])

    with room_lock:
        if room["status"] != "playing" or user_id not in room["players"]:
            return jsonify({"ok": False, "message": "አሁን አይቻልም"})
        card_num = room["players"][user_id]["card_num"]
        if check_winner(ALL_CARDS[card_num], room["called"]):
            room["status"] = "waiting"
            winner_name = room["players"][user_id]["name"]
            prize = room["pot"] * (1 - HOUSE_CUT)
            house_profit = room["pot"] * HOUSE_CUT
            update_balance(user_id, prize)
            update_balance(ADMIN_ID, house_profit)
            room["last_winner"] = {"name": winner_name, "card_num": card_num, "prize": prize}

            for pid in list(room["players"].keys()):
                try:
                    winner_msg = (
                        f"🏆 **BINGO! ጨዋታው አልቋል!** 🏆\n\n"
                        f"🎉 አሸናፊ፦ **{winner_name}**\n"
                        f"🎫 አሸናፊ ካርቴላ፦ **#{card_num}**\n"
                        f"💰 የተሸለመው ገንዘብ፦ **{prize:.2f} ብር**"
                    )
                    bot.send_message(pid, winner_msg, parse_mode="Markdown")
                except Exception:
                    pass

            room["players"].clear()
            room["taken_cards"].clear()
            room["pot"] = 0.0
            return jsonify({"ok": True, "message": f"🏆 BINGO! {prize:.2f} ብር አሸንፈዋል!"})
        return jsonify({"ok": False, "message": "❌ ገና አልሞላም!"})


def play_inline_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Play 🎮", web_app=types.WebAppInfo(url=WEBAPP_URL)))
    return markup


def promo_text():
    return (
        "🔥 🥇 ዛሬ አንድ ጨዋታ ቦነስ 20 ብር አለ!\n"
        "ገብተው እድሎን ይሞክሩ! 🎯\n\n"
        "Beteseb Bingo እየደራ ነው — አሁን ይግቡ! 🚀\n\n"
        "🎁 አዲስ ተጫዋቾች 20 ብር ቦነስ - በቀጥታ ያገኛሉ\n"
        "💰 ፈጣን ገቢ እና ወጪ በቴሌብር / CBE\n"
        "🏆 ብዙዎች እያሸነፉ ነው... ቀጣዩ እርስዎ ሊሆኑ ይችላሉ!\n\n"
        "🚀 ቦነስዎን ይውሰዱ • ይጫወቱ • ያሸንፉ!"
    )


def send_deposit_prompt(chat_id, user_id):
    deposit_states[user_id] = {"step": "awaiting_amount", "amount": None}
    bot.send_message(chat_id, f"ማስገባት የፈለጉትን የብር መጠን ከ {MIN_DEPOSIT} ብር ጀምሮ ያስገቡ።:")


def process_auto_deposit(chat_id, user_id, raw_text, expected_amount=None):
    ref_code, amount, provider = extract_receipt_info(raw_text)
    if amount is None and expected_amount is not None:
        amount = expected_amount

    if not ref_code:
        bot.send_message(
            chat_id,
            "❌ የደረሰኝ ቁጥር (Reference / Transaction ID) ማግኘት አልተቻለም።\n"
            "የቴሌብር ወይም CBE የክፍያ SMS/ደረሰኝ ጽሑፍ በቀጥታ ይላኩ።",
        )
        return

    if is_receipt_used(ref_code):
        bot.send_message(chat_id, f"⚠️ ይህ ደረሰኝ (`{ref_code}`) ቀድሞ ጥቅም ላይ ውሏል።", parse_mode="Markdown")
        return

    if RECEIPT_VERIFY_URL:
        try:
            ext_result = verify_receipt_external(ref_code, raw_text)
        except Exception as e:
            bot.send_message(chat_id, f"⚠️ የደረሰኝ ማረጋገጫ ሰርቨር ጊዜያዊ ችግር አጋጥሞታል ({e})።")
            return
        if not ext_result or not ext_result.get("valid"):
            bot.send_message(chat_id, f"❌ ደረሰኙ (`{ref_code}`) ትክክለኛ መሆኑ አልተረጋገጠም።")
            return
        amount = float(ext_result.get("amount", amount or 0))
        provider = ext_result.get("provider", provider)

    if amount is None or amount < MIN_DEPOSIT:
        bot.send_message(chat_id, f"❌ ትንሹ የማስገቢያ መጠን {MIN_DEPOSIT} ብር ነው።")
        return

    record_receipt(ref_code, user_id, amount, provider)
    update_balance(user_id, amount)
    new_bal = get_balance(user_id)
    deposit_states.pop(user_id, None)

    bot.send_message(
        chat_id,
        (
            f"✅ **ክፍያው በራስ-ሰር ተረጋግጧል!**\n\n"
            f"🏦 መንገድ፦ **{provider}**\n"
            f"🧾 ኮድ፦ `{ref_code}`\n"
            f"💵 የተጨመረው፦ **{amount:.2f} ብር**\n"
            f"💰 አዲስ ባላንስዎ፦ **{new_bal:.2f} ብር**"
        ),
        parse_mode="Markdown",
    )


def main_inline_markup():
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(types.InlineKeyboardButton("Play 🎮", web_app=types.WebAppInfo(url=WEBAPP_URL)))
    markup.add(
        types.InlineKeyboardButton("Balance 💵", callback_data="menu_balance"),
        types.InlineKeyboardButton("Deposit 💰", callback_data="menu_deposit"),
    )
    markup.add(
        types.InlineKeyboardButton("Contact Support...", callback_data="menu_support"),
        types.InlineKeyboardButton("Instruction 📖", callback_data="menu_instruction"),
    )
    markup.add(
        types.InlineKeyboardButton("Transfer 🎁", callback_data="menu_transfer"),
        types.InlineKeyboardButton("Withdraw 💸", callback_data="menu_withdraw"),
    )
    markup.add(types.InlineKeyboardButton("Invite 🔗", callback_data="menu_invite"))
    return markup


@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    name = message.from_user.first_name or "Player"
    bal = get_balance(user_id, name)

    text = (
        f"👋 Welcome back to **Beteseb Bingo**!\n"
        f"💵 ቀሪ ሂሳብዎ፦ **{bal:.2f} ብር** | 🎟 የካርቴላ ዋጋ፦ **{ENTRY_FEE} ብር**\n"
        f"ከታች ያሉትን ቁልፎች ወይም **Menu** ተጠቅመው ይምረጡ።"
    )
    if PROMO_IMAGE:
        bot.send_photo(message.chat.id, PROMO_IMAGE, caption=text, reply_markup=main_inline_markup(), parse_mode="Markdown")
    else:
        bot.send_message(message.chat.id, text, reply_markup=main_inline_markup(), parse_mode="Markdown")


@bot.message_handler(commands=['play'])
def play_cmd(message):
    bot.send_message(message.chat.id, "🎮 ጨዋታውን ለመክፈት ከታች ያለውን ቁልፍ ይጫኑ፦", reply_markup=play_inline_markup())


@bot.message_handler(commands=['balance'])
def balance_cmd(message):
    user_id = message.from_user.id
    name = message.from_user.first_name
    bal = get_balance(user_id, name)
    bot.send_message(message.chat.id, f"🆔 የእርስዎ ID፦ `{user_id}`\n💵 ቀሪ ሂሳብዎ፦ **{bal:.2f} ብር**", parse_mode="Markdown")


@bot.message_handler(commands=['deposit'])
def deposit_cmd(message):
    send_deposit_prompt(message.chat.id, message.from_user.id)


@bot.message_handler(commands=['withdraw'])
def withdraw_cmd(message):
    user_id = message.from_user.id
    bal = get_balance(user_id, message.from_user.first_name)
    bot.send_message(
        message.chat.id,
        f"💸 **ብር ወጪ ለማድረግ፦**\n\nቀሪ ሂሳብዎ **{bal:.2f} ብር** ነው። የሚፈልጉትን መጠን እና የቴሌብር/ባንክ ቁጥርዎን ለአድሚን ይላኩ።",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=['setmenu'])
def setmenu_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    setup_bot_commands()
    bot.reply_to(message, "✅ Menu commands & button refreshed.")


@bot.message_handler(commands=['promo'])
def send_promo(message):
    if message.from_user.id != ADMIN_ID:
        return
    if PROMO_IMAGE:
        bot.send_photo(message.chat.id, PROMO_IMAGE, caption=promo_text(), reply_markup=play_inline_markup())
    else:
        bot.send_message(message.chat.id, promo_text(), reply_markup=play_inline_markup())


@bot.message_handler(commands=['add'])
def admin_add_balance(message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        parts = message.text.split()
        target_id = int(parts[1])
        amount = float(parts[2])
        update_balance(target_id, amount)
        bot.reply_to(message, f"✅ ለተጠቃሚ `{target_id}` **{amount} ብር** ተጨምሯል።", parse_mode="Markdown")
        bot.send_message(target_id, f"💰 አድሚኑ **{amount} ብር** ወደ አካውንትዎ ገቢ አድርጓል!")
    except Exception:
        bot.reply_to(message, "❌ አጠቃቀም፦ `/add USER_ID AMOUNT`", parse_mode="Markdown")




transfer_states = {}


@bot.message_handler(commands=['register'])
def register_cmd(message):
    user_id = message.from_user.id
    name = message.from_user.first_name or "Player"
    bal = get_balance(user_id, name)
    bot.send_message(
        message.chat.id,
        f"✅ አካውንትዎ ተመዝግቧል።\n🆔 ID: `{user_id}`\n💵 ቀሪ ሂሳብ፦ **{bal:.2f} ብር**",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=['instruction'])
def instruction_cmd(message):
    bot.send_message(
        message.chat.id,
        (
            "📖 **የቢንጎ አጫወት መመሪያ፦**\n"
            "1. **Play 🎮** በመጫን ከ 1–400 ካርቴላ ይምረጡ።\n"
            "2. ጨዋታው ሲጀምር የሚወጡትን ቁጥሮች ይከታተሉ።\n"
            "3. መስመር (Row, Column ወይም Diagonal) ሲሞላ **BINGO!** ይጫኑ።"
        ),
        parse_mode="Markdown",
    )


@bot.message_handler(commands=['support'])
def support_cmd(message):
    bot.send_message(
        message.chat.id,
        f"🛟 **ድጋፍ ለማግኘት፦**\nስልክ / ክፍያ፦ `{PAYMENT_PHONE}`\nAdmin ID: `{ADMIN_ID}`",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=['invite'])
def invite_cmd(message):
    user_id = message.from_user.id
    bot_username = ""
    try:
        bot_username = bot.get_me().username or ""
    except Exception:
        pass
    link = f"https://t.me/{bot_username}?start={user_id}" if bot_username else f"ID: {user_id}"
    bot.send_message(
        message.chat.id,
        f"🔗 **ጓደኞችዎን ይጋብዙ፦**\n{link}",
        parse_mode="Markdown",
    )


@bot.message_handler(commands=['transfer'])
def transfer_cmd(message):
    user_id = message.from_user.id
    transfer_states[user_id] = True
    bot.send_message(
        message.chat.id,
        "🎁 ብር ለማስተላለፍ በዚህ ቅርጸት ይላኩ፦\n`RECEIVER_ID AMOUNT`\nምሳሌ፦ `123456789 50`",
        parse_mode="Markdown",
    )


@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    data = call.data
    msg = call.message
    user_id = call.from_user.id
    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    chat_id = msg.chat.id
    first_name = call.from_user.first_name or "Player"
    if data == "menu_balance":
        bal = get_balance(user_id, first_name)
        bot.send_message(chat_id, f"🆔 የእርስዎ ID፦ `{user_id}`\n💵 ቀሪ ሂሳብዎ፦ **{bal:.2f} ብር**", parse_mode="Markdown")
    elif data == "menu_deposit":
        send_deposit_prompt(chat_id, user_id)
    elif data == "menu_withdraw":
        bal = get_balance(user_id, first_name)
        bot.send_message(
            chat_id,
            f"💸 **ብር ወጪ ለማድረግ፦**\n\nቀሪ ሂሳብዎ **{bal:.2f} ብር** ነው። የሚፈልጉትን መጠን እና የቴሌብር/ባንክ ቁጥርዎን ለአድሚን ይላኩ።",
            parse_mode="Markdown",
        )
    elif data == "menu_support":
        bot.send_message(chat_id, f"🛟 **ድጋፍ ለማግኘት፦**\nስልክ / ክፍያ፦ `{PAYMENT_PHONE}`\nAdmin ID: `{ADMIN_ID}`", parse_mode="Markdown")
    elif data == "menu_instruction":
        bot.send_message(
            chat_id,
            (
                "📖 **የቢንጎ አጫወት መመሪያ፦**\n"
                "1. **Play 🎮** በመጫን ከ 1–400 ካርቴላ ይምረጡ።\n"
                "2. ጨዋታው ሲጀምር የሚወጡትን ቁጥሮች ይከታተሉ።\n"
                "3. መስመር (Row, Column ወይም Diagonal) ሲሞላ **BINGO!** ይጫኑ።"
            ),
            parse_mode="Markdown",
        )
    elif data == "menu_transfer":
        transfer_states[user_id] = True
        bot.send_message(chat_id, "🎁 ብር ለማስተላለፍ በዚህ ቅርጸት ይላኩ፦\n`RECEIVER_ID AMOUNT`\nምሳሌ፦ `123456789 50`", parse_mode="Markdown")
    elif data == "menu_invite":
        bot_username = ""
        try:
            bot_username = bot.get_me().username or ""
        except Exception:
            pass
        link = f"https://t.me/{bot_username}?start={user_id}" if bot_username else f"ID: {user_id}"
        bot.send_message(chat_id, f"🔗 **ጓደኞችዎን ይጋብዙ፦**\n{link}", parse_mode="Markdown")

@bot.message_handler(content_types=['photo'])
def photo_deposit_handler(message):
    user_id = message.from_user.id
    caption = (message.caption or "").strip()
    state = deposit_states.get(user_id)
    expected = state.get("amount") if state else None
    if caption:
        process_auto_deposit(message.chat.id, user_id, caption, expected_amount=expected)
    else:
        bot.send_message(
            message.chat.id,
            "📸 የፎቶ ደረሰኝ ብቻ በራስ-ሰር ማረጋገጥ አስተማማኝ ስላልሆነ፣ የክፍያ **SMS / Transaction ID** በጽሑፍ ይላኩ።",
        )


@bot.message_handler(func=lambda m: True)
def text_handler(message):
    user_id = message.from_user.id
    txt = (message.text or "").strip()
    state = deposit_states.get(user_id)

    if transfer_states.get(user_id):
        transfer_states.pop(user_id, None)
        try:
            parts = txt.split()
            receiver_id = int(parts[0])
            amount = float(parts[1])
            if amount <= 0 or receiver_id == user_id:
                raise ValueError()
            bal = get_balance(user_id, message.from_user.first_name or "Player")
            if bal < amount:
                bot.send_message(message.chat.id, f"❌ በቂ ባላንስ የለዎትም ({bal:.2f} ብር)።")
                return
            update_balance(user_id, -amount)
            update_balance(receiver_id, amount)
            bot.send_message(message.chat.id, f"✅ **{amount:.2f} ብር** ወደ `{receiver_id}` ተላልፏል።", parse_mode="Markdown")
            try:
                bot.send_message(receiver_id, f"🎁 ከ `{user_id}` **{amount:.2f} ብር** ተቀብለዋል።", parse_mode="Markdown")
            except Exception:
                pass
        except Exception:
            bot.send_message(message.chat.id, "❌ ትክክለኛ ቅርጸት አይደለም። ምሳሌ፦ `123456789 50`", parse_mode="Markdown")
        return

    if txt == "🎮 Play Bingo":
        play_cmd(message)
        return
    if txt == "💳 Deposit":
        deposit_cmd(message)
        return
    if txt == "💰 Balance":
        balance_cmd(message)
        return
    if txt == "💸 Withdraw":
        withdraw_cmd(message)
        return

    if state and state.get("step") == "awaiting_amount":
        try:
            amount = float(txt.replace(",", ""))
        except ValueError:
            bot.send_message(message.chat.id, f"⚠️ እባክዎ ቁጥር ብቻ ያስገቡ (ከ {MIN_DEPOSIT} ብር ጀምሮ)።")
            return
        if amount < MIN_DEPOSIT:
            bot.send_message(message.chat.id, f"⚠️ ትንሹ የማስገቢያ መጠን {MIN_DEPOSIT} ብር ነው።")
            return
        deposit_states[user_id] = {"step": "awaiting_receipt", "amount": amount}
        bot.send_message(
            message.chat.id,
            (
                f"💳 **{amount:.2f} ብር** ለማስገባት በቴሌብር ወይም CBE ወደ `{PAYMENT_PHONE}` ይላኩ።\n"
                f"ከዚያ የክፍያ **SMS / Transaction ID** እዚሁ ይላኩ — ቦቱ በራሱ አረጋግጦ ይሞላል።"
            ),
            parse_mode="Markdown",
        )
        return

    if state and state.get("step") == "awaiting_receipt":
        process_auto_deposit(message.chat.id, user_id, txt, expected_amount=state.get("amount"))
        return

    ref_code, amount, _ = extract_receipt_info(txt)
    if ref_code and amount:
        process_auto_deposit(message.chat.id, user_id, txt)


def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)


setup_bot_commands()
threading.Thread(target=run_web, daemon=True).start()

print("Beteseb Bingo Mini App + Menu/Auto-Deposit Bot ስራ ጀምሯል...")
bot.infinity_polling()
