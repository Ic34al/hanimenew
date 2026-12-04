from __future__ import annotations

import shutil
from functools import lru_cache


@lru_cache(maxsize=1)
def ensure_ffmpeg() -> tuple[str, str]:
    """Ensure ffmpeg and ffprobe exist even on minimal Heroku Python dynos."""
    try:
        import static_ffmpeg
        static_ffmpeg.add_paths(weak=True)
    except Exception as exc:
        raise RuntimeError(
            "Could not install the bundled FFmpeg runtime. Check outbound network "
            "access from the Heroku dyno and reinstall requirements."
        ) from exc

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        raise RuntimeError("FFmpeg runtime setup did not provide ffmpeg and ffprobe.")
    return ffmpeg, ffprobe
