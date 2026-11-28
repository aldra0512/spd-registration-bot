
import discord
import os
import re
import json
import asyncio

from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
REGISTRATION_CHANNEL_ID = int(
    os.getenv("REGISTRATION_CHANNEL_ID", "0")
)
REGISTRATION_CATEGORY_ID = int(
    os.getenv("REGISTRATION_CATEGORY_ID", "0")
)
PARTICIPANT_CHANNEL_ID = int(
    os.getenv("PARTICIPANT_CHANNEL_ID", "0")
)
EVENT_NAME = os.getenv(
    "EVENT_NAME", "SPD CHAMPIONSHIP S5"
)

DATA_FILE = Path(
    os.getenv("DATA_FILE", "participants.json")
)

DATA_FILE.parent.mkdir(
    parents=True,
    exist_ok=True
)

# -------------------------------------------------
# DATA PESERTA
# -------------------------------------------------

def load_data():
    if DATA_FILE.exists():
        try:
            result = json.loads(
                DATA_FILE.read_text(encoding="utf-8")
            )
            result.setdefault("participants_message_id", None)
            result.setdefault("registrations", [])
            return result
        except (json.JSONDecodeError, OSError):
            pass

    return {
        "participants_message_id": None,
        "registrations": []
    }


data = load_data()
data_lock = asyncio.Lock()

# -------------------------------------------------
# DISCORD BOT
# -------------------------------------------------

intents = discord.Intents.default()
intents.message_content = True

bot = discord.Client(intents=intents)

# -------------------------------------------------
# SIMPAN DATA
# -------------------------------------------------

def save_data():
    DATA_FILE.write_text(
        json.dumps(data, indent=4, ensure_ascii=False),
        encoding="utf-8"
    )


# -------------------------------------------------
# DETEKSI CHANNEL REGISTRASI
# Mendukung text channel dan forum threads
# -------------------------------------------------

def is_registration_area(channel):

    if REGISTRATION_CHANNEL_ID:
        if (
            channel.id == REGISTRATION_CHANNEL_ID
            or getattr(channel, "parent_id", None)
            == REGISTRATION_CHANNEL_ID
        ):
            return True

    category_id = getattr(channel, "category_id", None)

    if category_id is None:
        parent = getattr(channel, "parent", None)
        category_id = getattr(parent, "category_id", None)

    return bool(
        REGISTRATION_CATEGORY_ID
        and category_id == REGISTRATION_CATEGORY_ID
    )


# -------------------------------------------------
# DETEKSI FORMAT REGISTRASI
# -------------------------------------------------

PATTERNS = {
    "tag": r"^\s*[-•*]?\s*Tag Discord\s*:\s*(.*?)\s*$",

    "name": r"^\s*[-•*]?\s*Nama Driver\s*:\s*(.*?)\s*$",

    "car": r"^\s*[-•*]?\s*Mobil\b[^:\n]*:\s*(.*?)\s*$",

    "number": r"^\s*[-•*]?\s*Nomor Driver\b[^:\n]*:\s*(.*?)\s*$"
}


def get_field(content, pattern):

    match = re.search(
        pattern,
        content,
        re.IGNORECASE | re.MULTILINE
    )

    return match.group(1).strip() if match else ""


def parse_registration(content):

    return {
        key: get_field(content, pattern)
        for key, pattern in PATTERNS.items()
    }


def looks_like_registration(content):

    return bool(re.search(
        r"(?im)^\s*[-•*]?\s*"
        r"(Tag Discord|Nama Driver|Mobil\b|Nomor Driver)\b",
        content
    ))


# -------------------------------------------------
# DETEKSI LAMPIRAN FOTO
# Foto pertama = mobil
# Foto kedua = SIM mobil
# -------------------------------------------------

def is_image(attachment):

    extensions = {
        ".png", ".jpg", ".jpeg", ".webp", ".gif"
    }

    extension = Path(attachment.filename).suffix.lower()

    return (
        (attachment.content_type or "").startswith("image/")
        or extension in extensions
    )


# -------------------------------------------------
# AMBIL CHANNEL PESERTA
# -------------------------------------------------

async def get_participant_channel():

    channel = bot.get_channel(PARTICIPANT_CHANNEL_ID)

    if channel is None:
        channel = await bot.fetch_channel(
            PARTICIPANT_CHANNEL_ID
        )

    return channel


# -------------------------------------------------
# PERBARUI DAFTAR PESERTA
# -------------------------------------------------

async def update_participant_list():

    channel = await get_participant_channel()

    participants = sorted(
        data["registrations"],
        key=lambda item: item["created_at"]
    )

    lines = []

    for index, participant in enumerate(participants, 1):

        name = discord.utils.escape_markdown(
            participant["name"]
        )

        car = discord.utils.escape_markdown(
            participant["car"]
        )

        lines.append(
            f"**{index:02}. {name}**\n"
            f"🚘 {car} | "
            f"Driver No. `#{participant['number']}`\n"
            f"Discord: <@{participant['user_id']}>"
        )

    description = "\n\n".join(lines)

    if not description:
        description = "Belum ada peserta yang terdaftar."

    if len(description) > 4000:
        description = (
            description[:3950]
            + "\n\n... Daftar melebihi kapasitas tampilan."
        )

    embed = discord.Embed(
        title=f"🏁 {EVENT_NAME}",
        description=description,
        color=discord.Color.gold()
    )

    embed.add_field(
        name="TOTAL PARTICIPANTS",
        value=str(len(participants)),
        inline=True
    )

    embed.set_footer(
        text="Speed Demons Community • Official Participants"
    )

    # Edit pesan lama agar tidak membuat daftar baru
    message = None

    message_id = data.get("participants_message_id")

    if message_id:
        try:
            message = await channel.fetch_message(
                int(message_id)
            )
        except discord.NotFound:
            message = None

    if message:
        await message.edit(embed=embed)
    else:
        message = await channel.send(embed=embed)

        data["participants_message_id"] = message.id

        save_data()


# -------------------------------------------------
# NOTIFIKASI PESERTA
# -------------------------------------------------

async def notify(message, content):

    try:
        await message.reply(
            content,
            mention_author=False
        )
    except (discord.Forbidden, discord.HTTPException):
        print("Tidak bisa membalas pesan registrasi.")


# -------------------------------------------------
# PROSES PENDAFTARAN
# -------------------------------------------------

async def process_registration(message):

    fields = parse_registration(message.content)

    errors = []

    required_fields = {
        "name": "Nama Driver",
        "car": "Mobil / Class",
        "number": "Nomor Driver"
    }

    for key, label in required_fields.items():

        if not fields[key]:
            errors.append(f"Field **{label}** belum diisi.")

    number = fields["number"].strip().lstrip("#")

    if number and not number.isdigit():
        errors.append("Nomor driver harus berupa angka.")

    images = [
        attachment
        for attachment in message.attachments
        if is_image(attachment)
    ]

    if len(images) < 2:
        errors.append(
            "Wajib melampirkan dua gambar: "
            "foto mobil dan foto SIM mobil."
        )

    if errors:
        await notify(
            message,
            "❌ **Registrasi belum diterima.**\n\n"
            + "\n".join(errors)
        )
        return

    rejection = None

    async with data_lock:

        # Cegah pemrosesan ulang pesan yang sama
        if any(
            str(p["source_message_id"]) == str(message.id)
            for p in data["registrations"]
        ):
            return

        # Satu akun hanya boleh mendaftar sekali
        if any(
            str(p["user_id"]) == str(message.author.id)
            for p in data["registrations"]
        ):
            rejection = (
                "Akun Discord kamu sudah terdaftar. "
                "Hubungi admin untuk perubahan data."
            )

        # Nomor driver harus unik
        elif any(
            str(p["number"]) == number
            for p in data["registrations"]
        ):
            rejection = (
                f"Nomor driver **#{number}** sudah digunakan. "
                "Silakan pilih nomor lain."
            )

        else:

            participant = {
                "source_message_id": str(message.id),
                "user_id": str(message.author.id),
                "tag": fields["tag"] or message.author.mention,
                "name": fields["name"],
                "car": fields["car"],
                "number": number,
                "created_at": message.created_at.isoformat()
            }

            data["registrations"].append(participant)

            save_data()

            await update_participant_list()

    if rejection:
        await notify(message, "❌ " + rejection)
        return

    try:
        await message.add_reaction("✅")
    except discord.HTTPException:
        pass

    await notify(
        message,
        "✅ **REGISTRATION ACCEPTED!**\n\n"
        f"Driver: **{fields['name']}**\n"
        f"Car: **{fields['car']}**\n"
        f"Driver Number: **#{number}**\n\n"
        "Data kamu sudah masuk ke Event Participant."
    )


# -------------------------------------------------
# DETEKSI PESAN MASUK
# -------------------------------------------------

@bot.event
async def on_message(message):

    if message.author.bot:
        return

    if not is_registration_area(message.channel):
        return

    if not looks_like_registration(message.content):
        return

    await process_registration(message)


# -------------------------------------------------
# HAPUS PESERTA JIKA FORMULIR DIHAPUS
# -------------------------------------------------

@bot.event
async def on_raw_message_delete(payload):

    async with data_lock:

        old_count = len(data["registrations"])

        data["registrations"] = [
            p for p in data["registrations"]
            if str(p["source_message_id"]) != str(payload.message_id)
        ]

        if len(data["registrations"]) != old_count:

            save_data()

            await update_participant_list()


# -------------------------------------------------
# BOT ONLINE
# -------------------------------------------------

@bot.event
async def on_ready():

    print(f"Bot online: {bot.user}")

    if not hasattr(bot, "initialized"):

        bot.initialized = True

        await update_participant_list()


# -------------------------------------------------
# JALANKAN BOT
# -------------------------------------------------

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN belum diatur!")

bot.run(TOKEN)
