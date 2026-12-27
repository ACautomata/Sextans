from __future__ import annotations

from collections.abc import Iterator

import pytest
from fake_openai_server import ScriptedOpenAIServer


class OpenAIServerFixture:
    @pytest.fixture
    def openai_server(self) -> Iterator[ScriptedOpenAIServer]:
        server = ScriptedOpenAIServer().start()
        try:
            yield server
        finally:
            server.stop()


_openai_server_fixture = OpenAIServerFixture()
openai_server = _openai_server_fixture.openai_server
