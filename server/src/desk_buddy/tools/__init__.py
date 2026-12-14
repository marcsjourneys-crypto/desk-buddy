"""Tools Claude can call. Register every tool in build_tools()."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import TYPE_CHECKING

from desk_buddy.config import Settings
from desk_buddy.tools.notes import NoteVault, note_tools
from desk_buddy.tools.registry import Tool, ToolRegistry

# Anthropic's strict-schema limits count across every strict tool in one request: at most
# 20 strict tools, 24 optional parameters and 16 union-typed parameters (type arrays or
# anyOf). Skill tools add no optional or union-typed parameter, so only the tool count
# needs a budget: past it, skill tools go without strict (they check their inputs).
MAX_STRICT_TOOLS = 20

if TYPE_CHECKING:
    from desk_buddy.tools.camera import CameraTools
    from desk_buddy.tools.launch import LaunchTools
    from desk_buddy.tools.media import MediaKeys
    from desk_buddy.tools.skill_tools import SkillTools
    from desk_buddy.tools.spotify import MusicTools
    from desk_buddy.tools.timers import TimerTools
    from desk_buddy.tools.youtube import YouTubeTools


def build_tools(
    settings: Settings,
    *,
    music: MusicTools | None = None,
    launch: LaunchTools | None = None,
    youtube: YouTubeTools | None = None,
    media: MediaKeys | None = None,
    skills: SkillTools | None = None,
    timers: TimerTools | None = None,
    camera: CameraTools | None = None,
) -> ToolRegistry:
    """Every tool CARL has, given the settings. Note tools need a vault path; the timer
    tools whenever they are passed in (they aren't computer control); music tools
    are passed in only when computer control is on and Spotify is logged in; the app and
    website tools only when computer control is on (each only if its list isn't empty);
    the YouTube tools only when computer control is on (play_youtube only with a key);
    the media keys whenever computer control is on; the skill tools only when computer
    control is on, SKILLS_DIR is set, uv was found and a skill is approved. The camera's
    look whenever it is passed in, the CAMERA switch is on and a camera is connected now
    (checked here, at build time: it isn't computer control either); the tool checks the
    switch again when it runs."""
    tools: list[Tool] = []
    if settings.obsidian_vault_path:
        vault = NoteVault(
            Path(settings.obsidian_vault_path),
            daily_folder=settings.obsidian_daily_folder,
            ideas_folder=settings.obsidian_ideas_folder,
        )
        tools += note_tools(vault)
    if music is not None:
        tools += music.tools()
    if launch is not None:
        tools += launch.tools()
    if youtube is not None:
        tools += youtube.tools()
    if media is not None:
        tools += media.tools()
    if timers is not None:  # before the skills, so they take the strict budget first
        tools += timers.tools()
    if camera is not None and settings.camera and camera.connected:  # also before skills
        tools += camera.tools()
    if skills is not None:
        budget = MAX_STRICT_TOOLS - sum(1 for t in tools if t.strict)
        for tool in skills.tools():
            if budget > 0:
                budget -= 1
            else:
                tool = dataclasses.replace(tool, strict=False)
            tools.append(tool)
    return ToolRegistry(tools)
