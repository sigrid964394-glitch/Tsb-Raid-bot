import asyncio
import datetime
import json
import os
import aiohttp
import discord
from discord import app_commands, ui
from discord.ext import commands

# Securely load the token from environment variables (Cloud hosting safe)
TOKEN = os.getenv("TOKEN")

if not TOKEN:
    print("CRITICAL ERROR: No TOKEN environment variable found! Please set your bot token in your hosting provider's settings.")
    exit(1)

# Channel IDs specified by configuration
STATUS_CHANNEL_ID = 1561357393370153062  # ⋲⋑current-raid-status⋲⋑
ANNOUNCEMENT_CHANNEL_ID = 1561357393370153065  # raid annc
LOG_CHANNEL_ID = 1561357393370153065  # Log channel for archived raid summaries

DATA_FILE = "bot_data.json"

# Global states
active_raids = {}
notification_subscribers = set()
user_xp = {}
user_joined_counts = {}
host_counts = {}
total_raids_history = 0
announcement_message_ids = {}  # guild_id -> message object
last_raid_timestamp = {}  # guild_id -> datetime


def load_data():
    global notification_subscribers, user_xp, user_joined_counts, total_raids_history, host_counts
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
                total_raids_history = data.get("total_raids_history", 0)
                host_counts = {int(k): v for k, v in data.get("host_counts", {}).items()}
        except Exception as e:
            print(f"Notice: Resetting corrupted data file due to: {e}")
            try:
                os.remove(DATA_FILE)
            except Exception:
                pass


def save_data():
    try:
        data = {
            "subscribers": list(notification_subscribers),
            "user_xp": user_xp,
            "user_joined_counts": user_joined_counts,
            "total_raids_history": total_raids_history,
            "host_counts": host_counts
        }
        with open(DATA_FILE, "w") as f:
            json.dump(data, f, indent=4)
    except Exception as e:
        print(f"Error saving data: {e}")


# Load stored data safely on startup
load_data()


def build_raid_embed(raid_data: dict) -> discord.Embed:
    now = datetime.datetime.now(datetime.timezone.utc)
    elapsed = now - raid_data["start_time"]
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    timer_str = f"{mins}m {secs:02d}s"

    count = len(raid_data["responders"])
    heat_score = min(count * 10 + 11, 100)
    filled_blocks = min(heat_score // 10, 10)
    empty_blocks = 10 - filled_blocks
    heat_bar = "🔥" + ("🟥" * filled_blocks) + ("⬛" * empty_blocks)

    if raid_data["responders"]:
        responders_list = "\n".join([f"- <@{uid}>" for uid in raid_data["responders"]])
    else:
        responders_list = "*No responders yet.*"

    embed = discord.Embed(
        title="💥💥 RAID IN PROGRESS — MOVE NOW! 💥💥",
        description=f"**{raid_data['operation_name']}**",
        color=discord.Color.red(),
    )

    embed.add_field(name="🔴 TARGET:", value=f"**{raid_data['target']}**", inline=False)
    embed.add_field(name="🌐 JOIN SERVER:", value=f"[**CLICK HERE**]({raid_data['server_link']})", inline=False)
    embed.add_field(name="🔢 RAID #:", value=str(raid_data["raid_id"]), inline=True)
    embed.add_field(name="⏱ ELAPSED TIME:", value=f"🟢 {timer_str}", inline=True)
    embed.add_field(name="🔥 HEAT LEVEL:", value=f"{heat_score}/100\n{heat_bar}", inline=False)
    embed.add_field(name=f"🟢 LIVE RESPONDERS ({count}):", value=responders_list, inline=False)

    embed.set_footer(text=f"Operation Hosted by {raid_data['host'].display_name} | ⚠️ ASSEMBLE IMMEDIATELY!")
    return embed


async def update_raid_timer(guild: discord.Guild, message: discord.Message, raid_id: int):
    while True:
        await asyncio.sleep(15)
        raid_data = active_raids.get(guild.id)

        if not raid_data or not raid_data.get("active") or raid_data.get("raid_id") != raid_id:
            break

        try:
            embed = build_raid_embed(raid_data)
            await message.edit(embed=embed)
        except discord.NotFound:
            break
        except discord.HTTPException:
            pass


async def update_status_channels(guild: discord.Guild, active: bool, raid_data=None):
    status_channel = guild.get_channel(STATUS_CHANNEL_ID)

    if status_channel:
        try:
            async for msg in status_channel.history(limit=3):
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
        except Exception as e:
            print(f"Could not update status channel: {e}")


class RaidButtons(ui.View):
    def __init__(self, server_url: str):
        super().__init__(timeout=None)
        self.add_item(ui.Button(label="Join Server", url=server_url, emoji="🌐", style=discord.ButtonStyle.link))

    @ui.button(label="Participate", style=discord.ButtonStyle.success, emoji="✅", custom_id="raid_part_btn")
    async def participate_button(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        raid_data = active_raids.get(guild_id)

        if not raid_data or not raid_data.get("active"):
            await interaction.followup.send("There is no active raid right now.", ephemeral=True)
            return

        user_id = interaction.user.id
        if user_id in raid_data["responders"]:
            raid_data["responders"].remove(user_id)
            msg = "You left the live response roster."
        else:
            raid_data["responders"].add(user_id)
            user_joined_counts[user_id] = user_joined_counts.get(user_id, 0) + 1
            save_data()
            msg = "You joined the live response team!"

        embed = build_raid_embed(raid_data)
        try:
            await interaction.message.edit(embed=embed, view=self)
        except Exception:
            pass
        await interaction.followup.send(msg, ephemeral=True)


class RallyBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        # Instantly sync commands to your specific server ID for immediate visibility
        MY_SERVER_ID = discord.Object(id=1561357391574868051)
        self.tree.copy_global_to(guild=MY_SERVER_ID)
        await self.tree.sync(guild=MY_SERVER_ID)
        print("Commands instantly synced to server 1561357391574868051!")


bot = RallyBot()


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


@bot.tree.command(name="raidsubscribers", description="View list of users opted into DM alerts (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
async def raidsubscribers(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not notification_subscribers:
        await interaction.followup.send("No users are currently subscribed to raid DM alerts.", ephemeral=True)
        return

    sub_list = "\n".join([f"- <@{uid}> (`{uid}`)" for uid in notification_subscribers])
    embed = discord.Embed(
        title="📬 Raid DM Subscribers",
        description=f"Total Subscribers: **{len(notification_subscribers)}**\n\n{sub_list}",
        color=discord.Color.blurple()
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="snipe", description="Check if a Roblox user is currently playing The Strongest Battlegrounds (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(username="Roblox username to check")
async def snipe(interaction: discord.Interaction, username: str):
    await interaction.response.defer(ephemeral=True)

    # Step 1: Get Roblox User ID from Username
    async with aiohttp.ClientSession() as session:
        payload = {"usernames": [username], "excludeBannedUsers": True}
        async with session.post("https://users.roblox.com/v1/usernames/users", json=payload) as resp:
            if resp.status != 200:
                await interaction.followup.send("❌ Failed to connect to Roblox API.", ephemeral=True)
                return
            data = await resp.json()
            users = data.get("data", [])
            if not users:
                await interaction.followup.send(f"❌ Could not find Roblox user **{username}**.", ephemeral=True)
                return
            
            user_id = users[0]["id"]
            display_name = users[0]["displayName"]
            name = users[0]["name"]

        # Step 2: Check User Presence
        presence_payload = {"userIds": [user_id]}
        async with session.post("https://presence.roblox.com/v1/presence/users", json=presence_payload) as p_resp:
            if p_resp.status != 200:
                await interaction.followup.send("❌ Failed to fetch user presence from Roblox.", ephemeral=True)
                return
            p_data = await p_resp.json()
            presence_list = p_data.get("presenceTypes", []) or p_data.get("userPresences", [])
            
            # Fallback parsing for Roblox presence structure
            presences = p_data.get("userPresences", [])
            if not presences:
                await interaction.followup.send(f"❌ User **{name}** has their presence hidden or is offline.", ephemeral=True)
                return
            
            presence = presences[0]
            user_presence_type = presence.get("userPresenceType") # 0: Offline, 1: Online, 2: In Game, 3: In Studio
            game_name = presence.get("lastLocation", "Unknown")
            root_place_id = presence.get("rootPlaceId")
            universe_id = presence.get("universeId")

            embed = discord.Embed(
                title=f"🎯 Snipe Target: {name} (@{display_name})",
                color=discord.Color.orange()
            )

            if user_presence_type == 0:
                embed.description = f"status: **Offline 💤**"
                embed.color = discord.Color.dark_gray()
            elif user_presence_type == 1:
                embed.description = f"status: **Online (Website/App) 🌐**"
                embed.color = discord.Color.blue()
            elif user_presence_type == 2:
                # The Strongest Battlegrounds Universe ID is typically 10449761463 (or check place/game name)
                is_tsb = "battlegrounds" in game_name.lower() or universe_id == 10449761463
                
                embed.description = f"status: **In Game 🎮**\n📍 **Location/Game:** {game_name}"
                if is_tsb:
                    embed.color = discord.Color.green()
                    embed.add_field(name="⚠️ TARGET ACQUIRED", value="User appears to be playing **The Strongest Battlegrounds**!", inline=False)
                else:
                    embed.color = discord.Color.yellow()
                    embed.add_field(name="ℹ️ Note", value="User is in a Roblox game, but it might not be The Strongest Battlegrounds.", inline=False)
            elif user_presence_type == 3:
                embed.description = f"status: **In Roblox Studio 🛠️**"

            await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="myraids", description="Check how many raids you have joined, hosted, and your total XP")
async def myraids(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    user_id = interaction.user.id
    joined = user_joined_counts.get(user_id, 0)
    hosted = host_counts.get(user_id, 0)
    xp = user_xp.get(user_id, 0)

    embed = discord.Embed(
        title=f"👤 Raid Profile: {interaction.user.display_name}",
        color=discord.Color.purple(),
    )
    embed.add_field(name="🛡️ Raids Joined:", value=str(joined), inline=True)
    embed.add_field(name="👑 Raids Hosted:", value=str(hosted), inline=True)
    embed.add_field(name="⭐ Total XP:", value=f"{xp} XP", inline=True)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="raidhistory", description="Show total history of raids conducted on this server")
async def raidhistory(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(
        title="📊 Server Raid History",
        description=f"Total operations conducted so far: **{total_raids_history}**",
        color=discord.Color.teal(),
    )
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="raidstart", description="Launch a new operation raid instantly (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(
    operation_name="Name of the operation (e.g. Operation Silent Horizon)",
    target="Target group or players",
    server_link="Roblox server link",
)
async def raidstart(interaction: discord.Interaction, operation_name: str, target: str, server_link: str):
    global total_raids_history
    await interaction.response.defer(ephemeral=True)

    guild_id = interaction.guild_id

    # Enforce only 1 raid active at a time
    if guild_id in active_raids and active_raids[guild_id].get("active"):
        await interaction.followup.send("❌ An active raid is already in progress! End it before starting a new one.", ephemeral=True)
        return

    # Enforce 60-second cooldown between raids
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    last_time = last_raid_timestamp.get(guild_id)
    if last_time and (now_utc - last_time).total_seconds() < 60:
        remaining = int(60 - (now_utc - last_time).total_seconds())
        await interaction.followup.send(f"⏳ Raid cooldown active! Please wait {remaining} seconds before launching another operation.", ephemeral=True)
        return

    link = server_link.strip()
    if not (link.startswith("http://") or link.startswith("https://")):
        link = "https://" + link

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
        "responders": set(),
        "host": interaction.user,
        "start_time": now_utc,
        "message_id": None,
        "channel_id": ANNOUNCEMENT_CHANNEL_ID,
    }

    active_raids[guild_id] = raid_data

    embed = build_raid_embed(raid_data)
    view = RaidButtons(server_url=link)

    await interaction.followup.send("✅ Raid launched successfully!", ephemeral=True)

    announcement_channel = interaction.guild.get_channel(ANNOUNCEMENT_CHANNEL_ID)
    if announcement_channel:
        try:
            ann_msg = await announcement_channel.send(
                content="@everyone 🚨 **NEW RAID ANNOUNCEMENT**", 
                embed=embed, 
                view=view, 
                allowed_mentions=discord.AllowedMentions(everyone=True)
            )
            raid_data["message_id"] = ann_msg.id
            announcement_message_ids[guild_id] = ann_msg
            asyncio.create_task(update_raid_timer(interaction.guild, ann_msg, raid_id))
        except Exception as e:
            print(f"Error sending announcement: {e}")

    await update_status_channels(interaction.guild, active=True, raid_data=raid_data)

    # Send DMs to opted-in subscribers
    for user_id in notification_subscribers:
        try:
            user = bot.get_user(user_id) or await bot.fetch_user(user_id)
            if user:
                dm_embed = build_raid_embed(raid_data)
                dm_view = RaidButtons(server_url=link)
                await user.send(content="🚨 **RAID ALERT!** A new operation has started:", embed=dm_embed, view=dm_view)
        except Exception:
            pass


@bot.tree.command(name="raidend", description="End the active raid, show total time, distribute XP, and assign MVP (Admin only)")
@app_commands.checks.has_permissions(administrator=True)
@app_commands.describe(mvp="Optional MVP user to receive bonus XP")
async def raidend(interaction: discord.Interaction, mvp: discord.Member = None):
    guild_id = interaction.guild_id
    raid_data = active_raids.get(guild_id)

    if not raid_data or not raid_data.get("active"):
        await interaction.response.send_message("No raid is currently active to end.", ephemeral=True)
        return

    await interaction.response.defer()

    raid_data["active"] = False
    now = datetime.datetime.now(datetime.timezone.utc)
    elapsed = now - raid_data["start_time"]
    mins, secs = divmod(int(elapsed.total_seconds()), 60)
    duration_str = f"{mins}m {secs}s"

    ann_msg = announcement_message_ids.get(guild_id)
    if ann_msg:
        try:
            embed = build_raid_embed(raid_data)
            embed.color = discord.Color.dark_gray()
            embed.title = "⏹️ RAID HAS ENDED"
            await ann_msg.edit(content="⏹️ **RAID HAS ENDED**", embed=embed, view=None)
        except Exception:
            pass

    await update_status_channels(interaction.guild, active=False)

    # XP distribution
    responders = raid_data["responders"]
    xp_awarded = 100
    host_bonus = 150
    mvp_bonus = 150

    # Award participants
    for uid in responders:
        user_xp[uid] = user_xp.get(uid, 0) + xp_awarded

    # Award host bonus
    host_id = raid_data["host"].id
    user_xp[host_id] = user_xp.get(host_id, 0) + host_bonus

    # Award MVP bonus if specified
    if mvp:
        user_xp[mvp.id] = user_xp.get(mvp.id, 0) + mvp_bonus

    save_data()

    embed = discord.Embed(
        title="🏁 RAID CONCLUDED — SUMMARY",
        description=f"Operation **{raid_data['operation_name']}** has ended.",
        color=discord.Color.gold(),
    )
    embed.add_field(name="⏱ Total Duration:", value=duration_str, inline=True)
    embed.add_field(name="👥 Total Participants:", value=str(len(responders)), inline=True)
    embed.add_field(name="👑 Host Bonus:", value=f"<@{host_id}> (+{host_bonus} XP)", inline=True)
    
    if mvp:
        embed.add_field(name="🌟 Raid MVP:", value=f"<@{mvp.id}> (+{mvp_bonus} XP)", inline=True)

    embed.add_field(name="⭐ Standard XP:", value=f"+{xp_awarded} XP each", inline=True)

    if responders:
        roster_str = "\n".join([f"- <@{uid}>" for uid in responders])
        embed.add_field(name="🏆 Roster:", value=roster_str, inline=False)

    await interaction.followup.send(embed=embed)

    # Send archive copy to log channel
    log_channel = interaction.guild.get_channel(LOG_CHANNEL_ID)
    if log_channel and log_channel != interaction.channel:
        try:
            await log_channel.send(embed=embed)
        except Exception:
            pass


# Error handling for admin checks on restricted commands
@raidstart.error
@raidend.error
@raidsubscribers.error
@snipe.error
async def raid_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        if interaction.response.is_done():
            await interaction.followup.send("❌ You must have Administrator permissions to use this command.", ephemeral=True)
        else:
            await interaction.response.send_message("❌ You must have Administrator permissions to use this command.", ephemeral=True)


@bot.tree.command(name="raidleaderboard", description="Show Raid XP leaderboard")
async def raidleaderboard(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    if not user_xp:
        await interaction.followup.send("No XP records found yet.", ephemeral=True)
        return

    sorted_xp = sorted(user_xp.items(), key=lambda x: x[1], reverse=True)[:10]

    embed = discord.Embed(
        title="🏆 RAID XP LEADERBOARD",
        color=discord.Color.blue(),
    )

    lb_text = ""
    medals = ["🥇", "🥈", "🥉"]
    for idx, (user_id, xp) in enumerate(sorted_xp):
        prefix = medals[idx] if idx < 3 else f"`#{idx+1}`"
        lb_text += f"{prefix} <@{user_id}> — **{xp} XP**\n"

    embed.description = lb_text
    await interaction.followup.send(embed=embed, ephemeral=True)


bot.run(TOKEN)
