import sys
from unittest.mock import MagicMock, AsyncMock
from dataclasses import dataclass
from typing import Optional, Any, Dict

gateway = MagicMock()
gateway.config = MagicMock()
gateway.session = MagicMock()
gateway.platforms = MagicMock()
gateway.platforms.base = MagicMock()
gateway.platforms.helpers = MagicMock()
gateway.platforms.helpers.strip_markdown = lambda s: s


class MockPlatform:
    def __init__(self, name):
        self.name = name
    def __str__(self):
        return self.name
    def __eq__(self, other):
        if isinstance(other, MockPlatform):
            return self.name == other.name
        return NotImplemented
    def __hash__(self):
        return hash(self.name)

gateway.config.Platform = MockPlatform


class MockMessageType:
    TEXT = "text"


@dataclass
class MockSendResult:
    success: bool = False
    error: Optional[str] = None
    retryable: bool = False
    message_id: Optional[str] = None


@dataclass
class MockMessageEvent:
    text: str = ""
    message_type: str = "text"
    source: Any = None
    raw_message: Any = None
    message_id: str = ""


@dataclass
class MockSessionSource:
    platform: Any = None
    chat_id: str = ""
    chat_type: str = "dm"
    user_id: str = ""
    user_name: str = ""


class MockBasePlatformAdapter:
    splits_long_messages = False
    supports_code_blocks = True

    def __init__(self, config, platform):
        self.config = config
        self.platform = platform
        self._connected = False

    def _mark_connected(self):
        self._connected = True

    def _mark_disconnected(self):
        self._connected = False


gateway.platforms.base.BasePlatformAdapter = MockBasePlatformAdapter
gateway.platforms.base.SendResult = MockSendResult
gateway.platforms.base.MessageEvent = MockMessageEvent
gateway.platforms.base.MessageType = MockMessageType
gateway.session.SessionSource = MockSessionSource
gateway.platforms.helpers.strip_markdown = lambda s: s

sys.modules['gateway'] = gateway
sys.modules['gateway.config'] = gateway.config
sys.modules['gateway.platforms'] = gateway.platforms
sys.modules['gateway.platforms.base'] = gateway.platforms.base
sys.modules['gateway.platforms.helpers'] = gateway.platforms.helpers
sys.modules['gateway.session'] = gateway.session
