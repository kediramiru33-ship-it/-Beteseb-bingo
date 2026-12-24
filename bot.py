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
MIN_WITHDRAW = 100
HOUSE_CUT = 0.20

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing! Set BOT_TOKEN in Render Environment Variables.")

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

deposit_states = {}
withdraw_states = {}


def init_db():
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    name TEXT,
                    balance REAL DEFAULT 0.0,
                    play_wallet REAL DEFAULT 0.0,
                    main_wallet REAL DEFAULT 0.0
                )""")
    # Safe migration for existing installations: old balance becomes Play Wallet.
    columns = {row[1] for row in c.execute("PRAGMA table_info(users)").fetchall()}
    if "play_wallet" not in columns:
        c.execute("ALTER TABLE users ADD COLUMN play_wallet REAL DEFAULT 0.0")
        c.execute("UPDATE users SET play_wallet = COALESCE(balance, 0.0)")
    if "main_wallet" not in columns:
        c.execute("ALTER TABLE users ADD COLUMN main_wallet REAL DEFAULT 0.0")
    c.execute("""CREATE TABLE IF NOT EXISTS used_receipts (
                    ref_code TEXT PRIMARY KEY,
                    user_id INTEGER,
                    amount REAL,
                    provider TEXT,
                    verified_at TEXT
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS pending_deposits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ref_code TEXT UNIQUE,
                    user_id INTEGER NOT NULL,
                    amount REAL NOT NULL,
                    provider TEXT,
                    raw_text TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT DEFAULT (datetime('now')),
                    decided_at TEXT
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS pending_withdrawals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    full_name TEXT NOT NULL,
                    phone TEXT NOT NULL,
                    amount REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT DEFAULT (datetime('now')),
                    decided_at TEXT
                )""")
    conn.commit()
    conn.close()


def get_wallets(user_id, name=""):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT play_wallet, main_wallet FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if row is None:
        c.execute(
            "INSERT INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, ?, 20.0, 20.0, 0.0)",
            (user_id, name),
        )
        conn.commit()
        result = (20.0, 0.0)
    else:
        result = (float(row[0] or 0), float(row[1] or 0))
        if name:
            c.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, user_id))
            conn.commit()
    conn.close()
    return result


def get_balance(user_id, name=""):
    # Backward-compatible name: balance means playable funds.
    return get_wallets(user_id, name)[0]


def update_balance(user_id, amount):
    # Deposits, admin top-ups and transfers fund the Play Wallet.
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (user_id,))
    c.execute("UPDATE users SET play_wallet = play_wallet + ?, balance = play_wallet + ? WHERE user_id = ?", (amount, amount, user_id))
    conn.commit()
    conn.close()


def spend_game_fee(user_id, amount):
    """Spend game fees from Play Wallet first, then cover any shortfall from Main Wallet."""
    conn = sqlite3.connect("bingo_wallet.db", timeout=15, check_same_thread=False)
    c = conn.cursor()
    c.execute("BEGIN IMMEDIATE")
    c.execute("SELECT play_wallet, main_wallet FROM users WHERE user_id=?", (user_id,))
    row = c.fetchone()
    if not row:
        conn.rollback()
        conn.close()
        return False
    play_balance, main_balance = float(row[0] or 0), float(row[1] or 0)
    if play_balance + main_balance < amount:
        conn.rollback()
        conn.close()
        return False
    from_play = min(play_balance, amount)
    from_main = amount - from_play
    c.execute("UPDATE users SET play_wallet=play_wallet-?, main_wallet=main_wallet-?, balance=play_wallet-? WHERE user_id=?",
              (from_play, from_main, from_play, user_id))
    conn.commit()
    conn.close()
    return True


def update_main_wallet(user_id, amount):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (user_id,))
    c.execute("UPDATE users SET main_wallet = main_wallet + ? WHERE user_id = ?", (amount, user_id))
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
    "countdown_end": None,
    "auto_draw_enabled": True,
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


def finish_round(winner_id):
    """Award the first valid winner once. Caller must hold room_lock."""
    if room["status"] != "playing" or winner_id not in room["players"]:
        return None
    winner = room["players"][winner_id]
    winning_card = next(
        (n for n in winner["card_nums"] if check_winner(ALL_CARDS[n], winner.get("marked", []))),
        None,
    )
    if winning_card is None:
        return None
    room["status"] = "waiting"
    prize = round(room["pot"] * (1 - HOUSE_CUT), 2)
    house_profit = round(room["pot"] - prize, 2)
    update_main_wallet(winner_id, prize)
    update_main_wallet(ADMIN_ID, house_profit)
    room["last_winner"] = {"name": winner["name"], "card_num": winning_card, "prize": prize}
    winner_msg = (
        f"🏆 **BINGO! ጨዋታው አልቋል!** 🏆\n\n"
        f"🎉 አሸናፊ፦ **{winner['name']}**\n"
        f"🎫 አሸናፊ ካርቴላ፦ **#{winning_card}**\n"
        f"💰 ወደ Main Wallet የተጨመረው፦ **{prize:.2f} ብር**"
    )
    for pid in list(room["players"].keys()):
        try:
            bot.send_message(pid, winner_msg, parse_mode="Markdown")
        except Exception:
            pass
    room["players"].clear()
    room["taken_cards"].clear()
    room["pot"] = 0.0
    room["countdown_end"] = None
    return {"winner_id": winner_id, "prize": prize, "card_num": winning_card}


def begin_game_after_countdown():
    """Wait 60 seconds after the first card is selected, then start the round."""
    while True:
        with room_lock:
            if room["status"] != "countdown":
                return
            remaining = (room.get("countdown_end") or time.time()) - time.time()
            if remaining <= 0:
                if not room["players"]:
                    room["status"] = "waiting"
                    room["countdown_end"] = None
                    return
                room["status"] = "playing"
                room["countdown_end"] = None
                room["called"] = []
                room["pool"] = list(range(1, 76))
                room["last_winner"] = None
                random.shuffle(room["pool"])
                threading.Thread(target=auto_draw_numbers, daemon=True).start()
                return
        time.sleep(min(1, max(0.1, remaining)))


def auto_draw_numbers():
    while True:
        with room_lock:
            if room["status"] != "playing":
                break
            if not room.get("auto_draw_enabled", True):
                drawn = None
            elif not room["pool"]:
                break
            else:
                drawn = room["pool"].pop()
                room["called"].append(drawn)
                for player in room["players"].values():
                    if player.get("auto_mark_enabled", True):
                        player.setdefault("marked", []).append(drawn)
                for winner_id in list(room["players"].keys()):
                    if finish_round(winner_id):
                        break
        time.sleep(0.5 if drawn is None else 4)

    with room_lock:
        if room["status"] == "playing":
            room["status"] = "waiting"
            for pid in list(room["players"].keys()):
                update_balance(pid, ENTRY_FEE * len(room["players"][pid].get("card_nums", [])))
                try:
                    bot.send_message(pid, f"⚠️ ያለ አሸናፊ ስላለቀ የመመዝገቢያ {ENTRY_FEE} ብርዎ ተመልሶልዎታል።")
                except Exception:
                    pass
            room["players"].clear()
            room["taken_cards"].clear()
            room["pot"] = 0.0
            room["countdown_end"] = None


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
    play_wallet, main_wallet = get_wallets(user_id, name) if user_id else (0.0, 0.0)
    with room_lock:
        my_player = room["players"].get(user_id)
        my_card_nums = my_player["card_nums"] if my_player else []
        my_cards = [ALL_CARDS[n] for n in my_card_nums]
        auto_mark_enabled = my_player.get("auto_mark_enabled", True) if my_player else True
        marked = my_player.get("marked", []) if my_player else []
        last_drawn = room["called"][-1] if room["called"] else None
        remaining = max(0, int((room.get("countdown_end") or time.time()) - time.time())) if room["status"] == "countdown" else 0
        return jsonify({
            "status": room["status"], "balance": play_wallet, "play_wallet": play_wallet, "main_wallet": main_wallet, "entry_fee": ENTRY_FEE,
            "players_count": len(room["players"]), "prize": room["pot"] * (1 - HOUSE_CUT),
            "taken_cards": list(room["taken_cards"].keys()),
            "my_card_num": my_card_nums[0] if my_card_nums else None,
            "my_card": my_cards[0] if my_cards else None,
            "my_card_nums": my_card_nums, "my_cards": my_cards,
            "countdown_remaining": remaining,
            "called": room["called"], "called_labels": [num_label(n) for n in room["called"]],
            "last_drawn_label": num_label(last_drawn) if last_drawn else None,
            "last_winner": room["last_winner"],
            "auto_draw_enabled": room.get("auto_draw_enabled", True),
            "auto_mark_enabled": auto_mark_enabled,
            "marked": marked,
        })


@app.route('/api/auto-toggle', methods=['POST'])
def api_auto_toggle():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id", 0))
    enabled = bool(data.get("enabled"))
    with room_lock:
        player = room["players"].get(user_id)
        if not player:
            return jsonify({"ok": False, "message": "በጨዋታው ውስጥ ካርቴላ አልመረጡም።"})
        player["auto_mark_enabled"] = enabled
        if enabled:
            player["marked"] = list(dict.fromkeys(player.get("marked", []) + room["called"]))
    return jsonify({"ok": True, "message": "AUTO MARK ON — ቁጥሮች በራስ-ሰር ይመረጣሉ።" if enabled else "AUTO MARK OFF — በእጅ ይምረጡ።"})


@app.route('/api/mark', methods=['POST'])
def api_mark():
    data = request.get_json(force=True)
    user_id = int(data.get("user_id", 0))
    number = int(data.get("number", 0))
    with room_lock:
        player = room["players"].get(user_id)
        if not player or player.get("auto_mark_enabled", True):
            return jsonify({"ok": False, "message": "AUTO MARK OFF ያድርጉ ከዚያ በእጅ ይምረጡ።"})
        owned_numbers = set()
        for card_num in player.get("card_nums", []):
            card = ALL_CARDS[card_num]
            for col in ("B", "I", "N", "G", "O"):
                owned_numbers.update(v for v in card[col] if isinstance(v, int))
        if number not in owned_numbers or number not in room["called"]:
            return jsonify({"ok": False, "message": "የወጣ እና በካርቴላዎ ላይ ያለ ቁጥር ብቻ ይምረጡ።"})
        marked = player.setdefault("marked", [])
        if number in marked:
            marked.remove(number)
        else:
            marked.append(number)
        result = finish_round(user_id)
    if result:
        return jsonify({"ok": True, "bingo": True, "message": f"🏆 BINGO! {result['prize']:.2f} ብር Main Wallet ላይ ተጨምሯል!"})
    return jsonify({"ok": True})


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
        player = room["players"].get(user_id)
        if player is None:
            player = {"name": name, "card_nums": [], "auto_mark_enabled": True, "marked": []}
            room["players"][user_id] = player
        if len(player["card_nums"]) >= 3:
            return jsonify({"ok": False, "message": "⚠️ አንድ ሰው ከ3 ካርቴላ በላይ መምረጥ አይችልም!"})
        play_bal, main_bal = get_wallets(user_id, name)
        if play_bal + main_bal < ENTRY_FEE:
            if not player["card_nums"]:
                room["players"].pop(user_id, None)
            return jsonify({"ok": False, "message": f"❌ በቂ ባላንስ የለዎትም! Play + Main Wallet በአጠቃላይ {ENTRY_FEE} ብር ያስፈልጋል"})
        if not spend_game_fee(user_id, ENTRY_FEE):
            if not player["card_nums"]:
                room["players"].pop(user_id, None)
            return jsonify({"ok": False, "message": "❌ ባላንስዎ ተቀይሯል። እባክዎ እንደገና ይሞክሩ።"})
        room["pot"] += ENTRY_FEE
        player["card_nums"].append(card_num)
        room["taken_cards"][card_num] = user_id
        if room["status"] == "waiting":
            room["status"] = "countdown"
            room["countdown_end"] = time.time() + 60
            threading.Thread(target=begin_game_after_countdown, daemon=True).start()
        return jsonify({"ok": True, "message": f"✅ ካርቴላ #{card_num} ተመዝግቧል! ({len(player['card_nums'])}/3)"})


@app.route('/api/start', methods=['POST'])
def api_start():
    with room_lock:
        if room["status"] == "playing":
            return jsonify({"ok": False, "message": "ጨዋታው ቀድሞ ተጀምሯል!"})
        if not room["players"]:
            return jsonify({"ok": False, "message": "⚠️ መጀመሪያ ካርቴላ ይምረጡ!"})
        if room["status"] == "countdown":
            return jsonify({"ok": True, "message": "⏳ የ1 ደቂቃ ቆጠራው ተጀምሯል።"})
        room["status"] = "countdown"
        room["countdown_end"] = time.time() + 60
        threading.Thread(target=begin_game_after_countdown, daemon=True).start()
        return jsonify({"ok": True, "message": "⏳ የ1 ደቂቃ ቆጠራው ተጀምሯል።"})


@app.route('/api/claim', methods=['POST'])
def api_claim():
    data = request.get_json(force=True)
    user_id = int(data["user_id"])

    with room_lock:
        if room["status"] != "playing" or user_id not in room["players"]:
            return jsonify({"ok": False, "message": "አሁን አይቻልም"})
        winning_card = next((n for n in room["players"][user_id]["card_nums"] if check_winner(ALL_CARDS[n], room["players"][user_id].get("marked", []))), None)
        if winning_card is not None:
            card_num = winning_card
            room["status"] = "waiting"
            winner_name = room["players"][user_id]["name"]
            prize = room["pot"] * (1 - HOUSE_CUT)
            house_profit = room["pot"] * HOUSE_CUT
            update_main_wallet(user_id, prize)
            update_main_wallet(ADMIN_ID, house_profit)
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
            room["countdown_end"] = None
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
    """Submit a deposit for admin review. Balance is never credited automatically."""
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

    if amount is None or amount < MIN_DEPOSIT:
        bot.send_message(chat_id, f"❌ ትንሹ የማስገቢያ መጠን {MIN_DEPOSIT} ብር ነው።")
        return

    if is_receipt_used(ref_code):
        bot.send_message(chat_id, f"⚠️ ይህ ደረሰኝ (`{ref_code}`) ቀድሞ ጥቅም ላይ ውሏል።", parse_mode="Markdown")
        return

    conn = sqlite3.connect("bingo_wallet.db", timeout=15)
    try:
        c = conn.cursor()
        c.execute(
            "INSERT INTO pending_deposits (ref_code, user_id, amount, provider, raw_text) VALUES (?, ?, ?, ?, ?)",
            (ref_code, user_id, amount, provider, raw_text[:3000]),
        )
        deposit_id = c.lastrowid
        conn.commit()
    except sqlite3.IntegrityError:
        conn.rollback()
        bot.send_message(chat_id, "⚠️ ይህ Transaction ID አስቀድሞ ተልኳል፤ አድሚኑ እንዲያረጋግጥ ይጠብቁ።")
        return
    finally:
        conn.close()

    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("Approve ✅", callback_data=f"deposit_approve:{deposit_id}"),
        types.InlineKeyboardButton("Reject ❌", callback_data=f"deposit_reject:{deposit_id}"),
    )
    admin_text = (
        "💳 አዲስ የባላንስ ማስገቢያ ጥያቄ\n\n"
        f"🆔 Deposit ID: {deposit_id}\n"
        f"👤 User ID: {user_id}\n"
        f"💵 Amount: {amount:.2f} ብር\n"
        f"🏦 Provider: {provider}\n"
        f"🧾 Transaction ID: {ref_code}\n\n"
        "የክፍያውን ማስረጃ አረጋግጠው Approve ወይም Reject ይጫኑ።\n\n"
        f"📩 የተላከው ጽሑፍ:\n{raw_text[:2500]}"
    )
    try:
        bot.send_message(ADMIN_ID, admin_text, reply_markup=markup)
    except Exception as e:
        # Keep the request pending; do not credit the user if admin cannot be notified.
        conn = sqlite3.connect("bingo_wallet.db")
        conn.execute("DELETE FROM pending_deposits WHERE id = ? AND status = 'pending'", (deposit_id,))
        conn.commit()
        conn.close()
        bot.send_message(chat_id, "⚠️ ጥያቄውን ለአድሚን መላክ አልተቻለም። እባክዎ ቆይተው እንደገና ይሞክሩ።")
        print(f"Admin deposit notification failed: {e}")
        return

    deposit_states.pop(user_id, None)
    bot.send_message(
        chat_id,
        "⏳ የክፍያ ጥያቄዎ ለዋናው Admin ተልኳል።\n"
        "አድሚኑ እስኪያረጋግጥ ይጠብቁ፤ ከተፈቀደ በኋላ ባላንስዎ ይጨመራል።",
    )


def handle_deposit_decision(call, decision, deposit_id):
    if call.from_user.id != ADMIN_ID:
        bot.answer_callback_query(call.id, "ይህን ውሳኔ ማድረግ የሚችለው ዋናው Admin ብቻ ነው።", show_alert=True)
        return

    conn = sqlite3.connect("bingo_wallet.db", timeout=15)
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "SELECT ref_code, user_id, amount, provider, status FROM pending_deposits WHERE id = ?",
            (deposit_id,),
        )
        row = c.fetchone()
        if not row or row[4] != "pending":
            conn.rollback()
            bot.answer_callback_query(call.id, "ይህ ጥያቄ ቀድሞ ተወስኗል ወይም አልተገኘም።", show_alert=True)
            return

        ref_code, user_id, amount, provider, _status = row
        if decision == "approve":
            c.execute("SELECT 1 FROM used_receipts WHERE ref_code = ?", (ref_code,))
            if c.fetchone():
                c.execute("UPDATE pending_deposits SET status = 'rejected', decided_at = datetime('now') WHERE id = ?", (deposit_id,))
                conn.commit()
                bot.answer_callback_query(call.id, "ይህ Transaction ID ቀድሞ ጥቅም ላይ ውሏል።", show_alert=True)
                return
            c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, ?, 0.0, 0.0, 0.0)", (user_id, ""))
            c.execute("UPDATE users SET play_wallet = play_wallet + ?, balance = balance + ? WHERE user_id = ?", (amount, amount, user_id))
            c.execute(
                "INSERT INTO used_receipts (ref_code, user_id, amount, provider, verified_at) VALUES (?, ?, ?, ?, datetime('now'))",
                (ref_code, user_id, amount, provider),
            )
            c.execute("UPDATE pending_deposits SET status = 'approved', decided_at = datetime('now') WHERE id = ?", (deposit_id,))
            conn.commit()
        else:
            c.execute("UPDATE pending_deposits SET status = 'rejected', decided_at = datetime('now') WHERE id = ?", (deposit_id,))
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    try:
        if decision == "approve":
            new_bal = get_balance(user_id)
            bot.send_message(
                user_id,
                f"✅ ክፍያዎ በAdmin ተፈቅዷል።\n💵 ወደ Play Wallet የተጨመረው: {amount:.2f} ብር\n🎮 Play Wallet ቀሪ: {new_bal:.2f} ብር",
            )
            bot.answer_callback_query(call.id, "ክፍያው ተፈቅዷል።")
            bot.edit_message_text(
                f"✅ ክፍያው ተፈቅዷል\nUser: {user_id} | Amount: {amount:.2f} ብር | Ref: {ref_code}",
                call.message.chat.id, call.message.message_id,
            )
        else:
            bot.send_message(user_id, "❌ የክፍያ ጥያቄዎ በAdmin አልተፈቀደም። እባክዎ Support ያነጋግሩ።")
            bot.answer_callback_query(call.id, "ጥያቄው ውድቅ ተደርጓል።")
            bot.edit_message_text(
                f"❌ ክፍያው ውድቅ ተደርጓል\nUser: {user_id} | Amount: {amount:.2f} ብር | Ref: {ref_code}",
                call.message.chat.id, call.message.message_id,
            )
    except Exception as e:
        print(f"Deposit decision notification error: {e}")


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
    play_bal, main_bal = get_wallets(user_id, name)

    text = (
        f"👋 Welcome back to **Beteseb Bingo**!\n"
        f"🎮 Play Wallet፦ **{play_bal:.2f} ብር** | 🏦 Main Wallet፦ **{main_bal:.2f} ብር**\n"
        f"🎟 የካርቴላ ዋጋ፦ **{ENTRY_FEE} ብር**\n"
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
    play_bal, main_bal = get_wallets(user_id, name)
    bot.send_message(message.chat.id, f"🆔 የእርስዎ ID፦ `{user_id}`\n🎮 Play Wallet፦ **{play_bal:.2f} ብር**\n🏦 Main Wallet፦ **{main_bal:.2f} ብር**", parse_mode="Markdown")


@bot.message_handler(commands=['deposit'])
def deposit_cmd(message):
    send_deposit_prompt(message.chat.id, message.from_user.id)


@bot.message_handler(commands=['withdraw'])
def withdraw_cmd(message):
    user_id = message.from_user.id
    _play_bal, bal = get_wallets(user_id, message.from_user.first_name)
    if bal < MIN_WITHDRAW:
        bot.send_message(message.chat.id, f"❌ ወጪ ለማድረግ ቢያንስ {MIN_WITHDRAW} ብር በMain Wallet ላይ ሊኖርዎት ይገባል።\n🏦 አሁን ያለዎት: {bal:.2f} ብር")
        return
    withdraw_states[user_id] = {"step": "name"}
    bot.send_message(message.chat.id, f"💸 የወጪ ጥያቄ\n🏦 Main Wallet: {bal:.2f} ብር\n📌 ዝቅተኛ ወጪ: {MIN_WITHDRAW} ብር\n\n1️⃣ ሙሉ ስምዎን ያስገቡ።")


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
    play_bal, main_bal = get_wallets(user_id, name)
    bot.send_message(
        message.chat.id,
        f"✅ አካውንትዎ ተመዝግቧል።\n🆔 ID: `{user_id}`\n🎮 Play Wallet፦ **{play_bal:.2f} ብር**\n🏦 Main Wallet፦ **{main_bal:.2f} ብር**",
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
            "3. መስመር (Row, Column ወይም Diagonal) ሲሞላ ቦቱ በራሱ **BINGO!** ይላል።"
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
    chat_id = msg.chat.id
    if data.startswith("withdraw_approve:") or data.startswith("withdraw_reject:"):
        if user_id != ADMIN_ID:
            bot.answer_callback_query(call.id, "Admin ብቻ ነው ይህን ማድረግ የሚችለው።", show_alert=True)
            return
        action, raw_id = data.split(":", 1)
        try:
            wid = int(raw_id)
        except ValueError:
            bot.answer_callback_query(call.id, "የተሳሳተ ጥያቄ ነው።", show_alert=True)
            return
        conn = sqlite3.connect("bingo_wallet.db", timeout=15)
        c = conn.cursor()
        c.execute("SELECT user_id, amount, status FROM pending_withdrawals WHERE id=?", (wid,))
        row = c.fetchone()
        if not row or row[2] != "pending":
            conn.close()
            bot.answer_callback_query(call.id, "ይህ ጥያቄ ቀድሞ ተወስኗል።", show_alert=True)
            return
        target_id, amount, _ = row
        if action == "withdraw_approve":
            c.execute("UPDATE users SET main_wallet=main_wallet-? WHERE user_id=? AND main_wallet>=?", (amount, target_id, amount))
            if c.rowcount != 1:
                conn.rollback(); conn.close()
                bot.answer_callback_query(call.id, "በMain Wallet ላይ በቂ ቀሪ የለም።", show_alert=True)
                return
            status = "approved"
        else:
            status = "rejected"
        c.execute("UPDATE pending_withdrawals SET status=?, decided_at=datetime('now') WHERE id=? AND status='pending'", (status, wid))
        conn.commit(); conn.close()
        try:
            bot.send_message(target_id, (f"✅ {amount:g} ብር ወጪ ተጠናቋል።" if status == "approved" else "❌ የወጪ ጥያቄዎ በAdmin አልተፈቀደም።"))
        except Exception:
            pass
        try:
            bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg.message_id, reply_markup=None)
        except Exception:
            pass
        bot.answer_callback_query(call.id, "ውሳኔው ተመዝግቧል።")
        bot.send_message(chat_id, f"Withdrawal #{wid}: {status}")
        return

    if data.startswith("deposit_approve:") or data.startswith("deposit_reject:"):
        action, raw_id = data.split(":", 1)
        try:
            deposit_id = int(raw_id)
        except ValueError:
            bot.answer_callback_query(call.id, "የተሳሳተ ጥያቄ ነው።", show_alert=True)
            return
        handle_deposit_decision(call, "approve" if action == "deposit_approve" else "reject", deposit_id)
        return

    try:
        bot.answer_callback_query(call.id)
    except Exception:
        pass

    first_name = call.from_user.first_name or "Player"
    if data == "menu_balance":
        play_bal, main_bal = get_wallets(user_id, first_name)
        bot.send_message(chat_id, f"🆔 የእርስዎ ID፦ `{user_id}`\n🎮 Play Wallet፦ **{play_bal:.2f} ብር**\n🏦 Main Wallet፦ **{main_bal:.2f} ብር**", parse_mode="Markdown")
    elif data == "menu_deposit":
        send_deposit_prompt(chat_id, user_id)
    elif data == "menu_withdraw":
        _play_bal, bal = get_wallets(user_id, first_name)
        if bal < MIN_WITHDRAW:
            bot.send_message(chat_id, f"❌ ዝቅተኛ ወጪ {MIN_WITHDRAW} ብር ነው። Main Wallet: {bal:.2f} ብር")
        else:
            withdraw_states[user_id] = {"step": "name"}
            bot.send_message(chat_id, f"💸 የወጪ ጥያቄ\n🏦 Main Wallet: {bal:.2f} ብር\n📌 ዝቅተኛ ወጪ: {MIN_WITHDRAW} ብር\n\n1️⃣ ሙሉ ስምዎን ያስገቡ።")
    elif data == "menu_support":
        bot.send_message(chat_id, f"🛟 **ድጋፍ ለማግኘት፦**\nስልክ / ክፍያ፦ `{PAYMENT_PHONE}`\nAdmin ID: `{ADMIN_ID}`", parse_mode="Markdown")
    elif data == "menu_instruction":
        bot.send_message(
            chat_id,
            (
                "📖 **የቢንጎ አጫወት መመሪያ፦**\n"
                "1. **Play 🎮** በመጫን ከ 1–400 ካርቴላ ይምረጡ።\n"
                "2. ጨዋታው ሲጀምር የሚወጡትን ቁጥሮች ይከታተሉ።\n"
                "3. መስመር (Row, Column ወይም Diagonal) ሲሞላ ቦቱ በራሱ **BINGO!** ይላል።"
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

    wstate = withdraw_states.get(user_id)
    if wstate:
        if wstate["step"] == "name":
            if len(txt) < 2 or len(txt) > 80:
                bot.send_message(message.chat.id, "እባክዎ ትክክለኛ ሙሉ ስም ያስገቡ።")
                return
            wstate["full_name"] = txt
            wstate["step"] = "phone"
            bot.send_message(message.chat.id, "2️⃣ ገንዘቡ የሚላክበትን የቴሌብር/ባንክ ስልክ ቁጥር ያስገቡ።")
            return
        if wstate["step"] == "phone":
            phone = re.sub(r"[\s-]", "", txt)
            if not re.fullmatch(r"\+?\d{9,15}", phone):
                bot.send_message(message.chat.id, "❌ ትክክለኛ ስልክ ቁጥር ያስገቡ።")
                return
            wstate["phone"] = phone
            wstate["step"] = "amount"
            bot.send_message(message.chat.id, f"3️⃣ የሚፈልጉትን የወጪ መጠን ያስገቡ (ቢያንስ {MIN_WITHDRAW} ብር)።")
            return
        if wstate["step"] == "amount":
            try:
                amount = round(float(txt.replace(",", "")), 2)
            except ValueError:
                bot.send_message(message.chat.id, "❌ የብር መጠኑን በቁጥር ያስገቡ።")
                return
            _play, current_main = get_wallets(user_id, message.from_user.first_name or "Player")
            if amount < MIN_WITHDRAW:
                bot.send_message(message.chat.id, f"❌ ዝቅተኛ ወጪ {MIN_WITHDRAW} ብር ነው።")
                return
            if amount > current_main:
                bot.send_message(message.chat.id, f"❌ በቂ Main Wallet የለዎትም። ቀሪዎ {current_main:.2f} ብር ነው።")
                return
            conn = sqlite3.connect("bingo_wallet.db", timeout=15)
            c = conn.cursor()
            c.execute("INSERT INTO pending_withdrawals (user_id, full_name, phone, amount) VALUES (?, ?, ?, ?)", (user_id, wstate["full_name"], wstate["phone"], amount))
            wid = c.lastrowid
            conn.commit(); conn.close()
            withdraw_states.pop(user_id, None)
            markup = types.InlineKeyboardMarkup()
            markup.row(types.InlineKeyboardButton("✅ Approve", callback_data=f"withdraw_approve:{wid}"), types.InlineKeyboardButton("❌ Reject", callback_data=f"withdraw_reject:{wid}"))
            admin_msg = (f"💸 **አዲስ የወጪ ጥያቄ #{wid}**\n\n"
                         f"👤 ስም: {wstate['full_name']}\n📱 ስልክ: `{wstate['phone']}`\n"
                         f"💰 መጠን: **{amount:.2f} ብር**\n🆔 Telegram ID: `{user_id}`\n"
                         f"🏦 Main Wallet: {current_main:.2f} ብር")
            try:
                bot.send_message(ADMIN_ID, admin_msg, parse_mode="Markdown", reply_markup=markup)
            except Exception as e:
                conn = sqlite3.connect("bingo_wallet.db")
                conn.execute("UPDATE pending_withdrawals SET status='notification_failed' WHERE id=?", (wid,))
                conn.commit(); conn.close()
                bot.send_message(message.chat.id, "⚠️ ጥያቄው ወደ Admin መላክ አልተቻለም። እባክዎ ቆይተው ይሞክሩ።")
                print(f"Admin withdrawal notification failed: {e}")
                return
            bot.send_message(message.chat.id, "✅ የወጪ ጥያቄዎ ወደ አድሚኖች ተልኳል። እባክዎ ትንሽ ይጠብቁ")
            return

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
