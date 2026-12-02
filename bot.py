import asyncio
import json
import os
import re
from pathlib import Path

import discord
from discord import app_commands
from dotenv import load_dotenv

load_dotenv()

# ==========================================================
# CONFIGURATION
# ==========================================================

TOKEN = os.getenv("DISCORD_TOKEN")
REGISTRATION_CHANNEL_ID = int(os.getenv("REGISTRATION_CHANNEL_ID", "0"))
REGISTRATION_CATEGORY_ID = int(os.getenv("REGISTRATION_CATEGORY_ID", "0"))
PARTICIPANT_CHANNEL_ID = int(os.getenv("PARTICIPANT_CHANNEL_ID", "0"))
DATA_FILE = Path(os.getenv("DATA_FILE", "participants.json"))

# Optional: fill this with the Speed Demons server ID to make
# /participant appear in that server immediately after syncing.
# Leave as 0 to sync the command globally.
GUILD_ID = int(os.getenv("GUILD_ID", "0"))

# When /participant is first activated, the bot checks up to this
# many previous messages in the thread so existing registrations
# can also be added to the participant list.
BACKFILL_MESSAGE_LIMIT = 500

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN belum diatur di Environment Variables!")

if not PARTICIPANT_CHANNEL_ID:
    raise RuntimeError("PARTICIPANT_CHANNEL_ID belum diatur!")

DATA_FILE.parent.mkdir(parents=True, exist_ok=True)


# ==========================================================
# DATA STORAGE
# ==========================================================


def load_data():
    """Load event data and preserve data from the previous bot version."""
    if not DATA_FILE.exists():
        return {"events": {}, "legacy_registrations": [], "legacy_message_id": None}

    try:
        saved = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Gagal membaca file data: {exc}")
        return {"events": {}, "legacy_registrations": [], "legacy_message_id": None}

    # New format.
    if isinstance(saved, dict) and isinstance(saved.get("events"), dict):
        saved.setdefault("legacy_registrations", [])
        saved.setdefault("legacy_message_id", None)
        return saved

    # Migrate the old single-list format without deleting its records.
    if isinstance(saved, dict):
        return {
            "events": {},
            "legacy_registrations": saved.get("registrations", []),
            "legacy_message_id": saved.get("participants_message_id"),
        }

    return {"events": {}, "legacy_registrations": [], "legacy_message_id": None}


data = load_data()
data_lock = asyncio.Lock()


def save_data():
    """Write atomically so an interrupted write is less likely to corrupt JSON."""
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
    temporary_file.write_text(
        json.dumps(data, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary_file.replace(DATA_FILE)


# ==========================================================
# DISCORD CLIENT AND SLASH COMMANDS
# ==========================================================

intents = discord.Intents.default()
intents.message_content = True

bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)
commands_synced = False


# ==========================================================
# REGISTRATION FORM PARSING
# ==========================================================

PATTERNS = {
    "tag": r"^\s*[-•*]?\s*Tag Discord\s*:\s*(.*?)\s*$",
    "name": r"^\s*[-•*]?\s*Nama Driver\s*:\s*(.*?)\s*$",
    "car": r"^\s*[-•*]?\s*Mobil\b[^:\n]*:\s*(.*?)\s*$",
    "number": r"^\s*[-•*]?\s*Nomor Driver\b[^:\n]*:\s*(.*?)\s*$",
}


def get_field(content, pattern):
    match = re.search(pattern, content or "", re.IGNORECASE | re.MULTILINE)
    return match.group(1).strip() if match else ""


def parse_registration(content):
    return {key: get_field(content, pattern) for key, pattern in PATTERNS.items()}


def looks_like_registration(content):
    return bool(
        re.search(
            r"(?im)^\s*[-•*]?\s*(Tag Discord|Nama Driver|Mobil\b|Nomor Driver)\b",
            content or "",
        )
    )


def is_image(attachment):
    extensions = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
    extension = Path(attachment.filename).suffix.lower()
    return (
        (attachment.content_type or "").startswith("image/")
        or extension in extensions
    )


def is_valid_registration_thread(channel):
    """Only allow threads under the configured registration channel/category."""
    if not isinstance(channel, discord.Thread):
        return False

    if REGISTRATION_CHANNEL_ID and channel.parent_id == REGISTRATION_CHANNEL_ID:
        return True

    parent = channel.parent
    parent_category_id = getattr(parent, "category_id", None)
    return bool(
        REGISTRATION_CATEGORY_ID
        and parent_category_id == REGISTRATION_CATEGORY_ID
    )


# ==========================================================
# PARTICIPANT CHANNEL AND EMBED
# ==========================================================

async def get_participant_channel():
    channel = bot.get_channel(PARTICIPANT_CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(PARTICIPANT_CHANNEL_ID)

    if not isinstance(channel, discord.TextChannel):
        raise TypeError("PARTICIPANT_CHANNEL_ID harus mengarah ke text channel.")

    return channel


async def update_participant_list(thread_id):
    event_key = str(thread_id)
    event_data = data["events"].get(event_key)
    if event_data is None:
        return

    channel = await get_participant_channel()
    participants = sorted(
        event_data["registrations"],
        key=lambda item: item["created_at"],
    )

    blocks = []
    max_description_length = 3800

    for index, participant in enumerate(participants, 1):
        name = discord.utils.escape_markdown(participant["name"])
        car = discord.utils.escape_markdown(participant["car"])
        block = (
            f"**{index:02}. {name}**\n"
            f"🚘 {car} | Driver No. `#{participant['number']}`\n"
            f"Discord: <@{participant['user_id']}>"
        )

        current_description = "\n\n".join(blocks)
        candidate = f"{current_description}\n\n{block}" if blocks else block

        if len(candidate) > max_description_length:
            remaining = len(participants) - index + 1
            blocks.append(f"... dan {remaining} peserta lainnya. Buka data bot untuk daftar lengkap.")
            break

        blocks.append(block)

    description = "\n\n".join(blocks) if blocks else "Belum ada peserta yang terdaftar."
    event_title = str(event_data.get("thread_name") or "Event Registration")

    embed = discord.Embed(
        title=f"🏁 {event_title}"[:256],
        description=description,
        color=discord.Color.gold(),
    )
    embed.add_field(
        name="TOTAL PARTICIPANTS",
        value=str(len(participants)),
        inline=True,
    )
    embed.set_footer(text="Speed Demons Community • Official Participants")

    participant_message = None
    message_id = event_data.get("participant_message_id")

    if message_id:
        try:
            participant_message = await channel.fetch_message(int(message_id))
        except discord.NotFound:
            participant_message = None

    if participant_message:
        await participant_message.edit(embed=embed)
    else:
        participant_message = await channel.send(embed=embed)
        event_data["participant_message_id"] = participant_message.id
        save_data()


# ==========================================================
# REGISTRATION PROCESSING
# ==========================================================

async def notify(message, content):
    try:
        await message.reply(content, mention_author=False)
    except (discord.Forbidden, discord.HTTPException):
        print("Tidak bisa membalas pesan registrasi.")


async def process_registration(
    message,
    *,
    notify_user=True,
    add_reaction=True,
    refresh_list=True,
):
    """Validate and store one registration inside its own event thread."""
    if not isinstance(message.channel, discord.Thread):
        return "ignored"

    event_key = str(message.channel.id)
    fields = parse_registration(message.content)
    errors = []

    required_fields = {
        "name": "Nama Driver",
        "car": "Mobil / Class",
        "number": "Nomor Driver",
    }

    for key, label in required_fields.items():
        if not fields[key]:
            errors.append(f"Field **{label}** belum diisi.")

    number = fields["number"].strip().lstrip("#")
    if number and not number.isdigit():
        errors.append("Nomor driver harus berupa angka.")

    images = [attachment for attachment in message.attachments if is_image(attachment)]
    if len(images) < 2:
        errors.append(
            "Wajib melampirkan dua gambar: foto mobil dan foto SIM mobil."
        )

    if errors:
        if notify_user:
            await notify(
                message,
                "❌ **Registrasi belum diterima.**\n\n" + "\n".join(errors),
            )
        return "invalid"

    rejection = None

    async with data_lock:
        event_data = data["events"].get(event_key)
        if event_data is None:
            return "inactive"

        # Avoid processing the same Discord message more than once.
        if any(
            str(item["source_message_id"]) == str(message.id)
            for item in event_data["registrations"]
        ):
            return "duplicate_message"

        # One Discord account may register once per event/thread.
        if any(
            str(item["user_id"]) == str(message.author.id)
            for item in event_data["registrations"]
        ):
            rejection = (
                "Akun Discord kamu sudah terdaftar pada event ini. "
                "Hubungi admin untuk perubahan data."
            )

        # Driver numbers only need to be unique inside this event.
        elif any(
            str(item["number"]) == number
            for item in event_data["registrations"]
        ):
            rejection = (
                f"Nomor driver **#{number}** sudah digunakan pada event ini. "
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
                "created_at": message.created_at.isoformat(),
            }
            event_data["registrations"].append(participant)
            event_data["thread_name"] = message.channel.name
            save_data()

    if rejection:
        if notify_user:
            await notify(message, "❌ " + rejection)
        return "rejected"

    if refresh_list:
        try:
            await update_participant_list(message.channel.id)
        except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Gagal memperbarui daftar peserta: {exc}")

    if notify_user and add_reaction:
        try:
            await message.add_reaction("✅")
        except discord.HTTPException:
            pass

    if notify_user:
        await notify(
            message,
            "✅ **REGISTRATION ACCEPTED!**\n\n"
            f"Driver: **{fields['name']}**\n"
            f"Car: **{fields['car']}**\n"
            f"Driver Number: **#{number}**\n\n"
            "Data kamu sudah masuk ke Event Participant.",
        )

    return "accepted"


# ==========================================================
# /PARTICIPANT THREAD_ID
# ==========================================================

@tree.command(
    name="participant",
    description="Aktifkan atau perbarui daftar peserta dari thread registrasi.",
)
@app_commands.describe(
    thread_id="ID thread pada channel event registration (Copy Channel ID)."
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def participant_command(interaction: discord.Interaction, thread_id: str):
    await interaction.response.defer(ephemeral=True, thinking=True)

    if not thread_id.isdigit():
        await interaction.followup.send(
            "ID Thread harus berupa angka. Salin ID thread melalui Discord Developer Mode.",
            ephemeral=True,
        )
        return

    try:
        thread = await bot.fetch_channel(int(thread_id))
    except discord.NotFound:
        await interaction.followup.send("Thread tidak ditemukan. Periksa kembali ID-nya.", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.followup.send("Bot tidak memiliki akses untuk melihat thread tersebut.", ephemeral=True)
        return
    except discord.HTTPException as exc:
        await interaction.followup.send(f"Gagal mengambil thread dari Discord: {exc}", ephemeral=True)
        return

    if not isinstance(thread, discord.Thread):
        await interaction.followup.send(
            "ID tersebut bukan ID thread. Gunakan ID postingan/thread registrasi, bukan ID channel induk.",
            ephemeral=True,
        )
        return

    if interaction.guild is None or thread.guild.id != interaction.guild.id:
        await interaction.followup.send("Thread tersebut bukan bagian dari server ini.", ephemeral=True)
        return

    if not is_valid_registration_thread(thread):
        await interaction.followup.send(
            "Thread ini tidak berada di channel/kategori registrasi yang dikonfigurasi.",
            ephemeral=True,
        )
        return

    event_key = str(thread.id)

    async with data_lock:
        event_data = data["events"].setdefault(
            event_key,
            {
                "thread_id": event_key,
                "thread_name": thread.name,
                "participant_message_id": None,
                "registrations": [],
            },
        )
        event_data["thread_name"] = thread.name
        save_data()

    # Backfill previous submissions in this thread. Existing message IDs
    # are deduplicated, so running /participant again will not add them twice.
    imported = 0
    invalid = 0
    history_warning = None

    try:
        recent_messages = [
            old_message
            async for old_message in thread.history(
                limit=BACKFILL_MESSAGE_LIMIT,
                oldest_first=False,
            )
        ]
        # Discord returns newest-first by default; reverse it so participant
        # positions follow the original registration time.
        for old_message in reversed(recent_messages):
            if old_message.author.bot or not looks_like_registration(old_message.content):
                continue

            result = await process_registration(
                old_message,
                notify_user=False,
                add_reaction=False,
                refresh_list=False,
            )
            if result == "accepted":
                imported += 1
            elif result == "invalid":
                invalid += 1
    except discord.Forbidden:
        history_warning = (
            "Bot tidak dapat membaca riwayat thread. Periksa izin Read Message History."
        )
    except discord.HTTPException as exc:
        history_warning = f"Riwayat thread tidak bisa dibaca sepenuhnya: {exc}"

    try:
        await update_participant_list(thread.id)
    except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
        await interaction.followup.send(
            f"Thread berhasil diaktifkan, tetapi daftar peserta gagal dikirim. Periksa izin bot di channel participant. Detail: {exc}",
            ephemeral=True,
        )
        return

    event_count = len(data["events"][event_key]["registrations"])
    response = (
        f"✅ Daftar peserta untuk **{thread.name}** berhasil diaktifkan/diperbarui.\n"
        f"Registrasi lama yang baru diimpor: **{imported}**\n"
        f"Formulir tidak lengkap yang dilewati: **{invalid}**\n"
        f"Total peserta event ini: **{event_count}**\n\n"
        f"Peserta berikutnya yang mengirim formulir di thread ini akan diproses otomatis."
    )
    if history_warning:
        response += f"\n\n⚠️ {history_warning}"

    await interaction.followup.send(response, ephemeral=True)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "Perintah ini hanya bisa digunakan admin/server manager."
    else:
        print(f"Slash command error: {error!r}")
        message = "Terjadi kesalahan saat menjalankan perintah. Periksa Railway Deploy Logs."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


# ==========================================================
# AUTOMATIC MESSAGE MONITORING
# ==========================================================

@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if not isinstance(message.channel, discord.Thread):
        return

    if str(message.channel.id) not in data["events"]:
        return

    if not looks_like_registration(message.content):
        return

    await process_registration(message)


@bot.event
async def on_raw_message_delete(payload):
    event_key = str(payload.channel_id)
    message_key = str(payload.message_id)
    changed = False

    async with data_lock:
        event_data = data["events"].get(event_key)
        if event_data is None:
            return

        previous_count = len(event_data["registrations"])
        event_data["registrations"] = [
            item for item in event_data["registrations"]
            if str(item["source_message_id"]) != message_key
        ]
        changed = len(event_data["registrations"]) != previous_count

        if changed:
            save_data()

    if changed:
        try:
            await update_participant_list(int(event_key))
        except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Gagal memperbarui daftar setelah pesan dihapus: {exc}")


@bot.event
async def on_raw_thread_update(payload):
    """Keep the participant embed title synchronized with the thread name."""
    event_key = str(payload.thread_id)
    new_name = payload.data.get("name")

    if not new_name or event_key not in data["events"]:
        return

    async with data_lock:
        event_data = data["events"].get(event_key)
        if event_data is None or event_data.get("thread_name") == new_name:
            return
        event_data["thread_name"] = new_name
        save_data()

    try:
        await update_participant_list(int(event_key))
    except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
        print(f"Gagal memperbarui judul daftar peserta: {exc}")


# ==========================================================
# BOT STARTUP
# ==========================================================

@bot.event
async def on_ready():
    global commands_synced

    print(f"Bot online: {bot.user} (ID: {bot.user.id})")

    if not commands_synced:
        try:
            if GUILD_ID:
                target_guild = discord.Object(id=GUILD_ID)
                tree.copy_global_to(guild=target_guild)
                synced_commands = await tree.sync(guild=target_guild)
                print(f"Slash commands tersinkron untuk guild {GUILD_ID}: {len(synced_commands)}")
            else:
                synced_commands = await tree.sync()
                print(f"Global slash commands tersinkron: {len(synced_commands)}")
            commands_synced = True
        except discord.HTTPException as exc:
            print(f"Gagal sync slash commands: {exc}")

    # Refresh existing event lists after a Railway restart/redeploy.
    for event_key in list(data["events"].keys()):
        try:
            thread = await bot.fetch_channel(int(event_key))
            if isinstance(thread, discord.Thread):
                if data["events"][event_key].get("thread_name") != thread.name:
                    data["events"][event_key]["thread_name"] = thread.name
                    save_data()
            await update_participant_list(int(event_key))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Tidak dapat memulihkan daftar untuk thread {event_key}: {exc}")


bot.run(TOKEN)
