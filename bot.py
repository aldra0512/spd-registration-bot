import asyncio
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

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
GUILD_ID = int(os.getenv("GUILD_ID", "0"))
DATA_FILE = Path(os.getenv("DATA_FILE", "participants.json"))
BACKFILL_MESSAGE_LIMIT = 500

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN belum diatur di Environment Variables!")
if not PARTICIPANT_CHANNEL_ID:
    raise RuntimeError("PARTICIPANT_CHANNEL_ID belum diatur!")

DATA_FILE.parent.mkdir(parents=True, exist_ok=True)


def utc_now():
    return datetime.now(timezone.utc).isoformat()


# ==========================================================
# DATA STORAGE + MIGRATION
# ==========================================================


def load_data():
    empty = {"events": {}, "legacy_registrations": [], "legacy_message_id": None}
    if not DATA_FILE.exists():
        return empty

    try:
        saved = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        print(f"Gagal membaca data JSON: {exc}")
        return empty

    # New multi-event structure.
    if isinstance(saved, dict) and isinstance(saved.get("events"), dict):
        saved.setdefault("legacy_registrations", [])
        saved.setdefault("legacy_message_id", None)
        for event in saved["events"].values():
            event.setdefault("thread_name", "Event Registration")
            event.setdefault("participant_message_id", None)
            event.setdefault("is_open", True)
            event.setdefault("registrations", [])
            for record in event["registrations"]:
                # Records from the previous V2 bot were automatically accepted.
                # Preserve their previous meaning instead of making them pending.
                record.setdefault("status", "approved")
                record.setdefault("review_message_id", None)
                record.setdefault("reviewed_by", None)
                record.setdefault("reviewed_at", None)
                record.setdefault("attachments", [])
        return saved

    # Preserve data from the original single-event bot without guessing its event.
    if isinstance(saved, dict):
        old_records = saved.get("registrations", [])
        for record in old_records:
            record.setdefault("status", "approved")
        return {
            "events": {},
            "legacy_registrations": old_records,
            "legacy_message_id": saved.get("participants_message_id"),
        }

    return empty


data = load_data()
data_lock = asyncio.Lock()


def save_data():
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    temporary = DATA_FILE.with_name(DATA_FILE.name + ".tmp")
    temporary.write_text(
        json.dumps(data, indent=4, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary.replace(DATA_FILE)


def get_active_registrations(event_data):
    return [
        item for item in event_data.get("registrations", [])
        if item.get("status", "approved") in {"pending", "approved"}
    ]


def find_registration_by_review_message(message_id):
    target = str(message_id)
    for thread_id, event_data in data["events"].items():
        for record in event_data.get("registrations", []):
            if str(record.get("review_message_id")) == target:
                return thread_id, event_data, record
    return None, None, None


def find_registration_by_number(event_data, driver_number):
    number = str(driver_number).strip().lstrip("#")
    return next(
        (
            record for record in event_data.get("registrations", [])
            if str(record.get("number")) == number
            and record.get("status", "approved") in {"pending", "approved"}
        ),
        None,
    )


# ==========================================================
# DISCORD CLIENT + HELPERS
# ==========================================================

intents = discord.Intents.default()
intents.message_content = True
bot = discord.Client(intents=intents)
tree = app_commands.CommandTree(bot)
commands_synced = False
persistent_views_registered = False


def is_admin(interaction: discord.Interaction) -> bool:
    permissions = getattr(interaction.user, "guild_permissions", None)
    return bool(permissions and (permissions.manage_guild or permissions.administrator))


def is_valid_registration_thread(channel) -> bool:
    if not isinstance(channel, discord.Thread):
        return False
    if REGISTRATION_CHANNEL_ID and channel.parent_id == REGISTRATION_CHANNEL_ID:
        return True
    parent = channel.parent
    parent_category_id = getattr(parent, "category_id", None)
    return bool(REGISTRATION_CATEGORY_ID and parent_category_id == REGISTRATION_CATEGORY_ID)


async def fetch_registration_thread(thread_id: str):
    if not thread_id.isdigit():
        raise ValueError("ID thread harus berupa angka.")
    channel = await bot.fetch_channel(int(thread_id))
    if not isinstance(channel, discord.Thread):
        raise TypeError("ID yang diberikan bukan ID thread/postingan.")
    if not is_valid_registration_thread(channel):
        raise PermissionError("Thread tersebut bukan bagian dari channel/kategori registrasi yang diizinkan.")
    return channel


async def get_participant_channel():
    channel = bot.get_channel(PARTICIPANT_CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(PARTICIPANT_CHANNEL_ID)
    if not isinstance(channel, discord.TextChannel):
        raise TypeError("PARTICIPANT_CHANNEL_ID harus mengarah ke text channel.")
    return channel


async def safe_send_dm(user_id: int, message: str):
    try:
        user = bot.get_user(user_id) or await bot.fetch_user(user_id)
        await user.send(message)
    except (discord.Forbidden, discord.HTTPException, discord.NotFound):
        print(f"Tidak dapat mengirim DM ke user {user_id}.")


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


# ==========================================================
# EMBEDS + PARTICIPANT LIST
# ==========================================================


def status_label(status):
    return {
        "pending": "⏳ MENUNGGU PERSETUJUAN",
        "approved": "✅ DITERIMA",
        "rejected": "❌ DITOLAK",
        "removed": "➖ DIHAPUS ADMIN",
        "deleted": "🗑️ PESAN REGISTRASI DIHAPUS",
    }.get(status, str(status).upper())


def make_review_embed(record):
    status = record.get("status", "pending")
    color = {
        "pending": discord.Color.orange(),
        "approved": discord.Color.green(),
        "rejected": discord.Color.red(),
    }.get(status, discord.Color.dark_grey())

    embed = discord.Embed(
        title="📋 Pemeriksaan Registrasi Driver",
        description=f"**Status:** {status_label(status)}",
        color=color,
    )
    embed.add_field(name="Nama Driver", value=record.get("name", "-"), inline=True)
    embed.add_field(name="Nomor Driver", value=f"#{record.get('number', '-')}", inline=True)
    embed.add_field(name="Mobil / Class", value=record.get("car", "-")[:1024], inline=False)
    embed.add_field(name="Discord", value=f"<@{record.get('user_id')}>", inline=True)

    attachments = record.get("attachments", [])
    if attachments:
        links = []
        if len(attachments) >= 1:
            links.append(f"[Foto Mobil]({attachments[0]})")
        if len(attachments) >= 2:
            links.append(f"[Foto SIM Mobil]({attachments[1]})")
        embed.add_field(name="Lampiran", value=" • ".join(links), inline=False)

    if record.get("reviewed_by"):
        embed.add_field(name="Diproses oleh", value=f"<@{record['reviewed_by']}>", inline=True)
    if record.get("rejection_note"):
        embed.add_field(name="Catatan penolakan", value=record["rejection_note"][:1024], inline=False)
    embed.set_footer(text="SPD Registration Bot • Tombol hanya dapat digunakan admin")
    return embed


class RegistrationApprovalView(discord.ui.View):
    """Persistent approval buttons: one registered view handles every review card."""

    def __init__(self):
        super().__init__(timeout=None)
        approve = discord.ui.Button(
            label="Accept",
            emoji="✅",
            style=discord.ButtonStyle.success,
            custom_id="spdreg:approve:v3",
        )
        reject = discord.ui.Button(
            label="Reject",
            emoji="❌",
            style=discord.ButtonStyle.danger,
            custom_id="spdreg:reject:v3",
        )
        approve.callback = self.approve_callback
        reject.callback = self.reject_callback
        self.add_item(approve)
        self.add_item(reject)

    async def _process(self, interaction: discord.Interaction, new_status: str):
        if not is_admin(interaction):
            await interaction.response.send_message(
                "Perintah persetujuan hanya dapat digunakan admin/server manager.",
                ephemeral=True,
            )
            return

        if interaction.message is None:
            await interaction.response.send_message("Kartu review tidak ditemukan.", ephemeral=True)
            return

        async with data_lock:
            thread_id, event_data, record = find_registration_by_review_message(interaction.message.id)
            if record is None:
                await interaction.response.send_message(
                    "Data pendaftaran tidak ditemukan. Jalankan /participant-refresh pada event tersebut.",
                    ephemeral=True,
                )
                return
            if record.get("status") != "pending":
                await interaction.response.send_message(
                    f"Registrasi ini sudah diproses: {status_label(record.get('status'))}.",
                    ephemeral=True,
                )
                return

            record["status"] = new_status
            record["reviewed_by"] = str(interaction.user.id)
            record["reviewed_at"] = utc_now()
            save_data()
            user_id = int(record["user_id"])
            driver_name = record["name"]
            event_name = event_data.get("thread_name", "event")

        await interaction.response.edit_message(embed=make_review_embed(record), view=None)
        try:
            await update_participant_list(int(thread_id))
        except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Gagal memperbarui daftar peserta setelah approval: {exc}")

        if new_status == "approved":
            dm_text = f"✅ Registrasi **{driver_name}** untuk **{event_name}** telah diterima oleh admin."
            confirmation = f"✅ **{driver_name}** berhasil diterima dan masuk ke daftar peserta."
        else:
            dm_text = f"❌ Registrasi **{driver_name}** untuk **{event_name}** ditolak oleh admin. Kamu dapat menghubungi admin event untuk informasi lebih lanjut."
            confirmation = f"❌ Registrasi **{driver_name}** ditolak. Nomor driver sudah dapat digunakan peserta lain."
        await safe_send_dm(user_id, dm_text)
        await interaction.followup.send(confirmation, ephemeral=True)

    async def approve_callback(self, interaction: discord.Interaction):
        await self._process(interaction, "approved")

    async def reject_callback(self, interaction: discord.Interaction):
        await self._process(interaction, "rejected")


async def send_review_card(source_message, record):
    view = RegistrationApprovalView()
    review_message = await source_message.reply(
        "⏳ **Registrasi diterima sistem dan menunggu pemeriksaan admin.**",
        embed=make_review_embed(record),
        view=view,
        mention_author=False,
    )
    async with data_lock:
        for event_data in data["events"].values():
            for stored in event_data.get("registrations", []):
                if str(stored.get("source_message_id")) == str(source_message.id):
                    stored["review_message_id"] = str(review_message.id)
                    save_data()
                    return review_message
    return review_message


async def update_participant_list(thread_id: int):
    event_key = str(thread_id)
    event_data = data["events"].get(event_key)
    if event_data is None:
        return

    channel = await get_participant_channel()
    approved = sorted(
        [item for item in event_data.get("registrations", []) if item.get("status") == "approved"],
        key=lambda item: item.get("created_at", ""),
    )

    blocks = []
    for index, record in enumerate(approved, 1):
        name = discord.utils.escape_markdown(record.get("name", "Unknown"))
        car = discord.utils.escape_markdown(record.get("car", "-"))
        block = (
            f"**{index:02}. {name}**\n"
            f"🚘 {car} | Driver No. `#{record.get('number', '-')}`\n"
            f"Discord: <@{record.get('user_id')}>"
        )
        current = "\n\n".join(blocks)
        candidate = f"{current}\n\n{block}" if blocks else block
        if len(candidate) > 3800:
            blocks.append(f"... dan {len(approved) - index + 1} peserta lainnya.")
            break
        blocks.append(block)

    description = "\n\n".join(blocks) if blocks else "Belum ada peserta yang disetujui admin."
    event_title = str(event_data.get("thread_name") or "Event Registration")
    event_state = "🟢 REGISTRATION OPEN" if event_data.get("is_open", True) else "🔒 REGISTRATION CLOSED"

    embed = discord.Embed(
        title=f"🏁 {event_title}"[:256],
        description=description,
        color=discord.Color.gold(),
    )
    embed.add_field(name="TOTAL APPROVED", value=str(len(approved)), inline=True)
    embed.add_field(name="REGISTRATION", value=event_state, inline=True)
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
        event_data["participant_message_id"] = str(participant_message.id)
        save_data()


async def refresh_pending_review_cards(thread_id: int):
    event_key = str(thread_id)
    event_data = data["events"].get(event_key)
    if not event_data:
        return 0

    thread = await bot.fetch_channel(thread_id)
    recreated = 0
    for record in event_data.get("registrations", []):
        if record.get("status") != "pending":
            continue
        review_id = record.get("review_message_id")
        if review_id:
            try:
                await thread.fetch_message(int(review_id))
                continue
            except (discord.NotFound, discord.HTTPException):
                pass
        try:
            source = await thread.fetch_message(int(record["source_message_id"]))
            await send_review_card(source, record)
            recreated += 1
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, KeyError) as exc:
            print(f"Tidak dapat membuat ulang review card: {exc}")
    return recreated


async def disable_review_card(thread_id: int, record):
    """Remove approval buttons from a review card after admin removes a participant."""
    review_id = record.get("review_message_id")
    if not review_id:
        return
    try:
        thread = await bot.fetch_channel(thread_id)
        review_message = await thread.fetch_message(int(review_id))
        await review_message.edit(embed=make_review_embed(record), view=None)
    except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError) as exc:
        print(f"Tidak dapat menonaktifkan kartu review: {exc}")


# ==========================================================
# REGISTRATION PROCESSING
# ==========================================================

async def notify(message, content):
    try:
        await message.reply(content, mention_author=False)
    except (discord.Forbidden, discord.HTTPException):
        print("Tidak dapat membalas pesan registrasi.")


async def process_registration(message, *, create_review=True, notify_user=True):
    if not isinstance(message.channel, discord.Thread):
        return "ignored"

    event_key = str(message.channel.id)
    event_data = data["events"].get(event_key)
    if event_data is None:
        return "inactive"

    if not event_data.get("is_open", True):
        if notify_user:
            await notify(message, "🔒 **Pendaftaran event ini sedang ditutup.** Hubungi admin jika kamu perlu bantuan.")
        return "closed"

    fields = parse_registration(message.content)
    errors = []
    for key, label in {"name": "Nama Driver", "car": "Mobil / Class", "number": "Nomor Driver"}.items():
        if not fields[key]:
            errors.append(f"Field **{label}** belum diisi.")

    number = fields["number"].strip().lstrip("#")
    if number and not number.isdigit():
        errors.append("Nomor driver harus berupa angka.")

    images = [attachment for attachment in message.attachments if is_image(attachment)]
    if len(images) < 2:
        errors.append("Wajib melampirkan dua gambar: foto mobil dan foto SIM mobil.")

    if errors:
        if notify_user:
            await notify(message, "❌ **Registrasi belum diterima.**\n\n" + "\n".join(errors))
        return "invalid"

    rejection = None
    record = None
    async with data_lock:
        event_data = data["events"].get(event_key)
        if event_data is None:
            return "inactive"

        if any(str(item.get("source_message_id")) == str(message.id) for item in event_data["registrations"]):
            return "duplicate_message"

        active_records = get_active_registrations(event_data)
        if any(str(item.get("user_id")) == str(message.author.id) for item in active_records):
            rejection = "Akun Discord kamu sudah memiliki pendaftaran aktif untuk event ini. Hubungi admin jika perlu mengubah data."
        elif any(str(item.get("number")) == number for item in active_records):
            rejection = f"Nomor driver **#{number}** sedang digunakan pada event ini. Silakan pilih nomor lain."
        else:
            record = {
                "source_message_id": str(message.id),
                "user_id": str(message.author.id),
                "tag": fields["tag"] or message.author.mention,
                "name": fields["name"],
                "car": fields["car"],
                "number": number,
                "created_at": message.created_at.isoformat(),
                "status": "pending",
                "review_message_id": None,
                "reviewed_by": None,
                "reviewed_at": None,
                "rejection_note": None,
                "attachments": [attachment.url for attachment in images[:2]],
            }
            event_data["registrations"].append(record)
            event_data["thread_name"] = message.channel.name
            save_data()

    if rejection:
        if notify_user:
            await notify(message, "❌ " + rejection)
        return "rejected"

    if create_review and record is not None:
        try:
            await send_review_card(message, record)
        except (discord.Forbidden, discord.HTTPException) as exc:
            print(f"Gagal membuat kartu review untuk pesan {message.id}: {exc}")

    if notify_user:
        try:
            await message.add_reaction("🕒")
        except discord.HTTPException:
            pass
        await notify(
            message,
            "✅ **Formulir berhasil diterima sistem.**\n"
            "Status pendaftaran: **MENUNGGU PERSETUJUAN ADMIN**.\n"
            "Peserta baru masuk daftar resmi setelah admin menekan tombol Accept.",
        )

    return "pending"


# ==========================================================
# SLASH COMMANDS
# ==========================================================

@tree.command(name="participant", description="Aktifkan daftar peserta dari thread registrasi.")
@app_commands.describe(thread_id="ID thread pada channel event registration (Copy Channel ID).")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def participant_command(interaction: discord.Interaction, thread_id: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        thread = await fetch_registration_thread(thread_id)
    except ValueError as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return
    except discord.NotFound:
        await interaction.followup.send("Thread tidak ditemukan. Periksa kembali ID-nya.", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.followup.send("Bot tidak memiliki akses untuk melihat thread tersebut.", ephemeral=True)
        return
    except (TypeError, PermissionError) as exc:
        await interaction.followup.send(str(exc), ephemeral=True)
        return

    event_key = str(thread.id)
    async with data_lock:
        event_data = data["events"].setdefault(
            event_key,
            {
                "thread_id": event_key,
                "thread_name": thread.name,
                "participant_message_id": None,
                "is_open": True,
                "registrations": [],
            },
        )
        event_data.setdefault("is_open", True)
        event_data["thread_name"] = thread.name
        save_data()

    imported = 0
    invalid = 0
    history_warning = None
    try:
        previous_messages = [
            old_message async for old_message in thread.history(
                limit=BACKFILL_MESSAGE_LIMIT,
                oldest_first=False,
            )
        ]
        for old_message in reversed(previous_messages):
            if old_message.author.bot or not looks_like_registration(old_message.content):
                continue
            result = await process_registration(old_message, create_review=True, notify_user=False)
            if result == "pending":
                imported += 1
            elif result == "invalid":
                invalid += 1
    except discord.Forbidden:
        history_warning = "Bot tidak dapat membaca riwayat thread. Periksa izin Read Message History dan akses ke thread."
    except discord.HTTPException as exc:
        history_warning = f"Riwayat thread tidak bisa dibaca sepenuhnya: {exc}"

    recreated = await refresh_pending_review_cards(thread.id)
    try:
        await update_participant_list(thread.id)
    except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
        await interaction.followup.send(
            f"Thread tersimpan, tetapi daftar peserta gagal dikirim. Periksa izin channel participant. Detail: {exc}",
            ephemeral=True,
        )
        return

    event_data = data["events"][event_key]
    pending_count = sum(1 for item in event_data["registrations"] if item.get("status") == "pending")
    approved_count = sum(1 for item in event_data["registrations"] if item.get("status") == "approved")
    response = (
        f"✅ Daftar **{thread.name}** berhasil diaktifkan/diperbarui.\n"
        f"Form lama yang masuk antrean approval: **{imported}**\n"
        f"Kartu review yang dibuat ulang: **{recreated}**\n"
        f"Menunggu approval: **{pending_count}**\n"
        f"Peserta disetujui: **{approved_count}**\n"
        f"Status pendaftaran: **{'OPEN' if event_data.get('is_open', True) else 'CLOSED'}**"
    )
    if invalid:
        response += f"\nForm tidak lengkap yang dilewati: **{invalid}**"
    if history_warning:
        response += f"\n\n⚠️ {history_warning}"
    await interaction.followup.send(response, ephemeral=True)


@tree.command(name="registration-close", description="Tutup pendaftaran untuk satu thread event.")
@app_commands.describe(thread_id="ID thread event yang ingin ditutup.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def registration_close(interaction: discord.Interaction, thread_id: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    event_data = data["events"].get(thread_id)
    if event_data is None:
        await interaction.followup.send("Event belum diaktifkan. Jalankan /participant terlebih dahulu.", ephemeral=True)
        return
    async with data_lock:
        event_data["is_open"] = False
        save_data()
    await update_participant_list(int(thread_id))
    await interaction.followup.send(
        f"🔒 Pendaftaran **{event_data.get('thread_name', 'event')}** sudah ditutup. Form baru tidak akan diterima.",
        ephemeral=True,
    )


@tree.command(name="registration-open", description="Buka kembali pendaftaran untuk satu thread event.")
@app_commands.describe(thread_id="ID thread event yang ingin dibuka kembali.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def registration_open(interaction: discord.Interaction, thread_id: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    event_data = data["events"].get(thread_id)
    if event_data is None:
        await interaction.followup.send("Event belum diaktifkan. Jalankan /participant terlebih dahulu.", ephemeral=True)
        return
    async with data_lock:
        event_data["is_open"] = True
        save_data()
    await update_participant_list(int(thread_id))
    await interaction.followup.send(
        f"🟢 Pendaftaran **{event_data.get('thread_name', 'event')}** sudah dibuka kembali.",
        ephemeral=True,
    )


@tree.command(name="participant-refresh", description="Segarkan daftar peserta dan kartu approval event.")
@app_commands.describe(thread_id="ID thread event yang sudah diaktifkan.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def participant_refresh(interaction: discord.Interaction, thread_id: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    event_data = data["events"].get(thread_id)
    if event_data is None:
        await interaction.followup.send("Event belum diaktifkan. Jalankan /participant terlebih dahulu.", ephemeral=True)
        return
    try:
        thread = await fetch_registration_thread(thread_id)
        event_data["thread_name"] = thread.name
        save_data()
        recreated = await refresh_pending_review_cards(thread.id)
        await update_participant_list(thread.id)
        await interaction.followup.send(
            f"✅ Daftar **{thread.name}** diperbarui. Kartu approval dibuat ulang: **{recreated}**.",
            ephemeral=True,
        )
    except (discord.Forbidden, discord.NotFound, discord.HTTPException, TypeError, PermissionError) as exc:
        await interaction.followup.send(f"Gagal memperbarui event: {exc}", ephemeral=True)


@tree.command(name="participant-remove", description="Keluarkan peserta dari daftar resmi event.")
@app_commands.describe(thread_id="ID thread event.", driver_number="Nomor driver yang akan dikeluarkan, tanpa tanda #.")
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def participant_remove(interaction: discord.Interaction, thread_id: str, driver_number: str):
    await interaction.response.defer(ephemeral=True, thinking=True)
    event_data = data["events"].get(thread_id)
    if event_data is None:
        await interaction.followup.send("Event tidak ditemukan. Aktifkan dengan /participant.", ephemeral=True)
        return
    record = find_registration_by_number(event_data, driver_number)
    if record is None:
        await interaction.followup.send("Peserta aktif dengan nomor tersebut tidak ditemukan.", ephemeral=True)
        return
    async with data_lock:
        record["status"] = "removed"
        record["reviewed_by"] = str(interaction.user.id)
        record["reviewed_at"] = utc_now()
        save_data()
    await disable_review_card(int(thread_id), record)
    await update_participant_list(int(thread_id))
    await interaction.followup.send(
        f"✅ Driver **{record['name']}** (#{record['number']}) dikeluarkan dari daftar event. Data riwayat tetap disimpan.",
        ephemeral=True,
    )


@tree.command(name="participant-edit", description="Ubah data peserta pada satu event.")
@app_commands.describe(
    thread_id="ID thread event.",
    driver_number="Nomor driver saat ini.",
    new_name="Nama driver baru (opsional).",
    new_car="Mobil/class baru (opsional).",
    new_number="Nomor driver baru (opsional).",
)
@app_commands.guild_only()
@app_commands.checks.has_permissions(manage_guild=True)
async def participant_edit(
    interaction: discord.Interaction,
    thread_id: str,
    driver_number: str,
    new_name: Optional[str] = None,
    new_car: Optional[str] = None,
    new_number: Optional[str] = None,
):
    await interaction.response.defer(ephemeral=True, thinking=True)
    event_data = data["events"].get(thread_id)
    if event_data is None:
        await interaction.followup.send("Event tidak ditemukan. Aktifkan dengan /participant.", ephemeral=True)
        return
    if not any([new_name, new_car, new_number]):
        await interaction.followup.send("Isi minimal satu perubahan: new_name, new_car, atau new_number.", ephemeral=True)
        return
    record = find_registration_by_number(event_data, driver_number)
    if record is None:
        await interaction.followup.send("Peserta aktif dengan nomor tersebut tidak ditemukan.", ephemeral=True)
        return
    if new_number is not None:
        new_number = new_number.strip().lstrip("#")
        if not new_number.isdigit():
            await interaction.followup.send("Nomor baru harus berupa angka.", ephemeral=True)
            return
        if any(
            other is not record and str(other.get("number")) == new_number
            and other.get("status") in {"pending", "approved"}
            for other in event_data["registrations"]
        ):
            await interaction.followup.send(f"Nomor #{new_number} sudah dipakai pada event ini.", ephemeral=True)
            return

    async with data_lock:
        if new_name is not None:
            record["name"] = new_name.strip()[:100]
        if new_car is not None:
            record["car"] = new_car.strip()[:200]
        if new_number is not None:
            record["number"] = new_number
        record["last_edited_by"] = str(interaction.user.id)
        record["last_edited_at"] = utc_now()
        save_data()

    await update_participant_list(int(thread_id))
    if record.get("status") == "pending" and record.get("review_message_id"):
        try:
            thread = await bot.fetch_channel(int(thread_id))
            review_message = await thread.fetch_message(int(record["review_message_id"]))
            await review_message.edit(embed=make_review_embed(record), view=RegistrationApprovalView())
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass

    await interaction.followup.send(
        f"✅ Data **{record['name']}** berhasil diperbarui. Nomor saat ini: **#{record['number']}**.",
        ephemeral=True,
    )


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        message = "Perintah ini hanya dapat digunakan admin/server manager."
    elif isinstance(error, app_commands.CommandOnCooldown):
        message = "Perintah sedang cooldown. Coba beberapa saat lagi."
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
# AUTOMATIC EVENT HANDLERS
# ==========================================================

@bot.event
async def on_message(message):
    if message.author.bot or not isinstance(message.channel, discord.Thread):
        return
    event_key = str(message.channel.id)
    if event_key not in data["events"] or not looks_like_registration(message.content):
        return
    await process_registration(message)


@bot.event
async def on_raw_message_delete(payload):
    event_key = str(payload.channel_id)
    message_key = str(payload.message_id)
    event_data = data["events"].get(event_key)
    if event_data is None:
        return

    changed = False
    async with data_lock:
        for record in event_data.get("registrations", []):
            if str(record.get("source_message_id")) == message_key and record.get("status") in {"pending", "approved"}:
                record["status"] = "deleted"
                record["reviewed_at"] = utc_now()
                changed = True
                break
        if changed:
            save_data()

    if changed:
        try:
            await update_participant_list(int(event_key))
        except (discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Gagal memperbarui daftar setelah pesan dihapus: {exc}")


@bot.event
async def on_raw_thread_update(payload):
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
# STARTUP + SLASH COMMAND SYNC
# ==========================================================

@bot.event
async def on_ready():
    global commands_synced, persistent_views_registered
    print(f"Bot online: {bot.user} (ID: {bot.user.id})")

    if not persistent_views_registered:
        bot.add_view(RegistrationApprovalView())
        persistent_views_registered = True
        print("Persistent approval buttons registered.")

    if not commands_synced:
        try:
            if GUILD_ID:
                guild = discord.Object(id=GUILD_ID)
                tree.copy_global_to(guild=guild)
                synced = await tree.sync(guild=guild)
                print(f"Slash commands tersinkron untuk server {GUILD_ID}: {len(synced)} command.")
            else:
                synced = await tree.sync()
                print(f"Global slash commands tersinkron: {len(synced)} command.")
            commands_synced = True
        except discord.HTTPException as exc:
            print(f"Gagal sinkronisasi slash commands: {exc}")

    # Refresh event participant posts and restore any pending review cards.
    for event_key, event_data in list(data["events"].items()):
        try:
            thread = await bot.fetch_channel(int(event_key))
            if isinstance(thread, discord.Thread) and event_data.get("thread_name") != thread.name:
                event_data["thread_name"] = thread.name
                save_data()
            await refresh_pending_review_cards(int(event_key))
            await update_participant_list(int(event_key))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException, TypeError) as exc:
            print(f"Tidak dapat memulihkan daftar untuk thread {event_key}: {exc}")


bot.run(TOKEN)
