import os
import asyncio
import hashlib
import random
import re
import sqlite3
import threading
import time
import requests
import telebot
from flask import Flask, jsonify, request, send_file, send_from_directory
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
BONUS_WITHDRAW_MIN = 1000.0
HOUSE_CUT = 0.20

if not TOKEN:
    raise RuntimeError("BOT_TOKEN is missing! Set BOT_TOKEN in Render Environment Variables.")

bot = telebot.TeleBot(TOKEN)
app = Flask(__name__)

deposit_states = {}
withdraw_states = {}
transfer_states = {}


DB_PATH = os.environ.get("DB_PATH", "bingo_wallet.db").strip() or "bingo_wallet.db"


def get_db_conn():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


REFERRER_BONUS = 20.0
INVITED_BONUS = 10.0


def apply_referral_bonus(invited_user_id, referrer_id, invited_name="Player"):
    if not referrer_id or referrer_id == invited_user_id:
        return False
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("SELECT 1 FROM users WHERE user_id = ?", (invited_user_id,))
        if c.fetchone() is not None:
            conn.rollback()
            return False
        c.execute("SELECT 1 FROM users WHERE user_id = ?", (referrer_id,))
        if c.fetchone() is None:
            conn.rollback()
            return False
        try:
            c.execute(
                "INSERT INTO referrals (invited_user_id, referrer_id) VALUES (?, ?)",
                (invited_user_id, referrer_id),
            )
        except sqlite3.IntegrityError:
            conn.rollback()
            return False

        initial_play = 50.0 + INVITED_BONUS
        c.execute(
            "INSERT INTO users (user_id, name, balance, play_wallet, main_wallet, referral_bonus) VALUES (?, ?, ?, ?, ?, 0.0)",
            (invited_user_id, invited_name, initial_play, initial_play, 0.0),
        )
        c.execute(
            """UPDATE users
               SET play_wallet = COALESCE(play_wallet, 0.0) + ?,
                   balance = COALESCE(play_wallet, 0.0) + ?,
                   referral_bonus = COALESCE(referral_bonus, 0.0) + ?
               WHERE user_id = ?""",
            (REFERRER_BONUS, REFERRER_BONUS, REFERRER_BONUS, referrer_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def get_referral_stats(user_id):
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM referrals WHERE referrer_id = ?", (user_id,))
        count = int((c.fetchone() or [0])[0] or 0)
        c.execute("SELECT COALESCE(referral_bonus, 0.0) FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()
        bonus = float((row[0] if row else 0.0) or 0.0)
        return count, bonus
    finally:
        conn.close()


def init_db():
    conn = get_db_conn()
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    name TEXT,
                    balance REAL DEFAULT 0.0,
                    play_wallet REAL DEFAULT 0.0,
                    main_wallet REAL DEFAULT 0.0
                )""")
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
    if "referral_bonus" not in columns:
        c.execute("ALTER TABLE users ADD COLUMN referral_bonus REAL DEFAULT 0.0")
    c.execute("""CREATE TABLE IF NOT EXISTS referrals (
                    invited_user_id INTEGER PRIMARY KEY,
                    referrer_id INTEGER NOT NULL,
                    created_at TEXT DEFAULT (datetime('now'))
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS game_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_code TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    stake REAL NOT NULL,
                    cards_json TEXT NOT NULL,
                    prize REAL NOT NULL,
                    winners_count INTEGER NOT NULL DEFAULT 1,
                    result TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now'))
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS coupons (
                    code TEXT PRIMARY KEY,
                    amount REAL NOT NULL,
                    wallet_type TEXT NOT NULL DEFAULT 'play',
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    active INTEGER NOT NULL DEFAULT 1
                )""")
    c.execute("""CREATE TABLE IF NOT EXISTS coupon_redemptions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    amount REAL NOT NULL,
                    redeemed_at TEXT DEFAULT (datetime('now')),
                    UNIQUE(code, user_id)
                )""")
    conn.commit()
    conn.close()


def get_wallets(user_id, name=""):
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("SELECT play_wallet, main_wallet FROM users WHERE user_id = ?", (user_id,))
        row = c.fetchone()
        if row is None:
            c.execute(
                "INSERT INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, ?, 50.0, 50.0, 0.0)",
                (user_id, name),
            )
            conn.commit()
            result = (50.0, 0.0)
        else:
            result = (float(row[0] or 0), float(row[1] or 0))
            if name:
                c.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, user_id))
                conn.commit()
        return result
    finally:
        conn.close()


def get_balance(user_id, name=""):
    return get_wallets(user_id, name)[0]


def update_balance(user_id, amount):
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (user_id,))
        c.execute("UPDATE users SET play_wallet = play_wallet + ?, balance = play_wallet + ? WHERE user_id = ?", (amount, amount, user_id))
        conn.commit()
    finally:
        conn.close()


def spend_game_fee(user_id, amount):
    """Spend game fees from Play Wallet first, then cover any shortfall from Main Wallet."""
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("SELECT play_wallet, main_wallet FROM users WHERE user_id=?", (user_id,))
        row = c.fetchone()
        if not row:
            conn.rollback()
            return False
        play_balance, main_balance = float(row[0] or 0), float(row[1] or 0)
        if play_balance + main_balance < amount:
            conn.rollback()
            return False
        from_play = min(play_balance, amount)
        from_main = amount - from_play
        c.execute(
            "UPDATE users SET play_wallet=play_wallet-?, main_wallet=main_wallet-?, balance=play_wallet-? WHERE user_id=?",
            (from_play, from_main, from_play, user_id),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def update_main_wallet(user_id, amount):
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (user_id,))
        c.execute("UPDATE users SET main_wallet = main_wallet + ? WHERE user_id = ?", (amount, user_id))
        conn.commit()
    finally:
        conn.close()


def transfer_main_wallet(sender_id, receiver_id, amount):
    """Atomically transfer funds from sender's Main Wallet to receiver's Main Wallet."""
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (sender_id,))
        c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (receiver_id,))
        c.execute("UPDATE users SET main_wallet = main_wallet - ? WHERE user_id = ? AND main_wallet >= ?", (amount, sender_id, amount))
        if c.rowcount != 1:
            conn.rollback()
            return False
        c.execute("UPDATE users SET main_wallet = main_wallet + ? WHERE user_id = ?", (amount, receiver_id))
        conn.commit()
        return True
    finally:
        conn.close()


def is_receipt_used(ref_code):
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM used_receipts WHERE ref_code = ?", (ref_code,))
        return c.fetchone() is not None
    finally:
        conn.close()


def has_deposited(user_id):
    """Return True if the user has at least one approved deposit in used_receipts."""
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("SELECT 1 FROM used_receipts WHERE user_id = ? LIMIT 1", (user_id,))
        return c.fetchone() is not None
    finally:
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
        types.BotCommand("transfer", "Transfer main balance"),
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
        if WEBAPP_URL.startswith("https://"):
            bot.set_chat_menu_button(
                menu_button=types.MenuButtonWebApp(text="Play Bingo", web_app=types.WebAppInfo(url=WEBAPP_URL))
            )
    except Exception:
        pass


def main_reply_keyboard():
    markup = types.ReplyKeyboardMarkup(resize_keyboard=True)
    markup.row("🎮 Play Bingo", "💰 Balance")
    markup.row("💳 Deposit", "💸 Withdraw")
    markup.row("🎁 Transfer", "🔗 Invite")
    return markup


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
    "last_round_summary": None,
    "round_counter": 0,
    "countdown_end": None,
    "auto_draw_enabled": True,
}


def num_label(n):
    letter = "B" if n <= 15 else "I" if n <= 30 else "N" if n <= 45 else "G" if n <= 60 else "O"
    return f"{letter}-{n}"


def get_winning_line(card, called, require_last=False):
    cols = ['B', 'I', 'N', 'G', 'O']
    called_list = list(called or [])
    called_set = set(called_list)
    last_num = called_list[-1] if called_list else None

    grid_vals = [[card[c][r] for c in cols] for r in range(5)]
    grid_hit = [[(v == "FREE" or v in called_set) for v in row] for row in grid_vals]

    lines = []
    for i in range(5):
        lines.append((grid_vals[i], grid_hit[i]))
        lines.append(([grid_vals[r][i] for r in range(5)], [grid_hit[r][i] for r in range(5)]))
    lines.append(([grid_vals[i][i] for i in range(5)], [grid_hit[i][i] for i in range(5)]))
    lines.append(([grid_vals[i][4 - i] for i in range(5)], [grid_hit[i][4 - i] for i in range(5)]))
    lines.append((
        [grid_vals[0][0], grid_vals[0][4], grid_vals[4][0], grid_vals[4][4]],
        [grid_hit[0][0], grid_hit[0][4], grid_hit[4][0], grid_hit[4][4]],
    ))

    for vals, hits in lines:
        if all(hits):
            if not require_last:
                return [v for v in vals if isinstance(v, int)]
            if last_num is not None and last_num in vals:
                return [v for v in vals if isinstance(v, int)]
    return None


def check_winner(card, called, require_last=False):
    return get_winning_line(card, called, require_last=require_last) is not None


def finish_round(winner_id):
    """Award the first valid winner once. Caller must hold room_lock."""
    if room["status"] != "playing" or room.get("round_finished") or winner_id not in room["players"]:
        return None
    winner = room["players"][winner_id]
    called_list = list(room.get("called", []))
    winning_card = None
    winning_line_nums = None
    for n in winner["card_nums"]:
        line_nums = get_winning_line(ALL_CARDS[n], called_list, require_last=True)
        if line_nums is not None:
            winning_card = n
            winning_line_nums = line_nums
            break
    if winning_card is None:
        return None
    room["status"] = "waiting"
    room["round_finished"] = True
    room.pop("pending_winner_id", None)
    room["pending_win_at"] = None
    room["round_counter"] = int(room.get("round_counter", 0)) + 1
    prize = round(room["pot"] * (1 - HOUSE_CUT), 2)
    house_profit = round(room["pot"] - prize, 2)
    update_main_wallet(winner_id, prize)
    update_main_wallet(ADMIN_ID, house_profit)
    room["last_winner"] = {"name": winner["name"], "card_num": winning_card, "prize": prize}
    summary_expires = time.time() + 14
    last_called_num = called_list[-1] if called_list else None
    room["last_round_summary"] = {
        "round_id": room["round_counter"],
        "last_called_number": last_called_num,
        "winners": [{
            "user_id": winner_id,
            "name": winner["name"],
            "card_num": winning_card,
            "prize": prize,
            "card": ALL_CARDS[winning_card],
            "active_number": last_called_num,
            "winning_line": winning_line_nums or [],
        }],
        "called": list(room["called"]),
        "total_seconds": 14,
        "expires_at": summary_expires,
    }
    game_code = f"BB{room['round_counter']:04d}"
    try:
        h_conn = get_db_conn()
        hc = h_conn.cursor()
        for pid, pdata in room["players"].items():
            is_winner = (pid == winner_id)
            hc.execute(
                """INSERT INTO game_history (game_code, user_id, stake, cards_json, prize, winners_count, result)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    game_code,
                    pid,
                    float(ENTRY_FEE),
                    ",".join(str(x) for x in pdata.get("card_nums", [])),
                    float(prize if is_winner else 0.0),
                    1,
                    "Won" if is_winner else "Lost",
                ),
            )
        h_conn.commit()
        h_conn.close()
    except Exception:
        pass
    # Winner announcement is shown inside the Mini App modal; skip Telegram chat spam.
    room["pool"].clear()
    room["players"].clear()
    room["taken_cards"].clear()
    room["pot"] = 0.0
    room["countdown_end"] = None
    return {"winner_id": winner_id, "prize": prize, "card_num": winning_card}


def begin_game_after_countdown():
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
                room["round_finished"] = False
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
        drawn = None
        round_ended = False
        with room_lock:
            if room["status"] != "playing" or room.get("round_finished"):
                break
            if not room.get("auto_draw_enabled", True):
                drawn = None
            elif not room["pool"]:
                break
            else:
                # First, if a winner was already queued on the previous drawn number,
                # finish the round BEFORE drawing another number so require_last stays valid.
                if room.get("pending_winner_id") is not None:
                    pw_id = room.pop("pending_winner_id", None)
                    room["pending_win_at"] = None
                    if pw_id is not None and finish_round(pw_id):
                        round_ended = True
                else:
                    drawn = room["pool"].pop()
                    room["called"].append(drawn)
                    called_set = set(room["called"])
                    for player in room["players"].values():
                        marked_list = [n for n in player.get("marked", []) if n in called_set]
                        if player.get("auto_mark_enabled", True) and drawn not in marked_list:
                            marked_list.append(drawn)
                        player["marked"] = marked_list
                    for winner_id in list(room["players"].keys()):
                        card_nums = room["players"][winner_id].get("card_nums", [])
                        if any(check_winner(ALL_CARDS[n], room["called"], require_last=True) for n in card_nums):
                            room["pending_winner_id"] = winner_id
                            room["pending_win_at"] = time.time() + 2.0
                            break
        if round_ended:
            break
        time.sleep(2.0 if room.get('pending_winner_id') is not None else (0.5 if drawn is None else 4))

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
    # Resolve index.html relative to this Python file, not the process working
    # directory (Gunicorn/Render may start from a different directory).
    root_index = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
    if not os.path.isfile(root_index):
        app.logger.error("index.html is missing: %s", root_index)
        return "Zare Bingo app files are incomplete: index.html is missing.", 503
    response = send_file(root_index, mimetype="text/html", conditional=True)
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route('/healthz')
def healthz():
    return jsonify({"ok": True, "service": "zare-bingo", "webapp_url": WEBAPP_URL})


@app.route('/api/claim', methods=['POST'])
def api_claim():
    data = request.get_json(silent=True) or {}
    try:
        user_id = int(data.get("user_id", 0))
    except (TypeError, ValueError):
        user_id = 0
    if not user_id:
        return jsonify({"ok": False, "message": "የተጠቃሚ መለያ አልተገኘም።"}), 400
    with room_lock:
        if room.get("status") != "playing":
            return jsonify({"ok": False, "message": "አሁን ጨዋታ አይካሄድም።"})
        result = finish_round(user_id)
    if not result:
        return jsonify({"ok": False, "message": "BINGO አልተሟላም፤ የወጡትን ቁጥሮች ያረጋግጡ።"})
    return jsonify({"ok": True, "bingo": True, "message": f"🏆 BINGO! {result['prize']:.2f} ብር Main Wallet ላይ ተጨምሯል!"})



TTS_CACHE_DIR = "/tmp/tts_cache"
os.makedirs(TTS_CACHE_DIR, exist_ok=True)
tts_lock = threading.Lock()


def _number_to_amharic_py(n):
    ones = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"]
    tens = {2: "ሃያ", 3: "ሰላሳ", 4: "አርባ", 5: "ሃምሳ", 6: "ስልሳ", 7: "ሰባ", 8: "ሰማንያ", 9: "ዘጠና"}
    if n <= 0 or n > 400:
        return str(n)
    if n < 10:
        return ones[n]
    if n == 10:
        return "አስር"
    if n < 20:
        return "አስራ " + ones[n - 10]
    if n < 100:
        t, r = divmod(n, 10)
        return tens[t] + (" " + ones[r] if r else "")
    return str(n)


def _letter_to_amharic(letter):
    return {
        "B": "ቢ",
        "I": "አይ",
        "N": "ኤን",
        "G": "ጂ",
        "O": "ኦ",
    }.get(letter, letter)


def _bingo_phrase_amharic(num):
    letter = "B" if num <= 15 else "I" if num <= 30 else "N" if num <= 45 else "G" if num <= 60 else "O"
    return f"{_letter_to_amharic(letter)} {_number_to_amharic_py(num)}"


def _synth_edge_tts_mp3(phrase, voice_name, out_path):
    import edge_tts

    async def _run():
        communicate = edge_tts.Communicate(phrase, voice_name)
        await communicate.save(out_path)

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_run())
    finally:
        loop.close()


@app.route('/api/tts')
def api_tts():
    n_raw = request.args.get("n")
    text_raw = (request.args.get("text") or "").strip()
    if n_raw is not None:
        try:
            n = int(n_raw)
            phrase = _bingo_phrase_amharic(n)
        except ValueError:
            return jsonify({"ok": False, "error": "invalid number"}), 400
    else:
        if not text_raw:
            return jsonify({"ok": False, "error": "missing text"}), 400
        phrase = text_raw[:120]

    voice_name = "am-ET-AmehaNeural"
    cache_key = hashlib.sha256(f"{voice_name}:{phrase}".encode("utf-8")).hexdigest()
    mp3_path = os.path.join(TTS_CACHE_DIR, f"{cache_key}.mp3")

    with tts_lock:
        if not os.path.isfile(mp3_path) or os.path.getsize(mp3_path) < 200:
            tmp_path = mp3_path + ".tmp"
            try:
                _synth_edge_tts_mp3(phrase, voice_name, tmp_path)
                os.replace(tmp_path, mp3_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                # Fallback to English neural voice if Amharic neural voice is unavailable
                try:
                    fallback_voice = "en-US-GuyNeural"
                    fallback_phrase = phrase if n_raw is None else f"{'B' if int(n_raw)<=15 else 'I' if int(n_raw)<=30 else 'N' if int(n_raw)<=45 else 'G' if int(n_raw)<=60 else 'O'} {int(n_raw)}"
                    _synth_edge_tts_mp3(fallback_phrase, fallback_voice, tmp_path)
                    os.replace(tmp_path, mp3_path)
                except Exception as e:
                    return jsonify({"ok": False, "error": str(e)}), 502

    return send_from_directory(TTS_CACHE_DIR, f"{cache_key}.mp3", mimetype="audio/mpeg")




def _prewarm_bingo_tts():
    start_phrase = "ጨዋታው ተጀምሯል"
    start_key = hashlib.sha256(f"am-ET-AmehaNeural:{start_phrase}".encode("utf-8")).hexdigest()
    start_mp3 = os.path.join(TTS_CACHE_DIR, f"{start_key}.mp3")
    if not os.path.isfile(start_mp3) or os.path.getsize(start_mp3) < 200:
        tmp_start = start_mp3 + ".tmp"
        with tts_lock:
            try:
                _synth_edge_tts_mp3(start_phrase, "am-ET-AmehaNeural", tmp_start)
                os.replace(tmp_start, start_mp3)
            except Exception:
                try:
                    if os.path.exists(tmp_start):
                        os.remove(tmp_start)
                except OSError:
                    pass

    for num in range(1, 76):
        phrase = _bingo_phrase_amharic(num)
        letter = "B" if num <= 15 else "I" if num <= 30 else "N" if num <= 45 else "G" if num <= 60 else "O"
        voice_name = "am-ET-AmehaNeural"
        cache_key = hashlib.sha256(f"{voice_name}:{phrase}".encode("utf-8")).hexdigest()
        mp3_path = os.path.join(TTS_CACHE_DIR, f"{cache_key}.mp3")
        if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) >= 200:
            continue
        tmp_path = mp3_path + ".tmp"
        with tts_lock:
            if os.path.isfile(mp3_path) and os.path.getsize(mp3_path) >= 200:
                continue
            try:
                _synth_edge_tts_mp3(phrase, voice_name, tmp_path)
                os.replace(tmp_path, mp3_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                try:
                    _synth_edge_tts_mp3(f"{letter} {num}", "en-US-GuyNeural", tmp_path)
                    os.replace(tmp_path, mp3_path)
                except Exception:
                    try:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                    except OSError:
                        pass
        time.sleep(0.05)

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
        called_set = set(room["called"])
        marked = [n for n in (my_player.get("marked", []) if my_player else []) if n in called_set]
        last_drawn = room["called"][-1] if room["called"] else None
        remaining = max(0, int((room.get("countdown_end") or time.time()) - time.time())) if room["status"] == "countdown" else 0
        return jsonify({
            "status": room["status"],
            "balance": play_wallet,
            "play_wallet": play_wallet,
            "main_wallet": main_wallet,
            "entry_fee": ENTRY_FEE,
            "players_count": len(room["players"]),
            "prize": room["pot"] * (1 - HOUSE_CUT),
            "taken_cards": list(room["taken_cards"].keys()),
            "my_card_num": my_card_nums[0] if my_card_nums else None,
            "my_card": my_cards[0] if my_cards else None,
            "my_card_nums": my_card_nums,
            "my_cards": my_cards,
            "countdown_remaining": remaining,
            "called": (
                room["last_round_summary"]["called"]
                if room["status"] == "waiting" and room.get("last_round_summary") and time.time() < room["last_round_summary"].get("expires_at", 0)
                else room["called"]
            ),
            "called_labels": [
                num_label(n)
                for n in (
                    room["last_round_summary"]["called"]
                    if room["status"] == "waiting" and room.get("last_round_summary") and time.time() < room["last_round_summary"].get("expires_at", 0)
                    else room["called"]
                )
            ],
            "last_drawn_label": (
                num_label(room["last_round_summary"]["last_called_number"])
                if room["status"] == "waiting" and room.get("last_round_summary") and time.time() < room["last_round_summary"].get("expires_at", 0) and room["last_round_summary"].get("last_called_number")
                else (num_label(last_drawn) if last_drawn else None)
            ),
            "last_winner": room["last_winner"],
            "last_round_summary": (
                {
                    **room["last_round_summary"],
                    "remaining_seconds": max(0, int(room["last_round_summary"]["expires_at"] - time.time())),
                }
                if room.get("last_round_summary") and (
                    time.time() < room["last_round_summary"].get("expires_at", 0)
                    or room["status"] == "waiting"
                )
                else None
            ),
            "can_spectate": True,
            "can_pick_in_playing": False,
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
            called_set = set(room["called"])
            player["marked"] = [n for n in dict.fromkeys(player.get("marked", []) + room["called"]) if n in called_set]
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
        # Only allow bingo if the card actually wins using called numbers
        result = finish_round(user_id)
    if result:
        return jsonify({"ok": True, "bingo": True, "message": f"🏆 BINGO! {result['prize']:.2f} ብር Main Wallet ላይ ተጨምሯል!"})
    return jsonify({"ok": True})





@app.route('/api/wallet-history')
def api_wallet_history():
    user_id = int(request.args.get("user_id", 0) or 0)
    if not user_id:
        return jsonify({"ok": True, "transactions": [], "redemptions": []})
    conn = get_db_conn()
    try:
        c = conn.cursor()
        txs = []
        for ref_code, amt, provider, verified_at in c.execute(
            "SELECT ref_code, amount, provider, verified_at FROM used_receipts WHERE user_id=? ORDER BY rowid DESC LIMIT 20",
            (user_id,),
        ).fetchall():
            txs.append({"type": "Deposit", "amount": float(amt or 0), "status": "Approved", "date": verified_at or "", "ref": ref_code})
        for wid, amt, status, created_at in c.execute(
            "SELECT id, amount, status, created_at FROM pending_withdrawals WHERE user_id=? ORDER BY id DESC LIMIT 20",
            (user_id,),
        ).fetchall():
            st = "Approved" if status == "approved" else ("Rejected" if status == "rejected" else "Pending")
            txs.append({"type": "Withdraw", "amount": float(amt or 0), "status": st, "date": created_at or "", "ref": f"W{wid}"})
        redemptions = [
            {"code": r[0], "amount": float(r[1] or 0), "date": r[2] or ""}
            for r in c.execute(
                "SELECT code, amount, redeemed_at FROM coupon_redemptions WHERE user_id=? ORDER BY id DESC LIMIT 20",
                (user_id,),
            ).fetchall()
        ]
        return jsonify({"ok": True, "transactions": txs, "redemptions": redemptions})
    finally:
        conn.close()


@app.route('/api/game-history')
def api_game_history():
    user_id = int(request.args.get("user_id", 0) or 0)
    conn = get_db_conn()
    try:
        c = conn.cursor()
        total_games = int((c.execute("SELECT COUNT(*) FROM game_history").fetchone() or [0])[0] or 0)
        games_won = int((c.execute("SELECT COUNT(*) FROM game_history WHERE user_id=? AND result='Won'", (user_id,)).fetchone() or [0])[0] or 0)
        total_earning = float((c.execute("SELECT COALESCE(SUM(prize), 0) FROM game_history WHERE user_id=? AND result='Won'", (user_id,)).fetchone() or [0])[0] or 0)
        rows = c.execute(
            """SELECT game_code, stake, cards_json, prize, winners_count, result, created_at
               FROM game_history WHERE user_id=? ORDER BY id DESC LIMIT 25""",
            (user_id,),
        ).fetchall()
        items = [
            {
                "code": r[0],
                "stake": float(r[1] or ENTRY_FEE),
                "cards": r[2] or "",
                "prize": float(r[3] or 0),
                "winners": int(r[4] or 1),
                "result": r[5] or "Lost",
                "date": r[6] or "",
            }
            for r in rows
        ]
        invites, _bonus = get_referral_stats(user_id) if user_id else (0, 0.0)
        return jsonify({
            "ok": True,
            "total_games": total_games,
            "games_won": games_won,
            "total_earning": total_earning,
            "total_invites": invites,
            "games": items,
        })
    finally:
        conn.close()


@app.route('/api/redeem-coupon', methods=['POST'])
def api_redeem_coupon():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id", 0) or 0)
    code = (data.get("code") or "").strip().upper()
    if not user_id or not code:
        return jsonify({"ok": False, "message": "የኩፖን ኮድ ያስገቡ።"}), 400
    conn = get_db_conn()
    try:
        c = conn.cursor()
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(
            "SELECT amount, wallet_type, max_uses, used_count, active FROM coupons WHERE code=?",
            (code,),
        ).fetchone()
        if not row or not row[4] or int(row[3]) >= int(row[2]):
            conn.rollback()
            return jsonify({"ok": False, "message": "ኩፖኑ ትክክል አይደለም ወይም ተጠናቋል።"})
        if c.execute("SELECT 1 FROM coupon_redemptions WHERE code=? AND user_id=?", (code, user_id)).fetchone():
            conn.rollback()
            return jsonify({"ok": False, "message": "ይህን ኩፖን ቀድሞ ተጠቅመዋል።"})
        amount = float(row[0] or 0)
        wallet_type = row[1] or "play"
        c.execute("INSERT OR IGNORE INTO users (user_id, name, balance, play_wallet, main_wallet) VALUES (?, '', 0.0, 0.0, 0.0)", (user_id,))
        if wallet_type == "main":
            c.execute("UPDATE users SET main_wallet = main_wallet + ? WHERE user_id=?", (amount, user_id))
        else:
            c.execute("UPDATE users SET play_wallet = play_wallet + ?, balance = play_wallet + ? WHERE user_id=?", (amount, amount, user_id))
        c.execute("UPDATE coupons SET used_count = used_count + 1 WHERE code=?", (code,))
        c.execute("INSERT INTO coupon_redemptions (code, user_id, amount) VALUES (?, ?, ?)", (code, user_id, amount))
        conn.commit()
        return jsonify({"ok": True, "message": f"✅ {amount:.0f} ETB ኩፖን ተቀብለዋል!"})
    finally:
        conn.close()

@app.route('/api/leave', methods=['POST'])
def api_leave():
    data = request.get_json(silent=True) or {}
    user_id = int(data.get("user_id", 0) or 0)
    if not user_id:
        return jsonify({"ok": False, "message": "የተጠቃሚ መታወቂያ አልተገኘም።"}), 400
    with room_lock:
        if room["status"] == "playing":
            return jsonify({"ok": True, "kept_in_game": True, "message": "ወደ ሎቢ ተመልሰዋል። ጨዋታው እስኪያልቅ ካርቴላዎ በጨዋታው ይቆያል።"})
        player = room["players"].pop(user_id, None)
        if not player:
            return jsonify({"ok": True, "message": "ወደ ሎቢ ተመልሰዋል።"})
        cards = list(player.get("card_nums", []))
        for c_num in cards:
            if room["taken_cards"].get(c_num) == user_id:
                room["taken_cards"].pop(c_num, None)
        if room["status"] in ("waiting", "countdown") and cards:
            refund = round(ENTRY_FEE * len(cards), 2)
            room["pot"] = max(0.0, round(room["pot"] - refund, 2))
            update_balance(user_id, refund)
        if not room["players"] and room["status"] == "countdown":
            room["status"] = "waiting"
            room["countdown_end"] = None
            room["pot"] = 0.0
    return jsonify({"ok": True, "message": "ከጨዋታው ወጥተዋል።"})

@app.route('/api/unpick', methods=['POST'])
def api_unpick():
    data = request.get_json(force=True)
    user_id = int(data["user_id"])
    card_num = int(data["card_num"])
    with room_lock:
        if room["status"] == "playing":
            return jsonify({"ok": False, "message": "⏳ ጨዋታው ተጀምሯል! ካርቴላ መቀየር አይቻልም።"})
        player = room["players"].get(user_id)
        if not player or card_num not in player.get("card_nums", []) or room["taken_cards"].get(card_num) != user_id:
            return jsonify({"ok": False, "message": "⚠️ ይህ ካርቴላ የእርስዎ አይደለም ወይም አልተገኘም።"})
        player["card_nums"].remove(card_num)
        room["taken_cards"].pop(card_num, None)
        room["pot"] = max(0.0, round(room["pot"] - ENTRY_FEE, 2))
        update_balance(user_id, ENTRY_FEE)
        if not player["card_nums"]:
            room["players"].pop(user_id, None)
        if not room["players"] and room["status"] == "countdown":
            room["status"] = "waiting"
            room["countdown_end"] = None
            room["pot"] = 0.0
        return jsonify({"ok": True, "message": f"↩️ ካርቴላ #{card_num} ተሰርዟል፤ {ENTRY_FEE} ብር ተመልሷል።"})


@app.route('/api/pick', methods=['POST'])
def api_pick():
    data = request.get_json(force=True)
    user_id = int(data["user_id"])
    name = data.get("name", "Player")
    card_num = int(data["card_num"])
    with room_lock:
        if room["status"] == "playing":
            return jsonify({
                "ok": False,
                "spectate_only": True,
                "message": "⏳ ጨዋታው ተጀምሯል! ካርቴላ መምረጥ ባይቻልም የሚጠሩትን ቁጥሮች እዚህ ማየት ይችላሉ።",
            })
        if card_num < 1 or card_num > 400 or card_num in room["taken_cards"]:
            return jsonify({"ok": False, "message": "⚠️ ይህ ካርቴላ ተይዟል!"})
        player = room["players"].get(user_id)
        if player is None:
            player = {"name": name, "card_nums": [], "auto_mark_enabled": True, "marked": []}
            room["players"][user_id] = player
        if len(player["card_nums"]) >= 4:
            return jsonify({"ok": False, "message": "⚠️ አንድ ሰው ከ4 ካርቴላ በላይ መምረጥ አይችልም!"})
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
        return jsonify({"ok": True, "message": f"✅ ካርቴላ #{card_num} ተመዝግቧል! ({len(player['card_nums'])}/4)"})


def play_inline_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Play 🎮", web_app=types.WebAppInfo(url=WEBAPP_URL)))
    return markup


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


def promo_text():
    return (
        "🔥 🥇 ዛሬ አዲስ ተጫዋቾች 50 ብር ቦነስ አላቸው!\n"
        "ገብተው እድሎን ይሞክሩ! 🎯\n\n"
        "ዛሬ ቢንጎ እየደራ ነው — አሁን ይግቡ! 🚀\n\n"
        "🎁 አዲስ ተጫዋቾች 50 ብር ቦነስ - በቀጥታ ያገኛሉ\n"
        "💰 ፈጣን ገቢ እና ወጪ በቴሌብር / CBE\n"
        "🏆 ብዙዎች እያሸነፉ ነው... ቀጣዩ እርስዎ ሊሆኑ ይችላሉ!\n\n"
        "🚀 ቦነስዎን ይውሰዱ • ይጫወቱ • ያሸንፉ!"
    )


def send_deposit_prompt(chat_id, user_id):
    deposit_states[user_id] = {"step": "awaiting_amount", "amount": None}
    bot.send_message(chat_id, f"ማስገባት የፈለጉትን የብር መጠን ከ {MIN_DEPOSIT} ብር ጀምሮ ያስገቡ።")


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

    if amount is None or amount < MIN_DEPOSIT:
        bot.send_message(chat_id, f"❌ ትንሹ የማስገቢያ መጠን {MIN_DEPOSIT} ብር ነው።")
        return

    if is_receipt_used(ref_code):
        bot.send_message(chat_id, f"⚠️ ይህ ደረሰኝ (`{ref_code}`) ቀድሞ ጥቅም ላይ ውሏል።", parse_mode="Markdown")
        return

    conn = get_db_conn()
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
        f"📩 የተላከው ጽሑፍ:\n{raw_text[:2500]}"
    )
    try:
        bot.send_message(ADMIN_ID, admin_text, reply_markup=markup)
    except Exception as e:
        conn = get_db_conn()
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

    conn = get_db_conn()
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
            c.execute("UPDATE users SET play_wallet = play_wallet + ?, balance = play_wallet + ? WHERE user_id = ?", (amount, amount, user_id))
            c.execute(
                "INSERT INTO used_receipts (ref_code, user_id, amount, provider, verified_at) VALUES (?, ?, ?, ?, datetime('now'))",
                (ref_code, user_id, amount, provider),
            )
            c.execute("UPDATE pending_deposits SET status = 'approved', decided_at = datetime('now') WHERE id = ?", (deposit_id,))
            conn.commit()
        else:
            c.execute("UPDATE pending_deposits SET status = 'rejected', decided_at = datetime('now') WHERE id = ?", (deposit_id,))
            conn.commit()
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


@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    name = message.from_user.first_name or "Player"
    parts = (message.text or "").split(maxsplit=1)
    referrer_id = None
    if len(parts) == 2:
        raw_ref = parts[1].strip()
        if raw_ref.startswith("ref_"):
            raw_ref = raw_ref[4:]
        if raw_ref.isdigit():
            referrer_id = int(raw_ref)

    referred = apply_referral_bonus(user_id, referrer_id, name) if referrer_id else False
    play_bal, main_bal = get_wallets(user_id, name)
    if referred:
        try:
            bot.send_message(
                referrer_id,
                f"🎉 አዲስ ጓደኛዎ ({name}) በመጋበዣ ሊንክዎ ተቀላቅሏል! +{REFERRER_BONUS:.0f} ETB ቦነስ ወደ Play Walletዎ ተጨምሯል።",
            )
        except Exception:
            pass

    text = (
        f"👋 Welcome back to **ዛሬ ቢንጎ (Zare Bingo)**!\n"
        f"🎮 Play Wallet፦ **{play_bal:.2f} ብር** | 🏦 Main Wallet፦ **{main_bal:.2f} ብር**\n"
        f"🎟 የካርቴላ ዋጋ፦ **{ENTRY_FEE} ብር**\n"
        f"ከታች ያሉትን ቁልፎች ወይም **Menu** ተጠቅመው ይምረጡ።"
    )
    bot.send_message(message.chat.id, "ሜኑ ተከፍቷል።", reply_markup=main_reply_keyboard())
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
    play_bal, main_bal = get_wallets(user_id, message.from_user.first_name or "Player")
    bot.send_message(message.chat.id, f"🆔 የእርስዎ ID፦ `{user_id}`\n🎮 Play Wallet፦ **{play_bal:.2f} ብር**\n🏦 Main Wallet፦ **{main_bal:.2f} ብር**", parse_mode="Markdown")


@bot.message_handler(commands=['deposit'])
def deposit_cmd(message):
    send_deposit_prompt(message.chat.id, message.from_user.id)


@bot.message_handler(commands=['withdraw'])
def withdraw_cmd(message):
    user_id = message.from_user.id
    _play_bal, bal = get_wallets(user_id, message.from_user.first_name or "Player")
    deposited = has_deposited(user_id)
    required_min = MIN_WITHDRAW if deposited else BONUS_WITHDRAW_MIN
    if not deposited and bal < BONUS_WITHDRAW_MIN:
        bot.send_message(
            message.chat.id,
            f"❌ Deposit ሳያደርጉ በቦነስ ብቻ አሸንፈው ለማውጣት **Main Wallet** ቢያንስ **{BONUS_WITHDRAW_MIN:.0f} ብር** መድረስ አለበት።\n"
            f"🏦 አሁን ያለዎት Main Wallet: **{bal:.2f} ብር**\n"
            f"💡 ወይም ቢያንስ አንድ ጊዜ Deposit ካደረጉ ዝቅተኛው ወጪ **{MIN_WITHDRAW} ብር** ነው።",
            parse_mode="Markdown",
        )
        return
    if bal < required_min:
        bot.send_message(message.chat.id, f"❌ ወጪ ለማድረግ ቢያንስ {MIN_WITHDRAW} ብር በMain Wallet ላይ ሊኖርዎት ይገባል።\n🏦 አሁን ያለዎት: {bal:.2f} ብር")
        return
    withdraw_states[user_id] = {"step": "name"}
    bot.send_message(message.chat.id, f"💸 የወጪ ጥያቄ\n🏦 Main Wallet: {bal:.2f} ብር\n📌 ዝቅተኛ ወጪ: {MIN_WITHDRAW} ብር\n\n1️⃣ ሙሉ ስምዎን ያስገቡ።")


@bot.message_handler(commands=['setmenu'])
def setmenu_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    setup_bot_commands()
    bot.reply_to(message, "✅ Menu commands & WebApp button refreshed.")


@bot.message_handler(commands=['promo'])
def send_promo(message):
    if message.from_user.id != ADMIN_ID:
        return
    if PROMO_IMAGE:
        bot.send_photo(message.chat.id, PROMO_IMAGE, caption=promo_text(), reply_markup=play_inline_markup())
    else:
        bot.send_message(message.chat.id, promo_text(), reply_markup=play_inline_markup())


@bot.message_handler(commands=['coupon'])
def admin_coupon_cmd(message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        parts = message.text.split()
        code = parts[1].strip().upper()
        amount = float(parts[2])
        max_uses = int(parts[3]) if len(parts) > 3 else 50
        conn = get_db_conn()
        conn.execute(
            "INSERT OR REPLACE INTO coupons (code, amount, wallet_type, max_uses, used_count, active) VALUES (?, ?, 'play', ?, 0, 1)",
            (code, amount, max_uses),
        )
        conn.commit()
        conn.close()
        bot.reply_to(message, f"✅ ኩፖን `{code}` ({amount:.0f} ETB, {max_uses} uses) ተፈጥሯል።", parse_mode="Markdown")
    except Exception:
        bot.reply_to(message, "❌ አጠቃቀም፦ `/coupon CODE AMOUNT MAX_USES`", parse_mode="Markdown")


@bot.message_handler(commands=['add'])
def admin_add_balance(message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        parts = message.text.split()
        target_id = int(parts[1])
        amount = float(parts[2])
        update_balance(target_id, amount)
        bot.reply_to(message, f"✅ ለተጠቃሚ `{target_id}` **{amount} ብር** ወደ Play Wallet ተጨምሯል።", parse_mode="Markdown")
        bot.send_message(target_id, f"💰 አድሚኑ **{amount} ብር** ወደ Play Walletዎ ገቢ አድርጓል!")
    except Exception:
        bot.reply_to(message, "❌ አጠቃቀም፦ `/add USER_ID AMOUNT`", parse_mode="Markdown")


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
        "📖 **የቢንጎ አጫወት መመሪያ፦**\n"
        "1. **Play 🎮** በመጫን ከ 1–400 ካርቴላ ይምረጡ።\n"
        "2. ጨዋታው ሲጀምር የሚወጡትን ቁጥሮች ይከታተሉ።\n"
        "3. መስመር (Row, Column ወይም Diagonal) ሲሞላ ቦቱ በራሱ **BINGO!** ይላል።",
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
    bot_username = "Beteseb2_bingo_bot"
    try:
        me_username = (bot.get_me().username or "").strip()
        if me_username:
            bot_username = me_username
    except Exception:
        pass
    link = f"https://t.me/{bot_username}?start={user_id}"
    invited_count, bonus_earned = get_referral_stats(user_id)
    msg_text = (
        "🎁 የመጋበዣ ሊንክ (Referral System)\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "ጓደኞችዎን ይጋብዙ እና በእያንዳንዱ  በሚቀላቀሉት ጓደኛ ቦነስ ያግኙ!\n\n"
        "💵 እርስዎ 20 ETB፣ ጓደኛዎ ደግሞ 10 ETB ያገኛሉ!\n\n"
        "🔗 የእርስዎ መጋበዣ ሊንክ:\n"
        f"{link}\n\n"
        f"👥 የጋበዟቸው ሰዎች: {invited_count}\n"
        f"💰 ያገኙት ቦነስ: {bonus_earned:.2f} ETB\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "💡 ሊንኩን ኮፒ በማድረግ ለጓደኞችዎ ያጋሩ!"
    )
    bot.send_message(message.chat.id, msg_text)


@bot.message_handler(commands=['transfer'])
def transfer_cmd(message):
    user_id = message.from_user.id
    transfer_states[user_id] = True
    bot.send_message(
        message.chat.id,
        "🎁 ከMain Wallet ብር ለማስተላለፍ በዚህ ቅርጸት ይላኩ፦\n`RECEIVER_ID AMOUNT`\nምሳሌ፦ `123456789 50`",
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
        conn = get_db_conn()
        try:
            c = conn.cursor()
            c.execute("BEGIN IMMEDIATE")
            c.execute("SELECT user_id, amount, status FROM pending_withdrawals WHERE id=?", (wid,))
            row = c.fetchone()
            if not row or row[2] != "pending":
                conn.rollback()
                bot.answer_callback_query(call.id, "ይህ ጥያቄ ቀድሞ ተወስኗል።", show_alert=True)
                return
            target_id, amount, _ = row
            if action == "withdraw_approve":
                c.execute("UPDATE users SET main_wallet=main_wallet-? WHERE user_id=? AND main_wallet>=?", (amount, target_id, amount))
                if c.rowcount != 1:
                    conn.rollback()
                    bot.answer_callback_query(call.id, "በMain Wallet ላይ በቂ ቀሪ የለም።", show_alert=True)
                    return
                status = "approved"
            else:
                status = "rejected"
            c.execute("UPDATE pending_withdrawals SET status=?, decided_at=datetime('now') WHERE id=? AND status='pending'", (status, wid))
            conn.commit()
        finally:
            conn.close()
        try:
            bot.send_message(target_id, "✅ የወጪ ጥያቄዎ ተፈቅዷል።" if status == "approved" else "❌ የወጪ ጥያቄዎ በAdmin አልተፈቀደም።")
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
        deposited = has_deposited(user_id)
        required_min = MIN_WITHDRAW if deposited else BONUS_WITHDRAW_MIN
        if not deposited and bal < BONUS_WITHDRAW_MIN:
            bot.send_message(
                chat_id,
                f"❌ Deposit ሳያደርጉ በቦነስ ብቻ አሸንፈው ለማውጣት **Main Wallet** ቢያንስ **{BONUS_WITHDRAW_MIN:.0f} ብር** መድረስ አለበት።\n"
                f"🏦 አሁን ያለዎት Main Wallet: **{bal:.2f} ብር**\n"
                f"💡 ወይም Deposit ካደረጉ ዝቅተኛው ወጪ **{MIN_WITHDRAW} ብር** ነው።",
                parse_mode="Markdown",
            )
            return
        if bal < required_min:
            bot.send_message(chat_id, f"❌ ዝቅተኛ ወጪ {MIN_WITHDRAW} ብር ነው። Main Wallet: {bal:.2f} ብር")
        else:
            withdraw_states[user_id] = {"step": "name"}
            bot.send_message(chat_id, f"💸 የወጪ ጥያቄ\n🏦 Main Wallet: {bal:.2f} ብር\n📌 ዝቅተኛ ወጪ: {MIN_WITHDRAW} ብር\n\n1️⃣ ሙሉ ስምዎን ያስገቡ።")
    elif data == "menu_support":
        support_cmd(msg)
    elif data == "menu_instruction":
        instruction_cmd(msg)
    elif data == "menu_transfer":
        transfer_cmd(msg)
    elif data == "menu_invite":
        invite_cmd(msg)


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
            deposited = has_deposited(user_id)
            required_min = MIN_WITHDRAW if deposited else BONUS_WITHDRAW_MIN
            if not deposited and current_main < BONUS_WITHDRAW_MIN:
                withdraw_states.pop(user_id, None)
                bot.send_message(
                    message.chat.id,
                    f"❌ Deposit ሳያደርጉ በቦነስ ብቻ አሸንፈው ለማውጣት **Main Wallet** ቢያንስ **{BONUS_WITHDRAW_MIN:.0f} ብር** መድረስ አለበት።",
                    parse_mode="Markdown",
                )
                return
            if amount < required_min:
                bot.send_message(message.chat.id, f"❌ ዝቅተኛ ወጪ {MIN_WITHDRAW} ብር ነው።")
                return
            if amount > current_main:
                bot.send_message(message.chat.id, f"❌ በቂ Main Wallet የለዎትም። ቀሪዎ {current_main:.2f} ብር ነው።")
                return
            conn = get_db_conn()
            try:
                c = conn.cursor()
                c.execute("INSERT INTO pending_withdrawals (user_id, full_name, phone, amount) VALUES (?, ?, ?, ?)", (user_id, wstate["full_name"], wstate["phone"], amount))
                wid = c.lastrowid
                conn.commit()
            finally:
                conn.close()
            withdraw_states.pop(user_id, None)
            markup = types.InlineKeyboardMarkup()
            markup.row(types.InlineKeyboardButton("✅ Approve", callback_data=f"withdraw_approve:{wid}"), types.InlineKeyboardButton("❌ Reject", callback_data=f"withdraw_reject:{wid}"))
            admin_msg = (
                f"💸 **አዲስ የወጪ ጥያቄ #{wid}**\n\n"
                f"👤 ስም: {wstate['full_name']}\n📱 ስልክ: `{wstate['phone']}`\n"
                f"💰 መጠን: **{amount:.2f} ብር**\n🆔 Telegram ID: `{user_id}`\n"
                f"🏦 Main Wallet: {current_main:.2f} ብር"
            )
            try:
                bot.send_message(ADMIN_ID, admin_msg, parse_mode="Markdown", reply_markup=markup)
            except Exception as e:
                conn = get_db_conn()
                conn.execute("UPDATE pending_withdrawals SET status='notification_failed' WHERE id=?", (wid,))
                conn.commit()
                conn.close()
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
            amount = round(float(parts[1]), 2)
            if amount <= 0 or receiver_id == user_id:
                raise ValueError()
            if not transfer_main_wallet(user_id, receiver_id, amount):
                _play, main_bal = get_wallets(user_id, message.from_user.first_name or "Player")
                bot.send_message(message.chat.id, f"❌ በቂ Main Wallet የለዎትም ({main_bal:.2f} ብር)።")
                return
            bot.send_message(message.chat.id, f"✅ **{amount:.2f} ብር** ከMain Wallet ወደ `{receiver_id}` ተላልፏል።", parse_mode="Markdown")
            try:
                bot.send_message(receiver_id, f"🎁 ከ `{user_id}` **{amount:.2f} ብር** ወደ Main Wallet ተቀብለዋል።", parse_mode="Markdown")
            except Exception:
                pass
        except Exception:
            bot.send_message(message.chat.id, "❌ ትክክለኛ ቅርጸት አይደለም። ምሳሌ፦ `123456789 50`", parse_mode="Markdown")
        return

    if txt in ("🎮 Play Bingo", "Play Bingo"):
        play_cmd(message)
        return
    if txt in ("💳 Deposit", "Deposit"):
        deposit_cmd(message)
        return
    if txt in ("💰 Balance", "Balance"):
        balance_cmd(message)
        return
    if txt in ("💸 Withdraw", "Withdraw"):
        withdraw_cmd(message)
        return
    if txt in ("🎁 Transfer", "Transfer"):
        transfer_cmd(message)
        return
    if txt in ("🔗 Invite", "Invite"):
        invite_cmd(message)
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
            f"💳 **{amount:.2f} ብር** ለማስገባት በቴሌብር ወይም CBE ወደ `{PAYMENT_PHONE}` ይላኩ።\n"
            f"ከዚያ የክፍያ **SMS / Transaction ID** እዚሁ ይላኩ — ቦቱ ለAdmin ልኮ ያረጋግጣል።",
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
    threading.Thread(target=_prewarm_bingo_tts, daemon=True).start()
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)


def _ensure_tts_prewarm_once():
    if os.environ.get("DISABLE_TTS_PREWARM", "").strip() == "1":
        return
    threading.Thread(target=_prewarm_bingo_tts, daemon=True).start()


# Under gunicorn, only start polling if ENABLE_BOT_POLLING=1 is explicitly set
# (recommended: keep a single worker/service polling so 409 Conflict never happens).
_polling_started = False
_polling_lock = threading.Lock()


def start_bot_polling_once():
    global _polling_started
    with _polling_lock:
        if _polling_started:
            return
        _polling_started = True
    try:
        bot.delete_webhook(drop_pending_updates=False)
    except Exception:
        pass
    setup_bot_commands()
    _ensure_tts_prewarm_once()

    def _poll_loop():
        backoff = 5
        while True:
            try:
                bot.infinity_polling(skip_pending=True, timeout=25, long_polling_timeout=20)
                backoff = 5
            except Exception as e:
                err_s = str(e)
                if "409" in err_s or "Conflict" in err_s:
                    # Another instance holds getUpdates; back off longer instead of tight restart loop
                    time.sleep(min(60, backoff))
                    backoff = min(60, backoff * 2)
                else:
                    time.sleep(5)

    threading.Thread(target=_poll_loop, daemon=True).start()


if os.environ.get("ENABLE_BOT_POLLING", "1").strip().lower() in ("1", "true", "yes", "on"):
    start_bot_polling_once()

if __name__ == "__main__":
    run_web()
