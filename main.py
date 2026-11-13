import asyncio
import datetime
import json
import os
import re
import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands, tasks

# Bezpečné načtení tokenu z prostředí hostingu
TOKEN = os.getenv("TOKEN")

if not TOKEN:
    print("CRITICAL ERROR: No TOKEN found in environment variables!")
    exit(1)

# Channel IDs specified by configuration
STATUS_CHANNEL_ID = 1561357393370153062  # current-raid-status
ANNOUNCEMENT_CHANNEL_ID = 1561357393370153065  # raid annc
LOG_CHANNEL_ID = 1561357393370153065  # Log channel for archived raid summaries
STAFF_CHANNEL_ID = 1561414296100016278  # Staff channel for watchlist & alt alerts
RAID_LINES_CHANNEL_ID = 1561357393370153067  # Raid lines channel

# Role IDs
WATCHLIST_PING_ROLE_ID = 1482785026604269866
VERIFIED_ROLE_ID = 1561357391574868055  # Verified role ID required for announcements / DMs
BOT_OWNER_ID = 1482785026604269866     # Your personal Discord User ID for monthly backups

# Line Check / Queue Channel IDs
LINE_LIST_CHANNEL_ID = 1562111061551878215  # Channel where the 1-100 list Embed is posted
LINE_INPUT_CHANNEL_ID = 1561357393370153067  # Channel where users type q(number) or line(number)

# Direct Channel Links
SERVER_ANNOUNCEMENT_LINK = "https://discord.com/channels/1561357391574868051/1561357393370153065"
LINE_LIST_LINK = "https://discord.com/channels/1561357391574868051/1562111061551878215"
LINE_INPUT_LINK = "https://discord.com/channels/1561357391574868051/1561357393370153067"

# Path targeting local JSON storage
DATA_FILE = "bot_data.json"

# Banner URL for Raid Embeds (Set URL string or None)
RAID_BANNER_URL = None

# Global states
active_raids = {}
notification_subscribers = set()
user_xp = {}
user_joined_counts = {}
user_streaks = {}  # user_id -> int
host_counts = {}
watchlist = {}  # roblox_username -> {"user_id": int, "last_status": str, "last_spotted": str}
loa_records = {}  # user_id -> {"reason": str, "start": str}
verified_users = {}  # discord_user_id -> {"roblox_name": str, "roblox_id": int}
total_raids_history = 0
announcement_message_ids = {}  # guild_id -> message object
last_raid_timestamp = {}  # guild_id -> datetime

# Tracing pending data deletions (user_id -> asyncio.Task)
pending_deletions = {}

# Task tracking for 3-hour raid pings (guild_id -> asyncio.Task)
raid_reminder_tasks = {}

# Line Check Global State
active_line_check = {
    "active": False,
    "message_id": None,
    "lines": {}  # line_number (int 1-100) -> user_id (int)
}


def load_data():
    global notification_subscribers, user_xp, user_joined_counts, user_streaks, total_raids_history, host_counts, watchlist, loa_records, verified_users
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r") as f:
                content = f.read().strip()
                if not content:
                    return
                data = json.loads(content)
                notification_subscribers = set(int(uid) for uid in data.get("subscribers", []))
                user_xp = {int(k): v for k, v in data.get("user_xp", {}).items()}
                user_joined_counts = {int(k): v for k, v in data.get("user_joined_counts", {}).items()}
                user_streaks = {int(k): v for k, v in data.get("user_streaks", {}).items()}
                total_raids_history = data.get("total_raids_history", 0)
                host_counts = {int(k): v for k, v in data.get("host_counts", {}).items()}
                watchlist = data.get("watchlist", {})
                loa_records = {int(k): v for k, v in data.get("loa_records", {}).items()}
                verified_users = {int(k): v for k, v in data.get("verified_users", {}).items()}
                print("✅ Successfully loaded persistent bot data!")
        except Exception as e:
            print(f"Notice: Could not load data file due to: {e}")


def save_data():
    try:
        data = {
            "subscribers": list(notification_subscribers),
            "user_xp": user_xp,
            "user_joined_counts": user_joined_counts,
            "user_streaks": user_streaks,
            "total_raids_history": total_raids_history,
            "host_counts": host_counts,
            "watchlist": watchlist,
            "loa_records": loa_records,
            "verified_users": verified_users
        }
        with open(DATA_FILE, "w") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print(f"Error saving data: {e}")


# Load stored history on startup
load_data()


def reindex_line_gaps():
    """Posune všechny hráče dopředu, pokud v linii vznikne mezera."""
    if not active_line_check["lines"]:
        return
    sorted_positions = sorted(active_line_check["lines"].items(), key=lambda x: x[0])
    new_lines = {}
    for index, (_, uid) in enumerate(sorted_positions, start=1):
        new_lines[index] = uid
    active_line_check["lines"] = new_lines


async def get_user_avatar_url(session: aiohttp.ClientSession, user_id: int) -> str | None:
    """Fetches official Roblox user headshot thumbnail."""
    url = f"https://thumbnails.roblox.com/v1/users/avatar-headshot?userIds={user_id}&size=150x150&format=Png&isCircular=false"
    try:
        async with session.get(url, timeout=5) as resp:
            if resp.status == 200:
                data = await resp.json()
                data_list = data.get("data", [])
                if data_list:
                    return data_list[0].get("imageUrl")
    except Exception:
        pass
    return None


async def scan_public_servers_for_player(session: aiohttp.ClientSession, place_id: int, user_id: int) -> str | None:
    """Public server scanner fallback if user's privacy settings hide Job ID."""
    cursor = ""
    for _ in range(5):
        url = f"https://games.roblox.com/v1/games/{place_id}/servers/Public?limit=100&cursor={cursor}"
        try:
            async with session.get(url, timeout=5) as resp:
                if resp.status != 200:
                    break
                data = await resp.json()
                servers = data.get("data", [])
                for server in servers:
                    player_ids = server.get("playerIds", [])
                    if user_id in player_ids:
                        return server.get("id")
                cursor = data.get("nextPageCursor")
                if not cursor:
                    break
        except Exception:
            break
    return None


def get_active_raid():
    """Helper to fetch the current active raid regardless of guild context (handles DMs too)."""
    for g_id, raid_data in active_raids.items():
        if raid_data and raid_data.get("active"):
            return g_id, raid_data
    return None, None


def build_raid_embed(raid_data: dict) -> discord.Embed:
    start_time_unix = int(raid_data["start_time"].timestamp())
    
    responders = raid_data["responders"]
    if isinstance(responders, dict):
        responders = list(responders.keys())

    total_count = len(responders)

    if responders:
        members_mentions = " ".join([f"<@{uid}>" for uid in responders])
    else:
        members_mentions = "*No one joined yet*"

    embed = discord.Embed(
        title=f"⚔️ RAID — {raid_data['target'].upper()}",
        description=(
            f"👑 **Host:** <@{raid_data['host'].id}>\n"
            f"🎯 **Target:** {raid_data['target']}\n"
            f"🔗 **Private server:** {raid_data['server_link']}\n"
            f"⏰ **When:** <t:{start_time_unix}:R>\n\n"
            f"Click “**⚔️ Join raid**” to join the server directly!\n"
            f"⚠️ *Use the 'Line' button ONLY at the very start. Otherwise, use <#{RAID_LINES_CHANNEL_ID}>.*\n\n"
            f"✅ **Joining ({total_count})**\n"
            f"{members_mentions}"
        ),
        color=discord.Color.red(),
    )

    if RAID_BANNER_URL and RAID_BANNER_URL.startswith("http"):
        embed.set_image(url=RAID_BANNER_URL)

    embed.set_footer(text=f"Raid Department • Raid #{raid_data['raid_id']}")
    return embed


def build_line_check_embed() -> discord.Embed:
    total_filled = len(active_line_check["lines"])
    
    col1 = []
    for line_num in range(1, 51):
        uid = active_line_check["lines"].get(line_num)
        user_str = f"<@{uid}>" if uid else "*Empty*"
        col1.append(f"`#{line_num:02d}` {user_str}")

    col2 = []
    for line_num in range(51, 101):
        uid = active_line_check["lines"].get(line_num)
        user_str = f"<@{uid}>" if uid else "*Empty*"
        col2.append(f"`#{line_num:02d}` {user_str}")

    embed = discord.Embed(
        title="📋 CLAN RAID LINEUP CHECK",
        description=(
            f"### 📍 Queue Management (1–100)\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👀 **[View Lineup Channel]({LINE_LIST_LINK})**\n"
            f"✍️ **[Claim Line Spot]({LINE_INPUT_LINK})**\n\n"
            f"**How to claim a spot:**\n"
            f"Type `q(number)` or `line (number)` in <#{LINE_INPUT_CHANNEL_ID}> (e.g., `q12` or `line 5`).\n"
            f"Type `/removeoffline` if you need to step out.\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
        ),
        color=discord.Color.gold() if active_line_check["active"] else discord.Color.dark_gray()
    )

    embed.add_field(name="────────── Lines 1–50 ──────────", value="\n".join(col1), inline=True)
    embed.add_field(name="────────── Lines 51–100 ──────────", value="\n".join(col2), inline=True)

    status_str = "🟢 **OPEN & ACTIVE**" if active_line_check["active"] else "⏹️ **CLOSED**"
    embed.set_footer(text=f"Total Claimed: {total_filled}/100 • Queue Status: {status_str}")
    return embed


async def raid_three_hour_reminder(guild: discord.Guild, raid_id: int):
    try:
        while True:
            await asyncio.sleep(10800)
            raid_data = active_raids.get(guild.id)
            if not raid_data or not raid_data.get("active") or raid_data.get("raid_id") != raid_id:
                break
            announcement_channel = guild.get_channel(ANNOUNCEMENT_CHANNEL_ID)
            if announcement_channel:
                await announcement_channel.send(
                    content="@everyone 🚨 **The raid is still On-going anyone available join if you got time**",
                    allowed_mentions=discord.AllowedMentions(everyone=True)
                )
    except asyncio.CancelledError:
        pass


async def update_raid_timer(guild: discord.Guild, message: discord.Message, raid_id: int):
    while True:
        await asyncio.sleep(15)
        raid_data = active_raids.get(guild.id)
        if not raid_data or not raid_data.get("active") or raid_data.get("raid_id") != raid_id:
            break
        try:
            embed = build_raid_embed(raid_data)
            await message.edit(embed=embed)
        except Exception:
            break


async def update_status_channels(guild: discord.Guild, active: bool, raid_data=None):
    status_channel = guild.get_channel(STATUS_CHANNEL_ID)
    if status_channel:
        try:
            async for msg in status_channel.history(limit=5):
                if msg.author == guild.me:
                    await msg.delete()
            
            if active and raid_data:
                status_embed = discord.Embed(
                    title="🚨 RAID STATUS: ONGOING",
                    description=(
                        f"Operation **{raid_data['operation_name']}** is active against **{raid_data['target']}**!\n\n"
                        f"👉 **Announcements Channel:** <#{ANNOUNCEMENT_CHANNEL_ID}>\n"
                        f"🌐 **Roblox Server Link:** [Click Here to Join]({raid_data['server_link']})"
                    ),
                    color=discord.Color.green()
                )
                if raid_data.get("voice_channel_id"):
                    status_embed.add_field(name="🔊 VOICE LOBBY:", value=f"<#{raid_data['voice_channel_id']}>", inline=False)
                status_embed.add_field(name="🌐 JOIN SERVER:", value=f"[**CLICK HERE TO JOIN**]({raid_data['server_link']})", inline=False)
                view = RaidButtons(server_url=raid_data["server_link"])
                await status_channel.send(
                    content=f"@everyone 🚨 Active raid ongoing! Check <#{ANNOUNCEMENT_CHANNEL_ID}> or join below:", 
                    embed=status_embed, 
                    view=view,
                    allowed_mentions=discord.AllowedMentions(everyone=True)
                )
            else:
                status_embed = discord.Embed(
                    title="🟢 RAID STATUS: NO RAIDS ONGOING",
                    description="There are currently no active raids running. Stand by for orders.",
                    color=discord.Color.dark_gray()
                )
                await status_channel.send(embed=status_embed)

            if active_line_check["active"]:
                line_guide_embed = discord.Embed(
                    title="📋 LINE CHECK IS CURRENTLY OPEN!",
                    description=(
                        f"**1️⃣ View Lineup:** [Raid list]({LINE_LIST_LINK})\n"
                        f"**2️⃣ Claim Line:** [Raid lines]({LINE_INPUT_LINK})\n\n"
                        f"**How to type:** Simply send `q(number)` or `line (number)` in [Raid lines]({LINE_INPUT_LINK}) to claim your spot!\n"
                        f"**To leave the line:** Use `/removeoffline` to remove yourself if you have to go."
                    ),
                    color=discord.Color.gold()
                )
                await status_channel.send(embed=line_guide_embed)

        except Exception as e:
            print(f"Could not update status channel: {e}")


async def finalize_raid_conclusion(guild: discord.Guild, mvp_list: list[discord.Member | discord.User] = None) -> discord.Embed | None:
    """Shared cleanup, XP/streak distribution, and summary generation when ending a raid."""
    guild_id = guild.id
    raid_data = active_raids.get(guild_id)

    if not raid_data or not raid_data.get("active"):
        return None

    raid_data["active"] = False

    if guild_id in raid_reminder_tasks:
        raid_reminder_tasks[guild_id].cancel()
        del raid_reminder_tasks[guild_id]

    now = datetime.datetime.now(datetime.timezone.utc)
    elapsed = now - raid_data["start_time"]
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    duration_str = f"{mins}m {secs}s"

    voice_chan_id = raid_data.get("voice_channel_id")
    if voice_chan_id:
        v_chan = guild.get_channel(voice_chan_id)
        if v_chan:
            for member in v_chan.members:
                if not member.bot and member.id not in raid_data["responders"]:
                    raid_data["responders"].append(member.id)
                    user_joined_counts[member.id] = user_joined_counts.get(member.id, 0) + 1

    if active_line_check["active"]:
        active_line_check["active"] = False
        list_channel = guild.get_channel(LINE_LIST_CHANNEL_ID)
        if list_channel and active_line_check["message_id"]:
            try:
                old_l_msg = await list_channel.fetch_message(active_line_check["message_id"])
                await old_l_msg.delete()
                active_line_check["message_id"] = None
            except Exception as e:
                print(f"Could not auto-delete line check on raid end: {e}")

    if voice_chan_id:
        v_chan = guild.get_channel(voice_chan_id)
        if v_chan:
            try:
                await v_chan.delete(reason="Raid Concluded")
            except Exception as e:
                print(f"Could not delete temp voice channel: {e}")

    ann_msg = announcement_message_ids.get(guild_id)
    if ann_msg:
        try:
            embed = build_raid_embed(raid_data)
            embed.color = discord.Color.dark_gray()
            embed.title = "⏹️ RAID HAS ENDED"
            await ann_msg.edit(content="⏹️ **RAID HAS ENDED**", embed=embed, view=None)
        except Exception:
            pass

    try:
        await update_status_channels(guild, active=False)
    except Exception as e:
        print(f"Error updating status channels: {e}")

    responders = raid_data["responders"]
    if isinstance(responders, dict):
        responders_list = list(responders.keys())
    else:
        responders_list = list(responders)

    xp_awarded_base = 100
    host_bonus = 150
    mvp_bonus = 150

    for uid in responders_list:
        if uid not in loa_records:
            current_streak = user_streaks.get(uid, 0) + 1
            user_streaks[uid] = current_streak
        else:
            current_streak = user_streaks.get(uid, 0)

        streak_multiplier = min(1.0 + (current_streak * 0.1), 2.0)
        final_xp = int(xp_awarded_base * streak_multiplier)
        user_xp[uid] = user_xp.get(uid, 0) + final_xp

    host_id = raid_data["host"].id
    user_xp[host_id] = user_xp.get(host_id, 0) + host_bonus

    valid_mvps = [m for m in (mvp_list or []) if not m.bot]
    for m in valid_mvps:
        user_xp[m.id] = user_xp.get(m.id, 0) + mvp_bonus

    save_data()

    embed = discord.Embed(
        title="🏁 RAID CONCLUDED — SUMMARY",
        description=f"Operation **{raid_data['operation_name']}** has ended.\n*(Includes auto-scanned voice attendance)*",
        color=discord.Color.gold(),
    )
    embed.add_field(name="⏱ Total Duration:", value=duration_str, inline=True)
    embed.add_field(name="👥 Total Participants:", value=str(len(responders_list)), inline=True)
    embed.add_field(name="👑 Host Bonus:", value=f"<@{host_id}> (+{host_bonus} XP)", inline=True)

    if valid_mvps:
        mvp_mentions = ", ".join([f"<@{m.id}>" for m in valid_mvps])
        embed.add_field(name=f"🌟 Raid MVPs (+{mvp_bonus} XP each):", value=mvp_mentions, inline=False)

    return embed


class MVPUserSelect(ui.UserSelect):
    def __init__(self):
        super().__init__(
            placeholder="Select up to 5 MVPs (or submit with none selected)...",
            min_values=0,
            max_values=5,
            row=0
        )

    async def callback(self, interaction: discord.Interaction):
        self.view.selected_mvps = list(self.values)
        names = ", ".join([m.display_name for m in self.values]) if self.values else "None"
        await interaction.response.edit_message(
            content=f"🌟 **Selected MVPs ({len(self.values)}/5):** {names}\nClick **Confirm & End Raid** below to finalize and award XP."
        )


class ConfirmEndRaidButton(ui.Button):
    def __init__(self):
        super().__init__(label="Confirm & End Raid", emoji="🏁", style=discord.ButtonStyle.danger, row=1)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        if not guild:
            await interaction.followup.send("❌ Could not resolve server context.", ephemeral=True)
            return

        raid_data = active_raids.get(guild.id)
        if not raid_data or not raid_data.get("active"):
            await interaction.edit_original_response(content="❌ This raid has already ended.", view=None)
            return

        summary_embed = await finalize_raid_conclusion(guild, mvp_list=self.view.selected_mvps)
        await interaction.edit_original_response(content="✅ **Raid ended and XP awarded!**", view=None)

        if self.view.prompt_message:
            try:
                await self.view.prompt_message.delete()
            except Exception:
                pass

        if summary_embed:
            ann_channel = guild.get_channel(ANNOUNCEMENT_CHANNEL_ID)
            if ann_channel:
                await ann_channel.send(embed=summary_embed)


class EphemeralMVPSelectorView(ui.View):
    def __init__(self, prompt_message: discord.Message = None):
        super().__init__(timeout=300)
        self.selected_mvps = []
        self.prompt_message = prompt_message
        self.add_item(MVPUserSelect())
        self.add_item(ConfirmEndRaidButton())


class MassLeaveLaunchButton(ui.Button):
    def __init__(self, trigger_author_id: int):
        super().__init__(label="Select MVPs & End Raid", emoji="🌟", style=discord.ButtonStyle.primary)
        self.trigger_author_id = trigger_author_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.trigger_author_id and not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only the person who triggered Mass Leave or an Admin can select MVPs.", ephemeral=True)
            return

        raid_data = active_raids.get(interaction.guild_id)
        if not raid_data or not raid_data.get("active"):
            await interaction.response.send_message("❌ There is no active raid right now.", ephemeral=True)
            return

        view = EphemeralMVPSelectorView(prompt_message=interaction.message)
        await interaction.response.send_message(
            content="🌟 **Select up to 5 MVPs** from the dropdown below to grant them **+150 extra XP**, then click **Confirm & End Raid**:",
            view=view,
            ephemeral=True
        )


class MassLeaveTriggerView(ui.View):
    def __init__(self, trigger_author_id: int):
        super().__init__(timeout=600)
        self.add_item(MassLeaveLaunchButton(trigger_author_id))


class UpdateLinkModal(ui.Modal, title="Update Raid Private Server Link"):
    link_input = ui.TextInput(
        label="New Private Server Link",
        placeholder="Paste new Roblox server link here...",
        style=discord.TextStyle.short,
        required=True
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        raid_data = active_raids.get(guild_id)

        if not raid_data or not raid_data.get("active"):
            await interaction.followup.send("❌ There is no active raid running right now.", ephemeral=True)
            return

        new_link = self.link_input.value.strip()
        if not (new_link.startswith("http://") or new_link.startswith("https://") or new_link.startswith("roblox://") or new_link.startswith("roqol://")):
            new_link = "https://" + new_link

        raid_data["server_link"] = new_link

        ann_channel = interaction.guild.get_channel(ANNOUNCEMENT_CHANNEL_ID)
        msg_id = raid_data.get("message_id")
        if ann_channel and msg_id:
            try:
                msg = await ann_channel.fetch_message(msg_id)
                embed = build_raid_embed(raid_data)
                view = RaidButtons(server_url=new_link)
                await msg.edit(embed=embed, view=view)
            except Exception as e:
                print(f"Failed to edit announcement message with new link: {e}")

        await update_status_channels(interaction.guild, active=True, raid_data=raid_data)
        await interaction.followup.send(f"✅ Raid server link successfully updated to:\n`{new_link}`", ephemeral=True)


class UpdateLinkButton(ui.Button):
    def __init__(self):
        super().__init__(label="🔄 Update Link", style=discord.ButtonStyle.secondary, row=0)

    async def callback(self, interaction: discord.Interaction):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message("❌ Only administrators can update the raid link.", ephemeral=True)
            return
        await interaction.response.send_modal(UpdateLinkModal())


class DMAnnouncementView(ui.View):
    def __init__(self, jump_url: str):
        super().__init__(timeout=None)
        self.add_item(ui.Button(label="View Server", url=jump_url, emoji="🔗", style=discord.ButtonStyle.link))


class DMAnnouncementModal(ui.Modal, title="Send Direct DM Announcement"):
    title_input = ui.TextInput(
        label="Announcement Header",
        placeholder="e.g., CLAN ANNOUNCEMENT / IMPORTANT UPDATE",
        default="📢 CLAN ANNOUNCEMENT",
        max_length=100,
        required=True
    )
    body_input = ui.TextInput(
        label="Message Content (Supports multi-line)",
        style=discord.TextStyle.paragraph,
        placeholder="Write your announcement message here...\nPress Enter for new lines.",
        max_length=3500,
        required=True
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)

        verified_role = interaction.guild.get_role(VERIFIED_ROLE_ID)
        if not verified_role:
            await interaction.followup.send("❌ Verified role not found on this server.", ephemeral=True)
            return

        verified_members = [m for m in verified_role.members if not m.bot]
        total_targets = len(verified_members)

        if total_targets == 0:
            await interaction.followup.send("❌ No non-bot members found with the Verified role.", ephemeral=True)
            return

        embed = discord.Embed(
            title=self.title_input.value.strip(),
            description=self.body_input.value.strip(),
            color=discord.Color.gold(),
            timestamp=datetime.datetime.now(datetime.timezone.utc)
        )
        if interaction.guild.icon:
            embed.set_thumbnail(url=interaction.guild.icon.url)
        embed.set_footer(
            text=f"Sent by {interaction.user.display_name} • {interaction.guild.name}",
            icon_url=interaction.user.display_avatar.url if interaction.user.display_avatar else None
        )

        view = DMAnnouncementView(jump_url=SERVER_ANNOUNCEMENT_LINK)

        success_count = 0
        fail_count = 0

        progress_msg = await interaction.followup.send(
            f"⏳ **Sending DMs...** `0/{total_targets}` processed (0% complete)",
            ephemeral=True
        )

        for idx, member in enumerate(verified_members, start=1):
            try:
                await member.send(embed=embed, view=view)
                success_count += 1
            except Exception:
                fail_count += 1

            if idx % 10 == 0 or idx == total_targets:
                percent = int((idx / total_targets) * 100)
                filled_blocks = int(percent / 10)
                bar = "█" * filled_blocks + "░" * (10 - filled_blocks)
                try:
                    await progress_msg.edit(
                        content=f"⏳ **Sending DMs...** `[{bar}]` `{idx}/{total_targets}` ({percent}%)\n✅ Delivered: `{success_count}` | ❌ Failed/Closed: `{fail_count}`"
                    )
                except Exception:
                    pass

            await asyncio.sleep(0.5)

        await progress_msg.edit(
            content=(
                f"✅ **DM Broadcast Complete!** `[██████████]` 100%\n"
                f"📨 **Delivered:** `{success_count}` Verified members\n"
                f"⚠️ **Skipped / DMs Closed:** `{fail_count}`"
            )
        )


class LineModal(ui.Modal, title="Claim Line Number (Start Only)"):
    line_number_input = ui.TextInput(
        label="Line Number (1–100)",
        placeholder="Enter a number from 1 to 100...",
        min_length=1,
        max_length=3,
        required=True
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        
        if not active_line_check["active"]:
            await interaction.followup.send("❌ There is no active line check right now.", ephemeral=True)
            return

        try:
            line_num = int(self.line_number_input.value.strip())
        except ValueError:
            await interaction.followup.send("❌ Please enter a valid number between 1 and 100.", ephemeral=True)
            return

        if not (1 <= line_num <= 100):
            await interaction.followup.send("❌ Line number must be between 1 and 100.", ephemeral=True)
            return

        author_id = interaction.user.id

        previous_spots = [line for line, uid in active_line_check["lines"].items() if uid == author_id]
        for spot in previous_spots:
            del active_line_check["lines"][spot]

        active_line_check["lines"][line_num] = author_id

        list_channel = interaction.client.get_channel(LINE_LIST_CHANNEL_ID)
        if list_channel and active_line_check["message_id"]:
            try:
                msg = await list_channel.fetch_message(active_line_check["message_id"])
                embed = build_line_check_embed()
                await msg.edit(embed=embed)
            except Exception as e:
                print(f"Error updating line list embed from button: {e}")

        await interaction.followup.send(f"✅ Successfully claimed line `#{line_num}`!", ephemeral=True)


class SimpleJoinButton(ui.Button):
    def __init__(self):
        super().__init__(label="I'm joining", emoji="✅", style=discord.ButtonStyle.success, row=0)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        
        guild_id = interaction.guild_id
        raid_data = None
        
        if guild_id and guild_id in active_raids:
            raid_data = active_raids[guild_id]
        else:
            _, raid_data = get_active_raid()

        if not raid_data or not raid_data.get("active"):
            await interaction.followup.send("There is no active raid right now.", ephemeral=True)
            return

        user_id = interaction.user.id

        if isinstance(raid_data["responders"], dict):
            raid_data["responders"] = list(raid_data["responders"].keys())

        if user_id in raid_data["responders"]:
            raid_data["responders"].remove(user_id)
            msg = "You left the raid roster."
        else:
            raid_data["responders"].append(user_id)
            user_joined_counts[user_id] = user_joined_counts.get(user_id, 0) + 1
            save_data()
            msg = "✅ You joined the raid!"

        embed = build_raid_embed(raid_data)
        try:
            await interaction.message.edit(embed=embed)
        except Exception:
            pass
        await interaction.followup.send(msg, ephemeral=True)


class LineButton(ui.Button):
    def __init__(self):
        super().__init__(label="Line", emoji="🔢", style=discord.ButtonStyle.secondary, row=0)

    async def callback(self, interaction: discord.Interaction):
        if not active_line_check["active"]:
            await interaction.response.send_message("❌ There is no active line check right now.", ephemeral=True)
            return
        await interaction.response.send_modal(LineModal())


class RaidButtons(ui.View):
    def __init__(self, server_url: str):
        super().__init__(timeout=None)
        if server_url.startswith("http://") or server_url.startswith("https://"):
            self.add_item(ui.Button(label="Join raid", url=server_url, emoji="⚔️", style=discord.ButtonStyle.link, row=0))
        self.add_item(SimpleJoinButton())
        self.add_item(LineButton())
        self.add_item(UpdateLinkButton())


class WatchlistActionView(ui.View):
    def __init__(self, join_url: str):
        super().__init__(timeout=None)
        self.add_item(ui.Button(label="JOIN TARGET (RoPro)", url=join_url, emoji="⚡", style=discord.ButtonStyle.link))


async def schedule_user_data_purge(user_id: int):
    try:
        await asyncio.sleep(172800)
        user_xp.pop(user_id, None)
        user_joined_counts.pop(user_id, None)
        user_streaks.pop(user_id, None)
        host_counts.pop(user_id, None)
        loa_records.pop(user_id, None)
        verified_users.pop(user_id, None)
        save_data()
        print(f"🗑️ Purged all data for user {user_id} after 2 days of server absence.")
    except asyncio.CancelledError:
        print(f"🔄 User {user_id} rejoined within 2 days. Data deletion cancelled!")
    finally:
        pending_deletions.pop(user_id, None)


class RallyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        intents.voice_states = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        MY_SERVER_ID = discord.Object(id=1561357391574868051)
        self.tree.copy_global_to(guild=MY_SERVER_ID)
        synced = await self.tree.sync(guild=MY_SERVER_ID)
        print(f"✅ Synchronized {len(synced)} commands to server 1561357391574868051!")

        self.watchlist_loop.start()
        self.monthly_backup_loop.start()

    @tasks.loop(hours=24)
    async def monthly_backup_loop(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        if now.day == 1:
            try:
                owner = self.get_user(BOT_OWNER_ID) or await self.fetch_user(BOT_OWNER_ID)
                if owner and os.path.exists(DATA_FILE):
                    with open(DATA_FILE, "rb") as f:
                        file = discord.File(f, filename="bot_data_backup.json")
                        await owner.send(
                            content=f"📦 **Automated Monthly Backup** — `{now.strftime('%B %Y')}` data storage file:",
                            file=file
                        )
                    print("✅ Successfully sent monthly backup JSON to owner DMs.")
            except Exception as e:
                print(f"Failed to send monthly backup: {e}")

    async def on_member_remove(self, member: discord.Member):
        user_id = member.id
        
        if user_id in notification_subscribers:
            notification_subscribers.remove(user_id)
            save_data()

        user_spots = [line for line, uid in active_line_check["lines"].items() if uid == user_id]
        if user_spots:
            for spot in user_spots:
                del active_line_check["lines"][spot]
            reindex_line_gaps()
            list_channel = self.get_channel(LINE_LIST_CHANNEL_ID)
            if list_channel and active_line_check["message_id"]:
                try:
                    msg = await list_channel.fetch_message(active_line_check["message_id"])
                    embed = build_line_check_embed()
                    await msg.edit(embed=embed)
                except Exception:
                    pass

        if user_id not in pending_deletions:
            task = asyncio.create_task(schedule_user_data_purge(user_id))
            pending_deletions[user_id] = task

    async def on_member_join(self, member: discord.Member):
        user_id = member.id
        if user_id in pending_deletions:
            pending_deletions[user_id].cancel()
            print(f"✅ Member {member.display_name} rejoined! Restored streak and data.")

    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return

        if message.channel.id == ANNOUNCEMENT_CHANNEL_ID and "mass leave" in message.content.lower():
            guild_id = message.guild.id
            raid_data = active_raids.get(guild_id)
            
            # Delete all messages except the first ever sent in the channel AND the message containing 'mass leave'
            try:
                all_messages = []
                async for history_msg in message.channel.history(limit=None, oldest_first=True):
                    all_messages.append(history_msg)
                
                if all_messages:
                    first_message_id = all_messages[0].id
                    keep_ids = {first_message_id, message.id}
                    to_purge = [m for m in all_messages if m.id not in keep_ids]

                    now_utc = datetime.datetime.now(datetime.timezone.utc)
                    bulk_deletable = [m for m in to_purge if (now_utc - m.created_at).days < 14]
                    older_messages = [m for m in to_purge if (now_utc - m.created_at).days >= 14]

                    for i in range(0, len(bulk_deletable), 100):
                        chunk = bulk_deletable[i:i + 100]
                        if len(chunk) == 1:
                            await chunk[0].delete()
                        elif len(chunk) > 1:
                            await message.channel.delete_messages(chunk)

                    for old_msg in older_messages:
                        try:
                            await old_msg.delete()
                            await asyncio.sleep(0.3)
                        except Exception:
                            pass
            except Exception as e:
                print(f"Error purging announcement channel: {e}")

            if raid_data and raid_data.get("active"):
                try:
                    view = MassLeaveTriggerView(trigger_author_id=message.author.id)
                    await message.channel.send(
                        content=f"🚨 **Mass Leave detected!** <@{message.author.id}>, click the button below to select up to **5 MVPs** (+150 XP bonus) and finalize the raid:",
                        view=view
                    )
                except Exception as e:
                    print(f"Error sending MVP selection prompt: {e}")

        if message.channel.id == LINE_INPUT_CHANNEL_ID:
            text = message.content.strip().lower()
            match = re.match(r"^(?:q|line)\s*(\d+)$", text)
            
            if active_line_check["active"] and match:
                line_number = int(match.group(1))
                if 1 <= line_number <= 100:
                    try:
                        await message.delete()
                    except Exception:
                        pass

                    author_id = message.author.id

                    previous_spots = [line for line, uid in active_line_check["lines"].items() if uid == author_id]
                    for spot in previous_spots:
                        del active_line_check["lines"][spot]

                    active_line_check["lines"][line_number] = author_id

                    list_channel = self.get_channel(LINE_LIST_CHANNEL_ID)
                    if list_channel and active_line_check["message_id"]:
                        try:
                            msg = await list_channel.fetch_message(active_line_check["message_id"])
                            embed = build_line_check_embed()
                            await msg.edit(embed=embed)
                        except Exception as e:
                            print(f"Error updating line list embed: {e}")
                else:
                    try:
                        await message.delete()
                        await message.author.send("❌ Line numbers must be between 1 and 100.")
                    except Exception:
                        pass
            else:
                try:
                    await message.delete()
                except Exception:
                    pass

        await self.process_commands(message)

    @tasks.loop(seconds=90)
    async def watchlist_loop(self):
        if not watchlist:
            return

        async with aiohttp.ClientSession() as session:
            for username, data in list(watchlist.items()):
                user_id = data.get("user_id")
                if not user_id:
                    continue

                try:
                    presence_payload = {"userIds": [user_id]}
                    async with session.post("https://presence.roblox.com/v1/presence/users", json=presence_payload, timeout=5) as resp:
                        if resp.status == 200:
                            p_data = await resp.json()
                            presences = p_data.get("userPresences", [])
                            if presences:
                                presence = presences[0]
                                u_type = presence.get("userPresenceType", 0)
                                game_name = presence.get("lastLocation", "")
                                place_id = presence.get("placeId")
                                job_id = presence.get("gameId")

                                now_unix = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
                                
                                if u_type != 0:
                                    watchlist[username]["last_spotted"] = f"<t:{now_unix}:R>"

                                if u_type == 2 and not place_id:
                                    found_j_id = await scan_public_servers_for_player(session, 10449761463, user_id)
                                    if found_j_id:
                                        place_id = 10449761463
                                        job_id = found_j_id
                                        game_name = "The Strongest Battlegrounds"

                                is_tsb = u_type == 2 and (place_id == 10449761463 or "battlegrounds" in game_name.lower())
                                
                                if is_tsb:
                                    if data.get("last_status") != "TSB":
                                        watchlist[username]["last_status"] = "TSB"
                                        save_data()

                                        staff_channel = self.get_channel(STAFF_CHANNEL_ID)
                                        if staff_channel:
                                            avatar_url = await get_user_avatar_url(session, user_id)

                                            alert_embed = discord.Embed(
                                                title="🚨 STAFF WATCHLIST: TARGET DETECTED IN TSB!",
                                                description=f"Target **{username}** was detected actively playing **The Strongest Battlegrounds**!",
                                                color=discord.Color.brand_red()
                                            )
                                            alert_embed.add_field(name="📍 Location", value=game_name, inline=False)
                                            alert_embed.add_field(name="🕒 Last Spotted", value=f"<t:{now_unix}:R>", inline=True)
                                            if avatar_url:
                                                alert_embed.set_thumbnail(url=avatar_url)

                                            if not job_id and place_id:
                                                job_id = await scan_public_servers_for_player(session, place_id, user_id)

                                            view = None
                                            if job_id and place_id:
                                                ropro_join_url = f"https://www.roblox.com/games/start?placeId={place_id}&gameInstanceId={job_id}"
                                                view = WatchlistActionView(join_url=ropro_join_url)

                                            ping_content = f"<@&{WATCHLIST_PING_ROLE_ID}> 🎯 **TARGET SPOTTED!**"
                                            if view:
                                                await staff_channel.send(content=ping_content, embed=alert_embed, view=view)
                                            else:
                                                await staff_channel.send(content=ping_content, embed=alert_embed)
                                else:
                                    previous_status = data.get("last_status")
                                    new_status = "ONLINE" if u_type != 0 else "OFFLINE"
                                    if previous_status != new_status:
                                        watchlist[username]["last_status"] = new_status
                                        save_data()
                except Exception as e:
                    print(f"Watchlist loop error for {username}: {type(e).__name__} - {e}")
                
                await asyncio.sleep(1.5)


bot = RallyBot()


def check_raid_list_permissions():
    async def predicate(interaction: discord.Interaction) -> bool:
        channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
        if not channel:
            return False
        
        permissions = channel.permissions_for(interaction.user)
        if permissions.send_messages:
            return True
        else:
            await interaction.response.send_message("❌ You do not have permission to run this command.", ephemeral=True)
            return False
    return app_commands.check(predicate)


@bot.tree.command(name="verify", description="Link and verify your Roblox account (Checks account age for security)")
@app_commands.describe(username="Your exact Roblox username")
async def verify(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)

    try:
        async with aiohttp.ClientSession() as session:
            payload = {"usernames": [username], "excludeBannedUsers": True}
            async with session.post("https://users.roblox.com/v1/usernames/users", json=payload, timeout=5) as resp:
                if resp.status != 200:
                    await interaction.followup.send("❌ Failed to reach Roblox API.", ephemeral=True)
                    return
                data = await resp.json()
                users = data.get("data", [])
                if not users:
                    await interaction.followup.send(f"❌ Roblox user **{username}** not found.", ephemeral=True)
                    return
                
                user_id = users[0]["id"]
                name = users[0]["name"]
                display_name = users[0]["displayName"]

            async with session.get(f"https://users.roblox.com/v1/users/{user_id}", timeout=5) as u_resp:
                if u_resp.status != 200:
                    await interaction.followup.send("❌ Could not fetch Roblox account details.", ephemeral=True)
                    return
                u_data = await u_resp.json()
                created_raw = u_data.get("created")
                if not created_raw:
                    await interaction.followup.send("❌ Error parsing account creation date.", ephemeral=True)
                    return

                dt = datetime.datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                account_age_days = (datetime.datetime.now(datetime.timezone.utc) - dt).days

            verified_users[interaction.user.id] = {
                "roblox_name": name,
                "roblox_id": user_id
            }
            save_data()

            verified_role = interaction.guild.get_role(VERIFIED_ROLE_ID)
            if verified_role and isinstance(interaction.user, discord.Member):
                try:
                    await interaction.user.add_roles(verified_role)
                except Exception as e:
                    print(f"Could not assign Verified role: {e}")

            if account_age_days < 30:
                staff_channel = interaction.guild.get_channel(STAFF_CHANNEL_ID)
                if staff_channel:
                    alert_embed = discord.Embed(
                        title="⚠️ SUSPICIOUS VERIFICATION (NEW ACCOUNT)",
                        description=f"Member <@{interaction.user.id}> verified with Roblox account **{name}** (`{user_id}`).",
                        color=discord.Color.yellow()
                    )
                    alert_embed.add_field(name="📅 Account Age", value=f"{account_age_days} days old (Created: {dt.strftime('%Y-%m-%d')})", inline=False)
                    await staff_channel.send(embed=alert_embed)

            await interaction.followup.send(f"✅ Successfully verified as **{name}** (@{display_name})! Account Age: `{account_age_days}` days.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ An error occurred while executing `/verify`: `{e}`", ephemeral=True)


@bot.tree.command(name="checklistend", description="End the current line check queue manually (Authorized roles only)")
@check_raid_list_permissions()
async def checklistend(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not active_line_check["active"]:
        await interaction.followup.send("❌ No line check is currently active.", ephemeral=True)
        return

    active_line_check["active"] = False

    list_channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
    if list_channel and active_line_check["message_id"]:
        try:
            msg = await list_channel.fetch_message(active_line_check["message_id"])
            await msg.delete()
            active_line_check["message_id"] = None
        except Exception as e:
            print(f"Could not delete line check message: {e}")

    await update_status_channels(interaction.guild, active=active_raids.get(interaction.guild_id, {}).get("active", False))

    await interaction.followup.send("✅ Line check closed and deleted successfully!", ephemeral=True)


@bot.tree.command(name="dmannc", description="Open a pop-up modal to send a styled DM announcement to all Verified members (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def dmannc(interaction: discord.Interaction):
    await interaction.response.send_modal(DMAnnouncementModal())


@bot.tree.command(name="announce", description="Forward an existing announcement link to Verified DMs")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(message_link="The Discord message link to forward to Verified members")
async def announce(interaction: discord.Interaction, message_link: str):
    await interaction.response.defer(ephemeral=True)

    pattern = r"https://discord\.com/channels/(\d+)/(\d+)/(\d+)"
    match = re.match(pattern, message_link.strip())
    if not match:
        await interaction.followup.send("❌ Invalid Discord message link format!", ephemeral=True)
        return

    _, channel_id, message_id = map(int, match.groups())
    
    src_channel = interaction.guild.get_channel(channel_id)
    if not src_channel:
        await interaction.followup.send("❌ Source channel not found in this server.", ephemeral=True)
        return

    try:
        target_message = await src_channel.fetch_message(message_id)
    except Exception as e:
        await interaction.followup.send(f"❌ Failed to fetch message: `{e}`", ephemeral=True)
        return

    verified_role = interaction.guild.get_role(VERIFIED_ROLE_ID)
    if not verified_role:
        await interaction.followup.send("❌ Verified role not found on this server.", ephemeral=True)
        return

    verified_members = [m for m in verified_role.members if not m.bot]
    
    if not verified_members:
        await interaction.followup.send("❌ No non-bot members found with the Verified role.", ephemeral=True)
        return

    parts = []
    if target_message.content:
        parts.append(target_message.content)
    if target_message.attachments:
        attachment_urls = "\n".join(att.url for att in target_message.attachments)
        parts.append(attachment_urls)
    parts.append(f"🔗 **Original Message:** {message_link.strip()}")

    full_content = "\n\n".join(parts)
    embeds_to_send = target_message.embeds if target_message.embeds else []

    success_count = 0
    fail_count = 0

    for member in verified_members:
        try:
            await member.send(content=full_content, embeds=embeds_to_send)
            success_count += 1
            await asyncio.sleep(0.5)
        except Exception:
            fail_count += 1

    await interaction.followup.send(
        f"✅ Announcement forwarded to **{success_count}** Verified members ({fail_count} failed/DMs closed).",
        ephemeral=True
    )


@bot.tree.command(name="dmall", description="DM all Verified members with the active raid details (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def dmall(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild_id = interaction.guild_id
    raid_data = active_raids.get(guild_id)

    if not raid_data or not raid_data.get("active"):
        await interaction.followup.send("❌ There is no active raid in progress to DM members about.", ephemeral=True)
        return

    verified_role = interaction.guild.get_role(VERIFIED_ROLE_ID)
    if not verified_role:
        await interaction.followup.send("❌ Verified role not found on this server.", ephemeral=True)
        return

    verified_members = [m for m in verified_role.members if not m.bot]

    embed = build_raid_embed(raid_data)
    view = RaidButtons(server_url=raid_data["server_link"])

    success_count = 0
    fail_count = 0

    for member in verified_members:
        try:
            await member.send(
                content="🚨 **EMERGENCY RAID ALERT!** An active operation is underway, join immediately:",
                embed=embed,
                view=view
            )
            success_count += 1
            await asyncio.sleep(0.5)
        except Exception:
            fail_count += 1

    await interaction.followup.send(
        f"✅ Mass DM complete! Successfully sent to **{success_count}** Verified members ({fail_count} skipped/failed).",
        ephemeral=True
    )


@bot.tree.command(name="raidstart", description="Launch a new operation raid instantly (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(operation_name="Operation name", target="Target group", server_link="Roblox link")
async def raidstart(interaction: discord.Interaction, operation_name: str, target: str, server_link: str):
    global total_raids_history
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    guild_id = interaction.guild_id

    if guild_id in active_raids and active_raids[guild_id].get("active"):
        await interaction.followup.send("❌ An active raid is already in progress!", ephemeral=True)
        return

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    last_time = last_raid_timestamp.get(guild_id)
    if last_time and (now_utc - last_time).total_seconds() < 60:
        remaining = int(60 - (now_utc - last_time).total_seconds())
        await interaction.followup.send(f"⏳ Cooldown active! Wait {remaining}s.", ephemeral=True)
        return

    link = server_link.strip()
    if not (link.startswith("http://") or link.startswith("https://") or link.startswith("roblox://") or link.startswith("roqol://")):
        link = "https://" + link

    temp_voice = None
    try:
        temp_voice = await guild.create_voice_channel(
            name=f"🔊 🚨-{operation_name[:15]}",
            reason="Auto-created Raid Voice Channel"
        )
    except Exception as e:
        print(f"Could not create temp voice channel: {e}")

    total_raids_history += 1
    host_id = interaction.user.id
    host_counts[host_id] = host_counts.get(host_id, 0) + 1
    last_raid_timestamp[guild_id] = now_utc
    save_data()

    raid_id = total_raids_history
    raid_data = {
        "active": True,
        "operation_name": operation_name,
        "target": target,
        "server_link": link,
        "raid_id": raid_id,
        "responders": [],
        "host": interaction.user,
        "start_time": now_utc,
        "message_id": None,
        "channel_id": ANNOUNCEMENT_CHANNEL_ID,
        "voice_channel_id": temp_voice.id if temp_voice else None
    }
    active_raids[guild_id] = raid_data

    embed = build_raid_embed(raid_data)
    view = RaidButtons(server_url=link)
    await interaction.followup.send("✅ Raid launched successfully!", ephemeral=True)

    announcement_channel = interaction.guild.get_channel(ANNOUNCEMENT_CHANNEL_ID)
    if announcement_channel:
        try:
            ann_msg = await announcement_channel.send(
                content="@everyone ⚔️ **RAID TIME!** Everyone join! 🔥", 
                embed=embed, 
                view=view, 
                allowed_mentions=discord.AllowedMentions(everyone=True)
            )
            raid_data["message_id"] = ann_msg.id
            announcement_message_ids[guild_id] = ann_msg
            asyncio.create_task(update_raid_timer(interaction.guild, ann_msg, raid_id))
        except Exception as e:
            print(f"Error sending announcement: {e}")

    if guild_id in raid_reminder_tasks:
        raid_reminder_tasks[guild_id].cancel()
    raid_reminder_tasks[guild_id] = asyncio.create_task(raid_three_hour_reminder(guild, raid_id))

    list_channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
    if list_channel:
        try:
            if active_line_check["message_id"]:
                try:
                    old_msg = await list_channel.fetch_message(active_line_check["message_id"])
                    await old_msg.delete()
                except Exception:
                    pass

            active_line_check["active"] = True
            active_line_check["lines"] = {}

            line_embed = build_line_check_embed()
            msg = await list_channel.send(content="🚨 **RAID LINE CHECK IS NOW OPEN!**", embed=line_embed)
            active_line_check["message_id"] = msg.id
        except Exception as e:
            print(f"Failed to auto-trigger line check on raid start: {e}")

    await update_status_channels(interaction.guild, active=True, raid_data=raid_data)

    for user_id in notification_subscribers:
        try:
            user = bot.get_user(user_id) or await bot.fetch_user(user_id)
            if user:
                dm_embed = build_raid_embed(raid_data)
                dm_view = RaidButtons(server_url=link)
                await user.send(content="🚨 **RAID ALERT!** A new operation has started:", embed=dm_embed, view=dm_view)
        except Exception:
            pass


@bot.tree.command(name="raidend", description="End active raid, auto-scan voice channel attendance, distribute XP with streaks (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(mvp="Optional MVP user")
async def raidend(interaction: discord.Interaction, mvp: discord.Member = None):
    await interaction.response.defer(ephemeral=False)
    
    guild = interaction.guild
    guild_id = interaction.guild_id
    raid_data = active_raids.get(guild_id)

    if not raid_data or not raid_data.get("active"):
        await interaction.followup.send("No raid is currently active to end.", ephemeral=True)
        return

    mvp_list = [mvp] if mvp else []
    embed = await finalize_raid_conclusion(guild, mvp_list=mvp_list)
    if embed:
        await interaction.followup.send(embed=embed)


@bot.tree.command(name="setline", description="Admin override: Assign a member directly to a line number")
@check_raid_list_permissions()
@app_commands.describe(member="Member to assign", line_number="Line number 1-100")
async def setline(interaction: discord.Interaction, member: discord.Member, line_number: int):
    await interaction.response.defer(ephemeral=True)

    if not active_line_check["active"]:
        await interaction.followup.send("❌ No line check is currently active.", ephemeral=True)
        return

    if not (1 <= line_number <= 100):
        await interaction.followup.send("❌ Line number must be between 1 and 100.", ephemeral=True)
        return

    previous_spots = [line for line, uid in active_line_check["lines"].items() if uid == member.id]
    for spot in previous_spots:
        del active_line_check["lines"][spot]

    active_line_check["lines"][line_number] = member.id
    reindex_line_gaps()

    list_channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
    if list_channel and active_line_check["message_id"]:
        try:
            msg = await list_channel.fetch_message(active_line_check["message_id"])
            embed = build_line_check_embed()
            await msg.edit(embed=embed)
        except Exception as e:
            print(f"Error updating line list embed: {e}")

    await interaction.followup.send(f"✅ Assigned **{member.display_name}** to line `#{line_number}`!", ephemeral=True)


@bot.tree.command(name="kickline", description="Admin override: Remove a member from the line check queue")
@check_raid_list_permissions()
@app_commands.describe(member="Member to remove from lines")
async def kickline(interaction: discord.Interaction, member: discord.Member):
    await interaction.response.defer(ephemeral=True)

    if not active_line_check["active"]:
        await interaction.followup.send("❌ No line check is currently active.", ephemeral=True)
        return

    user_spots = [line for line, uid in active_line_check["lines"].items() if uid == member.id]

    if not user_spots:
        await interaction.followup.send(f"❌ **{member.display_name}** is not holding any spot.", ephemeral=True)
        return

    for spot in user_spots:
        del active_line_check["lines"][spot]

    reindex_line_gaps()

    list_channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
    if list_channel and active_line_check["message_id"]:
        try:
            msg = await list_channel.fetch_message(active_line_check["message_id"])
            embed = build_line_check_embed()
            await msg.edit(embed=embed)
        except Exception as e:
            print(f"Error updating line list embed: {e}")

    await interaction.followup.send(f"✅ Removed **{member.display_name}** from the line list!", ephemeral=True)


@bot.tree.command(name="removeoffline", description="Remove yourself from the current raid line check")
async def removeoffline(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not active_line_check["active"]:
        await interaction.followup.send("❌ No line check is currently active.", ephemeral=True)
        return

    author_id = interaction.user.id
    user_spots = [line for line, uid in active_line_check["lines"].items() if uid == author_id]

    if not user_spots:
        await interaction.followup.send("❌ You are not currently holding any spot on the line check list.", ephemeral=True)
        return

    for spot in user_spots:
        del active_line_check["lines"][spot]

    reindex_line_gaps()

    list_channel = interaction.guild.get_channel(LINE_LIST_CHANNEL_ID)
    if list_channel and active_line_check["message_id"]:
        try:
            msg = await list_channel.fetch_message(active_line_check["message_id"])
            embed = build_line_check_embed()
            await msg.edit(embed=embed)
        except Exception as e:
            print(f"Error updating line list embed: {e}")

    await interaction.followup.send("✅ You have been successfully removed from the line check list!", ephemeral=True)


@bot.tree.command(name="loa", description="Submit a Leave of Absence notice to freeze your raid streak")
@app_commands.describe(reason="Reason for inactivity")
async def loa(interaction: discord.Interaction, reason: str):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    loa_records[user_id] = {
        "reason": reason,
        "start": now_str
    }
    save_data()

    await interaction.followup.send(f"✅ Leave of Absence logged! Your streak is now protected.\nReason: *{reason}*", ephemeral=True)


@bot.tree.command(name="loaremove", description="Return from Leave of Absence and unfreeze streak")
async def loaremove(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id

    if user_id in loa_records:
        del loa_records[user_id]
        save_data()
        await interaction.followup.send("✅ Welcome back! Your Leave of Absence status has been cleared.", ephemeral=True)
    else:
        await interaction.followup.send("❌ You do not have an active Leave of Absence logged.", ephemeral=True)


@bot.tree.command(name="loalist", description="View all clan members currently on Leave of Absence (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def loalist(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    if not loa_records:
        await interaction.followup.send("No members are currently on Leave of Absence.", ephemeral=True)
        return

    txt = "\n".join([f"- <@{uid}>: Reason: *{data['reason']}* (Since `{data['start']}`)" for uid, data in loa_records.items()])
    embed = discord.Embed(title="🛡️ Active Leaves of Absence", description=txt, color=discord.Color.purple())
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="testraid", description="Test how the raid embed and buttons look without pinging anyone (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(operation_name="Operation name", target="Target group", server_link="Roblox link")
async def testraid(interaction: discord.Interaction, operation_name: str, target: str, server_link: str):
    await interaction.response.defer(ephemeral=True)

    link = server_link.strip()
    if not (link.startswith("http://") or link.startswith("https://") or link.startswith("roblox://") or link.startswith("roqol://")):
        link = "https://" + link

    mock_raid_data = {
        "active": True,
        "operation_name": operation_name,
        "target": target,
        "server_link": link,
        "raid_id": 999,
        "responders": [interaction.user.id],
        "host": interaction.user,
        "start_time": datetime.datetime.now(datetime.timezone.utc),
    }

    embed = build_raid_embed(mock_raid_data)
    view = RaidButtons(server_url=link)

    await interaction.followup.send(
        content="🧪 **TEST PREVIEW** (Only you can see this message):",
        embed=embed,
        view=view,
        ephemeral=True
    )


@bot.tree.command(name="snipe", description="Precise check if a Roblox user is playing TSB with RoPro join link & Avatar")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(username="Roblox username to check")
async def snipe(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)

    try:
        async with aiohttp.ClientSession() as session:
            payload = {"usernames": [username], "excludeBannedUsers": True}
            async with session.post("https://users.roblox.com/v1/usernames/users", json=payload, timeout=5) as resp:
                if resp.status != 200:
                    await interaction.followup.send("❌ Failed to reach Roblox Users API.", ephemeral=True)
                    return
                data = await resp.json()
                users = data.get("data", [])
                if not users:
                    await interaction.followup.send(f"❌ Roblox user **{username}** not found.", ephemeral=True)
                    return
                
                user_id = users[0]["id"]
                display_name = users[0]["displayName"]
                name = users[0]["name"]

            created_str = "Unknown"
            account_age_days = "Unknown"
            async with session.get(f"https://users.roblox.com/v1/users/{user_id}", timeout=5) as u_resp:
                if u_resp.status == 200:
                    u_data = await u_resp.json()
                    created_raw = u_data.get("created")
                    if created_raw:
                        dt = datetime.datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                        created_str = dt.strftime("%Y-%m-%d")
                        account_age_days = (datetime.datetime.now(datetime.timezone.utc) - dt).days

            avatar_url = await get_user_avatar_url(session, user_id)

            presence_payload = {"userIds": [user_id]}
            async with session.post("https://presence.roblox.com/v1/presence/users", json=presence_payload, timeout=5) as p_resp:
                if p_resp.status != 200:
                    await interaction.followup.send("❌ Failed to reach Roblox Presence API.", ephemeral=True)
                    return
                p_data = await p_resp.json()
                presences = p_data.get("userPresences", [])
                
                presence = presences[0] if presences else {}
                user_presence_type = presence.get("userPresenceType", 0)
                game_name = presence.get("lastLocation", "Unknown")
                place_id = presence.get("placeId")
                job_id = presence.get("gameId")

                embed = discord.Embed(
                    title=f"🎯 Precise Snipe: {name} (@{display_name})",
                    color=discord.Color.orange()
                )

                if avatar_url:
                    embed.set_thumbnail(url=avatar_url)

                embed.add_field(name="📅 Created:", value=f"{created_str} (`{account_age_days}` days old)", inline=True)

                now_unix = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
                view = None

                if user_presence_type in (0, 2) and not place_id:
                    tsb_place_id = 10449761463
                    found_job_id = await scan_public_servers_for_player(session, tsb_place_id, user_id)
                    
                    if found_job_id:
                        user_presence_type = 2
                        place_id = tsb_place_id
                        job_id = found_job_id
                        game_name = "The Strongest Battlegrounds"

                if user_presence_type == 0:
                    embed.description = "Status: **Offline / Hidden Privacy 💤**"
                    embed.color = discord.Color.dark_gray()
                    
                    saved_spotted = watchlist.get(name, {}).get("last_spotted", "Unknown / Not recorded")
                    embed.add_field(name="🕒 Last Online / Spotted:", value=saved_spotted, inline=False)
                else:
                    if name in watchlist:
                        watchlist[name]["last_spotted"] = f"<t:{now_unix}:R>"
                        save_data()

                    embed.add_field(name="🕒 Last Online / Spotted:", value=f"<t:{now_unix}:R> (Right Now)", inline=False)

                    if user_presence_type == 1:
                        embed.description = "Status: **Online on Website/App 🌐**"
                        embed.color = discord.Color.blue()
                    elif user_presence_type == 2:
                        is_tsb = place_id == 10449761463 or "battlegrounds" in game_name.lower()
                        
                        embed.description = f"Status: **In Game 🎮**\n📍 **Location:** {game_name}\n🆔 **Place ID:** `{place_id}`"
                        
                        if not job_id and place_id:
                            job_id = await scan_public_servers_for_player(session, place_id, user_id)

                        if job_id:
                            ropro_join_url = f"https://www.roblox.com/games/start?placeId={place_id}&gameInstanceId={job_id}"
                            view = WatchlistActionView(join_url=ropro_join_url)

                        if is_tsb:
                            embed.color = discord.Color.green()
                            embed.add_field(name="🚨 TARGET ACQUIRED", value="User is actively playing **The Strongest Battlegrounds**!", inline=False)
                        else:
                            embed.color = discord.Color.yellow()
                            embed.add_field(name="⚠️ Different Game", value="User is playing a Roblox game, but it is NOT The Strongest Battlegrounds.", inline=False)
                    elif user_presence_type == 3:
                        embed.description = "Status: **In Roblox Studio 🛠️**"

                if view:
                    await interaction.followup.send(embed=embed, view=view, ephemeral=True)
                else:
                    await interaction.followup.send(embed=embed, ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Roblox API timed out or failed: `{e}`", ephemeral=True)


@bot.tree.command(name="watchadd", description="Add a Roblox user to automated target watchlist (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def watchadd(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    try:
        async with aiohttp.ClientSession() as session:
            payload = {"usernames": [username], "excludeBannedUsers": True}
            async with session.post("https://users.roblox.com/v1/usernames/users", json=payload, timeout=5) as resp:
                if resp.status != 200:
                    await interaction.followup.send("❌ Roblox API error.", ephemeral=True)
                    return
                data = await resp.json()
                users = data.get("data", [])
                if not users:
                    await interaction.followup.send(f"❌ Could not find Roblox user **{username}**.", ephemeral=True)
                    return
                uid = users[0]["id"]
                name = users[0]["name"]
                watchlist[name] = {"user_id": uid, "last_status": "OFFLINE", "last_spotted": "Never"}
                save_data()
                await interaction.followup.send(f"✅ Added **{name}** (`{uid}`) to watchlist!", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"❌ Error: `{e}`", ephemeral=True)


@bot.tree.command(name="watchremove", description="Remove a Roblox user from automated watchlist (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def watchremove(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)
    if username in watchlist:
        del watchlist[username]
        save_data()
        await interaction.followup.send(f"❌ Removed **{username}** from watchlist.", ephemeral=True)
    else:
        await interaction.followup.send(f"User **{username}** was not in watchlist.", ephemeral=True)


@bot.tree.command(name="watchlist", description="Show all current targets on background watchlist (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def watchlist_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not watchlist:
        await interaction.followup.send("Watchlist is currently empty.", ephemeral=True)
        return
    
    txt = "\n".join([f"- **{u}**: Status = `{d['last_status']}` | Last Spotted: {d.get('last_spotted', 'Never')}" for u, d in watchlist.items()])
    embed = discord.Embed(title="🎯 Target Watchlist", description=txt, color=discord.Color.dark_red())
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="rally", description="Launch an emergency rally ping and create temp voice lobby (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def rally(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    voice_chan = await guild.create_voice_channel(name="🔊 🚨-EMERGENCY-RALLY", reason="Emergency Rally Call")
    embed = discord.Embed(
        title="🚨 EMERGENCY CLAN RALLY — ALL UNITS ASSEMBLE 🚨",
        description=f"An immediate call-to-arms has been sounded by **{interaction.user.display_name}**!\n\nJoin the voice channel immediately: <#{voice_chan.id}>",
        color=discord.Color.dark_red()
    )
    await interaction.followup.send(content="@everyone 🚨 **EMERGENCY RALLY!**", embed=embed, ephemeral=False)


@bot.tree.command(name="raidnotify", description="Opt-in to direct message alerts when a raid starts")
async def raidnotify(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    if user_id in notification_subscribers:
        await interaction.followup.send("❌ You are already opted into DM alerts.", ephemeral=True)
    else:
        notification_subscribers.add(user_id)
        save_data()
        await interaction.followup.send("✅ You will now receive a DM whenever a new raid starts!", ephemeral=True)


@bot.tree.command(name="raidunnotify", description="Opt-out of direct message alerts when a raid starts")
async def raidunnotify(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    if user_id in notification_subscribers:
        notification_subscribers.remove(user_id)
        save_data()
        await interaction.followup.send("❌ You have unsubscribed from raid DM alerts.", ephemeral=True)
    else:
        await interaction.followup.send("❌ You were not subscribed to raid DM alerts.", ephemeral=True)


@bot.tree.command(name="raidnotifylist", description="Show all members opted into raid DM alerts (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def raidnotifylist(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not notification_subscribers:
        await interaction.followup.send("❌ No members are currently opted into raid DM alerts.", ephemeral=True)
        return
    
    mentions = [f"<@{uid}>" for uid in notification_subscribers]
    txt = "\n".join(mentions)
    
    embed = discord.Embed(
        title=f"🔔 Raid Notification Subscribers ({len(notification_subscribers)})",
        description=txt,
        color=discord.Color.blue()
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="myraids", description="Check your raid stats, auto-rank progress, XP multipliers, and streak")
async def myraids(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    joined = user_joined_counts.get(user_id, 0)
    hosted = host_counts.get(user_id, 0)
    xp = user_xp.get(user_id, 0)
    streak = user_streaks.get(user_id, 0)
    is_loa = " (On Leave of Absence)" if user_id in loa_records else ""
    verified_info = verified_users.get(user_id)
    v_text = f"Verified as **{verified_info['roblox_name']}**" if verified_info else "Not Verified (`/verify`)"

    rank_title = "Recruit 🪖"
    next_rank_req = 5
    if joined >= 25:
        rank_title = "Elite Commander 🌟"
        next_rank_req = 25
    elif joined >= 10:
        rank_title = "Vanguard Veteran 🛡️"
        next_rank_req = 25
    elif joined >= 5:
        rank_title = "Soldier ⚔️"
        next_rank_req = 10

    progress = min(joined, next_rank_req)
    bar_filled = int((progress / next_rank_req) * 10)
    rank_bar = "█" * bar_filled + "░" * (10 - bar_filled)

    streak_multiplier_pct = min(int(streak * 10), 100)

    embed = discord.Embed(
        title=f"👤 Raid Profile: {interaction.user.display_name}",
        color=discord.Color.purple(),
    )
    if verified_info:
        async with aiohttp.ClientSession() as session:
            avatar_url = await get_user_avatar_url(session, verified_info["roblox_id"])
            if avatar_url:
                embed.set_thumbnail(url=avatar_url)

    embed.add_field(name="🔗 Roblox Status:", value=v_text, inline=False)
    embed.add_field(name="🎖️ Clan Rank:", value=f"**{rank_title}**\n`[{rank_bar}]` ({joined}/{next_rank_req} raids)", inline=False)
    embed.add_field(name="🛡️ Raids Joined:", value=str(joined), inline=True)
    embed.add_field(name="👑 Raids Hosted:", value=str(hosted), inline=True)
    embed.add_field(name="🔥 Attendance Streak:", value=f"{streak} in a row (+{streak_multiplier_pct}% XP Boost){is_loa}", inline=False)
    embed.add_field(name="⭐ Total Earned XP:", value=f"{xp} XP", inline=True)

    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="hoststats", description="Show staff raid hosting leaderboard")
async def hoststats(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not host_counts:
        await interaction.followup.send("No raid hosting records found yet.", ephemeral=True)
        return

    sorted_hosts = sorted(host_counts.items(), key=lambda x: x[1], reverse=True)[:10]
    embed = discord.Embed(title="👑 STAFF HOSTING LEADERBOARD", color=discord.Color.dark_gold())
    lb_text = ""
    medals = ["🥇", "🥈", "🥉"]
    for idx, (user_id, count) in enumerate(sorted_hosts):
        prefix = medals[idx] if idx < 3 else f"`#{idx+1}`"
        lb_text += f"{prefix} <@{user_id}> — **{count}** raids hosted\n"

    embed.description = lb_text
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="raidleaderboard", description="Show Raid XP leaderboard")
async def raidleaderboard(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not user_xp:
        await interaction.followup.send("No XP records found yet.", ephemeral=True)
        return

    sorted_xp = sorted(user_xp.items(), key=lambda x: x[1], reverse=True)[:10]
    embed = discord.Embed(title="🏆 RAID XP LEADERBOARD", color=discord.Color.blue())
    lb_text = ""
    medals = ["🥇", "🥈", "🥉"]
    for idx, (user_id, xp) in enumerate(sorted_xp):
        prefix = medals[idx] if idx < 3 else f"`#{idx+1}`"
        streak = user_streaks.get(user_id, 0)
        lb_text += f"{prefix} <@{user_id}> — **{xp} XP** (🔥 Streak: {streak})\n"

    embed.description = lb_text
    await interaction.followup.send(embed=embed, ephemeral=True)


bot.run(TOKEN)
