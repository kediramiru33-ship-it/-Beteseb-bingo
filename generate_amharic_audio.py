import asyncio
import os
import edge_tts

os.makedirs("static/audio", exist_ok=True)
VOICE = os.environ.get("AMHARIC_VOICE", "am-ET-AmehaNeural")  # or "am-ET-MekdesNeural" (female)

ONES = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"]
TENS = {2: "ሃያ", 3: "ሰላሳ", 4: "አርባ", 5: "ሃምሳ", 6: "ስልሳ", 7: "ሰባ"}


def num_to_amharic(n: int) -> str:
    if n < 10:
        return ONES[n]
    if n == 10:
        return "አስር"
    if n < 20:
        return "አስራ " + ONES[n - 10]
    t, r = divmod(n, 10)
    return TENS[t] + (" " + ONES[r] if r else "")


def letter_for(n: int) -> str:
    return "B" if n <= 15 else "I" if n <= 30 else "N" if n <= 45 else "G" if n <= 60 else "O"


async def main():
    # Letters
    for letter in ("B", "I", "N", "G", "O"):
        path = f"static/audio/{letter}.mp3"
        if not os.path.exists(path):
            await edge_tts.Communicate(letter, VOICE).save(path)

    # Numbers 1..75 (e.g., "B አንድ", "O ሰባ አምስት")
    for n in range(1, 76):
        path = f"static/audio/{n}.mp3"
        if not os.path.exists(path):
            text = f"{letter_for(n)} {num_to_amharic(n)}"
            await edge_tts.Communicate(text, VOICE).save(path)

    # Bingo call
    bingo_path = "static/audio/bingo.mp3"
    if not os.path.exists(bingo_path):
        await edge_tts.Communicate("ቢንጎ! አሸናፊ ተገኝቷል!", VOICE).save(bingo_path)

    print("All Amharic audio files generated in static/audio/")


if __name__ == "__main__":
    asyncio.run(main())
