"""
UniChat Agent Bot adapter.

Receives webhook events from UniChat and replies as an
AI agent bot via the UniChat API.
"""

import asyncio
import json
import logging
import os
from typing import Any, Dict, Optional

try:
    from aiohttp import web, ClientSession, ClientTimeout

    AIOHTTP_AVAILABLE = True
except ImportError:
    AIOHTTP_AVAILABLE = False
    web = None
    ClientSession = None

from gateway.config import Platform
from gateway.platforms.base import (
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
)
from gateway.platforms.helpers import strip_markdown
from gateway.session import SessionSource

logger = logging.getLogger(__name__)

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8647
DEFAULT_WEBHOOK_PATH = "/webhooks/unichat"


def check_unichat_requirements() -> bool:
    return AIOHTTP_AVAILABLE


class UniChatAdapter(BasePlatformAdapter):
    """UniChat Agent Bot adapter.

    Listens for UniChat webhook events, processes them through
    the Hermes agent, and replies via the UniChat API.
    """

    splits_long_messages = False
    supports_code_blocks = True

    def __init__(self, config):
        super().__init__(config, Platform("unichat"))
        self._base_url: str = ""
        self._admin_token: str = ""
        self._webhook_secret: str = ""
        self._host: str = DEFAULT_HOST
        self._port: int = DEFAULT_PORT
        self._webhook_path: str = DEFAULT_WEBHOOK_PATH
        self._runner: Optional[web.AppRunner] = None
        self._http_client: Optional[ClientSession] = None
        self._account_id: Optional[int] = None
        self._background_tasks: set = set()

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        if not AIOHTTP_AVAILABLE:
            logger.error("[UniChat] aiohttp not installed")
            return False

        self._base_url = os.getenv("UNICHAT_BASE_URL", "").rstrip("/")
        self._admin_token = os.getenv("UNICHAT_ADMIN_TOKEN", "")
        self._webhook_secret = os.getenv("UNICHAT_WEBHOOK_SECRET", "")

        if not self._base_url:
            logger.error("[UniChat] UNICHAT_BASE_URL is not set")
            return False
        if not self._admin_token:
            logger.error("[UniChat] UNICHAT_ADMIN_TOKEN is not set")
            return False
        if not self._webhook_secret:
            logger.error("[UniChat] UNICHAT_WEBHOOK_SECRET is not set")
            return False

        extra = getattr(self.config, "extra", {}) or {}
        self._host = extra.get("host", os.getenv("UNICHAT_WEBHOOK_HOST", DEFAULT_HOST))
        self._port = int(
            extra.get("port", os.getenv("UNICHAT_WEBHOOK_PORT", str(DEFAULT_PORT)))
        )
        self._webhook_path = extra.get(
            "path", os.getenv("UNICHAT_WEBHOOK_PATH", DEFAULT_WEBHOOK_PATH)
        )
        self._account_id = extra.get("account_id")

        self._http_client = ClientSession(
            base_url=self._base_url,
            timeout=ClientTimeout(total=30),
            headers={
                "Authorization": f"Bearer {self._admin_token}",
                "Content-Type": "application/json",
            },
        )

        app = web.Application()
        app.router.add_post(self._webhook_path, self._handle_webhook)
        app.router.add_get("/health", self._handle_health)

        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self._host, self._port)
        await site.start()
        self._mark_connected()
        logger.info(
            "[UniChat] Listening on %s:%d%s",
            self._host, self._port, self._webhook_path,
        )
        return True

    async def disconnect(self) -> None:
        if self._http_client:
            await self._http_client.close()
            self._http_client = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._mark_disconnected()
        logger.info("[UniChat] Disconnected")

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        if not self._http_client:
            return SendResult(success=False, error="Not connected")
        if not content or not content.strip():
            return SendResult(success=True, message_id=None)

        content = strip_markdown(content)

        parts = chat_id.split(":", 2)
        if len(parts) != 3:
            return SendResult(success=False, error=f"Invalid chat_id: {chat_id}")
        _, inbox_id, conversation_id = parts

        metadata = metadata or {}
        handoff = metadata.get("handoff", False)
        source_id = reply_to or ""

        try:
            resp = await self._http_client.post(
                "/api/v1/agentbot/reply",
                json={
                    "conversation_id": conversation_id,
                    "content": content,
                    "handoff": handoff,
                    "source_id": source_id,
                },
            )
            if resp.status >= 400:
                body = await resp.text()
                logger.error(
                    "[UniChat] Failed to send message to conv %s (HTTP %d): %s",
                    conversation_id, resp.status, body,
                )
                return SendResult(
                    success=False,
                    error=f"UniChat API error: HTTP {resp.status}",
                    retryable=resp.status >= 500,
                )
            result = await resp.json()
            msg_id = str(result.get("message_id", ""))
            return SendResult(success=True, message_id=msg_id)
        except Exception as e:
            logger.error("[UniChat] send() error: %s", e)
            return SendResult(success=False, error=str(e), retryable=True)

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "platform": "unichat"})

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        raw_body = await request.read()

        try:
            payload = json.loads(raw_body)
        except json.JSONDecodeError:
            return web.json_response({"error": "Bad JSON"}, status=400)

        auth_header = request.headers.get("Authorization", "")
        expected_token = f"Bearer {self._webhook_secret}"
        if auth_header != expected_token:
            logger.warning("[UniChat] Invalid webhook auth header")
            return web.json_response({"error": "Unauthorized"}, status=401)

        body = payload.get("body", payload)
        event = body.get("event", "")

        if event != "message.created":
            return web.json_response({"status": "ignored", "event": event})

        conversation_id = str(body.get("conversation_id", "") or "")
        inbox_id = str(body.get("inbox_id", "") or "")
        content = body.get("content", "")
        message_id = str(body.get("message_id", "") or "")

        if not conversation_id or not inbox_id:
            logger.warning("[UniChat] Missing conversation_id or inbox_id")
            return web.json_response({"error": "Missing identifiers"}, status=400)

        session_chat_id = f"unichat:{inbox_id}:{conversation_id}"
        source = SessionSource(
            platform=Platform("unichat"),
            chat_id=session_chat_id,
            chat_type="dm",
            user_id="unknown",
            user_name="Unknown",
        )

        event_obj = MessageEvent(
            text=content,
            message_type=MessageType.TEXT,
            source=source,
            raw_message=payload,
            message_id=message_id,
        )

        task = asyncio.create_task(self.handle_message(event_obj))
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

        return web.json_response({"status": "accepted"})

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "unichat"}


async def _standalone_send(pconfig, chat_id, message, **kwargs) -> dict:
    base_url = os.getenv("UNICHAT_BASE_URL", "").rstrip("/")
    token = os.getenv("UNICHAT_ADMIN_TOKEN", "")
    if not base_url or not token:
        return {"error": "UNICHAT_BASE_URL or UNICHAT_ADMIN_TOKEN not set"}
    parts = chat_id.split(":", 2)
    if len(parts) != 3:
        return {"error": f"Invalid chat_id: {chat_id}"}
    _, inbox_id, conversation_id = parts
    try:
        from aiohttp import ClientSession, ClientTimeout

        async with ClientSession(
            base_url=base_url,
            timeout=ClientTimeout(total=30),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
        ) as session:
            async with session.post(
                "/api/v1/agentbot/reply",
                json={
                    "conversation_id": conversation_id,
                    "content": message,
                    "handoff": False,
                },
            ) as resp:
                if resp.status >= 400:
                    return {"error": f"HTTP {resp.status}"}
                result = await resp.json()
                return {"success": True, "message_id": str(result.get("message_id", ""))}
    except Exception as e:
        return {"error": str(e)}


def _build_adapter(config) -> UniChatAdapter:
    return UniChatAdapter(config)


def _is_connected(config) -> bool:
    return bool(
        os.getenv("UNICHAT_BASE_URL")
        and os.getenv("UNICHAT_ADMIN_TOKEN")
        and os.getenv("UNICHAT_WEBHOOK_SECRET")
    )


def _apply_yaml_config(yaml_cfg: dict, unichat_cfg: dict) -> Optional[dict]:
    """Translate config.yaml ``unichat:`` keys into env vars + extra.

    Users configure UniChat in ``config.yaml``::

        unichat:
          enabled: true
          base_url: https://unichat.example.com
          admin_token: "<token>"
          webhook_secret: "<secret>"
          port: 8647
          path: /webhooks/unichat
          host: 0.0.0.0
          account_id: 1

    Env vars take precedence over YAML. Non-env keys (``port``, ``path``,
    ``host``, ``account_id``) are returned as ``extra`` dict.
    """
    if not os.getenv("UNICHAT_BASE_URL") and unichat_cfg.get("base_url"):
        os.environ["UNICHAT_BASE_URL"] = unichat_cfg["base_url"]
    if not os.getenv("UNICHAT_ADMIN_TOKEN") and unichat_cfg.get("admin_token"):
        os.environ["UNICHAT_ADMIN_TOKEN"] = unichat_cfg["admin_token"]
    if not os.getenv("UNICHAT_WEBHOOK_SECRET") and unichat_cfg.get("webhook_secret"):
        os.environ["UNICHAT_WEBHOOK_SECRET"] = unichat_cfg["webhook_secret"]
    extra = {}
    for key in ("port", "path", "host", "account_id"):
        if key in unichat_cfg:
            extra[key] = unichat_cfg[key]
    return extra or None


def interactive_setup() -> None:
    """Interactive setup wizard for UniChat Agent Bot."""
    from hermes_cli.config import get_env_value, save_env_value
    from hermes_cli.cli_output import (
        prompt,
        prompt_yes_no,
        print_info,
        print_success,
        print_warning,
    )

    print()
    print_info("UniChat Agent Bot configuration")
    print()

    existing_url = get_env_value("UNICHAT_BASE_URL")
    if existing_url:
        print_success(f"UniChat is already configured (URL: {existing_url})")
        if not prompt_yes_no("Reconfigure UniChat?", False):
            return

    base_url = prompt("  UniChat server URL", default=existing_url or "https://unichat.example.com")
    if base_url:
        save_env_value("UNICHAT_BASE_URL", base_url.rstrip("/"))

    admin_token = prompt("  Admin token", password=True)
    if admin_token:
        save_env_value("UNICHAT_ADMIN_TOKEN", admin_token)

    webhook_secret = prompt("  Webhook secret", password=True)
    if webhook_secret:
        save_env_value("UNICHAT_WEBHOOK_SECRET", webhook_secret)

    print()
    print_success("UniChat Agent Bot configured!")


def register(ctx) -> None:
    """Plugin entry point — called by the Hermes plugin system."""
    ctx.register_platform(
        name="unichat",
        label="UniChat",
        adapter_factory=_build_adapter,
        check_fn=check_unichat_requirements,
        is_connected=_is_connected,
        required_env=[
            "UNICHAT_BASE_URL",
            "UNICHAT_ADMIN_TOKEN",
            "UNICHAT_WEBHOOK_SECRET",
        ],
        install_hint="pip install 'hermes-agent[aiohttp]'",
        setup_fn=interactive_setup,
        standalone_sender_fn=_standalone_send,
        emoji="🔗",
        allow_update_command=True,
        apply_yaml_config_fn=_apply_yaml_config,
    )
