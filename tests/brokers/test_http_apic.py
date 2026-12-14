"""APIC sessions: log in for a cookie, and again when it expires."""

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import BaseTestServer, TestServer

from huginn.brokers import (
    AuthenticationError,
    ConnectionConfig,
    ConnectionError,
    HTTPBroker,
)

PATH = "/api/node/class/fabricNode.json"


class FakeApic:
    """Accept one user and only the newest session."""

    def __init__(self) -> None:
        """Start without sessions."""
        self.allow = True
        self.logins = 0
        self.valid = ""
        self.requests: list[str] = []
        self.login_status = 200

    async def login(self, request: web.Request) -> web.Response:
        """Set the session cookie."""
        assert "Authorization" not in request.headers
        user = (await request.json())["aaaUser"]["attributes"]
        if user != {"name": "admin", "pwd": "right"}:
            return web.json_response({"imdata": []}, status=401)
        self.logins += 1
        self.valid = f"session-{self.logins}"
        response = web.json_response({"imdata": []}, status=self.login_status)
        response.set_cookie("APIC-cookie", self.valid)
        return response

    async def answer(self, request: web.Request) -> web.Response:
        """Refuse an expired session with 403, as an APIC does."""
        self.requests.append(request.method)
        if not self.allow or request.cookies.get("APIC-cookie") != self.valid:
            return web.json_response({"imdata": []}, status=403)
        return web.json_response({"totalCount": "0", "imdata": []})


@pytest.fixture
def apic() -> FakeApic:
    """Return the state behind the server."""
    return FakeApic()


@pytest_asyncio.fixture
async def server(apic: FakeApic) -> AsyncIterator[BaseTestServer]:
    """Serve it on an IP address, whose cookies aiohttp drops by default."""
    app = web.Application()
    app.router.add_post("/api/aaaLogin.json", apic.login)
    app.router.add_route("*", "/{tail:.*}", apic.answer)
    async with TestServer(app, host="127.0.0.1") as running:
        yield running


def _config(server: BaseTestServer, password: str = "right") -> ConnectionConfig:
    assert server.port is not None
    return ConnectionConfig(
        device_name="apic-1",
        host="127.0.0.1",
        port=server.port,
        os="apic",
        credentials={"username": "admin", "password": password},
        options={"scheme": "http"},
    )


@pytest.mark.asyncio
async def test_one_login_for_several_requests(
    apic: FakeApic, server: BaseTestServer
) -> None:
    """The cookie from the login is sent with every request."""
    broker = HTTPBroker()
    handle = await broker.connect(_config(server))
    for _ in range(2):
        result = await broker.get(handle, PATH)
        assert result.structured == {"totalCount": "0", "imdata": []}
    await broker.disconnect(handle)
    assert apic.logins == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["get", "edit"])
async def test_expired_session_logs_in_again(
    apic: FakeApic, server: BaseTestServer, operation: str
) -> None:
    """A refused request is repeated after a new login."""
    broker = HTTPBroker()
    handle = await broker.connect(_config(server))
    apic.valid = "expired"
    if operation == "get":
        await broker.get(handle, PATH)
    else:
        await broker.edit(handle, "{}", path="/api/mo/uni.json")
    await broker.disconnect(handle)
    assert apic.logins == 2
    assert len(apic.requests) == 2


@pytest.mark.asyncio
async def test_still_refused_after_login(
    apic: FakeApic, server: BaseTestServer
) -> None:
    """A user without access gets an error after one more try, not a loop."""
    broker = HTTPBroker()
    handle = await broker.connect(_config(server))
    apic.allow = False
    with pytest.raises(AuthenticationError, match="403"):
        await broker.get(handle, PATH)
    await broker.disconnect(handle)
    assert len(apic.requests) == 2


@pytest.mark.asyncio
async def test_wrong_password(server: BaseTestServer) -> None:
    """The error names the host and not the password."""
    with pytest.raises(AuthenticationError, match="127.0.0.1 refused: 401") as error:
        await HTTPBroker().connect(_config(server, password="wrong"))
    assert "wrong" not in str(error.value)


@pytest.mark.asyncio
async def test_login_fails(apic: FakeApic, server: BaseTestServer) -> None:
    """Any other status is a connection error."""
    apic.login_status = 503
    with pytest.raises(ConnectionError, match="failed: 503"):
        await HTTPBroker().connect(_config(server))


@pytest.mark.asyncio
async def test_unreachable_apic(server: BaseTestServer) -> None:
    """An APIC that doesn't answer fails at connect, not at the first request."""
    config = _config(server)
    await server.close()
    with pytest.raises(ConnectionError, match="APIC login"):
        await HTTPBroker().connect(config)
