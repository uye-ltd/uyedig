import asyncio
import json
import logging
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from uyedig.core import ConfigurationError
from uyedig.sources import HttpSettings
from uyedig.sources._http import (
    BrowserMode,
    NodriverFetcher,
    Request,
    TransportError,
    identity,
    solve,
)
from uyedig.sources._http import client as client_module
from uyedig.sources._http import launch as launch_module
from uyedig.sources._http import nodriver as nodriver_module


@dataclass
class FakeTab:
    """Record navigation and emit the final document response."""

    status: int | None = 200
    url: str = "about:blank"
    content: str = "<html>ready</html>"
    content_sequence: list[str] = field(default_factory=list)
    navigation_status: int = 200
    callback: Callable[[object], None] | None = None
    closed: bool = False
    close_error: Exception | None = None
    fronts: int = 0
    ready_states: list[str] = field(default_factory=list)
    target: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(target_id="target-1"))
    commands: list[object] = field(default_factory=list)
    document: object = None
    frames: list[FakeFrame] = field(default_factory=list)
    frame_requests: int = 0

    # What the browser answers `identity`: its own User-Agent, and what a page reports of it.
    owner: object = None
    reported: object = None
    identity_reads: int = 0

    def add_handler(self, event: object, callback: Callable[[object], None]) -> None:
        self.callback = callback

    async def send(self, command: object) -> object:
        if not isinstance(command, str):
            self.commands.append(command)
            return self.answer(command)
        self.url = command
        if self.status is not None and self.callback is not None:
            self.callback(
                SimpleNamespace(
                    type_=SimpleNamespace(value="Document"),
                    response=SimpleNamespace(
                        url=command,
                        status=self.status,
                        headers={"Content-Type": "text/html"},
                    ),
                ),
            )
        return None

    def answer(self, command: object) -> object:
        match command:
            case ("get_document", _):
                return self.document
            case ("quads", _):
                return [[272, 304, 572, 304, 572, 369, 272, 369]]
            case ("mouse", "mouseReleased", _):
                self.content = "<html>ready</html>"
        return None

    async def get_frames(self) -> list[FakeFrame]:
        self.frame_requests += 1
        return self.frames

    async def bring_to_front(self) -> None:
        self.fronts += 1

    async def evaluate(
        self, expression: str, *, await_promise: bool = False, return_by_value: bool = False
    ) -> object:
        if expression == identity.USER_AGENT:
            return self.owner
        if expression == identity.READ:
            self.identity_reads += 1
            return self.reported
        state = self.ready_states.pop(0) if self.ready_states else "complete"
        return json.dumps([state == "loading", 0, self.url, self.navigation_status])

    async def sleep(self, seconds: float) -> None:
        pass

    async def get_content(self) -> str:
        if self.content_sequence:
            return self.content_sequence.pop(0)
        return self.content

    async def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


@dataclass
class FakeFrame:
    """The target of the Turnstile widget."""

    document: object
    target: SimpleNamespace = field(
        default_factory=lambda: SimpleNamespace(url=nodriver_module._WIDGET + "turnstile/x"),
    )
    fails: bool = False
    closed: bool = False

    async def send(self, command: object) -> object:
        if self.fails:
            raise FakeProtocolError("No target with given id")
        if command[0] == "get_document":  # type: ignore[index]
            return self.document
        return [[9, 20, 177, 20, 177, 44, 9, 44]]

    async def aclose(self) -> None:
        self.closed = True


def node(name: str, *children: object, shadow: object = None, **attributes: str) -> object:
    return SimpleNamespace(
        node_name=name,
        backend_node_id=len(attributes),
        attributes=[item for pair in attributes.items() for item in pair],
        children=list(children),
        shadow_roots=[shadow] if shadow is not None else None,
        content_document=None,
    )


def challenge_tree() -> object:
    """A challenge page whose widget sits in a closed shadow root, and the widget's document."""
    widget = node("IFRAME", src=nodriver_module._WIDGET + "turnstile/x")
    return node("#document", node("HTML", node("DIV", shadow=node("#document-fragment", widget))))


def widget_tree() -> object:
    return node("#document", node("BODY", node("LABEL"), node("INPUT", type="checkbox")))


@dataclass
class FakeProcess:
    """Record whether shutdown waited for the subprocess."""

    waited: bool = False
    returncode: int | None = None
    ignores_stop: bool = False
    killed: bool = False

    async def wait(self) -> int:
        self.waited = True
        if self.ignores_stop and not self.killed:
            await asyncio.sleep(10)
        return 0

    def kill(self) -> None:
        self.killed = True


class FakeConfig:
    """Nodriver's configuration: the options and the default switches."""

    def __init__(self, **options: object) -> None:
        self.options = options
        self._default_browser_args = ["--remote-allow-origins=*", "--no-first-run"]
        self.uses_custom_data_dir = True
        self.user_data_dir = ""


@dataclass
class FakeBrowser:
    """Provide a new tab and track shutdown."""

    tab: FakeTab
    stopped: bool = False
    closed: bool = False
    _process: FakeProcess = field(default_factory=FakeProcess)
    socket: SimpleNamespace = field(default_factory=lambda: SimpleNamespace(close_code=None))
    config: FakeConfig = field(default_factory=FakeConfig)
    scenario: Scenario | None = None
    get_error: Exception | None = None
    keeper_error: Exception | None = None
    close_error: Exception | None = None
    targets: list[FakeTab] = field(default_factory=list)
    commands: list[object] = field(default_factory=list)
    refuses_targets: bool = False
    refusals: int = 0
    opens: int = 0

    # The second tab opened, when the test gives one: the browser's own page is read there.
    scratch: FakeTab | None = None

    async def start(self) -> FakeBrowser:
        """Launch, or fail once the process runs, as Nodriver does."""
        assert self.scenario is not None
        await asyncio.sleep(10 if self.scenario.launch_hangs else 0)
        if self.scenario.launch_error is not None:
            raise self.scenario.launch_error
        self.scenario.launched.append(self.config.options)
        return self

    async def get(self, url: str, *, new_tab: bool) -> FakeTab:
        self.opens += 1
        if self.get_error is not None:
            raise self.get_error
        return self.scratch if self.opens == 2 and self.scratch is not None else self.tab

    async def send(self, command: object) -> str:
        self.commands.append(command)
        if self.keeper_error is not None:
            raise self.keeper_error
        if self.refuses_targets or self.refusals:
            self.refusals = max(self.refusals - 1, 0)
            raise FakeProtocolError("Hidden target can be created only when remote debugging ...")
        return "target-1"

    async def update_targets(self) -> None:
        self.targets = [self.tab]

    def stop(self) -> None:
        self.stopped = True

    async def aclose(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


class FakeProtocolError(Exception):
    pass


class FakeWebSocketError(Exception):
    """The base of the errors a closed websocket raises."""


@dataclass
class Scenario:
    """Hold fake browser objects and launch arguments."""

    tab: FakeTab = field(default_factory=FakeTab)
    launched: list[dict[str, object]] = field(default_factory=list)
    browser: FakeBrowser | None = None
    launch_error: Exception | None = None
    scratch: FakeTab | None = None
    browsers: list[FakeBrowser] = field(default_factory=list)
    keeper_error: Exception | None = None
    launch_hangs: bool = False

    # How the browser answers the hidden targets it refuses, as `FakeBrowser` takes it.
    refusal: dict[str, Any] = field(default_factory=dict)


@pytest.fixture
def scenario(monkeypatch: pytest.MonkeyPatch) -> Scenario:
    state = Scenario()

    def browser(config: FakeConfig) -> FakeBrowser:
        options: dict[str, Any] = {"scratch": state.scratch, "keeper_error": state.keeper_error}
        state.browser = FakeBrowser(
            state.tab, scenario=state, config=config, **options | state.refusal
        )
        state.browsers.append(state.browser)
        return state.browser

    def set_user_agent_override(
        user_agent: object,
        accept_language: object = None,
        platform: object = None,
        user_agent_metadata: object = None,
    ) -> tuple[str, object, dict[str, object]]:
        """Nodriver's signature: a parameter it does not have is rejected."""
        return "user_agent", user_agent, {"user_agent_metadata": user_agent_metadata}

    def set_device_metrics_override(**options: object) -> tuple[str, dict[str, object]]:
        """Nodriver's parameters, by their names: another name is rejected."""
        assert {"width", "height", "device_scale_factor", "mobile"} <= set(options)
        assert set(options) <= {
            "width",
            "height",
            "device_scale_factor",
            "mobile",
            "screen_width",
            "screen_height",
        }
        return "metrics", options

    network = SimpleNamespace(
        ResponseReceived=object,
        set_user_agent_override=set_user_agent_override,
    )
    network.enable = object
    page = SimpleNamespace(navigate=str)
    target = SimpleNamespace(create_target=lambda url, **options: ("create_target", url, options))
    emulation = SimpleNamespace(
        set_focus_emulation_enabled=lambda **options: ("focus", options),
        set_device_metrics_override=set_device_metrics_override,
        UserAgentBrandVersion=lambda **options: ("brand", options),
        UserAgentMetadata=lambda **options: ("metadata", options),
    )
    dom = SimpleNamespace(
        get_document=lambda **options: ("get_document", options),
        get_content_quads=lambda **options: ("quads", options),
    )
    input_ = SimpleNamespace(
        dispatch_mouse_event=lambda type_, **options: ("mouse", type_, options),
        MouseButton=str,
    )
    cdp = SimpleNamespace(
        network=network,
        page=page,
        target=target,
        emulation=emulation,
        dom=dom,
        input_=input_,
    )
    module = SimpleNamespace(
        Browser=browser,
        cdp=cdp,
        Config=FakeConfig,
        ProtocolException=FakeProtocolError,
        core=SimpleNamespace(
            connection=SimpleNamespace(
                websockets=SimpleNamespace(
                    exceptions=SimpleNamespace(WebSocketException=FakeWebSocketError),
                ),
            ),
        ),
    )
    monkeypatch.setattr(nodriver_module, "_module", lambda: module)
    return state


@pytest.mark.asyncio
async def test_fetch_navigates_tab_without_browser_reference(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, proxy="http://proxy.test:8080")

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert response.url == "https://example.test/page"
    assert response.status == 200
    assert response.headers == {"content-type": "text/html"}
    assert response.text == "<html>ready</html>"
    assert scenario.launched == [
        {
            "headless": True,
            "browser_args": [
                "--proxy-server=http://proxy.test:8080",
                "--window-size=1440,900",
                "--screen-info={1440x900}",
            ],
        },
    ]
    assert scenario.tab.closed
    assert scenario.browser is not None
    assert scenario.browser.stopped
    assert scenario.browser.closed
    assert scenario.browser._process.waited


@pytest.mark.asyncio
async def test_rendered_page_without_document_event_is_returned(scenario: Scenario) -> None:
    scenario.tab.status = None
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert response.status == 200
    assert response.text == "<html>ready</html>"
    assert scenario.tab.closed


@pytest.mark.asyncio
async def test_navigation_status_without_document_event_is_returned(scenario: Scenario) -> None:
    scenario.tab.status = None
    scenario.tab.navigation_status = 403
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert response.status == 403


@pytest.mark.asyncio
async def test_chrome_network_error_is_not_a_success(scenario: Scenario) -> None:
    scenario.tab.status = None
    scenario.tab.content = '<html><body class="neterror">ERR_INVALID_HANDLE</body></html>'
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    with pytest.raises(TransportError, match="Chrome could not load"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))


@pytest.mark.asyncio
async def test_explicit_browser_and_sandbox_settings(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(
        timeout=5,
        max_bytes=100,
        browser_path=Path("/custom/chrome"),
        sandbox=False,
    )

    await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.launched == [
        {
            "headless": True,
            "browser_args": ["--window-size=1440,900", "--screen-info={1440x900}"],
            "browser_executable_path": "/custom/chrome",
            "sandbox": False,
        },
    ]


@pytest.mark.asyncio
async def test_launch_settings_reach_chrome(
    scenario: Scenario,
    page_report: Callable[..., str],
) -> None:
    scenario.scratch = FakeTab(reported=page_report())
    settings = HttpSettings(
        browser_window_size="1280x720",
        browser_args=("--disable-features=Translate", "--lang=en-US"),
        proxy_bypass=("a.example",),
    )
    fetcher = client_module._nodriver(settings, "http://proxy.test:8080")

    await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.launched == [
        {
            "headless": True,
            "browser_args": [
                "--proxy-server=http://proxy.test:8080",
                "--proxy-bypass-list=a.example",
                "--window-size=1280,720",
                "--screen-info={1280x720}",
                "--disable-features=Translate",
                "--lang=en-US",
            ],
        },
    ]


@pytest.mark.asyncio
async def test_a_visible_window_has_no_virtual_screen(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HEADED)

    await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.launched[0]["browser_args"] == ["--window-size=1440,900"]


@pytest.mark.asyncio
async def test_explicit_profile_is_passed_to_nodriver(scenario: Scenario, tmp_path: Path) -> None:
    profile = tmp_path / "nodriver-profile"
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, profile_dir=profile)

    await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert scenario.launched[0]["user_data_dir"] == str(profile)


@pytest.mark.asyncio
async def test_a_hidden_browser_ignores_the_kept_profile(
    scenario: Scenario, tmp_path: Path
) -> None:
    profile = tmp_path / "nodriver-profile"
    fetcher = NodriverFetcher(
        timeout=5, max_bytes=100, mode=BrowserMode.HIDDEN, profile_dir=profile
    )

    await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert "user_data_dir" not in scenario.launched[0]


@pytest.mark.asyncio
async def test_waits_for_required_page_state(scenario: Scenario) -> None:
    scenario.tab.content_sequence = ["<html>loading</html>", "<html>READY</html>"]
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, challenge_wait=1)

    response = await fetcher.fetch(
        Request("GET", "https://example.test/page", required_marker=b"READY"),
    )

    assert response.text == "<html>READY</html>"


@pytest.mark.asyncio
async def test_returns_incomplete_page_when_wait_expires(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, challenge_wait=0)

    response = await fetcher.fetch(
        Request("GET", "https://example.test/page", required_marker=b"MISSING"),
    )

    assert b"MISSING" not in response.content


@pytest.mark.asyncio
async def test_empty_page_without_document_event_fails(scenario: Scenario) -> None:
    scenario.tab.status = None
    scenario.tab.content = ""
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    with pytest.raises(TransportError, match="did not load a document"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.tab.closed


@pytest.mark.asyncio
async def test_authenticated_proxy_is_rejected(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(
        timeout=5,
        max_bytes=100,
        proxy="http://user:password@proxy.test:8080",
    )

    with pytest.raises(ConfigurationError, match="authenticated HTTP proxy"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.launched == []


@pytest.mark.asyncio
async def test_concurrent_first_fetches_launch_one_browser(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    request = Request("GET", "https://example.test/page")

    await asyncio.gather(fetcher.fetch(request), fetcher.fetch(request))

    assert len(scenario.launched) == 1


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (FileNotFoundError("could not determine browser executable"), ConfigurationError),
        (RuntimeError("profile is already in use"), TransportError),
        (Exception("Failed to connect to browser"), TransportError),
        (FakeWebSocketError("rejected"), TransportError),
    ],
)
@pytest.mark.asyncio
async def test_launch_failures(
    scenario: Scenario,
    error: Exception,
    expected: type[Exception],
) -> None:
    scenario.launch_error = error
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    with pytest.raises(expected):
        await fetcher.fetch(Request("GET", "https://example.test/page"))


@pytest.mark.asyncio
async def test_visible_browser_brings_a_challenge_to_the_front(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    challenge = "<html><title>Just a moment...</title></html>"
    scenario.tab.content_sequence = [challenge, challenge, "<html>solved</html>"]
    fetcher = NodriverFetcher(
        timeout=5,
        max_bytes=100,
        mode=BrowserMode.HEADED,
        challenge_wait=0,
        manual_challenge_wait=1,
    )

    with caplog.at_level(logging.WARNING, logger="uyedig.sources._http.nodriver"):
        response = await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert response.text == "<html>solved</html>"
    assert scenario.tab.fronts == 1
    assert "solve the challenge in the browser window" in caplog.text


@pytest.mark.asyncio
async def test_visible_browser_returns_a_page_missing_only_its_marker(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HEADED, challenge_wait=0)

    response = await fetcher.fetch(
        Request("GET", "https://example.test/page", required_marker=b"MISSING"),
    )

    assert b"MISSING" not in response.content
    assert scenario.tab.fronts == 0


@pytest.mark.asyncio
async def test_an_error_status_without_a_page_is_returned(scenario: Scenario) -> None:
    scenario.tab.status = 403
    scenario.tab.content = (
        '<html><body class="neterror">ERR_HTTP_RESPONSE_CODE_FAILURE</body></html>'
    )
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000)

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert response.status == 403
    assert response.content == b""


@pytest.mark.asyncio
async def test_a_document_still_loading_is_not_ready(scenario: Scenario) -> None:
    scenario.tab.ready_states = ["loading", "complete"]
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, challenge_wait=1)

    await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert scenario.tab.ready_states == []


@pytest.mark.asyncio
async def test_a_refusal_is_not_offered_for_solving(scenario: Scenario) -> None:
    scenario.tab.status = 403
    scenario.tab.content = "<html><a href='https://errors.edgesuite.net/x'>Denied</a></html>"
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000, mode=BrowserMode.HEADED, challenge_wait=0)

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))

    assert response.status == 403
    assert scenario.tab.fronts == 0


@pytest.mark.asyncio
async def test_a_hidden_browser_opens_hidden_targets_without_a_window(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario.tab.content = "<html><title>Just a moment...</title></html>"
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000, mode=BrowserMode.HIDDEN, challenge_wait=0)

    with caplog.at_level(logging.WARNING, logger="uyedig.sources._http.nodriver"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert scenario.launched == [
        {
            "headless": False,
            "browser_args": ["--window-size=1440,900", "--no-startup-window"],
        },
    ]
    assert scenario.browser is not None
    assert scenario.browser.config._default_browser_args == ["--no-first-run"]
    assert scenario.browser.commands == [("create_target", "about:blank", {"hidden": True})] * 2
    assert scenario.tab.commands[:2] == [
        ("focus", {"enabled": True}),
        (
            "metrics",
            {"width": 1440, "height": 900, "device_scale_factor": 0, "mobile": False},
        ),
    ]
    assert scenario.tab.fronts == 0
    assert "solve the challenge" not in caplog.text


@pytest.mark.asyncio
async def test_a_refused_hidden_target_is_a_transport_error(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000, mode=BrowserMode.HIDDEN)
    browser = await fetcher._open()
    assert isinstance(browser, FakeBrowser)
    browser.refuses_targets = True

    with pytest.raises(TransportError, match="could not open a tab"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()


def mouse_commands(tab: FakeTab) -> list[object]:
    return [item for item in tab.commands if isinstance(item, tuple) and item[0] == "mouse"]


@pytest.fixture
def still(monkeypatch: pytest.MonkeyPatch) -> None:
    """Treat a page as static at once and skip the pauses of the mouse."""
    monkeypatch.setattr(solve.Wait.__init__, "__defaults__", (0.0, True))
    monkeypatch.setattr(solve, "MOUSE_STEP_SECONDS", 0.0)
    monkeypatch.setattr(solve, "CLICK_SECONDS", 0.0)
    monkeypatch.setattr(solve, "POLL_SECONDS", 0.001)


@pytest.mark.asyncio
@pytest.mark.usefixtures("still")
async def test_a_hidden_browser_clicks_the_checkbox_in_the_widget_frame(
    scenario: Scenario,
) -> None:
    scenario.tab.content = "<html><title>Just a moment...</title></html>"
    scenario.tab.document = challenge_tree()
    frame = FakeFrame(widget_tree())
    scenario.tab.frames = [FakeFrame(None, SimpleNamespace(url="https://ads.test/")), frame]
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000, mode=BrowserMode.HIDDEN, auto_solve=True)

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert response.text == "<html>ready</html>"
    mouse = mouse_commands(scenario.tab)
    assert len(mouse) == solve.MOUSE_STEPS + 2
    press = {"x": 293.0, "y": 336.0, "button": "left", "click_count": 1}
    assert mouse[-2:] == [
        ("mouse", "mousePressed", {"buttons": 1, **press}),
        ("mouse", "mouseReleased", {"buttons": 0, **press}),
    ]
    assert frame.closed


@pytest.mark.asyncio
@pytest.mark.usefixtures("still")
@pytest.mark.parametrize("case", ["no widget", "no frame", "no checkbox", "frame gone"])
async def test_a_checkbox_that_cannot_be_found_is_not_clicked(
    scenario: Scenario,
    case: str,
) -> None:
    scenario.tab.content = "<html><title>Just a moment...</title></html>"
    scenario.tab.document = node("#document") if case == "no widget" else challenge_tree()
    if case != "no frame":
        tree = node("#document") if case == "no checkbox" else widget_tree()
        scenario.tab.frames = [FakeFrame(tree, fails=case == "frame gone")]
    fetcher = NodriverFetcher(
        timeout=5,
        max_bytes=1000,
        mode=BrowserMode.HIDDEN,
        auto_solve=True,
        challenge_wait=0.05,
    )

    response = await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert "Just a moment" in response.text
    assert not mouse_commands(scenario.tab)


@pytest.mark.asyncio
async def test_a_hidden_browser_retries_its_first_target_while_chrome_starts(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario.refusal = {"refusals": 2}
    monkeypatch.setattr(nodriver_module, "_KEEPER_RETRY_SECONDS", 0.0)
    fetcher = NodriverFetcher(timeout=5, max_bytes=1000, mode=BrowserMode.HIDDEN)

    await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()

    assert scenario.browser is not None
    assert len(scenario.browser.commands) == 4


@pytest.mark.asyncio
async def test_a_hidden_browser_that_keeps_refusing_targets_fails_to_launch(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scenario.refusal = {"refuses_targets": True}
    fetcher = NodriverFetcher(timeout=0.05, max_bytes=1000, mode=BrowserMode.HIDDEN)

    with pytest.raises(TransportError, match="could not open a hidden tab"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()


@pytest.mark.asyncio
async def test_a_tab_that_never_shows_a_document_fails(scenario: Scenario) -> None:
    scenario.tab.status = None
    scenario.tab.content = ""
    fetcher = NodriverFetcher(timeout=0.05, max_bytes=1000)

    with pytest.raises(TransportError, match="did not load a document"):
        await fetcher.fetch(Request("GET", "https://example.test/page"))
    await fetcher.aclose()


MASKED = HttpSettings(browser_mask_headless=True)
PAGE = Request("GET", "https://example.test/page")


def decoded(report: str) -> identity.PageIdentity:
    seen = identity.decode(report)
    assert seen is not None
    return seen


def hints(seen: identity.PageIdentity) -> dict[str, object]:
    """Return what Nodriver is given besides the User-Agent of an identity."""

    def listed(brands: tuple[identity.Brand, ...]) -> list[object]:
        return [("brand", {"brand": item.brand, "version": item.version}) for item in brands]

    return {
        "user_agent_metadata": (
            "metadata",
            {
                "brands": listed(seen.brands),
                "full_version_list": listed(seen.full_versions),
                "platform": seen.platform,
                "platform_version": seen.platform_version,
                "architecture": seen.architecture,
                "model": seen.model,
                "mobile": seen.mobile,
                "bitness": seen.bitness,
                "wow64": seen.wow64,
            },
        )
    }


def identity_commands(tab: FakeTab) -> list[object]:
    return [item for item in tab.commands if isinstance(item, tuple) and item[0] != "quads"]


@pytest.mark.asyncio
async def test_a_masked_headless_browser_presents_its_own_identity(
    scenario: Scenario,
    page_report: Callable[..., str],
) -> None:
    scenario.scratch = scratch = FakeTab(reported=page_report())
    fetcher = client_module._nodriver(MASKED, None)

    response = await fetcher.fetch(PAGE)
    await fetcher.aclose()

    masked = identity.unheadless(decoded(page_report()))
    assert response.text == "<html>ready</html>"
    assert scratch.closed
    assert scratch.url == identity.OWN_PAGE
    assert scratch.identity_reads == 1
    assert scenario.tab.url == PAGE.url
    assert scenario.launched == [
        {"headless": True, "browser_args": ["--window-size=1440,900", "--screen-info={1440x900}"]}
    ]
    assert identity_commands(scenario.tab) == [("user_agent", masked.user_agent, hints(masked))]


@pytest.mark.asyncio
async def test_a_masked_headless_browser_presents_the_identity_its_profile_kept(
    scenario: Scenario,
    tmp_path: Path,
    page_report: Callable[..., str],
) -> None:
    profile = tmp_path / "profile"
    kept = decoded(page_report(windowed=True))
    identity.store(profile, kept)
    scenario.scratch = scratch = FakeTab(owner=json.loads(page_report())["userAgent"])
    settings = HttpSettings(browser_mask_headless=True, nodriver_profile_dir=profile)
    fetcher = client_module._nodriver(settings, None)

    await fetcher.fetch(PAGE)
    await fetcher.aclose()

    [launch] = scenario.launched
    assert scratch.closed
    assert scratch.url == "about:blank"  # the browser's own page is not loaded
    assert scratch.identity_reads == 0
    assert launch["user_data_dir"] == str(profile)
    assert launch["browser_args"] == ["--window-size=1440,900", "--screen-info={1440x900}"]
    assert identity_commands(scenario.tab) == [("user_agent", kept.user_agent, hints(kept))]
    assert identity.load(profile) == kept


@pytest.mark.asyncio
async def test_the_identity_of_another_browser_gives_way_to_the_browser_s_own(
    scenario: Scenario,
    tmp_path: Path,
    page_report: Callable[..., str],
) -> None:
    profile = tmp_path / "profile"
    identity.store(
        profile,
        decoded(
            page_report(windowed=True, userAgent="Mozilla/5.0 (Windows NT 10.0) Chrome/155.0.0.0")
        ),
    )
    scenario.scratch = FakeTab(owner=json.loads(page_report())["userAgent"], reported=page_report())
    settings = HttpSettings(browser_mask_headless=True, nodriver_profile_dir=profile)
    fetcher = client_module._nodriver(settings, None)

    await fetcher.fetch(PAGE)

    [launch] = scenario.launched
    assert launch["browser_args"] == ["--window-size=1440,900", "--screen-info={1440x900}"]
    assert not (profile / identity.IDENTITY_FILE).exists()
    own = identity.unheadless(decoded(page_report()))
    assert identity_commands(scenario.tab) == [("user_agent", own.user_agent, hints(own))]


class RefusingTab(FakeTab):
    """A tab whose browser answers every command with an error."""

    async def send(self, command: object) -> object:
        raise FakeProtocolError("No target with given id")


@pytest.mark.asyncio
@pytest.mark.parametrize("scratch", [FakeTab(), RefusingTab()])
async def test_a_headless_browser_whose_own_identity_cannot_be_read_is_not_masked(
    scenario: Scenario,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    scratch: FakeTab,
) -> None:
    monkeypatch.setattr(nodriver_module, "_KEEPER_RETRY_SECONDS", 0.0)
    scenario.scratch = scratch
    fetcher = client_module._nodriver(MASKED.model_copy(update={"timeout": 0.05}), None)

    with caplog.at_level(logging.WARNING, logger="uyedig.sources._http.nodriver"):
        response = await fetcher.fetch(PAGE)

    assert response.text == "<html>ready</html>"
    assert scratch.closed
    assert identity_commands(scenario.tab) == []
    assert "headless Nodriver is not masked" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [BrowserMode.HEADED, BrowserMode.HIDDEN])
async def test_a_windowed_browser_keeps_what_its_page_reports_of_it(
    scenario: Scenario,
    tmp_path: Path,
    page_report: Callable[..., str],
    mode: BrowserMode,
) -> None:
    profile = tmp_path / "profile"
    scenario.tab.reported = page_report(windowed=True)
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=mode, profile_dir=profile)

    await fetcher.fetch(PAGE)
    await fetcher.fetch(PAGE)

    assert identity.load(profile) == decoded(page_report(windowed=True))
    assert scenario.tab.identity_reads == 1


@pytest.mark.asyncio
async def test_a_windowed_browser_keeps_nothing_from_an_insecure_page(
    scenario: Scenario,
    tmp_path: Path,
) -> None:
    profile = tmp_path / "profile"
    scenario.tab.reported = None
    fetcher = NodriverFetcher(
        timeout=5, max_bytes=100, mode=BrowserMode.HEADED, profile_dir=profile
    )

    await fetcher.fetch(PAGE)
    await fetcher.fetch(PAGE)

    assert scenario.tab.identity_reads == 2
    assert not (profile / identity.IDENTITY_FILE).exists()


@pytest.mark.asyncio
async def test_a_temporary_profile_keeps_no_identity(scenario: Scenario) -> None:
    scenario.tab.reported = "{}"
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HEADED)

    await fetcher.fetch(PAGE)

    assert scenario.tab.identity_reads == 0


def test_nodriver_names_the_errors_of_its_websocket() -> None:
    closed = nodriver_module._errors(nodriver_module._module())[-1]

    assert closed.__name__ == "WebSocketException"


@pytest.mark.asyncio
@pytest.mark.parametrize("sign", ["process", "connection"])
async def test_a_dead_browser_is_relaunched_once(
    scenario: Scenario,
    tmp_path: Path,
    sign: str,
) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    await fetcher.fetch(PAGE)
    [dead] = scenario.browsers
    profile = tmp_path / "uc_profile"
    profile.mkdir()
    dead.config.uses_custom_data_dir = False
    dead.config.user_data_dir = str(profile)
    dead.get_error = FakeWebSocketError("no close frame")
    dead.close_error = FakeWebSocketError("no close frame")
    if sign == "process":
        dead._process.returncode = -9
    else:
        dead.socket.close_code = 1006

    await asyncio.gather(fetcher.fetch(PAGE), fetcher.fetch(PAGE))

    assert len(scenario.browsers) == 2
    assert dead.stopped
    assert dead._process.waited
    assert not profile.exists()


@pytest.mark.asyncio
async def test_a_tab_error_keeps_the_browser(scenario: Scenario) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    await fetcher.fetch(PAGE)
    [browser] = scenario.browsers
    browser.get_error = FakeProtocolError("refused")
    with pytest.raises(TransportError, match="could not open a tab"):
        await fetcher.fetch(PAGE)

    browser.get_error = None
    await fetcher.fetch(PAGE)

    assert scenario.browsers == [browser]
    assert not browser.stopped


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [FakeWebSocketError("closed"), RuntimeError("no socket"), ConnectionError("closed")]
)
async def test_a_tab_that_cannot_be_opened_is_a_transport_error(
    scenario: Scenario,
    error: Exception,
) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    await fetcher.fetch(PAGE)
    scenario.browsers[0].get_error = error

    with pytest.raises(TransportError, match="could not open a tab"):
        await fetcher.fetch(PAGE)


@pytest.mark.asyncio
async def test_a_connection_lost_while_loading_is_a_transport_error(scenario: Scenario) -> None:
    scenario.scratch = BrokenTab(close_error=FakeWebSocketError("closed"))
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    await fetcher.fetch(PAGE)

    with pytest.raises(TransportError, match="connection lost"):
        await fetcher.fetch(PAGE)


class BrokenTab(FakeTab):
    """A tab whose browser has died."""

    async def send(self, command: object) -> object:
        raise FakeWebSocketError("connection lost")


@pytest.mark.asyncio
async def test_a_tab_that_cannot_be_closed_keeps_its_response(scenario: Scenario) -> None:
    scenario.tab.close_error = FakeWebSocketError("closed")
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    response = await fetcher.fetch(PAGE)

    assert response.status == 200


@pytest.mark.asyncio
async def test_a_hidden_tab_that_vanished_is_a_transport_error(scenario: Scenario) -> None:
    scenario.tab.target.target_id = "another"
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HIDDEN)

    with pytest.raises(TransportError, match="closed its hidden tab"):
        await fetcher.fetch(PAGE)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [FakeProtocolError("no"), FakeWebSocketError("closed")])
async def test_a_hidden_browser_without_its_first_target_is_closed(
    scenario: Scenario,
    error: Exception,
) -> None:
    scenario.keeper_error = error
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HIDDEN)

    with pytest.raises(TransportError):
        await fetcher.fetch(PAGE)
    assert scenario.browsers[0].stopped

    scenario.keeper_error = None
    await fetcher.fetch(PAGE)
    assert len(scenario.browsers) == 2


@pytest.mark.asyncio
async def test_a_mask_tab_that_cannot_be_opened_is_a_transport_error(scenario: Scenario) -> None:
    fetcher = client_module._nodriver(MASKED, None)
    browser = await fetcher._open()  # type: ignore[attr-defined]  # the factory's type is Fetcher
    tabs = iter([scenario.tab])

    async def second_fails(url: str, *, new_tab: bool) -> FakeTab:
        if (tab := next(tabs, None)) is None:
            raise FakeProtocolError("refused")
        return tab

    browser.get = second_fails

    with pytest.raises(TransportError, match="could not open a tab: refused"):
        await fetcher.fetch(PAGE)


@pytest.mark.asyncio
async def test_a_browser_that_does_not_exit_is_killed(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(launch_module, "EXIT_SECONDS", 0.01)
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    await fetcher.fetch(PAGE)
    process = scenario.browsers[0]._process
    process.ignores_stop = True

    async with asyncio.timeout(2):
        await fetcher.aclose()

    assert process.killed


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "missing", "cancelled"])
async def test_a_failed_start_stops_its_process_and_removes_its_profile(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str,
) -> None:
    profile = tmp_path / "uc_profile"
    profile.mkdir()

    class TemporaryConfig(FakeConfig):
        def __init__(self, **options: object) -> None:
            super().__init__(**options)
            self.uses_custom_data_dir = False
            self.user_data_dir = str(profile)

    monkeypatch.setitem(vars(nodriver_module._module()), "Config", TemporaryConfig)
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)
    scenario.launch_hangs = failure == "cancelled"
    scenario.launch_error = (
        FileNotFoundError("no Chrome") if failure == "missing" else Exception("Failed to connect")
    )

    fetch = asyncio.create_task(fetcher.fetch(PAGE))
    await asyncio.sleep(0.01)
    if failure == "cancelled":
        fetch.cancel()
    [error] = await asyncio.gather(fetch, return_exceptions=True)

    kinds = {"error": TransportError, "missing": ConfigurationError}
    assert type(error) is kinds.get(failure, asyncio.CancelledError)
    [browser] = scenario.browsers
    assert browser.stopped
    assert browser._process.waited
    assert not profile.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kept", [True, False])
async def test_only_nodriver_s_own_profile_is_removed(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kept: bool,
) -> None:
    config = pytest.importorskip("nodriver").Config
    monkeypatch.setitem(
        vars(nodriver_module._module()),
        "Config",
        lambda **options: config(browser_executable_path="/chrome", **options),
    )
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    given = tmp_path / "nodriver-profile"
    given.mkdir()
    (given / "Cookies").touch()
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, profile_dir=given if kept else None)
    # Nodriver's own configuration does not keep its options, which the fake start records.
    monkeypatch.setattr(config, "options", {}, raising=False)

    await fetcher.fetch(PAGE)
    assert scenario.browser is not None
    profile = Path(scenario.browser.config.user_data_dir)
    assert await asyncio.to_thread(profile.is_dir)
    await fetcher.aclose()

    assert (profile == given) is kept
    assert await asyncio.to_thread(profile.exists) is kept
    assert (given / "Cookies").exists()


async def never(*args: object, **options: object) -> object:
    """Answer nothing, as a hung Chrome does."""
    return await asyncio.get_running_loop().create_future()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "owner", "command"),
    [
        (BrowserMode.HEADED, "browser", "get"),
        (BrowserMode.HIDDEN, "browser", "update_targets"),
        (BrowserMode.HIDDEN, "tab", "send"),
        (BrowserMode.HEADED, "tab", "send"),
        (BrowserMode.HEADED, "tab", "get_content"),
        (BrowserMode.HEADED, "tab", "bring_to_front"),
    ],
)
async def test_a_hung_browser_is_a_transport_error(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
    mode: BrowserMode,
    owner: str,
    command: str,
) -> None:
    scenario.tab.content = "<script>sucuri_cloudproxy_js=''</script>"
    fetcher = NodriverFetcher(timeout=0.05, max_bytes=100, mode=mode, challenge_wait=0)
    browser = await fetcher._open()
    monkeypatch.setattr(browser if owner == "browser" else scenario.tab, command, never)

    async with asyncio.timeout(5):
        with pytest.raises(TransportError, match="did not answer"):
            await fetcher.fetch(PAGE)

    assert scenario.tab.closed is (owner == "tab")


@pytest.mark.asyncio
async def test_a_hung_launch_is_a_transport_error(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(nodriver_module, "_LAUNCH_SECONDS", 0.05)
    scenario.launch_hangs = True
    fetcher = NodriverFetcher(timeout=5, max_bytes=100)

    with pytest.raises(TransportError, match="browser launch failed"):
        await fetcher.fetch(PAGE)

    assert scenario.browsers[0].stopped


@pytest.mark.asyncio
async def test_a_hung_tab_that_cannot_be_closed_keeps_its_response(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(scenario.tab, "close", never)
    fetcher = NodriverFetcher(timeout=0.05, max_bytes=100)

    async with asyncio.timeout(5):
        response = await fetcher.fetch(PAGE)

    assert response.status == 200


@pytest.mark.asyncio
async def test_a_tab_cancelled_while_it_is_prepared_is_closed(
    scenario: Scenario,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetcher = NodriverFetcher(timeout=5, max_bytes=100, mode=BrowserMode.HIDDEN)
    await fetcher._open()
    monkeypatch.setattr(scenario.tab, "send", never)

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.05):
            await fetcher.fetch(PAGE)

    assert scenario.tab.closed
