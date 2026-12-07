# cogs/utils/rate_match.py
"""レート戦ボード: 「始める」でお知らせ付きのパネルを投稿し、人数を匿名で表示する（メンションなし）。"""
import asyncio
import datetime
import logging
import os
from collections import defaultdict

import discord
from discord import ui
from discord.ext import commands, tasks

from cogs.utils.db_handler import db

logger = logging.getLogger(__name__)

JST = datetime.timezone(datetime.timedelta(hours=9))
DAY_BOUNDARY_HOUR = 5
AUTO_END_HOURS = 4
# 任意: .env に設定するとパネルにサイトへのリンクボタンが出る
RATE_MATCH_URL = os.getenv("RATE_MATCH_URL", "").strip()

START_ID = "rate_board:start"
STOP_ID = "rate_board:stop"

ACTIVE_COLOUR = discord.Colour.from_rgb(255, 112, 67)
IDLE_COLOUR = discord.Colour.from_rgb(79, 84, 92)
NO_MENTIONS = discord.AllowedMentions.none()


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat(timespec="seconds")


def _parse(value: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(value).astimezone(datetime.timezone.utc)


def _business_day_start(now: datetime.datetime) -> datetime.datetime:
    business_date = (now.astimezone(JST) - datetime.timedelta(hours=DAY_BOUNDARY_HOUR)).date()
    return datetime.datetime.combine(
        business_date, datetime.time(DAY_BOUNDARY_HOUR, tzinfo=JST)
    ).astimezone(datetime.timezone.utc)


def _fmt_duration(seconds: float) -> str:
    hours, minutes = divmod(max(int(seconds), 0) // 60, 60)
    return f"{hours}時間{minutes:02d}分" if hours else f"{minutes}分"


class RateBoardView(ui.LayoutView):
    """custom_id 固定の永続パネル。表示内容は押されるたびにDBから組み立て直す。"""

    def __init__(self, items: list[ui.Item] | None = None, accent: discord.Colour = IDLE_COLOUR):
        super().__init__(timeout=None)
        start_button = ui.Button(
            label="レート戦を始める", style=discord.ButtonStyle.success, custom_id=START_ID
        )
        stop_button = ui.Button(
            label="やめる", style=discord.ButtonStyle.secondary, custom_id=STOP_ID
        )
        start_button.callback = self._on_start
        stop_button.callback = self._on_stop
        buttons: list[ui.Item] = [start_button, stop_button]
        if RATE_MATCH_URL:
            buttons.append(
                ui.Button(label="サイトを開く", style=discord.ButtonStyle.link, url=RATE_MATCH_URL)
            )

        self.add_item(
            ui.Container(
                *(items or [ui.TextDisplay("## レート戦")]),
                ui.Separator(),
                ui.ActionRow(*buttons),
                accent_colour=accent,
            )
        )

    async def _on_start(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("RateMatchCog")
        if cog:
            await cog.handle_start(interaction)

    async def _on_stop(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("RateMatchCog")
        if cog:
            await cog.handle_stop(interaction)


def _retired_view(announced_at: str) -> ui.LayoutView:
    """次のお知らせが出た後の古いメッセージ。パネルを外してお知らせ文だけ残す。"""
    ts = int(_parse(announced_at).timestamp())
    view = ui.LayoutView()
    view.add_item(ui.TextDisplay(f"**レート戦が始まりました**\n-# <t:{ts}:t>"))
    return view


class RateMatchCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._last_day_start: datetime.datetime | None = None
        self.bot.add_view(RateBoardView())

    async def cog_load(self):
        await db.execute("""
            CREATE TABLE IF NOT EXISTS rate_active_sessions (
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, user_id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS rate_session_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                guild_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                end_reason TEXT NOT NULL
            )
        """)
        # announced_at: そのパネルが「始まりました」のお知らせを兼ねているときの投稿時刻（設置直後は NULL）
        await db.execute("""
            CREATE TABLE IF NOT EXISTS rate_panels (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                announced_at TEXT
            )
        """)
        columns = {row["name"] for row in await db.fetchall("PRAGMA table_info(rate_panels)")}
        if "announced_at" not in columns:
            await db.execute("ALTER TABLE rate_panels ADD COLUMN announced_at TEXT")
        self.maintenance_loop.start()

    async def cog_unload(self):
        self.maintenance_loop.cancel()

    # --- 表示の組み立て ---
    async def build_board_view(self, guild: discord.Guild, announced_at: str | None = None) -> RateBoardView:
        now = _utcnow()
        day_start = _business_day_start(now)
        active_rows = await db.fetchall(
            "SELECT user_id, started_at FROM rate_active_sessions WHERE guild_id = ?", (guild.id,)
        )
        log_rows = await db.fetchall(
            "SELECT user_id, started_at, ended_at FROM rate_session_log WHERE guild_id = ? AND ended_at >= ?",
            (guild.id, _iso(day_start)),
        )

        # 本日（朝5時区切り）の集計。日をまたいだセッションは今日の分だけ数える
        today_users: set[int] = set()
        today_seconds = 0.0
        for row in log_rows:
            today_users.add(row["user_id"])
            today_seconds += (_parse(row["ended_at"]) - max(_parse(row["started_at"]), day_start)).total_seconds()
        for row in active_rows:
            today_users.add(row["user_id"])
            today_seconds += (now - max(_parse(row["started_at"]), day_start)).total_seconds()

        if announced_at and active_rows:
            ts = int(_parse(announced_at).timestamp())
            header = f"## レート戦が始まりました\n-# RATE MATCH　·　<t:{ts}:t>"
        elif announced_at:
            # 全員やめて0人になったら「始まりました」のままだと紛らわしいので切り替える
            header = "## レート戦は終了しました\n-# RATE MATCH"
        else:
            header = "## レート戦\n-# RATE MATCH"

        # スナイプ防止のため、誰が・いつから潜っているかは出さず人数だけを表示する
        items: list[ui.Item] = [
            ui.TextDisplay(header),
            ui.Separator(spacing=discord.SeparatorSpacing.large),
            ui.TextDisplay(f"# {len(active_rows)}人\n-# 対戦中"),
            ui.Separator(),
            ui.TextDisplay(f"-# 本日 {len(today_users)}人　·　のべ {_fmt_duration(today_seconds)}"),
        ]
        accent = ACTIVE_COLOUR if active_rows else IDLE_COLOUR
        return RateBoardView(items, accent)

    async def _get_panel(self, guild_id: int):
        return await db.fetchone(
            "SELECT channel_id, message_id, announced_at FROM rate_panels WHERE guild_id = ?", (guild_id,)
        )

    async def _refresh_registered_panel(self, guild: discord.Guild):
        """今のパネルをその場で編集して数字を更新する（新しい投稿はしないので通知は出ない）。"""
        row = await self._get_panel(guild.id)
        if not row:
            return
        channel = guild.get_channel(row["channel_id"])
        if channel is None:
            return
        try:
            await channel.get_partial_message(row["message_id"]).edit(
                view=await self.build_board_view(guild, row["announced_at"]), allowed_mentions=NO_MENTIONS
            )
        except discord.NotFound:
            await db.execute("DELETE FROM rate_panels WHERE guild_id = ?", (guild.id,))
        except discord.HTTPException:
            logger.warning("レート戦パネルの更新に失敗しました (guild=%s)", guild.id, exc_info=True)

    async def _retire_panel(self, guild: discord.Guild, row):
        """役目を終えたパネルを片付ける。お知らせを兼ねていたものは文だけ残し、設置直後のものは消す。"""
        channel = guild.get_channel(row["channel_id"])
        if channel is None:
            return
        message = channel.get_partial_message(row["message_id"])
        try:
            if row["announced_at"]:
                await message.edit(view=_retired_view(row["announced_at"]), allowed_mentions=NO_MENTIONS)
            else:
                await message.delete()
        except discord.HTTPException:
            pass

    async def _end_session(self, guild_id: int, user_id: int, started_at: str, ended_at: datetime.datetime, reason: str):
        await db.execute(
            "INSERT INTO rate_session_log (guild_id, user_id, started_at, ended_at, end_reason) VALUES (?, ?, ?, ?, ?)",
            (guild_id, user_id, started_at, _iso(ended_at), reason),
        )
        await db.execute(
            "DELETE FROM rate_active_sessions WHERE guild_id = ? AND user_id = ?", (guild_id, user_id)
        )

    # --- ボタン処理 ---
    async def handle_start(self, interaction: discord.Interaction):
        guild = interaction.guild
        async with self.locks[guild.id]:
            row = await db.fetchone(
                "SELECT started_at FROM rate_active_sessions WHERE guild_id = ? AND user_id = ?",
                (guild.id, interaction.user.id),
            )
            if row:
                ts = int(_parse(row["started_at"]).timestamp())
                await interaction.response.send_message(
                    f"すでにレート戦中です（<t:{ts}:t> から）。終わったら「やめる」を押してください。", ephemeral=True
                )
                return

            now_iso = _iso(_utcnow())
            await db.execute(
                "INSERT INTO rate_active_sessions (guild_id, user_id, started_at) VALUES (?, ?, ?)",
                (guild.id, interaction.user.id, now_iso),
            )
            await interaction.response.send_message(
                "レート戦を開始しました！がんばってください。\n"
                f"-# 終わったら「やめる」を押してください（押し忘れても{AUTO_END_HOURS}時間で自動終了します）。",
                ephemeral=True,
            )

            # お知らせとパネルを1つのメッセージで投稿（匿名・メンションなし）
            old = await self._get_panel(guild.id)
            channel = (guild.get_channel(old["channel_id"]) if old else None) or interaction.channel
            try:
                message = await channel.send(
                    view=await self.build_board_view(guild, now_iso), allowed_mentions=NO_MENTIONS
                )
            except discord.HTTPException:
                logger.warning("レート戦開始のお知らせに失敗しました (guild=%s)", guild.id, exc_info=True)
                await self._refresh_registered_panel(guild)
                return
            await db.execute(
                "INSERT OR REPLACE INTO rate_panels (guild_id, channel_id, message_id, announced_at) VALUES (?, ?, ?, ?)",
                (guild.id, channel.id, message.id, now_iso),
            )
            if old:
                await self._retire_panel(guild, old)

    async def handle_stop(self, interaction: discord.Interaction):
        guild = interaction.guild
        async with self.locks[guild.id]:
            row = await db.fetchone(
                "SELECT started_at FROM rate_active_sessions WHERE guild_id = ? AND user_id = ?",
                (guild.id, interaction.user.id),
            )
            if not row:
                await interaction.response.send_message(
                    "今はレート戦中ではありません。始めるときは「レート戦を始める」を押してください。", ephemeral=True
                )
                return

            now = _utcnow()
            await self._end_session(guild.id, interaction.user.id, row["started_at"], now, "manual")
            feedback = (
                f"おつかれさまでした！今回のレート戦は **{_fmt_duration((now - _parse(row['started_at'])).total_seconds())}** でした。"
            )
            panel = await self._get_panel(guild.id)
            if panel and panel["message_id"] == interaction.message.id:
                await interaction.response.edit_message(
                    view=await self.build_board_view(guild, panel["announced_at"]), allowed_mentions=NO_MENTIONS
                )
                await interaction.followup.send(feedback, ephemeral=True)
            else:
                await interaction.response.send_message(feedback, ephemeral=True)
                await self._refresh_registered_panel(guild)

    # --- 押し忘れの自動終了・日付切り替え時の表示更新 ---
    @tasks.loop(minutes=5)
    async def maintenance_loop(self):
        now = _utcnow()
        cutoff = now - datetime.timedelta(hours=AUTO_END_HOURS)
        expired = await db.fetchall(
            "SELECT guild_id, user_id, started_at FROM rate_active_sessions WHERE started_at < ?",
            (_iso(cutoff),),
        )
        guild_ids = {row["guild_id"] for row in expired}
        for row in expired:
            async with self.locks[row["guild_id"]]:
                # 押し忘れなので、終了時刻は上限時間ちょうどとして記録する
                ended_at = _parse(row["started_at"]) + datetime.timedelta(hours=AUTO_END_HOURS)
                await self._end_session(row["guild_id"], row["user_id"], row["started_at"], ended_at, "timeout")

        day_start = _business_day_start(now)
        if self._last_day_start is not None and day_start != self._last_day_start:
            guild_ids |= {row["guild_id"] for row in await db.fetchall("SELECT guild_id FROM rate_panels")}
        self._last_day_start = day_start

        for guild_id in guild_ids:
            guild = self.bot.get_guild(guild_id)
            if guild:
                async with self.locks[guild_id]:
                    await self._refresh_registered_panel(guild)

    @maintenance_loop.before_loop
    async def before_maintenance_loop(self):
        await self.bot.wait_until_ready()

    # --- 管理者コマンド ---
    @commands.command(name="レート戦パネル設置")
    @commands.guild_only()
    @commands.has_permissions(manage_channels=True)
    async def setup_rate_panel(self, ctx: commands.Context):
        async with self.locks[ctx.guild.id]:
            old = await self._get_panel(ctx.guild.id)
            message = await ctx.send(
                view=await self.build_board_view(ctx.guild), allowed_mentions=NO_MENTIONS, silent=True
            )
            await db.execute(
                "INSERT OR REPLACE INTO rate_panels (guild_id, channel_id, message_id, announced_at) VALUES (?, ?, ?, NULL)",
                (ctx.guild.id, ctx.channel.id, message.id),
            )
            if old:
                await self._retire_panel(ctx.guild, old)

    @setup_rate_panel.error
    async def setup_rate_panel_error(self, ctx: commands.Context, error: commands.CommandError):
        if isinstance(error, commands.MissingPermissions):
            await ctx.send("❌ このコマンドを実行するには`チャンネルの管理`権限が必要です。")
        elif isinstance(error, commands.NoPrivateMessage):
            await ctx.send("❌ このコマンドはサーバー内でのみ使えます。")
        else:
            raise error


async def setup(bot: commands.Bot):
    await bot.add_cog(RateMatchCog(bot))
