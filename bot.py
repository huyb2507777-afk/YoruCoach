"""Discord Bot for Valorant VOD Review Coach with embedded aiohttp health-check server."""

from __future__ import annotations

import asyncio
import logging
import os
import uuid

import discord
from aiohttp import web
from dotenv import load_dotenv

from analyzer import ValorantCoachAnalyzer, VodReviewResult

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("valorant-vod-coach")

SUPPORTED_VIDEO_EXTS = (".mp4", ".mov", ".webm")
VALORANT_RED = 0xFF4655
THREAD_NAME_MAX_LEN = 95
EMBED_FIELD_MAX_LEN = 1024
EMBED_DESC_MAX_LEN = 4096
DISCORD_MESSAGE_MAX_LEN = 2000
MAX_CONCURRENT_REVIEWS = 2
THREAD_HISTORY_LIMIT = 15

REACTION_PROCESSING = "⏳"
REACTION_DONE = "✅"
REACTION_ERROR = "❌"


def _truncate(text: str, limit: int) -> str:
    """Safely truncate text to Discord's character limits."""
    cleaned = (text or "").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 1)].rstrip() + "…"


def _build_thread_name(summary: str) -> str:
    """Build a short, readable thread title from the VOD review summary."""
    first_line = (summary or "").strip().splitlines()[0].strip() if summary else ""
    if not first_line:
        return "VOD Review"
    # Prefer the first sentence when it is reasonably short.
    for sep in (". ", "! ", "? "):
        if sep in first_line:
            candidate = first_line.split(sep, 1)[0].strip()
            if 12 <= len(candidate) <= THREAD_NAME_MAX_LEN:
                return candidate
    return _truncate(first_line, THREAD_NAME_MAX_LEN)


def _format_review_embed(
    result: VodReviewResult,
    player_rank: str,
    model: str,
) -> discord.Embed:
    """Format a structured VOD review into a mobile-friendly Vietnamese Discord Embed."""
    embed = discord.Embed(
        title=f"🎯 VOD Review — Rank {player_rank}",
        description=_truncate(result.summary, EMBED_DESC_MAX_LEN),
        color=VALORANT_RED,
    )
    embed.add_field(
        name="🧭 Positioning & Escape",
        value=_truncate(result.positioning_and_escape, EMBED_FIELD_MAX_LEN),
        inline=False,
    )
    embed.add_field(
        name="🎯 Crosshair & Peek",
        value=_truncate(result.crosshair_and_peek, EMBED_FIELD_MAX_LEN),
        inline=False,
    )
    embed.add_field(
        name="🗺️ Minimap & KAST",
        value=_truncate(result.minimap_and_kast, EMBED_FIELD_MAX_LEN),
        inline=False,
    )
    embed.add_field(
        name="🛠️ 1 Cách Sửa Cụ Thể",
        value=_truncate(result.concrete_fix, EMBED_FIELD_MAX_LEN),
        inline=False,
    )

    tags_text = " ".join(f"#{tag}" for tag in result.error_tags) if result.error_tags else "none"
    embed.set_footer(
        text=_truncate(
            f"Tags: {tags_text} • Model: {model} • Reply trong thread để hỏi Coach 1-1",
            2048,
        )
    )
    return embed


def _extract_message_text(msg: discord.Message) -> str:
    """Extract text content plus embed fields so the Coach remembers prior reviews."""
    parts: list[str] = []
    if msg.content and msg.content.strip():
        parts.append(msg.content.strip())
    for embed in msg.embeds:
        if embed.title:
            parts.append(embed.title)
        if embed.description:
            parts.append(embed.description)
        for field in embed.fields:
            parts.append(f"{field.name}: {field.value}")
        if embed.footer and embed.footer.text:
            parts.append(embed.footer.text)
    return "\n".join(parts).strip()


def _split_discord_message(text: str, limit: int = DISCORD_MESSAGE_MAX_LEN) -> list[str]:
    """Split long responses into Discord-safe chunks preferring newline boundaries."""
    remaining = (text or "").strip()
    if not remaining:
        return []
    chunks: list[str] = []
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at < limit // 2:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _build_health_app() -> web.Application:
    """Create the lightweight aiohttp health-check web app for Hugging Face Spaces."""

    async def health_handler(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"}, status=200)

    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    return app


def _find_video_attachment(message: discord.Message) -> discord.Attachment | None:
    """Return the first supported video attachment (.mp4, .mov, .webm)."""
    for attachment in message.attachments:
        if attachment.filename.lower().endswith(SUPPORTED_VIDEO_EXTS):
            return attachment
    return None


class ValorantCoachBot(discord.Client):
    """Discord bot running VOD analysis and health-check HTTP server on one event loop."""

    def __init__(
        self,
        *,
        target_channel_id: int,
        analyzer: ValorantCoachAnalyzer,
        port: int = 7860,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)

        self.target_channel_id = target_channel_id
        self.analyzer = analyzer
        self.port = port
        self._review_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REVIEWS)
        self._web_runner: web.AppRunner | None = None

    async def setup_hook(self) -> None:
        """Start the aiohttp health-check server inside Discord's asyncio event loop."""
        app = _build_health_app()
        self._web_runner = web.AppRunner(app)
        await self._web_runner.setup()
        site = web.TCPSite(self._web_runner, host="0.0.0.0", port=self.port)
        await site.start()
        logger.info("Health-check server listening on 0.0.0.0:%d", self.port)

    async def close(self) -> None:
        """Cleanly shut down the aiohttp server before closing the Discord client."""
        if self._web_runner is not None:
            await self._web_runner.cleanup()
            self._web_runner = None
            logger.info("Health-check server stopped.")
        await super().close()

    async def on_ready(self) -> None:
        fallback_info = (
            f" | Fallback={self.analyzer.fallback_model}"
            if self.analyzer.fallback_model
            else ""
        )
        logger.info(
            "Bot logged in as %s (id=%s) | Target channel=%s | Model=%s%s | Rank=%s",
            self.user,
            self.user.id if self.user else "unknown",
            self.target_channel_id,
            self.analyzer.model,
            fallback_info,
            self.analyzer.player_rank,
        )

    async def _replace_reaction(
        self,
        message: discord.Message,
        remove_emoji: str,
        add_emoji: str,
    ) -> None:
        """Remove a bot reaction and add the next status reaction safely."""
        if self.user is not None:
            try:
                await message.remove_reaction(remove_emoji, self.user)
            except discord.HTTPException:
                pass
        try:
            await message.add_reaction(add_emoji)
        except discord.HTTPException as exc:
            logger.warning("Failed to add reaction %s: %s", add_emoji, exc)

    async def _handle_video_message(
        self,
        message: discord.Message,
        attachment: discord.Attachment,
    ) -> None:
        """Download, analyze, and post a structured VOD review in a new Thread."""
        try:
            await message.add_reaction(REACTION_PROCESSING)
        except discord.HTTPException as exc:
            logger.warning("Failed to add processing reaction: %s", exc)

        _, ext = os.path.splitext(attachment.filename)
        safe_ext = ext.lower() if ext.lower() in SUPPORTED_VIDEO_EXTS else ".mp4"
        raw_path = f"/tmp/vod_raw_{uuid.uuid4().hex}{safe_ext}"
        cleaned_by_analyzer = False

        try:
            async with self._review_semaphore:
                logger.info(
                    "Downloading clip '%s' (%.2f MB) from user %s...",
                    attachment.filename,
                    attachment.size / (1024 * 1024),
                    message.author,
                )
                await attachment.save(raw_path)

                cleaned_by_analyzer = True
                result = await self.analyzer.analyze_video(
                    raw_path,
                    user_context=message.content,
                )

            thread_name = _build_thread_name(result.summary)
            thread = await message.create_thread(
                name=thread_name,
                auto_archive_duration=1440,
            )
            embed = _format_review_embed(
                result=result,
                player_rank=self.analyzer.player_rank,
                model=self.analyzer.model,
            )
            await thread.send(embed=embed)
            await self._replace_reaction(message, REACTION_PROCESSING, REACTION_DONE)
            logger.info("Completed VOD review in thread '%s' (%s)", thread.name, thread.id)

        except Exception as exc:
            logger.exception("Error while reviewing clip '%s': %s", attachment.filename, exc)
            await self._replace_reaction(message, REACTION_PROCESSING, REACTION_ERROR)
            error_msg = _truncate(str(exc) or exc.__class__.__name__, 300)
            try:
                await message.reply(
                    f"❌ Không thể phân tích clip này.\n**Nguyên nhân:** `{error_msg}`",
                    mention_author=False,
                )
            except discord.HTTPException as reply_exc:
                logger.warning("Failed to send error reply: %s", reply_exc)
        finally:
            if not cleaned_by_analyzer and os.path.exists(raw_path):
                try:
                    os.remove(raw_path)
                    logger.info("Cleaned up raw temp file: %s", raw_path)
                except OSError as rm_exc:
                    logger.warning("Failed to remove %s: %s", raw_path, rm_exc)

    async def _collect_thread_history(
        self,
        thread: discord.Thread,
    ) -> list[dict[str, str]]:
        """Read recent thread messages (oldest -> newest) and merge consecutive same-role turns."""
        raw_messages = [
            msg async for msg in thread.history(limit=THREAD_HISTORY_LIMIT, oldest_first=False)
        ]
        raw_messages.reverse()

        history: list[dict[str, str]] = []
        bot_id = self.user.id if self.user else None

        for msg in raw_messages:
            text = _extract_message_text(msg)
            if not text:
                continue
            if bot_id is not None and msg.author.id == bot_id:
                role = "model"
                entry = text
            else:
                role = "user"
                entry = f"{msg.author.display_name}: {text}"

            if history and history[-1]["role"] == role:
                history[-1]["text"] += f"\n\n{entry}"
            else:
                history.append({"role": role, "text": entry})

        return history

    async def _handle_thread_followup(self, message: discord.Message) -> None:
        """Handle 1-1 follow-up questions inside a VOD review thread created by the bot."""
        assert isinstance(message.channel, discord.Thread)
        thread = message.channel

        if not (message.content or "").strip():
            return

        try:
            async with thread.typing():
                history = await self._collect_thread_history(thread)
                reply = await self.analyzer.reply_in_thread(history)

            chunks = _split_discord_message(reply)
            for idx, chunk in enumerate(chunks):
                if idx == 0:
                    await message.reply(chunk, mention_author=False)
                else:
                    await thread.send(chunk)
        except Exception as exc:
            logger.exception("Error during thread follow-up reply: %s", exc)
            error_msg = _truncate(str(exc) or exc.__class__.__name__, 250)
            try:
                await message.reply(
                    f"❌ Coach gặp lỗi khi trả lời: `{error_msg}`",
                    mention_author=False,
                )
            except discord.HTTPException:
                pass

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return

        # Flow 2: Follow-up discussion inside a Thread owned by this bot under TARGET_CHANNEL_ID
        if isinstance(message.channel, discord.Thread):
            if (
                self.user is not None
                and message.channel.parent_id == self.target_channel_id
                and message.channel.owner_id == self.user.id
            ):
                await self._handle_thread_followup(message)
            return

        # Flow 1: New video clip posted directly in TARGET_CHANNEL_ID
        if message.channel.id != self.target_channel_id:
            return

        attachment = _find_video_attachment(message)
        if attachment is None:
            return

        await self._handle_video_message(message, attachment)


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Thiếu biến môi trường bắt buộc: {name}")
    return value


def main() -> None:
    discord_token = _require_env("DISCORD_BOT_TOKEN")
    gemini_api_key = _require_env("GEMINI_API_KEY")
    target_channel_id_raw = _require_env("TARGET_CHANNEL_ID")

    try:
        target_channel_id = int(target_channel_id_raw)
    except ValueError as exc:
        raise RuntimeError("TARGET_CHANNEL_ID phải là một số nguyên (Channel ID).") from exc

    gemini_model = os.getenv("GEMINI_MODEL", "gemini-4-hydrogen").strip() or "gemini-4-hydrogen"
    gemini_fallback_model = os.getenv("GEMINI_FALLBACK_MODEL", "").strip() or None
    player_rank = os.getenv("PLAYER_RANK", "Diamond").strip() or "Diamond"
    port = int(os.getenv("PORT", "7860").strip() or "7860")

    analyzer = ValorantCoachAnalyzer(
        api_key=gemini_api_key,
        model=gemini_model,
        player_rank=player_rank,
        fallback_model=gemini_fallback_model,
    )
    bot = ValorantCoachBot(
        target_channel_id=target_channel_id,
        analyzer=analyzer,
        port=port,
    )
    bot.run(discord_token, log_handler=None)


if __name__ == "__main__":
    main()
