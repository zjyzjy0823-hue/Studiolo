from pathlib import Path
from unittest.mock import Mock

import pytest

from agent_node import session_events


@pytest.fixture(autouse=True)
def isolate_session_event_store(tmp_path, monkeypatch):
    # The default-enabled daemon must never write test events to the user's log.
    event_path = Mock(wraps=Path)
    event_path.home.return_value = tmp_path
    monkeypatch.setattr(session_events, "Path", event_path)
