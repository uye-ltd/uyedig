import asyncio
import contextlib
import logging
import re
import shutil
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import Protocol, cast

from uyedig.core import (
    ConfigurationError,
    SourceError,
    TraceEvent,
    pause_adapter_timeout,
    trace,
)
from uyedig.sources._http import identity, solve
from uyedig.sources._http.challenge import SOLVABLE_CHALLENGES, SOLVE_PROMPT, detect_challenge
from uyedig.sources._http.launch import HIDDEN_SWITCH, proxy_args, stop_process, window_args
from uyedig.sources._http.messages import (
    BrowserMode,
    Request,
    Response,
    ResponseTooLargeError,
    TransportError,
    install_command,
    lower_headers,
)


class _NavigationResponse(Protocol):
    url: str
    status: int
    headers: Mapping[str, str]


class _ResourceType(Protocol):
    value: str


class _ResponseEvent(Protocol):
    type_: _ResourceType
    response: _NavigationResponse


class _TargetInfo(Protocol):
    target_id: str
    url: str


class _Node(Protocol):
    node_name: str
    backend_node_id: int
    attributes: list[str] | None
    children: list[_Node] | None
    shadow_roots: list[_Node] | None
    content_document: _Node | None


class _Frame(Protocol):
    target: _TargetInfo

    async def send(self, command: object) -> object: ...
    async def aclose(self) -> None: ...


class _Tab(Protocol):
    url: str
    target: _TargetInfo

    async def send(self, command: object) -> object: ...
    async def evaluate(
        self, expression: str, *, await_promise: bool = False, return_by_value: bool = False
    ) -> object: ...
    async def sleep(self, seconds: float) -> object: ...
    async def get_content(self) -> str: ...
    async def bring_to_front(self) -> object: ...
    async def close(self) -> object: ...
    async def get_frames(self) -> list[_Frame]: ...
    def add_handler(self, event: object, callback: Callable[[object], None]) -> None: ...


class _Socket(Protocol):
    close_code: int | None


class _Config(Protocol):
    uses_custom_data_dir: bool
    user_data_dir: str


class _Browser(Protocol):
    _process: asyncio.subprocess.Process | None
    config: _Config
    socket: _Socket | None
    targets: list[_Tab]

    async def start(self) -> object: ...
    async def get(self, url: str, *, new_tab: bool) -> _Tab: ...
    async def send(self, command: object) -> object: ...
    async def update_targets(self) -> None: ...
    async def aclose(self) -> None: ...
    def stop(self) -> None: ...


def _module() -> object:
    import nodriver  # type: ignore[import-untyped]  # noqa: PLC0415 -- optional package lacks py.typed

    return nodriver


def _errors(module: object) -> tuple[type[Exception], ...]:
    """Return what Nodriver raises when a command fails or its browser is gone.

    The websocket errors are reached through Nodriver, whose dependency they come from (R6).
    """
    websockets = vars(vars(module)["core"])["connection"].websockets
    protocol_error = vars(module)["ProtocolException"]
    return OSError, RuntimeError, protocol_error, websockets.exceptions.WebSocketException


def _alive(browser: _Browser) -> bool:
    """Whether the browser's process runs and its connection is open."""
    process, socket = browser._process, browser.socket
    exited = process is not None and process.returncode is not None
    return not exited and socket is not None and socket.close_code is None


MISSING_EXTRA = (
    f"Nodriver needs the 'nodriver' extra: {install_command('nodriver')} and install Chrome"
)
MISSING_BROWSER = "Chrome for Nodriver is not installed"
_MIN_HTTP_STATUS = 100
_MIN_ERROR_STATUS = 400
_ALLOW_ORIGINS = "--remote-allow-origins"

# The frame of the Turnstile widget of a Cloudflare challenge.
_WIDGET = "https://challenges.cloudflare.com/cdn-cgi/challenge-platform/"

# Chrome refuses hidden targets for a moment after it starts; the first one is retried.
_REFUSED_TARGET = "remote debugging"
_KEEPER_RETRY_SECONDS = 0.1

# Longest start of Chrome; Nodriver waits for its first answer without a limit.
_LAUNCH_SECONDS = 30.0

logger = logging.getLogger(__name__)


async def _within[T](seconds: float, command: Awaitable[T]) -> T:
    """Wait for a browser command; a hung Chrome never answers, and Nodriver sets no limit.

    The adapter's timeout does not cover this: it is paused while a visible browser works.
    """
    try:
        async with asyncio.timeout(seconds):
            return await command
    except TimeoutError as error:
        raise TimeoutError(f"Chrome did not answer within {seconds:g} s") from error


def _hidden_config(module: object, options: dict[str, object]) -> object:
    """Return Nodriver's configuration without the switch that forbids hidden targets."""
    config = vars(module)["Config"](**options)

    # Chrome 156 refuses Target.createTarget(hidden) while --remote-allow-origins is set;
    # Nodriver's websocket client sends no Origin header, so it does not need the switch.
    # Nodriver has no option to drop one of its default switches.
    defaults = config._default_browser_args
    config._default_browser_args = [arg for arg in defaults if not arg.startswith(_ALLOW_ORIGINS)]
    return config


def _chrome_error_page(content: bytes) -> bool:
    """Whether Chrome rendered its own network error instead of the requested page."""
    return bool(
        re.search(rb"ERR_[A-Z_]+", content)
        and (b'class="neterror"' in content or b"chromewebdata" in content),
    )


def _final(url: str, responses: list[_NavigationResponse]) -> _NavigationResponse | None:
    """Return the document response of a page's URL, or the last one when none matches."""
    return next(
        (item for item in reversed(responses) if item.url == url),
        responses[-1] if responses else None,
    )


def _find(node: _Node, name: str, attribute: str, prefix: str) -> _Node | None:
    """Return the first descendant element with an attribute value, through shadow roots."""
    values = node.attributes or []
    if node.node_name == name and dict(zip(values[::2], values[1::2], strict=False)).get(
        attribute,
        "",
    ).startswith(prefix):
        return node
    nested = [
        *(node.children or []),
        *(node.shadow_roots or []),
        *([node.content_document] if node.content_document is not None else []),
    ]
    return next(
        (found for child in nested if (found := _find(child, name, attribute, prefix))), None
    )


class _ErrorStatus(Exception):  # noqa: N818 -- a result, not an error
    """Chrome rendered its own page for an error status with an empty body."""

    def __init__(self, response: Response) -> None:
        super().__init__(response.status)
        self.response = response


class _TabView:
    """A Nodriver tab as `solve` reads it and clicks in it."""

    def __init__(
        self,
        tab: _Tab,
        module: object,
        responses: list[_NavigationResponse],
        timeout: float,
    ) -> None:
        self._tab = tab
        self._cdp = vars(vars(module)["cdp"])
        self._protocol_error = cast(type[Exception], vars(module)["ProtocolException"])
        self._errors = _errors(module)
        self._responses = responses
        self._timeout = timeout
        self._frame: _Frame | None = None
        self._clicks = 0
        self.response: Response | None = None

    async def read(self) -> solve.State | None:
        """Return what the tab shows, or None while it has no document to read."""
        try:
            content = await _within(self._timeout, self._tab.get_content())
            value = await _within(
                self._timeout,
                self._tab.evaluate(solve.PAGE_STATE, return_by_value=True),
            )
        except self._protocol_error:
            return None
        if (decoded := solve.decode_state(value)) is None:
            return None
        loading, activity, url, navigation_status = decoded
        page = content.encode()
        if _chrome_error_page(page):
            final = self._responses[-1] if self._responses else None
            if final is None or final.status < _MIN_ERROR_STATUS:
                raise TransportError("Chrome could not load the page")
            headers = lower_headers(final.headers)
            raise _ErrorStatus(
                Response(url=final.url, status=final.status, content=b"", headers=headers),
            )

        # A new tab shows about:blank until the navigation commits.
        final = _final(url, self._responses)
        if url == "about:blank" or (final is None and not page.strip()):
            return None
        status = final.status if final is not None else navigation_status
        if status < _MIN_HTTP_STATUS:
            status = 200
        headers = lower_headers(final.headers) if final is not None else {}
        self.response = Response(url=url, status=status, content=page, headers=headers)
        return solve.State(
            content=page,
            url=url,
            loaded=not loading,
            activity=activity,
            challenge=detect_challenge(status, headers, page),
        )

    async def identity(self) -> identity.PageIdentity | None:
        """Return what the tab reports of its browser; a page that cannot be read gives none."""
        try:
            value = await _within(
                self._timeout,
                self._tab.evaluate(identity.READ, await_promise=True, return_by_value=True),
            )
        except self._errors:
            return None
        return identity.decode(value)

    async def _send(self, target: _Tab | _Frame, command: object) -> object:
        return await _within(self._timeout, target.send(command))

    async def checkbox(self) -> solve.Point | None:
        """Return the center of the Turnstile checkbox, which has a target of its own."""
        dom = vars(self._cdp["dom"])
        try:
            root = cast(
                _Node, await self._send(self._tab, dom["get_document"](depth=-1, pierce=True))
            )
            widget = _find(root, "IFRAME", "src", _WIDGET)
            if widget is None or (frame := await self._widget_frame()) is None:
                return None
            quads = await self._send(
                self._tab,
                dom["get_content_quads"](backend_node_id=widget.backend_node_id),
            )
            inner = cast(_Node, await self._send(frame, dom["get_document"](depth=-1, pierce=True)))
            checkbox = _find(inner, "INPUT", "type", "checkbox")
            if checkbox is None:
                return None
            boxes = await self._send(
                frame,
                dom["get_content_quads"](backend_node_id=checkbox.backend_node_id),
            )
        except self._protocol_error:
            await self.aclose()
            return None
        if not quads or not boxes:
            return None
        left, top = cast(list[list[float]], quads)[0][:2]
        box = cast(list[list[float]], boxes)[0]
        height = box[5] - box[1]
        return solve.Point(left + box[0] + height / 2, top + box[1] + height / 2)

    async def _widget_frame(self) -> _Frame | None:
        if self._frame is None:
            frames = await _within(self._timeout, self._tab.get_frames())
            self._frame = next(
                (frame for frame in frames if frame.target.url.startswith(_WIDGET)),
                None,
            )
        return self._frame

    async def click(self, point: solve.Point) -> None:
        """Move the mouse to the checkbox in steps and click it once."""
        self._clicks += 1
        trace(
            logger,
            TraceEvent.HTTP_SOLVE,
            url=self.response.url if self.response is not None else None,
            fetcher=NodriverFetcher.name,
            attempt=self._clicks,
        )
        input_ = vars(self._cdp["input_"])
        mouse = input_["dispatch_mouse_event"]
        for step in solve.mouse_path(point):
            await self._send(self._tab, mouse("mouseMoved", x=step.x, y=step.y))
            await asyncio.sleep(solve.MOUSE_STEP_SECONDS)
        left = input_["MouseButton"]("left")
        press = {"x": point.x, "y": point.y, "button": left, "click_count": 1}
        await self._send(self._tab, mouse("mousePressed", buttons=1, **press))
        await asyncio.sleep(solve.CLICK_SECONDS)
        await self._send(self._tab, mouse("mouseReleased", buttons=0, **press))

    async def aclose(self) -> None:
        """Close the connection to the widget's frame."""
        if self._frame is not None:
            frame, self._frame = self._frame, None
            with contextlib.suppress(*self._errors):
                await _within(self._timeout, frame.aclose())


def _hints(module: object, seen: identity.PageIdentity) -> object:
    """Return Nodriver's Client Hints of an identity, for `network.set_user_agent_override`."""
    emulation = vars(vars(vars(module)["cdp"])["emulation"])
    brand, metadata = emulation["UserAgentBrandVersion"], emulation["UserAgentMetadata"]

    def listed(brands: tuple[identity.Brand, ...]) -> list[object]:
        return [brand(brand=item.brand, version=item.version) for item in brands]

    return metadata(
        brands=listed(seen.brands),
        full_version_list=listed(seen.full_versions),
        platform=seen.platform,
        platform_version=seen.platform_version,
        architecture=seen.architecture,
        model=seen.model,
        mobile=seen.mobile,
        bitness=seen.bitness,
        wow64=seen.wow64,
    )


class NodriverFetcher:
    """Chrome transport controlled through Nodriver."""

    name = "nodriver"

    def __init__(  # noqa: PLR0913 -- transport launch options are independent settings
        self,
        *,
        timeout: float,
        max_bytes: int,
        proxy: str | None = None,
        mode: BrowserMode = BrowserMode.HEADLESS,
        browser_path: Path | None = None,
        sandbox: bool = True,
        challenge_wait: float = 10.0,
        auto_solve: bool = False,
        manual_challenge_wait: float = 60.0,
        profile_dir: Path | None = None,
        mask_headless: bool = False,
        window_size: str = "1440x900",
        args: Collection[str] = (),
        bypass: Collection[str] = (),
    ) -> None:
        try:
            _module()
        except ImportError as error:
            raise ConfigurationError(MISSING_EXTRA) from error
        self._timeout = timeout
        self._max_bytes = max_bytes
        self._proxy = proxy
        self._bypass = tuple(bypass)
        self._mode = mode
        self._browser_path = browser_path
        self._sandbox = sandbox
        self._challenge_wait = challenge_wait
        self._auto_solve = auto_solve and mode is not BrowserMode.HEADLESS
        self._manual_challenge_wait = manual_challenge_wait
        self._profile_dir = profile_dir
        self._mask_headless = mask_headless and mode is BrowserMode.HEADLESS
        self._window_size = window_size
        self._args = tuple(args)
        self._browser: _Browser | None = None
        self._opening = asyncio.Lock()

        # The identity a masked headless browser presents, read once per launch: the one its
        # profile kept, or its own without the headless tokens.
        self._mask: identity.PageIdentity | None = None
        self._masking = asyncio.Lock()
        self._stored = False

        # One challenged tab at a time is brought to the front of a visible browser.
        self._front = asyncio.Lock()

    async def _open(self) -> _Browser:
        async with self._opening:
            if self._browser is not None and _alive(self._browser):
                return self._browser

            # Launching is a cost shared by every source of the lookup, not adapter time.
            async with pause_adapter_timeout():
                await self.aclose()
                return await self._launch()

    async def _launch(self) -> _Browser:
        module = _module()

        if self._browser is None:
            self._mask, self._stored = None, False
            args = [
                *proxy_args(self._proxy, self._bypass, "Nodriver"),
                *window_args(self._window_size, headless=self._mode is BrowserMode.HEADLESS),
                *([HIDDEN_SWITCH] if self._mode is BrowserMode.HIDDEN else []),
                *self._args,
            ]
            try:
                browser = await self._start(module, args)
                if self._mode is BrowserMode.HIDDEN:
                    await self._keep_profile(browser, module)
            except BaseException:
                await self.aclose()
                raise
            return browser
        return self._browser

    async def _start(self, module: object, args: list[str]) -> _Browser:
        """Start Chrome, held from before its process runs so that a failure can stop it."""
        try:
            create = cast(Callable[[object], _Browser], vars(module)["Browser"])
            self._browser = browser = create(self._config(module, args))
            await _within(_LAUNCH_SECONDS, browser.start())
        except FileNotFoundError as error:
            raise ConfigurationError(MISSING_BROWSER) from error
        except Exception as error:  # Browser.start raises a bare Exception
            raise TransportError(f"browser launch failed: {error}") from error
        return browser

    def _config(self, module: object, args: list[str]) -> object:
        options: dict[str, object] = {
            "headless": self._mode is BrowserMode.HEADLESS,
            "browser_args": args,
        }
        if self._browser_path is not None:
            options["browser_executable_path"] = str(self._browser_path)
        # A hidden browser starts without a window, and Chrome creates hidden targets only
        # while some debuggable target exists (target_handler.cc). On a fresh profile the
        # component extensions' service workers are such targets as they install; on a
        # reused one nothing runs and every hidden target is refused. Nodriver's temporary
        # profile, removed on close, keeps hidden mode working.
        if self._profile_dir is not None and self._mode is not BrowserMode.HIDDEN:
            options["user_data_dir"] = str(self._profile_dir)
        if not self._sandbox:
            options["sandbox"] = False
        if self._mode is BrowserMode.HIDDEN:
            return _hidden_config(module, options)
        return vars(module)["Config"](**options)

    async def fetch(self, request: Request) -> Response:
        """Load a document and return its rendered HTML and final navigation status."""
        module = _module()

        if request.method != "GET":
            raise SourceError(f"the Nodriver transport cannot send {request.method} requests")
        browser = await self._open()
        errors = _errors(module)
        try:
            tab = await self._new_tab(browser, module)
        except errors as error:
            raise TransportError(f"Nodriver could not open a tab: {error}") from error
        responses: list[_NavigationResponse] = []

        def record(event: object) -> None:
            received = cast(_ResponseEvent, event)
            if received.type_.value == "Document":
                responses.append(received.response)

        cdp = vars(vars(module)["cdp"])
        network = vars(cdp["network"])
        navigate = vars(cdp["page"])["navigate"]
        tab.add_handler(network["ResponseReceived"], record)
        view = _TabView(tab, module, responses, self._timeout)
        try:
            await _within(self._timeout, tab.send(network["enable"]()))
            await _within(self._timeout, tab.send(navigate(request.full_url)))
            response = await self._ready_response(tab, view, request.required_marker)
        except _ErrorStatus as error:
            return error.response
        except errors as error:
            raise TransportError(f"{type(error).__name__}: {error}") from error
        finally:
            await view.aclose()
            await self._close_tab(tab, module)
        if len(response.content) > self._max_bytes:
            raise ResponseTooLargeError(f"response is larger than {self._max_bytes} bytes")
        return response

    async def _keep_profile(self, browser: _Browser, module: object) -> None:
        """Open a hidden target that stays open while the browser runs.

        Without a window, the browser drops its profile when its last page closes and then
        refuses to create hidden targets.
        """
        target = vars(vars(vars(module)["cdp"])["target"])
        errors = _errors(module)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while True:
            try:
                keeper = target["create_target"]("about:blank", hidden=True)
                await _within(self._timeout, browser.send(keeper))
            except errors as error:
                if _REFUSED_TARGET not in str(error) or loop.time() >= deadline:
                    raise TransportError(
                        f"Nodriver could not open a hidden tab: {error}"
                    ) from error
                await asyncio.sleep(_KEEPER_RETRY_SECONDS)
            else:
                return

    async def _new_tab(self, browser: _Browser, module: object) -> _Tab:
        """Open a tab; a hidden browser opens a hidden target, which has no window."""
        hidden = self._mode is BrowserMode.HIDDEN
        if hidden:
            tab = await self._hidden_tab(browser, module)
        else:
            tab = await _within(self._timeout, browser.get("about:blank", new_tab=True))
        try:
            if hidden:
                await self._size(module, tab)
            await self._prepare(browser, module, tab)
        except BaseException:
            await self._close_tab(tab, module)
            raise
        return tab

    async def _close_tab(self, tab: _Tab, module: object) -> None:
        with contextlib.suppress(*_errors(module)):
            await _within(self._timeout, tab.close())

    async def _hidden_tab(self, browser: _Browser, module: object) -> _Tab:
        create = vars(vars(vars(module)["cdp"])["target"])["create_target"]
        target_id = await _within(
            self._timeout,
            browser.send(create("about:blank", hidden=True)),
        )
        await _within(self._timeout, browser.update_targets())
        tab = next((tab for tab in browser.targets if tab.target.target_id == target_id), None)
        if tab is None:
            raise TransportError("Chrome closed its hidden tab")
        return tab

    async def _size(self, module: object, tab: _Tab) -> None:
        """Give a hidden tab focus and the size its window would have.

        Without a window the page measures 0x0 and has no focus; the size is on the real screen
        at its real scale.
        """
        emulation = vars(vars(vars(module)["cdp"])["emulation"])
        width, _, height = self._window_size.partition("x")
        focus = emulation["set_focus_emulation_enabled"](enabled=True)
        await _within(self._timeout, tab.send(focus))
        metrics = emulation["set_device_metrics_override"](
            width=int(width),
            height=int(height),
            device_scale_factor=0,
            mobile=False,
        )
        await _within(self._timeout, tab.send(metrics))

    async def _prepare(self, browser: _Browser, module: object, tab: _Tab) -> None:
        """Give a tab the identity its headless browser presents, before its first navigation."""
        if not self._mask_headless:
            return
        async with self._masking:
            if self._mask is None:
                self._mask = await self._read_mask(browser, module)
            mask = self._mask
        if mask is None:
            return
        cdp = vars(vars(module)["cdp"])
        network = vars(cdp["network"])["set_user_agent_override"]
        override = network(mask.user_agent, user_agent_metadata=_hints(module, mask))
        await _within(self._timeout, tab.send(override))

    async def _read_mask(self, browser: _Browser, module: object) -> identity.PageIdentity | None:
        """Read once what this headless browser presents: its profile's identity, or its own."""
        errors = _errors(module)
        navigate = vars(vars(vars(module)["cdp"])["page"])["navigate"]
        kept = identity.load(self._profile_dir) if self._profile_dir is not None else None
        tab = await _within(self._timeout, browser.get("about:blank", new_tab=True))
        try:
            own: object = await _within(
                self._timeout,
                tab.evaluate(identity.USER_AGENT, return_by_value=True),
            )
            if kept is not None and isinstance(own, str) and identity.belongs_to(kept, own):
                logger.info("headless Nodriver presents the identity its profile kept")
                return kept
            await _within(self._timeout, tab.send(navigate(identity.OWN_PAGE)))
            seen = await self._own_identity(tab)
        except errors as error:
            logger.warning("headless Nodriver is not masked: %s", error)
            return None
        finally:
            await self._close_tab(tab, module)
        if self._profile_dir is not None:
            identity.discard(self._profile_dir)
        logger.info("headless Nodriver presents its own identity without the headless tokens")
        return identity.unheadless(seen)

    async def _own_identity(self, tab: _Tab) -> identity.PageIdentity:
        """Wait for the browser's own page to load and return what it reports."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._timeout
        while True:
            value = await _within(
                self._timeout,
                tab.evaluate(identity.READ, await_promise=True, return_by_value=True),
            )
            if (seen := identity.decode(value)) is not None:
                return seen
            if loop.time() >= deadline:
                raise TimeoutError(
                    f"Chrome did not load {identity.OWN_PAGE} within {self._timeout:g} s"
                )
            await asyncio.sleep(_KEEPER_RETRY_SECONDS)

    async def _keep_identity(self, view: _TabView) -> None:
        """Keep what a windowed page reports of its browser, for the headless sessions to come."""
        if self._stored or self._mode is BrowserMode.HEADLESS or self._profile_dir is None:
            return
        if (seen := await view.identity()) is not None:
            self._stored = identity.store(self._profile_dir, seen)

    async def _ready_response(
        self,
        tab: _Tab,
        view: _TabView,
        marker: bytes | None,
    ) -> Response:
        """Wait for the page to clear; a visible browser then asks the visitor for help."""
        wait = solve.Wait(self._timeout, self._challenge_wait)
        state = await solve.settle(view, marker, wait, auto_solve=self._auto_solve)
        if state is None or view.response is None:
            raise TransportError("Nodriver did not load a document")
        await self._keep_identity(view)
        if self._mode is BrowserMode.HEADED and state.challenge in SOLVABLE_CHALLENGES:
            async with pause_adapter_timeout(), self._front:
                await _within(self._timeout, tab.bring_to_front())
                logger.warning(SOLVE_PROMPT, view.response.url, self._manual_challenge_wait)
                manual = solve.Wait(self._timeout, self._manual_challenge_wait, None, shared=False)
                await solve.settle(view, marker, manual)
        return view.response

    async def aclose(self) -> None:
        """Stop the browser and discard its temporary profile."""
        if self._browser is not None:
            browser = self._browser
            process = browser._process
            with contextlib.suppress(*_errors(_module())):
                await _within(self._timeout, browser.aclose())
            browser.stop()
            if process is not None:
                await stop_process(process)
            await asyncio.sleep(0)
            if not browser.config.uses_custom_data_dir:
                profile = browser.config.user_data_dir
                await asyncio.to_thread(shutil.rmtree, profile, ignore_errors=True)
            self._browser = None
