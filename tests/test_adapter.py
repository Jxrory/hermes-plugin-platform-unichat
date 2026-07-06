import os
import json
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from adapter import (
    UniChatAdapter,
    _is_connected,
    _apply_yaml_config,
    check_unichat_requirements,
    _standalone_send,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DEFAULT_WEBHOOK_PATH,
)


class TestConfiguration:
    def test_is_connected_all_vars_set(self, monkeypatch):
        monkeypatch.setenv("UNICHAT_BASE_URL", "http://test:8000")
        monkeypatch.setenv("UNICHAT_ADMIN_TOKEN", "test-token")
        monkeypatch.setenv("UNICHAT_WEBHOOK_SECRET", "test-secret")
        assert _is_connected(None) is True

    def test_is_connected_missing_vars(self, monkeypatch):
        monkeypatch.delenv("UNICHAT_BASE_URL", raising=False)
        monkeypatch.delenv("UNICHAT_ADMIN_TOKEN", raising=False)
        monkeypatch.delenv("UNICHAT_WEBHOOK_SECRET", raising=False)
        assert _is_connected(None) is False

    def test_apply_yaml_config_sets_env_vars(self, monkeypatch):
        monkeypatch.delenv("UNICHAT_BASE_URL", raising=False)
        yaml_cfg = {
            "base_url": "http://yaml:8000",
            "admin_token": "yaml-token",
            "webhook_secret": "yaml-secret",
            "port": 9999,
        }
        extra = _apply_yaml_config(None, yaml_cfg)
        assert os.environ["UNICHAT_BASE_URL"] == "http://yaml:8000"
        assert os.environ["UNICHAT_ADMIN_TOKEN"] == "yaml-token"
        assert os.environ["UNICHAT_WEBHOOK_SECRET"] == "yaml-secret"
        assert extra == {"port": 9999}

    def test_apply_yaml_config_env_var_precedence(self, monkeypatch):
        monkeypatch.setenv("UNICHAT_BASE_URL", "http://env:8000")
        yaml_cfg = {"base_url": "http://yaml:8000", "admin_token": "yaml-token", "webhook_secret": "yaml-secret"}
        _apply_yaml_config(None, yaml_cfg)
        assert os.environ["UNICHAT_BASE_URL"] == "http://env:8000"

    def test_check_requirements(self):
        assert check_unichat_requirements() is True


@pytest.fixture
def adapter():
    config = MagicMock()
    config.extra = {}
    return UniChatAdapter(config)


@pytest.mark.asyncio
class TestLifecycle:
    async def test_connect_success(self, adapter, monkeypatch):
        monkeypatch.setenv("UNICHAT_BASE_URL", "http://test:8000")
        monkeypatch.setenv("UNICHAT_ADMIN_TOKEN", "test-token")
        monkeypatch.setenv("UNICHAT_WEBHOOK_SECRET", "test-secret")

        with patch("adapter.ClientSession") as mock_session_cls, \
             patch("adapter.web.AppRunner") as mock_runner_cls, \
             patch("adapter.web.TCPSite") as mock_tcp_site:

            mock_runner = MagicMock()
            mock_runner.setup = AsyncMock()
            mock_runner_cls.return_value = mock_runner

            mock_site = MagicMock()
            mock_site.start = AsyncMock()
            mock_tcp_site.return_value = mock_site

            result = await adapter.connect()
            assert result is True
            assert adapter._connected is True
            assert adapter._base_url == "http://test:8000"

    async def test_connect_missing_env(self, adapter, monkeypatch):
        monkeypatch.delenv("UNICHAT_BASE_URL", raising=False)
        monkeypatch.delenv("UNICHAT_ADMIN_TOKEN", raising=False)
        monkeypatch.delenv("UNICHAT_WEBHOOK_SECRET", raising=False)

        result = await adapter.connect()
        assert result is False

    async def test_disconnect(self, adapter):
        mock_client = AsyncMock()
        adapter._http_client = mock_client
        adapter._runner = MagicMock()
        adapter._runner.cleanup = AsyncMock()
        adapter._connected = True

        await adapter.disconnect()
        assert adapter._connected is False
        mock_client.close.assert_awaited_once()


@pytest.mark.asyncio
class TestWebhookAuth:
    async def test_missing_auth_header(self, adapter):
        request = MagicMock()
        request.headers = {}
        request.read = AsyncMock(return_value=json.dumps({"event": "message.created"}).encode())

        adapter._webhook_secret = "test-secret"
        resp = await adapter._handle_webhook(request)
        assert resp.status == 401

    async def test_wrong_auth_header(self, adapter):
        request = MagicMock()
        request.headers = {"Authorization": "Bearer wrong-secret"}
        request.read = AsyncMock(return_value=json.dumps({"event": "message.created"}).encode())

        adapter._webhook_secret = "test-secret"
        resp = await adapter._handle_webhook(request)
        assert resp.status == 401

    async def test_valid_auth(self, adapter):
        request = MagicMock()
        request.headers = {"Authorization": "Bearer test-secret"}
        request.read = AsyncMock(return_value=json.dumps({
            "event": "message.created",
            "conversation_id": "conv-1",
            "inbox_id": "inbox-1",
            "content": "Hello",
            "message_id": "msg-1",
        }).encode())

        adapter._webhook_secret = "test-secret"
        adapter.handle_message = AsyncMock()

        resp = await adapter._handle_webhook(request)
        assert resp.status == 200


@pytest.mark.asyncio
class TestInboundParsing:
    async def test_parses_full_payload(self, adapter):
        payload = {
            "event": "message.created",
            "conversation_id": "conv-123",
            "inbox_id": "inbox-456",
            "content": "Hello from user",
            "message_id": "msg-789",
        }
        request = MagicMock()
        request.headers = {"Authorization": "Bearer test-secret"}
        request.read = AsyncMock(return_value=json.dumps(payload).encode())

        adapter._webhook_secret = "test-secret"
        adapter.handle_message = AsyncMock()

        resp = await adapter._handle_webhook(request)
        assert resp.status == 200

        body = json.loads(resp.body)
        assert body["status"] == "accepted"

    async def test_ignores_non_message_events(self, adapter):
        payload = {"event": "conversation.resolved"}
        request = MagicMock()
        request.headers = {"Authorization": "Bearer test-secret"}
        request.read = AsyncMock(return_value=json.dumps(payload).encode())

        adapter._webhook_secret = "test-secret"
        resp = await adapter._handle_webhook(request)
        body = json.loads(resp.body)
        assert body["status"] == "ignored"

    async def test_validates_required_fields(self, adapter):
        payload = {"event": "message.created", "conversation_id": ""}
        request = MagicMock()
        request.headers = {"Authorization": "Bearer test-secret"}
        request.read = AsyncMock(return_value=json.dumps(payload).encode())

        adapter._webhook_secret = "test-secret"
        resp = await adapter._handle_webhook(request)
        assert resp.status == 400

    async def test_handle_message_called(self, adapter):
        payload = {
            "event": "message.created",
            "conversation_id": "conv-1",
            "inbox_id": "inbox-1",
            "content": "Hi",
            "message_id": "msg-1",
        }
        request = MagicMock()
        request.headers = {"Authorization": "Bearer test-secret"}
        request.read = AsyncMock(return_value=json.dumps(payload).encode())

        adapter._webhook_secret = "test-secret"
        adapter.handle_message = AsyncMock()

        await adapter._handle_webhook(request)
        adapter.handle_message.assert_called_once()


@pytest.mark.asyncio
class TestHealthEndpoint:
    async def test_health(self, adapter):
        request = MagicMock()
        resp = await adapter._handle_health(request)
        assert resp.status == 200
        body = json.loads(resp.body)
        assert body["status"] == "ok"
        assert body["platform"] == "unichat"


@pytest.mark.asyncio
class TestSend:
    async def test_send_success(self, adapter):
        adapter._http_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"message_id": "reply-1"})
        adapter._http_client.post = AsyncMock(return_value=mock_resp)

        result = await adapter.send(
            chat_id="unichat:inbox-1:conv-1",
            content="Hello response",
            reply_to="original-msg-id",
        )
        assert result.success is True
        assert result.message_id == "reply-1"

        adapter._http_client.post.assert_called_once()
        call_kwargs = adapter._http_client.post.call_args[1]
        assert call_kwargs["json"]["conversation_id"] == "conv-1"
        assert call_kwargs["json"]["content"] == "Hello response"
        assert call_kwargs["json"]["source_id"] == "original-msg-id"

    async def test_send_handoff(self, adapter):
        adapter._http_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"message_id": "reply-2"})
        adapter._http_client.post = AsyncMock(return_value=mock_resp)

        result = await adapter.send(
            chat_id="unichat:inbox-1:conv-1",
            content="Transfer to human",
            metadata={"handoff": True},
        )
        assert result.success is True

        call_kwargs = adapter._http_client.post.call_args[1]
        assert call_kwargs["json"]["handoff"] is True

    async def test_send_no_handoff(self, adapter):
        adapter._http_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.json = AsyncMock(return_value={"message_id": "reply-3"})
        adapter._http_client.post = AsyncMock(return_value=mock_resp)

        result = await adapter.send(
            chat_id="unichat:inbox-1:conv-1",
            content="Normal reply",
        )
        assert result.success is True

        call_kwargs = adapter._http_client.post.call_args[1]
        assert call_kwargs["json"]["handoff"] is False

    async def test_send_invalid_chat_id(self, adapter):
        adapter._http_client = MagicMock()
        result = await adapter.send(chat_id="invalid", content="test")
        assert result.success is False
        assert "Invalid chat_id" in result.error

    async def test_send_not_connected(self, adapter):
        adapter._http_client = None
        result = await adapter.send(chat_id="unichat:inbox-1:conv-1", content="test")
        assert result.success is False
        assert "Not connected" in result.error

    async def test_send_empty_content(self, adapter):
        adapter._http_client = MagicMock()
        result = await adapter.send(chat_id="unichat:inbox-1:conv-1", content="")
        assert result.success is True
        assert result.message_id is None

    async def test_send_4xx_error(self, adapter):
        adapter._http_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 400
        mock_resp.text = AsyncMock(return_value='{"error":"bad request"}')
        adapter._http_client.post = AsyncMock(return_value=mock_resp)

        result = await adapter.send(chat_id="unichat:inbox-1:conv-1", content="test")
        assert result.success is False
        assert result.retryable is False

    async def test_send_5xx_error(self, adapter):
        adapter._http_client = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 500
        mock_resp.text = AsyncMock(return_value="Internal error")
        adapter._http_client.post = AsyncMock(return_value=mock_resp)

        result = await adapter.send(chat_id="unichat:inbox-1:conv-1", content="test")
        assert result.success is False
        assert result.retryable is True

    async def test_send_exception(self, adapter):
        adapter._http_client = MagicMock()
        adapter._http_client.post = AsyncMock(side_effect=Exception("Connection refused"))

        result = await adapter.send(chat_id="unichat:inbox-1:conv-1", content="test")
        assert result.success is False
        assert result.retryable is True


class TestStandaloneSend:
    @pytest.mark.asyncio
    async def test_standalone_send_success(self, monkeypatch):
        monkeypatch.setenv("UNICHAT_BASE_URL", "http://test:8000")
        monkeypatch.setenv("UNICHAT_ADMIN_TOKEN", "test-token")

        with patch("aiohttp.ClientSession") as mock_session_cls:
            mock_session = MagicMock()
            mock_session.__aenter__.return_value = mock_session
            mock_resp = MagicMock()
            mock_resp.status = 200
            mock_resp.json = AsyncMock(return_value={"message_id": "standalone-1"})
            mock_session.post = MagicMock()
            mock_session.post.return_value.__aenter__ = AsyncMock(return_value=mock_resp)
            mock_session.post.return_value.__aexit__ = AsyncMock(return_value=None)
            mock_session_cls.return_value = mock_session

            result = await _standalone_send(None, "unichat:inbox-1:conv-1", "Standalone msg")
            assert result["success"] is True
            assert result["message_id"] == "standalone-1"

    @pytest.mark.asyncio
    async def test_standalone_send_missing_env(self, monkeypatch):
        monkeypatch.delenv("UNICHAT_BASE_URL", raising=False)
        monkeypatch.delenv("UNICHAT_ADMIN_TOKEN", raising=False)

        result = await _standalone_send(None, "unichat:inbox-1:conv-1", "test")
        assert "error" in result

    @pytest.mark.asyncio
    async def test_standalone_send_invalid_chat_id(self, monkeypatch):
        monkeypatch.setenv("UNICHAT_BASE_URL", "http://test:8000")
        monkeypatch.setenv("UNICHAT_ADMIN_TOKEN", "test-token")

        result = await _standalone_send(None, "invalid", "test")
        assert "error" in result


@pytest.mark.asyncio
class TestGetChatInfo:
    async def test_get_chat_info(self, adapter):
        info = await adapter.get_chat_info("unichat:inbox-1:conv-1")
        assert info["name"] == "unichat:inbox-1:conv-1"
        assert info["type"] == "unichat"
