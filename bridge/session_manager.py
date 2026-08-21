"""
Session Manager — persistent ClaudeSDKClient with streaming text blocks.

Key design (matching OpenClaw's approach):
- Text blocks are sent to Telegram AS THEY ARRIVE (not after the full turn)
- Tool calls happen silently between text blocks
- No timeout on the overall turn — work can take 30+ minutes
- Session persists across restarts via resume
"""

import asyncio
import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import List, Callable, Optional, Awaitable
import time

from prompt_builder import PromptBuilder

logger = logging.getLogger(__name__)

# Global autocompaction window for every bot (Cory, 2026-08-06): compact the
# session's context once it reaches this many tokens. The bundled claude CLI
# reads CLAUDE_CODE_AUTO_COMPACT_WINDOW (consumed by its applyAutoCompactWindow)
# and the SDK subprocess inherits our env, so setting it here — shared code that
# runs on every agent's connect AND reconnect — makes it global across all bots
# regardless of launcher (ctl.sh / launchd / manual). setdefault means a
# per-agent config.env value still wins if one is ever set.
os.environ.setdefault("CLAUDE_CODE_AUTO_COMPACT_WINDOW", "500000")

DEFAULT_MODEL = "claude-sonnet-4-6"

# Valid effort (thinking-depth) levels accepted by ClaudeAgentOptions.effort.
# Mirrors claude_agent_sdk.types.EffortLevel (SDK >= 0.2.x adds "xhigh").
VALID_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _load_session_state(path: Path) -> dict:
    try:
        if path.exists():
            data = json.loads(path.read_text())
            logger.info(f"Loaded session state: session_id={data.get('session_id', 'none')}")
            return data
    except Exception as e:
        logger.warning(f"Failed to load session state: {e}")
    return {}


def _save_session_state(path: Path, state: dict):
    try:
        path.write_text(json.dumps(state, indent=2))
        logger.info(f"Saved session state: session_id={state.get('session_id', 'none')}")
    except Exception as e:
        logger.error(f"Failed to save session state: {e}")


def _is_auth_error(text: str) -> bool:
    """Detect an Anthropic API 401/auth failure surfaced as assistant text.

    Claude Code emits auth failures ("Failed to authenticate. API Error: 401 ...")
    as a normal text block instead of exiting the process, so the receive loop
    never sees the subprocess die and the stale OAuth token gets reused on every
    subsequent message. We sniff for it explicitly so send_message() can force a
    fresh subprocess that re-reads ~/.claude credentials.
    """
    if not text:
        return False
    t = text.lower()
    return (
        "authentication_error" in t
        or "invalid authentication credentials" in t
        or "api error: 401" in t
    )


class SessionManager:
    def __init__(self, workspace_dir: str, prompt_builder=None,
                 model: str = None, session_file: str = None,
                 effort: str = None):
        self.workspace_dir = workspace_dir
        self.prompt_builder = prompt_builder or PromptBuilder(workspace_dir)
        self.is_ready = False
        self.last_activity = time.time()
        self._sdk_available = False
        # Track whether model came from explicit config (env). If so, it wins
        # over any saved value in session_state.json — otherwise model bumps in
        # config.env get silently ignored on resume.
        self._model_from_config = model is not None
        self.model = model or DEFAULT_MODEL
        # Effort (thinking depth). None => don't pass an effort flag; let the
        # model/SDK use its default. Same config-vs-saved precedence as model.
        self._effort_from_config = effort is not None
        self.effort = effort
        self._client = None
        self._receiver_task = None
        self._session_id = None
        self._session_file = Path(session_file) if session_file else Path(workspace_dir) / "session_state.json"

        # Streaming state
        self._current_text_blocks: List[str] = []
        self._turn_complete = asyncio.Event()
        self._on_text_block: Optional[Callable[[str], Awaitable[None]]] = None
        self._on_turn_start: Optional[Callable[[], Awaitable[None]]] = None
        self._on_turn_end: Optional[Callable[[], Awaitable[None]]] = None
        self._interrupt_requested = False
        self._last_block_time = time.time()
        self._auth_error = False  # Set when a turn's response is an API 401 auth failure

        # Load persisted state
        state = _load_session_state(self._session_file)
        self._session_id = state.get("session_id")

        # Time-awareness state (Cory, 2026-08-21): the model has no clock, so every
        # turn gets a prepended header with the current datetime plus elapsed time
        # since the last HUMAN message and since the last turn end. Persisted so a
        # bridge restart doesn't amnesia the clock. See _build_time_header().
        self._last_human_ts: Optional[float] = state.get("last_human_ts")
        self._last_turn_end_ts: Optional[float] = state.get("last_turn_end_ts")
        saved_model = state.get("model")
        if saved_model and not self._model_from_config:
            # Only honor saved model when nothing was specified in config.
            # This keeps `/model` runtime overrides sticky across reboots
            # while letting a config.env edit actually take effect.
            self.model = saved_model
        elif saved_model and saved_model != self.model:
            logger.info(
                f"Config model ({self.model}) overrides saved model "
                f"({saved_model}); updating session state."
            )

        saved_effort = state.get("effort")
        if saved_effort and not self._effort_from_config:
            # Same precedence as model: honor a sticky `/effort` override across
            # reboots, but let an explicit config value take priority.
            self.effort = saved_effort
        elif saved_effort and saved_effort != self.effort:
            logger.info(
                f"Config effort ({self.effort}) overrides saved effort "
                f"({saved_effort}); updating session state."
            )

        try:
            from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions
            self._sdk_available = True
            logger.info("Agent SDK loaded")
        except ImportError:
            logger.error("claude-agent-sdk not installed")

    def _persist_state(self):
        """Save session id + model + effort + time-awareness stamps to disk in one place."""
        _save_session_state(self._session_file, {
            "session_id": self._session_id,
            "model": self.model,
            "effort": self.effort,
            "last_human_ts": self._last_human_ts,
            "last_turn_end_ts": self._last_turn_end_ts,
            "updated_at": time.time(),
        })

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        """Compact human duration: 42s, 5m12s, 3h04m, 2d13h."""
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds}s"
        minutes, s = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}m{s:02d}s"
        hours, m = divmod(minutes, 60)
        if hours < 24:
            return f"{hours}h{m:02d}m"
        days, h = divmod(hours, 24)
        return f"{days}d{h}h"

    def _build_time_header(self, source: str) -> str:
        """One-line temporal context prepended to every turn's input.

        The model has no clock; after compaction or a long gap its sense of
        'now' is whatever stale date is left in context (this produced real
        wrong-dated memory writes). The header makes each turn self-locating
        in time and tells the agent whether a human is actually present
        (source: human) or this is machine-initiated (source: inject/...).
        """
        now = time.time()
        now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z (%A)")
        parts = [f"now: {now_str}", f"source: {source}"]
        if self._last_human_ts is not None:
            parts.append(f"{self._fmt_duration(now - self._last_human_ts)} since last human message")
        else:
            parts.append("no prior human message on record")
        if self._last_turn_end_ts is not None:
            parts.append(f"{self._fmt_duration(now - self._last_turn_end_ts)} since last turn end")
        return "[" + " | ".join(parts) + "]"

    def set_callbacks(self,
                      on_text_block: Callable[[str], Awaitable[None]],
                      on_turn_start: Callable[[], Awaitable[None]] = None,
                      on_turn_end: Callable[[], Awaitable[None]] = None):
        """Set callbacks for streaming text blocks to Telegram."""
        self._on_text_block = on_text_block
        self._on_turn_start = on_turn_start
        self._on_turn_end = on_turn_end

    async def start(self) -> bool:
        if not self._sdk_available:
            return False
        await self._connect()
        self.is_ready = True
        logger.info("SessionManager ready (streaming mode)")
        return True

    async def _connect(self):
        from claude_agent_sdk import ClaudeSDKClient, ClaudeAgentOptions

        is_resume = self._session_id is not None

        allowed_tools = ["Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebSearch", "WebFetch"]

        options = ClaudeAgentOptions(
            model=self.model,
            cwd=self.workspace_dir,
            allowed_tools=allowed_tools,
            permission_mode="bypassPermissions",
        )

        # Opt-in "Claude in Chrome" integration (per-agent via ENABLE_CHROME in config.env).
        # Renders `--chrome` on the CLI, which pairs with the Chrome extension and exposes
        # mcp__claude-in-chrome__* tools. Off by default so other agents don't fight over the extension.
        if os.getenv("ENABLE_CHROME", "").strip().lower() in ("1", "true", "yes", "on"):
            options.extra_args = {"chrome": None}
            options.allowed_tools = allowed_tools + ["mcp__claude-in-chrome"]
            logger.info("Claude-in-Chrome integration ENABLED (--chrome)")

        # Only set effort when explicitly chosen; None keeps model/SDK default.
        if self.effort:
            options.effort = self.effort
            logger.info(f"Effort level set to '{self.effort}'")

        if self._session_id:
            # Resume existing session — it already has the system prompt
            options.resume = self._session_id
            logger.info(f"Resuming session: {self._session_id} (no new system prompt)")
        else:
            # New session — set the system prompt
            options.system_prompt = self.prompt_builder.build_system_prompt(is_resume=False)
            logger.info(f"New session with system prompt ({len(options.system_prompt)} chars)")

        self._client = ClaudeSDKClient(options=options)
        await self._client.connect()
        logger.info(f"ClaudeSDKClient connected (model={self.model}, effort={self.effort or 'default'}, resume={self._session_id or 'new'})")

        self._receiver_task = asyncio.create_task(self._receive_loop())

    async def _receive_loop(self):
        """Background task that processes streaming messages from Claude.
        
        Key: AssistantMessage text blocks are forwarded to Telegram IMMEDIATELY
        rather than waiting for the full turn to complete.
        """
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

        try:
            async for msg in self._client.receive_messages():
                if isinstance(msg, SystemMessage):
                    self._capture_session_id_from_system(msg)
                    self._check_compaction(msg)

                elif isinstance(msg, AssistantMessage):
                    self._capture_session_id_from_assistant(msg)

                    # SUBAGENT FILTER (2026-07-26). Text produced INSIDE a Task/Agent
                    # subagent carries a non-None parent_tool_use_id — SDK contract:
                    # "Always None for top-level conversation messages". Subagent output
                    # is internal working chatter and must never reach Telegram.
                    # This was leaking BEFORE the out-of-band fix (verified live: a probe
                    # subagent replying "SUBAGENT_PROBE_OK" was delivered to the user).
                    if getattr(msg, "parent_tool_use_id", None) is not None:
                        logger.info(
                            f"Filtered subagent text (parent_tool_use_id={msg.parent_tool_use_id})"
                        )
                        continue

                    # Extract text from this message and stream it out
                    if hasattr(msg, 'content'):
                        text_parts = []
                        for block in msg.content:
                            if hasattr(block, 'text') and block.text:
                                text_parts.append(block.text)
                        
                        if text_parts:
                            text = '\n'.join(text_parts)

                            if _is_auth_error(text):
                                # Don't stream the raw 401 to the user — flag it so
                                # send_message() can reconnect (fresh subprocess =
                                # fresh credentials) and retry the turn.
                                self._auth_error = True
                                logger.warning(f"Auth error (401) in assistant text: {text[:120]}")
                            else:
                                self._current_text_blocks.append(text)
                                self._last_block_time = time.time()

                                # Stream this block to Telegram immediately
                                if self._on_text_block:
                                    try:
                                        await self._on_text_block(text)
                                    except Exception as e:
                                        logger.error(f"Error in text block callback: {e}")

                elif isinstance(msg, ResultMessage):
                    # Turn complete
                    self._last_turn_end_ts = time.time()
                    self._persist_state()
                    logger.info(f"Turn complete: {len(self._current_text_blocks)} text blocks")
                    if self._on_turn_end:
                        try:
                            await self._on_turn_end()
                        except Exception as e:
                            logger.error(f"Error in turn_end callback: {e}")
                    self._turn_complete.set()

        except Exception as e:
            logger.error(f"Receive loop error: {e}")
            self._turn_complete.set()
        
        # If we get here, the stream ended (Claude Code process exited)
        logger.warning("Receive loop ended — Claude Code stream closed. Will reconnect on next message.")
        self._client = None  # Mark as disconnected

    def _capture_session_id_from_system(self, msg):
        if hasattr(msg, 'data') and isinstance(msg.data, dict):
            sid = msg.data.get('session_id') or msg.data.get('sessionId')
            if sid and sid != self._session_id:
                self._session_id = sid
                self._persist_state()
                logger.info(f"Captured session ID: {sid}")

    def _check_compaction(self, msg):
        """Detect compaction events and trigger background dreaming."""
        try:
            # SystemMessage may have subtype as attribute or in data dict
            subtype = getattr(msg, 'subtype', None)
            if not subtype and hasattr(msg, 'data') and isinstance(msg.data, dict):
                subtype = msg.data.get('subtype')
            
            if subtype == 'compact_boundary':
                logger.info("🌙 Compaction detected — triggering background dream cycle")
                # Run dreaming as a background subprocess so it doesn't block
                import subprocess
                bridge_dir = Path(__file__).parent.parent
                dream_script = bridge_dir / "dream.sh"
                agent_dir = self._session_file.parent if self._session_file else None
                
                if dream_script.exists() and agent_dir:
                    agent_name = agent_dir.name
                    subprocess.Popen(
                        [str(dream_script), agent_name],
                        cwd=str(bridge_dir),
                        stdout=open(agent_dir / "dream.log", "a"),
                        stderr=subprocess.STDOUT,
                        start_new_session=True,  # Fully detach
                    )
                    logger.info(f"🌙 Dream process launched for {agent_name}")
                else:
                    logger.warning(f"Cannot dream: script={dream_script.exists()}, agent_dir={agent_dir}")
        except Exception as e:
            logger.error(f"Error checking compaction: {e}")

    def _capture_session_id_from_assistant(self, msg):
        if hasattr(msg, 'session_id') and msg.session_id and msg.session_id != self._session_id:
            self._session_id = msg.session_id
            self._persist_state()
            logger.info(f"Captured session ID from assistant: {msg.session_id}")

    async def _reconnect(self):
        logger.info("Reconnecting ClaudeSDKClient...")
        try:
            if self._receiver_task:
                self._receiver_task.cancel()
                try:
                    await self._receiver_task
                except (asyncio.CancelledError, Exception):
                    pass
            if self._client:
                await self._client.disconnect()
        except Exception as e:
            logger.warning(f"Error during disconnect: {e}")

        self._client = None
        self._receiver_task = None
        await self._connect()

    async def stop(self):
        if self._session_id:
            self._persist_state()

        if self._receiver_task:
            self._receiver_task.cancel()
            try:
                await self._receiver_task
            except (asyncio.CancelledError, Exception):
                pass
        if self._client:
            await self._client.disconnect()
        self.is_ready = False
        logger.info("SessionManager stopped")

    async def send_message(self, message: str, source: str = "human") -> str:
        """Send a message. Text blocks stream to Telegram via callbacks.

        `source` tags who initiated the turn ("human" for Telegram messages,
        "inject" / caller-supplied for /inject wake triggers). It is surfaced in
        the prepended time header and only source=="human" advances last_human_ts.

        Returns the full concatenated response (for compatibility),
        but the real delivery happens through on_text_block callbacks.

        Watchdog: if no text block arrives for 120s, sends a status update
        so the user knows we're still working (not frozen).
        Hard timeout at 600s to prevent infinite hangs.
        """
        if not self._sdk_available:
            return "Session not connected"

        # Auto-reconnect if client died
        if not self._client:
            logger.info("Client disconnected — reconnecting before send")
            try:
                await self._reconnect()
            except Exception as e:
                logger.error(f"Reconnect failed: {e}")
                return f"Session reconnect failed: {e}"

        # Prepend temporal context BEFORE updating last_human_ts so the header
        # reflects the gap this message is arriving after, not zero.
        header = self._build_time_header(source)
        if source == "human":
            self._last_human_ts = time.time()
            self._persist_state()
        message = f"{header}\n{message}"

        # One retry: if a turn comes back as an API 401 auth failure, the current
        # subprocess is holding a stale OAuth token. _reconnect() spawns a fresh
        # subprocess that re-reads ~/.claude credentials, then we replay the turn.
        MAX_ATTEMPTS = 2

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                self.last_activity = time.time()
                self._current_text_blocks = []
                self._turn_complete.clear()
                self._interrupt_requested = False  # Clear any stale interrupt from previous turn
                self._auth_error = False
                self._last_block_time = time.time()

                logger.info(f"Sending message ({len(message)} chars), model={self.model}, attempt={attempt}")

                # Only fire turn_start on the first attempt (a retry is transparent).
                if attempt == 1 and self._on_turn_start:
                    try:
                        await self._on_turn_start()
                    except Exception as e:
                        logger.error(f"Error in turn_start callback: {e}")

                # Send the user message
                await self._client.query(message)

                # Wait for turn to complete with watchdog status updates
                WATCHDOG_INTERVAL = 120  # Send status every 2 min of silence

                while not self._turn_complete.is_set():
                    # Check for interrupt (user sent new message)
                    if self._interrupt_requested:
                        logger.info("Interrupt requested — abandoning current turn")
                        self._interrupt_requested = False
                        return None  # Signal to caller: interrupted, don't send response

                    try:
                        await asyncio.wait_for(
                            self._turn_complete.wait(),
                            timeout=WATCHDOG_INTERVAL
                        )
                    except asyncio.TimeoutError:
                        # Check interrupt again after wait
                        if self._interrupt_requested:
                            logger.info("Interrupt requested during watchdog wait")
                            self._interrupt_requested = False
                            return None

                        elapsed = time.time() - self._last_block_time
                        mins = int(elapsed // 60)
                        logger.info(f"Watchdog: {elapsed:.0f}s since last text block ({mins}m)")
                        if self._on_text_block and mins >= 2:
                            await self._on_text_block(f"⏳ Still working... ({mins}m elapsed, running tools)")

                # Auth-failure recovery: reconnect with fresh credentials and retry once.
                if self._auth_error and attempt < MAX_ATTEMPTS:
                    logger.warning("Auth 401 in response — reconnecting with fresh credentials and retrying turn")
                    if self._on_text_block:
                        try:
                            await self._on_text_block("🔑 Refreshing session credentials, one moment…")
                        except Exception:
                            pass
                    await self._reconnect()
                    continue

                if self._auth_error:
                    logger.error("Auth 401 persists after reconnect — Claude Code login needs re-auth")
                    return ("🔑 Authentication is failing (API 401) even after a session refresh. "
                            "The Claude Code login on the host likely needs re-auth — run `claude` "
                            "and `/login` there, then message me again.")

                response = "\n\n".join(self._current_text_blocks).strip()
                if not response:
                    response = "(No text response — tool work completed silently)"

                logger.info(f"Done: {len(message)}>{len(response)} chars, {len(self._current_text_blocks)} blocks")
                return response

            except Exception as e:
                logger.error(f"Query error: {e}")
                try:
                    await self._reconnect()
                except Exception as re:
                    logger.error(f"Reconnect failed: {re}")
                return f"Error: {str(e)}"

    def request_interrupt(self):
        """Request that the current turn be abandoned so a new message can be processed."""
        if not self._turn_complete.is_set():
            logger.info("Interrupt requested by user")
            self._interrupt_requested = True

    async def stop_current_task(self) -> str:
        """Send interrupt signal to Claude Code to abort the current tool call.
        
        This actually sends SIGINT to the subprocess, which makes Claude Code
        abort whatever tool it's running and return a text response acknowledging
        the interruption. The session stays alive.
        """
        if not self._client:
            return "No active session"
        
        if self._turn_complete.is_set():
            return "Nothing running right now"
        
        try:
            logger.info("Sending interrupt signal to Claude Code")
            await self._client.interrupt()
            self._interrupt_requested = True  # Also set flag so send_message loop exits
            return "Stop signal sent — Claude will abort current work"
        except Exception as e:
            logger.error(f"Error sending interrupt: {e}")
            return f"Failed to stop: {e}"

    def set_model(self, model: str) -> str:
        old_model = self.model
        self.model = model
        self._persist_state()
        logger.info(f"Model changed: {old_model} -> {model}")
        asyncio.create_task(self._reconnect())
        return f"Model changed: {old_model} -> {model}"

    def set_effort(self, effort: str) -> str:
        """Change the thinking-effort level and reconnect so it takes effect.

        `effort` must be one of VALID_EFFORTS. The change is persisted and the
        Claude subprocess is reconnected (a new turn picks up the new options).
        """
        effort = (effort or "").strip().lower()
        if effort not in VALID_EFFORTS:
            return (f"Invalid effort '{effort}'. "
                    f"Choose one of: {', '.join(VALID_EFFORTS)}")
        old_effort = self.effort or "default"
        self.effort = effort
        self._persist_state()
        logger.info(f"Effort changed: {old_effort} -> {effort}")
        asyncio.create_task(self._reconnect())
        return f"Effort changed: {old_effort} -> {effort}"

    def get_status(self) -> dict:
        connected = self._client is not None and self._receiver_task is not None
        return {
            "ready": self.is_ready,
            "sdk_available": self._sdk_available,
            "model": self.model,
            "effort": self.effort or "default",
            "connected": connected,
            "session_id": self._session_id or "none",
            "last_activity": self.last_activity,
        }
