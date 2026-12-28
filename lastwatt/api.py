"""HTTP layer. Every route except login, health and tickets needs a signed-in coordinator."""
import asyncio
import json
import mimetypes
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal, NamedTuple
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from .contracts import HTTP, ErrorCode, Refused
from .demo import MOST_ENTRIES, DemoHubs
from .engine import Engine
from .supervisor import Supervisor

# Windows takes these from its registry, where another program may have changed them. Browsers then refuse the page.
for kind, ending in (("text/javascript", ".js"), ("text/css", ".css"), ("image/svg+xml", ".svg")):
    mimetypes.add_type(kind, ending)

WEB = Path(__file__).resolve().parent.parent / "web"
DEFAULT_PIN = "2468"
BODY_LIMIT = 16_384
SESSION_HOURS = 12
HEADERS = [
    (b"content-security-policy", b"default-src 'self'; style-src 'self' 'unsafe-inline'; object-src 'none'; "
                                 b"base-uri 'none'; form-action 'self'; frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"), (b"cache-control", b"no-store"),
]


class Login(BaseModel):
    name: str = Field(max_length=40)
    pin: str = Field(max_length=40)


class SecurityHeaders:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        async def with_headers(message):
            if message["type"] == "http.response.start":
                ours = {name for name, _ in HEADERS}
                message["headers"] = [h for h in message.get("headers", []) if h[0].lower() not in ours] + HEADERS
            await send(message)
        await self.app(scope, receive, with_headers if scope["type"] == "http" else send)


class WrongPins:
    """Five wrong PINs a minute per address. A try counts before it is checked, so parallel guesses do not slip by."""

    def __init__(self, most=5, window=60.0):
        self.most, self.window, self.tries, self.lock = most, window, {}, threading.Lock()

    def begin(self, address):
        with self.lock:
            now = time.monotonic()
            self.tries = {a: kept for a, old in self.tries.items() if (kept := [t for t in old if t > now - self.window])}
            mine = self.tries.setdefault(address, [])
            if len(mine) >= self.most:
                raise Refused(ErrorCode.RATE_LIMITED, "Too many wrong PINs. Wait a minute and try again.")
            mine.append(now)
            return now

    def succeeded(self, address, mark):
        with self.lock:
            if mark in self.tries.get(address, []):
                self.tries[address].remove(mark)


class Buckets:
    """Token bucket per user: 30 commands a second, bursts of 60."""

    def __init__(self, rate=30.0, burst=60.0):
        self.rate, self.burst, self.left, self.lock = rate, burst, {}, threading.Lock()

    def take(self, who):
        with self.lock:
            now = time.monotonic()
            tokens, then = self.left.get(who, (self.burst, now))
            tokens = min(self.burst, tokens + (now - then) * self.rate)
            self.left[who] = (max(tokens - 1, 0) if tokens >= 1 else tokens, now)
            if tokens < 1:
                raise Refused(ErrorCode.RATE_LIMITED, "Too many commands at once. Slow down a little.")


class Hub:
    """One night and everything the server keeps beside it."""

    def __init__(self, engine, buckets=None):
        self.engine, self.stream, self.buckets, self.drill = engine, Broadcast(), buckets or Buckets(), threading.Lock()
        engine.listen(self.stream.push)


class Visit(NamedTuple):
    """A signed-in request: which hub it is for and who sent it."""
    hub: Hub
    who: str


class Broadcast:
    """Fans engine events out to open streams and keeps the last 500 for screens that reconnect.
    Meter snapshots carry no id and are not kept: the next one is a second away."""

    def __init__(self, keep=500):
        self.ring, self.last, self.readers, self.lock = deque(maxlen=keep), 0, {}, threading.Lock()

    def push(self, kind, data):
        with self.lock:
            text = f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
            if kind != "meters":
                self.last += 1
                text = f"id: {self.last}\n{text}"
                self.ring.append((self.last, text))
            for queue, loop in list(self.readers.items()):
                try:
                    loop.call_soon_threadsafe(self._offer, queue, text)
                except RuntimeError:                  # that server loop has stopped
                    self.readers.pop(queue, None)

    @staticmethod
    def _offer(queue, text):
        if queue.qsize() >= 1000:                     # far behind: end the stream, the browser resumes by itself
            while not queue.empty():
                queue.get_nowait()
            text = None
        queue.put_nowait(text)

    def join(self, after):
        queue = asyncio.Queue()
        with self.lock:
            self.readers[queue] = asyncio.get_running_loop()
            return queue, [text for n, text in self.ring if after is not None and n > after]

    def end(self):
        """Close every open stream, so that a stopping server does not have to cut them off."""
        with self.lock:
            readers = list(self.readers.items())
        for queue, loop in readers:
            loop.call_soon_threadsafe(queue.put_nowait, None)

    def leave(self, queue):
        with self.lock:
            self.readers.pop(queue, None)


async def _body(request: Request) -> bytes:
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > BODY_LIMIT:
            raise Refused(ErrorCode.INVALID, "This request is too large.")
    return data


def _error(code, message, status=None):
    return JSONResponse({"code": code, "message": message}, status or HTTP[code])


def demo_wanted():
    return os.environ.get("LASTWATT_DEMO") == "1"


def create_app(db_path=None, start_plugs=True, supervisor=None, demo=None):
    """One hub behind a PIN, or with LASTWATT_DEMO=1 a private throwaway hub for every visitor."""
    demos = main = None
    if demo_wanted() if demo is None else demo:
        demos = DemoHubs(lambda engine: Hub(engine, Buckets(rate=5.0, burst=30.0)), supervisor, start_plugs)
    else:
        main = Hub(Engine(db_path or os.environ.get("LASTWATT_DB") or "lastwatt.db", supervisor))
        main.engine.log.set_pin("coordinator", os.environ.get("LASTWATT_PIN") or DEFAULT_PIN)
    wrong = WrongPins()
    solving = {"plan": threading.BoundedSemaphore(8 if demos else 3), "quote": threading.BoundedSemaphore(4 if demos else 2)}

    @contextmanager
    def seat(kind):
        """Few solves may queue at once, so a flood of them cannot use up the server's threads."""
        if not solving[kind].acquire(blocking=False):
            raise Refused(ErrorCode.RATE_LIMITED, f"A {kind} is already being worked out. Try again in a moment.")
        try:
            yield
        finally:
            solving[kind].release()

    @asynccontextmanager
    async def lifespan(_):
        if main and start_plugs:
            main.engine.plugs.start()
        yield
        await run_in_threadpool(demos.close if demos else main.engine.close)

    app = FastAPI(title="LastWatt", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine, app.state.stream, app.state.demos = main and main.engine, demos or main.stream, demos
    app.add_middleware(SecurityHeaders)

    @app.exception_handler(Refused)
    async def refused(_, err):
        return _error(err.code, err.message)

    @app.exception_handler(RequestValidationError)
    async def invalid(_, err):
        return _error(ErrorCode.INVALID, f"{err.errors()[0]['loc'][-1]} is missing or not allowed.")

    @app.exception_handler(HTTPException)
    async def not_found(_, err):
        if err.status_code in (404, 405):
            return _error(ErrorCode.NOT_FOUND, "There is nothing at this address.")
        return _error(ErrorCode.INVALID, "This request could not be read.")

    @app.exception_handler(Exception)
    async def broken(_, err):
        answer = _error(ErrorCode.INTERNAL, "Something went wrong here. Check the screen before trying again.")
        for name, value in HEADERS:                   # this answer is built outside the header middleware
            answer.headers[name.decode()] = value.decode()
        return answer

    def signed_in(token, touch=True):
        if demos:
            hub = demos.find(token, touch)
            return hub and Visit(hub, "coordinator")
        name = main.engine.log.who(token)
        return name and Visit(main, name)

    def user(request: Request) -> Visit:
        visit = signed_in(request.cookies.get("session"))
        if visit is None:
            raise Refused(ErrorCode.UNAUTHENTICATED, "Sign in first.")
        return visit

    def roomy(at: Visit):
        """A demo hub lives in memory, so its log may not grow for ever."""
        if demos and at.hub.engine.state.version >= MOST_ENTRIES:
            raise Refused(ErrorCode.RATE_LIMITED, "This demo night is full. Leave the demo and start a new one.")

    def with_cookie(answer, request, token):
        # Behind a host's proxy the last hop is plain HTTP. A false header here only costs its sender the cookie.
        secure = request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")
        answer.set_cookie("session", token, httponly=True, samesite="strict", max_age=SESSION_HOURS * 3600, secure=secure)
        return answer

    def same_site(request: Request):
        """SameSite cookies still travel between ports of one host, so writes also check where they came from."""
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise Refused(ErrorCode.UNAUTHENTICATED, "This request came from another site.")

    # ---- signing in
    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/demo")
    def is_demo():
        return {"demo": demos is not None}

    @app.post("/api/demo", dependencies=[Depends(same_site)])
    def start_demo(request: Request):
        if demos is None:
            raise Refused(ErrorCode.NOT_FOUND, "This hub is not a demo.")
        token = request.cookies.get("session")
        if demos.find(token) is None:
            token = demos.open()
        return with_cookie(JSONResponse({"name": "coordinator"}, 201), request, token)

    @app.post("/api/login", dependencies=[Depends(same_site)])
    async def login(request: Request):
        if demos:
            raise Refused(ErrorCode.NOT_FOUND, "The demo has no PIN. Start it from the first page.")
        try:
            sent = Login.model_validate_json(await _body(request))
        except ValidationError as err:
            raise Refused(ErrorCode.INVALID, "Send a name and a PIN.") from err
        address = request.client.host if request.client else ""
        mark = wrong.begin(address)
        token = await run_in_threadpool(main.engine.log.login, sent.name, sent.pin)
        if token is None:
            raise Refused(ErrorCode.UNAUTHENTICATED, "That name and PIN do not match.")
        wrong.succeeded(address, mark)
        return with_cookie(JSONResponse({"name": sent.name}), request, token)

    @app.post("/api/logout", dependencies=[Depends(same_site)])
    def logout(request: Request, _=Depends(user)):
        (demos.leave if demos else main.engine.log.logout)(request.cookies.get("session"))
        answer = JSONResponse({"ok": True})
        answer.delete_cookie("session", httponly=True, samesite="strict")
        return answer

    # ---- the plan
    @app.get("/api/view")
    def view(at=Depends(user)):
        return JSONResponse(at.hub.engine.view())

    @app.post("/api/commands", dependencies=[Depends(same_site)])
    async def commands(request: Request, at=Depends(user)):
        at.hub.buckets.take(at.who)
        roomy(at)
        text = await _body(request)
        return JSONResponse(await run_in_threadpool(at.hub.engine.submit, text, at.who))

    @app.post("/api/plans", dependencies=[Depends(same_site)])
    def plans(at=Depends(user)):
        roomy(at)
        with seat("plan"):
            return JSONResponse(at.hub.engine.propose(at.who), 201)

    @app.get("/api/quote")
    def quote(at=Depends(user)):
        with seat("quote"):
            return JSONResponse(at.hub.engine.quote())

    @app.get("/api/compare")
    def compare(at=Depends(user)):
        return JSONResponse(at.hub.engine.compare())

    @app.get("/api/replay")
    def replay(at=Depends(user)):
        return JSONResponse(at.hub.engine.replay())

    # ---- chaos drills
    @app.get("/api/chaos")
    def drills(_=Depends(user)):
        from .chaos import CASES
        return JSONResponse([{"name": n, "title": c.title, "injects": c.injects} for n, c in CASES.items()])

    @app.post("/api/chaos/{name}", dependencies=[Depends(same_site)])
    def run_drill(name: str, target: Literal["live", "sandbox"] = "sandbox", at=Depends(user)):
        from . import chaos
        hub = at.hub
        roomy(at)
        if name != "all" and name not in chaos.CASES:
            raise Refused(ErrorCode.NOT_FOUND, "There is no drill with that name.")
        if not hub.drill.acquire(blocking=False):
            raise Refused(ErrorCode.RATE_LIMITED, "Another drill is still running.")
        try:
            if name != "all" and target == "live":
                verdicts = [chaos.run(hub.engine, name)]
            else:
                verdicts = _in_sandbox(chaos, name, demos and demos.supervisor)
        finally:
            hub.drill.release()
        for verdict in verdicts:
            hub.engine.emit("chaos", verdict)
        return JSONResponse(verdicts if name == "all" else verdicts[0])

    # ---- live updates
    @app.get("/api/stream")
    async def events(request: Request, at=Depends(user)):
        engine, stream = at.hub.engine, at.hub.stream
        last = request.headers.get("last-event-id", "")
        queue, missed = stream.join(int(last) if last.isascii() and last.isdigit() and len(last) < 16 else None)
        token = request.cookies.get("session")

        async def lines():
            try:
                now = await run_in_threadpool(engine.pulse)     # tells a new or returning screen to refresh
                yield f"retry: 1000\nevent: state\ndata: {json.dumps(now)}\n\n"
                for text in missed:
                    yield text
                checked = time.monotonic()
                while True:
                    try:
                        text = await asyncio.wait_for(queue.get(), 15)
                    except TimeoutError:
                        text = ": still here\n\n"
                    if text is None:
                        return
                    if time.monotonic() - checked > 15:         # signing out also ends the stream
                        checked = time.monotonic()
                        if await run_in_threadpool(signed_in, token, False) is None:
                            return
                    yield text
            finally:
                stream.leave(queue)
        return StreamingResponse(lines(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # ---- guests
    @app.get("/api/tickets/{code}")
    def ticket(code: str):
        return JSONResponse((demos or main.engine).ticket(code))

    @app.get("/t/{code}")
    def ticket_page(code: str):
        page = WEB / "ticket.html"
        if not page.is_file():
            raise Refused(ErrorCode.NOT_FOUND, "The ticket page is not installed.")
        return FileResponse(page)

    app.mount("/", StaticFiles(directory=WEB, html=True, check_dir=False), name="web")
    return app


def _in_sandbox(chaos, name, shared=None):
    """Run drills on throwaway hubs with their own solver, so the live one never waits for them.
    The public demo shares its solver instead, because a small server has no memory for another."""
    solver, opened = shared or Supervisor(), []

    def factory():
        opened.append(Engine(":memory:", solver))
        return opened[-1]
    try:
        return chaos.run_all(factory) if name == "all" else [chaos.run(factory(), name)]
    finally:
        for sandbox in opened:
            sandbox.close()
        if not shared:
            solver.close()
