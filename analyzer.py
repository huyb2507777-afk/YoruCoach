"""Async video compression with FFmpeg and Gemini analysis using google-genai SDK."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field, field_validator

from prompts import (
    build_vod_user_prompt,
    get_thread_chat_system_prompt,
    get_vod_system_prompt,
)

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 2
FILE_PROCESSING_TIMEOUT_SECONDS = 180
TRANSIENT_HTTP_CODES = {500, 502, 503, 504}
NON_RETRYABLE_HTTP_CODES = {400, 401, 403, 404, 429}
RETRY_DELAYS_SECONDS = (3, 6, 12)
TRANSIENT_ERROR_MARKERS = (
    "503",
    "unavailable",
    "high demand",
    "overloaded",
    "internal",
    "deadline_exceeded",
)


def _is_transient_gemini_error(exc: Exception) -> bool:
    """Return True only for temporary server/network errors worth retrying."""
    code = getattr(exc, "code", None)
    if code is None:
        code = getattr(exc, "status_code", None)
    if code is not None:
        try:
            code_int = int(code)
            if code_int in NON_RETRYABLE_HTTP_CODES:
                return False
            if code_int in TRANSIENT_HTTP_CODES:
                return True
        except (TypeError, ValueError):
            pass

    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True

    msg = str(exc).lower()
    if any(f"{c} " in msg for c in NON_RETRYABLE_HTTP_CODES):
        return False
    return any(marker in msg for marker in TRANSIENT_ERROR_MARKERS)


class VodReviewResult(BaseModel):
    """Structured JSON output schema returned by Gemini for a Valorant VOD."""

    summary: str = Field(
        description="Tóm tắt ngắn gọn 1-2 câu về pha xử lý và lỗi cốt lõi."
    )
    positioning_and_escape: str = Field(
        description="Phân tích góc đứng, độ hở và đường rút về cover sau khi bắn hụt."
    )
    crosshair_and_peek: str = Field(
        description="Phân tích crosshair placement, cách peek/swing và tách góc."
    )
    minimap_and_kast: str = Field(
        description="Phân tích minimap, vị trí đồng đội, spacing và rủi ro tụt KAST."
    )
    concrete_fix: str = Field(
        description="Đúng 1 cách sửa cụ thể: đứng góc nào, timing nào hoặc xả skill gì."
    )
    error_tags: list[str] = Field(
        default_factory=list,
        description="Tối đa 3 tag tiếng Anh dạng snake_case (vd: dry_peek, untraded_death).",
    )

    @field_validator("error_tags", mode="before")
    @classmethod
    def normalize_error_tags(cls, value: Any) -> list[str]:
        """Normalize tags to lowercase snake_case, deduplicate, and cap at 3."""
        if not value:
            return []
        if isinstance(value, str):
            raw_items = [value]
        elif isinstance(value, list):
            raw_items = value
        else:
            return []

        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            tag = str(item).strip().lower()
            tag = tag.lstrip("#")
            tag = re.sub(r"[\s\-/]+", "_", tag)
            tag = re.sub(r"[^a-z0-9_]", "", tag)
            tag = re.sub(r"_+", "_", tag).strip("_")
            if tag and tag not in seen:
                seen.add(tag)
                cleaned.append(tag)
            if len(cleaned) >= 3:
                break
        return cleaned


def _safe_remove(path: str | None) -> None:
    """Remove a temporary file if it exists without raising on failure."""
    if not path:
        return
    try:
        if os.path.exists(path):
            os.remove(path)
            logger.info("Removed temp file: %s", path)
    except OSError as exc:
        logger.warning("Failed to remove temp file %s: %s", path, exc)


def _get_file_state_name(file_obj: Any) -> str:
    """Extract uppercase state string safely from enum or string."""
    state = getattr(file_obj, "state", None)
    if state is None:
        return ""
    name = getattr(state, "name", None)
    if name:
        return str(name).upper()
    return str(state).split(".")[-1].upper()


async def compress_video(input_path: str, output_path: str) -> str:
    """Compress video to 720p @ 12 fps with lightweight audio without blocking the event loop."""
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "28",
        "-vf",
        "scale=-2:720,fps=12",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-movflags",
        "+faststart",
        output_path,
    ]
    logger.info("Starting FFmpeg compression: %s -> %s", input_path, output_path)
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()

    if process.returncode != 0:
        err_text = stderr.decode("utf-8", errors="replace").strip()
        tail = err_text[-600:] if len(err_text) > 600 else err_text
        raise RuntimeError(f"FFmpeg nén video thất bại (exit {process.returncode}): {tail}")

    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        raise RuntimeError("FFmpeg hoàn tất nhưng file đầu ra trống hoặc không tồn tại.")

    orig_mb = os.path.getsize(input_path) / (1024 * 1024)
    comp_mb = os.path.getsize(output_path) / (1024 * 1024)
    logger.info("Compressed video: %.2f MB -> %.2f MB", orig_mb, comp_mb)
    return output_path


class ValorantCoachAnalyzer:
    """Handles video compression, Gemini File API lifecycle, and coach inference."""

    def __init__(
        self,
        api_key: str,
        model: str = "gemini-4-hydrogen",
        player_rank: str = "Diamond",
        fallback_model: str | None = None,
    ) -> None:
        self.client = genai.Client(api_key=api_key)
        self.model = model
        self.player_rank = player_rank
        cleaned_fallback = (fallback_model or "").strip()
        self.fallback_model = (
            cleaned_fallback if cleaned_fallback and cleaned_fallback != model else None
        )

    async def _generate_content_with_retry(
        self,
        *,
        contents: Any,
        config: types.GenerateContentConfig,
    ) -> Any:
        """Call generate_content with exponential backoff retry and optional fallback model."""
        models_to_try = [self.model]
        if self.fallback_model:
            models_to_try.append(self.fallback_model)

        last_exc: Exception | None = None
        for model_idx, model_name in enumerate(models_to_try):
            total_attempts = len(RETRY_DELAYS_SECONDS) + 1
            for attempt in range(total_attempts):
                try:
                    return await self.client.aio.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=config,
                    )
                except Exception as exc:
                    last_exc = exc
                    if not _is_transient_gemini_error(exc):
                        raise

                    if attempt < len(RETRY_DELAYS_SECONDS):
                        delay = RETRY_DELAYS_SECONDS[attempt]
                        logger.warning(
                            "Transient Gemini error on model=%s (attempt %d/%d): %s — retrying in %ds",
                            model_name,
                            attempt + 1,
                            total_attempts,
                            str(exc)[:200],
                            delay,
                        )
                        await asyncio.sleep(delay)
                    elif model_idx < len(models_to_try) - 1:
                        next_model = models_to_try[model_idx + 1]
                        logger.warning(
                            "Exhausted retries on model=%s (%s) — falling back to model=%s",
                            model_name,
                            str(exc)[:200],
                            next_model,
                        )
                        break
                    else:
                        raise

        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Không có model Gemini khả dụng để gọi API.")

    async def _wait_for_active_file(self, file_name: str) -> Any:
        """Poll Gemini File API until the uploaded video transitions to ACTIVE."""
        deadline = time.monotonic() + FILE_PROCESSING_TIMEOUT_SECONDS
        while True:
            file_info = await self.client.aio.files.get(name=file_name)
            state_name = _get_file_state_name(file_info)
            logger.info("Gemini file %s state: %s", file_name, state_name)

            if state_name == "ACTIVE":
                return file_info
            if state_name == "FAILED":
                error_detail = getattr(file_info, "error", None)
                raise RuntimeError(
                    f"Gemini File API xử lý video thất bại ({error_detail or 'FAILED'})."
                )
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    f"Quá thời gian chờ ({FILE_PROCESSING_TIMEOUT_SECONDS}s) Gemini xử lý video."
                )

            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def analyze_video(
        self,
        raw_video_path: str,
        user_context: str | None = None,
    ) -> VodReviewResult:
        """Compress, upload, analyze a Valorant clip, and always clean up local & remote files."""
        compressed_path = f"/tmp/vod_compressed_{uuid.uuid4().hex}.mp4"
        uploaded_file: Any = None

        try:
            await compress_video(raw_video_path, compressed_path)

            logger.info("Uploading compressed video to Gemini File API...")
            uploaded_file = await self.client.aio.files.upload(
                file=compressed_path,
                config=types.UploadFileConfig(mime_type="video/mp4"),
            )
            logger.info("Uploaded file name: %s", uploaded_file.name)

            if _get_file_state_name(uploaded_file) != "ACTIVE":
                uploaded_file = await self._wait_for_active_file(uploaded_file.name)

            config = types.GenerateContentConfig(
                system_instruction=get_vod_system_prompt(self.player_rank),
                media_resolution=types.MediaResolution.MEDIA_RESOLUTION_HIGH,
                response_mime_type="application/json",
                response_schema=VodReviewResult,
                temperature=0.3,
            )

            logger.info(
                "Calling model=%s for VOD review (rank=%s)...",
                self.model,
                self.player_rank,
            )
            response = await self._generate_content_with_retry(
                contents=[uploaded_file, build_vod_user_prompt(user_context)],
                config=config,
            )

            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, VodReviewResult):
                return parsed

            raw_text = (getattr(response, "text", None) or "").strip()
            if not raw_text:
                raise RuntimeError("Gemini trả về nội dung rỗng khi phân tích clip.")
            return VodReviewResult.model_validate_json(raw_text)

        finally:
            if uploaded_file is not None and getattr(uploaded_file, "name", None):
                try:
                    await self.client.aio.files.delete(name=uploaded_file.name)
                    logger.info("Deleted remote Gemini file: %s", uploaded_file.name)
                except Exception as exc:
                    logger.warning(
                        "Failed to delete remote Gemini file %s: %s",
                        uploaded_file.name,
                        exc,
                    )

            _safe_remove(compressed_path)
            _safe_remove(raw_video_path)

    async def reply_in_thread(self, history: list[dict[str, str]]) -> str:
        """Continue 1-1 coaching conversation using recent thread messages as context."""
        contents: list[types.Content] = []
        for turn in history:
            text = (turn.get("text") or "").strip()
            if not text:
                continue
            role = "model" if turn.get("role") == "model" else "user"
            contents.append(
                types.Content(role=role, parts=[types.Part.from_text(text=text)])
            )

        if not contents:
            raise ValueError("Lịch sử hội thoại trong thread trống.")

        config = types.GenerateContentConfig(
            system_instruction=get_thread_chat_system_prompt(self.player_rank),
            temperature=0.4,
        )

        response = await self._generate_content_with_retry(
            contents=contents,
            config=config,
        )
        reply = (getattr(response, "text", None) or "").strip()
        if not reply:
            return "Mình chưa đọc rõ ý bạn, bạn nói cụ thể hơn về thời điểm trong clip nhé."
        return reply
