import telebot
from telebot import types
import random
import threading
import time
import sqlite3

TOKEN = "9200499395:AAEKbKDT2yrKMddgYLVbauGZy9bmwfGMWkE"
ADMIN_ID = 7211055290
ENTRY_FEE = 10        # የአንድ ካርቴላ መመዝገቢያ ዋጋ (በብር)
HOUSE_CUT = 0.20      # 20% የቤት (Admin) ኮሚሽን

bot = telebot.TeleBot(TOKEN)

# ================= 1. ዳታቤዝ (SQLite Wallet System) =================
def init_db():
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY,
                    name TEXT,
                    balance REAL DEFAULT 0.0
                )""")
    conn.commit()
    conn.close()

def get_balance(user_id, name=""):
    conn = sqlite3.connect("bingo_wallet.db", check_same_thread=False)
    c = conn.cursor()
    c.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
    row = c.fetchone()
    if row is None:
        # ለአዲስ ተጫዋች የሙከራ 20 ብር ቦነስ መስጠት (ከፈለጉ 0.0 ያድርጉት)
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
    c.execute("UPDATE users SET balance = balance + ? WHERE user_id = ?", (amount, user_id))
    conn.commit()
    conn.close()

init_db()

# ================= 2. 100 ቋሚ ካርቴላዎች =================
def create_100_cards():
    cards = {}
    ranges = {'B': range(1, 16), 'I': range(16, 31), 'N': range(31, 46), 'G': range(46, 61), 'O': range(61, 76)}
    for card_num in range(1, 101):
        random.seed(card_num)
        card = {letter: random.sample(num_range, 5) for letter, num_range in ranges.items()}
        card['N'][2] = "FREE"
        cards[card_num] = card
    random.seed()
    return cards

ALL_CARDS = create_100_cards()

# ================= 3. የጨዋታ ክፍል (Room State) =================
room = {
    "status": "waiting",
    "players": {},        # {user_id: {"name": str, "card_num": int, "msg_id": int}}
    "taken_cards": {},    # {card_num: user_id}
    "pot": 0.0,           # የተሰበሰበ ጠቅላላ ብር
    "called": [],
    "pool": []
}

def format_card(card_num, called_numbers):
    card = ALL_CARDS[card_num]
    text = f"🎫 **ካርቴላ #{card_num}**\n` B  |  I  |  N  |  G  |  O `\n`--------------------------`\n"
    for row in range(5):
        row_str = []
        for col in ['B', 'I', 'N', 'G', 'O']:
            val = card[col][row]
            row_str.append(" ✅ " if (val == "FREE" or val in called_numbers) else f"{val:^4}")
        text += "`" + "|".join(row_str) + "`\n"
    return text

def get_card_selection_keyboard(page=0):
    markup = types.InlineKeyboardMarkup(row_width=5)
    start_num = page * 25 + 1
    buttons = [
        types.InlineKeyboardButton(f"❌{n}" if n in room["taken_cards"] else f"{n}", callback_data="taken" if n in room["taken_cards"] else f"pick_{n}")
        for n in range(start_num, start_num + 25)
    ]
    markup.add(*buttons)

    nav = []
    if page > 0: nav.append(types.InlineKeyboardButton("⬅️ ቀዳሚ", callback_data=f"page_{page-1}"))
    if page < 3: nav.append(types.InlineKeyboardButton("ቀጣይ ➡️", callback_data=f"page_{page+1}"))
    markup.add(*nav)
    markup.add(types.InlineKeyboardButton("🚀 ጨዋታውን አስጀምር", callback_data="start_round"))
    return markup

# ================= 4. ትዕዛዞች (Commands) =================
@bot.message_handler(commands=['start'])
def start(message):
    user_id = message.from_user.id
    name = message.from_user.first_name
    bal = get_balance(user_id, name)

    markup = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    markup.add("🎮 ካርቴላ ምረጥ", "💰 ባላንስ (Wallet)", "💳 ብር አስገባ (Deposit)", "💸 ወጪ አድርግ (Withdraw)")

    bot.send_message(
        message.chat.id,
        f"ሰላም **{name}**! ወደ ቢንጎ ቦት እንኳን በደህና መጡ።\n\n"
        f"💵 የእርስዎ ቀሪ ሂሳብ፦ **{bal:.2f} ብር**\n"
        f"🎟 የአንድ ካርቴላ ዋጋ፦ **{ENTRY_FEE} ብር**\n\n"
        f"ለመጀመር ከታች ያሉትን ቁልፎች ይጠቀሙ፦",
        reply_markup=markup,
        parse_mode="Markdown"
    )

# የአድሚን ብር መጨመሪያ ትዕዛዝ: /add 12345678 100
@bot.message_handler(commands=['add'])
def admin_add_balance(message):
    if message.from_user.id != ADMIN_ID:
        return
    try:
        parts = message.text.split()
        target_id = int(parts[1])
        amount = float(parts[2])
        update_balance(target_id, amount)
        bot.reply_to(message, f"✅ ለተጠቃሚ `{target_id}` **{amount} ብር** በተሳካ ሁኔታ ተጨምሯል።", parse_mode="Markdown")
        bot.send_message(target_id, f"💰 አድሚኑ **{amount} ብር** ወደ አካውንትዎ ገቢ አድርጓል!")
    except:
        bot.reply_to(message, "❌ አጠቃቀም፦ `/add USER_ID AMOUNT` (ለምሳሌ፦ `/add 987654321 50`)", parse_mode="Markdown")

# የሜኑ ቁልፎች ምላሽ
@bot.message_handler(func=lambda m: True)
def menu_handler(message):
    user_id = message.from_user.id
    name = message.from_user.first_name
    bal = get_balance(user_id, name)

    if message.text == "💰 ባላንስ (Wallet)":
        bot.send_message(message.chat.id, f"🆔 የእርስዎ ID፦ `{user_id}`\n💵 ቀሪ ሂሳብዎ፦ **{bal:.2f} ብር**", parse_mode="Markdown")

    elif message.text == "💳 ብር አስገባ (Deposit)":
        bot.send_message(
            message.chat.id,
            f"💳 **ብር ለማስገባት፦**\n\n"
            f"1. በቴሌብር (Telebirr) ወይም CBE ወደ `09XXXXXXXX` ይላኩ።\n"
            f"2. የከፈሉበትን ደረሰኝ (Screenshot) እና የእርስዎን ID (`{user_id}`) ለአድሚን ይላኩ።\n"
            f"3. ወዲያውኑ ባላንስዎ ይሞላል።",
            parse_mode="Markdown"
        )

    elif message.text == "💸 ወጪ አድርግ (Withdraw)":
        bot.send_message(
            message.chat.id,
            f"💸 **ብር ወጪ ለማድረግ፦**\n\n"
            f"ቀሪ ሂሳብዎ **{bal:.2f} ብር** ነው። ወጪ ለማድረግ የሚፈልጉትን መጠን እና የቴሌብር/ባንክ ቁጥርዎን ለአድሚን ይላኩ።",
            parse_mode="Markdown"
        )

    elif message.text == "🎮 ካርቴላ ምረጥ":
        if room["status"] == "playing":
            bot.send_message(message.chat.id, "⏳ ጨዋታ ተጀምሯል! ይህ ዙር እስኪያልቅ ይጠብቁ።")
            return
        bot.send_message(
            message.chat.id,
            f"🎟 የካርቴላ ዋጋ፦ **{ENTRY_FEE} ብር** | 💵 ባላንስዎ፦ **{bal:.2f} ብር**\n\nካርቴላ ይምረጡ፦",
            reply_markup=get_card_selection_keyboard(0),
            parse_mode="Markdown"
        )

# ================= 5. የካርቴላ እና ጨዋታ ቁልፎች (Callbacks) =================
@bot.callback_query_handler(func=lambda call: True)
def callback_handler(call):
    user_id = call.from_user.id
    name = call.from_user.first_name

    if call.data.startswith("page_"):
        page = int(call.data.split("_")[1])
        bot.edit_message_reply_markup(call.message.chat.id, call.message.message_id, reply_markup=get_card_selection_keyboard(page))

    elif call.data == "taken":
        bot.answer_callback_query(call.id, "⚠️ ይህ ካርቴላ ተይዟል!", show_alert=True)

    elif call.data.startswith("pick_"):
        if room["status"] == "playing":
            bot.answer_callback_query(call.id, "ጨዋታው ተጀምሯል!", show_alert=True)
            return

        card_num = int(call.data.split("_")[1])
        if card_num in room["taken_cards"]:
            bot.answer_callback_query(call.id, "ቀድሞ ተይዟል!", show_alert=True)
            return

        if user_id not in room["players"]:
            bal = get_balance(user_id, name)
            if bal < ENTRY_FEE:
                bot.answer_callback_query(call.id, f"❌ በቂ ባላንስ የለዎትም! ቢያንስ {ENTRY_FEE} ብር ያስፈልጋል።", show_alert=True)
                return
            update_balance(user_id, -ENTRY_FEE)
            room["pot"] += ENTRY_FEE
        else:
            old_card = room["players"][user_id]["card_num"]
            del room["taken_cards"][old_card]

        room["taken_cards"][card_num] = user_id
        room["players"][user_id] = {"name": name, "card_num": card_num, "msg_id": call.message.message_id}

        prize = room["pot"] * (1 - HOUSE_CUT)
        bot.answer_callback_query(call.id, f"✅ ካርቴላ #{card_num} ተመዝግቧል! ({ENTRY_FEE} ብር ተቀንሷል)")

        text = (
            f"✅ **ካርቴላ #{card_num} ተመዝግቧል!**\n"
            f"👥 ተጫዋቾች፦ **{len(room['players'])}** | 🏆 የአሸናፊ ሽልማት፦ **{prize:.2f} ብር**\n\n"
            + format_card(card_num, [])
        )
        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🚀 ጨዋታውን አስጀምር", callback_data="start_round"))
        bot.edit_message_text(text, call.message.chat.id, call.message.message_id, reply_markup=markup, parse_mode="Markdown")

    elif call.data == "start_round":
        if room["status"] == "playing":
            return
        if len(room["players"]) < 1:
            bot.answer_callback_query(call.id, "ቢያንስ 1 ተጫዋች ያስፈልጋል!")
            return

        room["status"] = "playing"
        room["called"] = []
        room["pool"] = list(range(1, 76))
        random.shuffle(room["pool"])
        threading.Thread(target=auto_draw_numbers, daemon=True).start()

    elif call.data == "claim_bingo":
        if room["status"] != "playing" or user_id not in room["players"]:
            return

        card_num = room["players"][user_id]["card_num"]
        if check_winner(ALL_CARDS[card_num], room["called"]):
            room["status"] = "waiting"
            winner_name = room["players"][user_id]["name"]
            
            prize = room["pot"] * (1 - HOUSE_CUT)
            house_profit = room["pot"] * HOUSE_CUT
            update_balance(user_id, prize)
            update_balance(ADMIN_ID, house_profit)

            for pid in list(room["players"].keys()):
                try:
                    bot.send_message(
                        pid,
                        f"🏆 **BINGO! ጨዋታው አልቋል!** 🏆\n\n"
                        f"🎉 አሸናፊ፦ **{winner_name}**\n"
                        f"🎫 አሸናፊ ካርቴላ፦ **#{card_num}**\n"
                        f"💰 የተሸለመው ገንዘብ፦ **{prize:.2f} ብር**",
                        parse_mode="Markdown"
                    )
                except:
                    pass

            room["players"].clear()
            room["taken_cards"].clear()
            room["pot"] = 0.0
        else:
            bot.answer_callback_query(call.id, "❌ ገና አልሞላም!", show_alert=True)

def auto_draw_numbers():
    while room["status"] == "playing" and room["pool"]:
        drawn = room["pool"].pop()
        room["called"].append(drawn)
        letter = "B" if drawn <= 15 else "I" if drawn <= 30 else "N" if drawn <= 45 else "G" if drawn <= 60 else "O"
        prize = room["pot"] * (1 - HOUSE_CUT)

        markup = types.InlineKeyboardMarkup()
        markup.add(types.InlineKeyboardButton("🏆 BINGO! (አሸንፌያለሁ)", callback_data="claim_bingo"))

        for pid, pdata in list(room["players"].items()):
            text = (
                f"📢 የወጣው ቁጥር፦ **{letter}-{drawn}** ({len(room['called'])}/75)\n"
                f"🏆 ሽልማት፦ **{prize:.2f} ብር** | 👥 ተጫዋቾች፦ {len(room['players'])}\n\n"
                + format_card(pdata["card_num"], room["called"])
            )
            try:
                bot.edit_message_text(text, pid, pdata["msg_id"], reply_markup=markup, parse_mode="Markdown")
            except:
                pass
        time.sleep(4)

    if room["status"] == "playing":
        room["status"] = "waiting"
        for pid in list(room["players"].keys()):
            update_balance(pid, ENTRY_FEE)
            try:
                bot.send_message(pid, f"⚠️ ያለ አሸናፊ ስላለቀ የመመዝገቢያ {ENTRY_FEE} ብርዎ ተመልሶልዎታል።")
            except:
                pass
        room["players"].clear()
        room["taken_cards"].clear()
        room["pot"] = 0.0

def check_winner(card, called):
    cols = ['B', 'I', 'N', 'G', 'O']
    grid = [[(card[c][r] == "FREE" or card[c][r] in called) for c in cols] for r in range(5)]
    for i in range(5):
        if all(grid[i]) or all(grid[r][i] for r in range(5)):
            return True
    if all(grid[i][i] for i in range(5)) or all(grid[i][4 - i] for i in range(5)):
        return True
    return False
from flask import Flask
import os

app = Flask(__name__)

@app.route('/')
def home():
    return "Bingo Bot is Running!"

def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port)

threading.Thread(target=run_web, daemon=True).start()

print("Wallet ቢንጎ ቦት ስራ ጀምሯል...")
bot.infinity_polling()
