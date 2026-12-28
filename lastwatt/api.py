"""HTTP layer. Every route except login, health and tickets needs a signed-in coordinator."""
import asyncio
import json
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from .contracts import HTTP, ErrorCode, Refused
from .engine import Engine
from .supervisor import Supervisor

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


def create_app(db_path=None, start_plugs=True, supervisor=None):
    engine = Engine(db_path or os.environ.get("LASTWATT_DB") or "lastwatt.db", supervisor)
    engine.log.set_pin("coordinator", os.environ.get("LASTWATT_PIN") or DEFAULT_PIN)
    wrong, buckets, stream, drill = WrongPins(), Buckets(), Broadcast(), threading.Lock()
    engine.listen(stream.push)
    solving = {"plan": threading.BoundedSemaphore(3), "quote": threading.BoundedSemaphore(2)}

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
        if start_plugs:
            engine.plugs.start()
        yield
        await run_in_threadpool(engine.close)

    app = FastAPI(title="LastWatt", version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine, app.state.stream = engine, stream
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

    def user(request: Request):
        name = engine.log.who(request.cookies.get("session"))
        if name is None:
            raise Refused(ErrorCode.UNAUTHENTICATED, "Sign in first.")
        return name

    def same_site(request: Request):
        """SameSite cookies still travel between ports of one host, so writes also check where they came from."""
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            raise Refused(ErrorCode.UNAUTHENTICATED, "This request came from another site.")

    # ---- signing in
    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.post("/api/login", dependencies=[Depends(same_site)])
    async def login(request: Request):
        try:
            sent = Login.model_validate_json(await _body(request))
        except ValidationError as err:
            raise Refused(ErrorCode.INVALID, "Send a name and a PIN.") from err
        address = request.client.host if request.client else ""
        mark = wrong.begin(address)
        token = await run_in_threadpool(engine.log.login, sent.name, sent.pin)
        if token is None:
            raise Refused(ErrorCode.UNAUTHENTICATED, "That name and PIN do not match.")
        wrong.succeeded(address, mark)
        answer = JSONResponse({"name": sent.name})
        answer.set_cookie("session", token, httponly=True, samesite="strict", max_age=SESSION_HOURS * 3600,
                          secure=request.url.scheme == "https")
        return answer

    @app.post("/api/logout", dependencies=[Depends(same_site)])
    def logout(request: Request, _=Depends(user)):
        engine.log.logout(request.cookies.get("session"))
        answer = JSONResponse({"ok": True})
        answer.delete_cookie("session", httponly=True, samesite="strict")
        return answer

    # ---- the plan
    @app.get("/api/view")
    def view(_=Depends(user)):
        return JSONResponse(engine.view())

    @app.post("/api/commands", dependencies=[Depends(same_site)])
    async def commands(request: Request, who=Depends(user)):
        buckets.take(who)
        text = await _body(request)
        return JSONResponse(await run_in_threadpool(engine.submit, text, who))

    @app.post("/api/plans", dependencies=[Depends(same_site)])
    def plans(who=Depends(user)):
        with seat("plan"):
            return JSONResponse(engine.propose(who), 201)

    @app.get("/api/quote")
    def quote(_=Depends(user)):
        with seat("quote"):
            return JSONResponse(engine.quote())

    @app.get("/api/compare")
    def compare(_=Depends(user)):
        return JSONResponse(engine.compare())

    @app.get("/api/replay")
    def replay(_=Depends(user)):
        return JSONResponse(engine.replay())

    # ---- chaos drills
    @app.get("/api/chaos")
    def drills(_=Depends(user)):
        from .chaos import CASES
        return JSONResponse([{"name": n, "title": c.title, "injects": c.injects} for n, c in CASES.items()])

    @app.post("/api/chaos/{name}", dependencies=[Depends(same_site)])
    def run_drill(name: str, target: Literal["live", "sandbox"] = "sandbox", _=Depends(user)):
        from . import chaos
        if name != "all" and name not in chaos.CASES:
            raise Refused(ErrorCode.NOT_FOUND, "There is no drill with that name.")
        if not drill.acquire(blocking=False):
            raise Refused(ErrorCode.RATE_LIMITED, "Another drill is still running.")
        try:
            if name != "all" and target == "live":
                verdicts = [chaos.run(engine, name)]
            else:
                verdicts = _in_sandbox(chaos, name)
        finally:
            drill.release()
        for verdict in verdicts:
            engine.emit("chaos", verdict)
        return JSONResponse(verdicts if name == "all" else verdicts[0])

    # ---- live updates
    @app.get("/api/stream")
    async def events(request: Request, _=Depends(user)):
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
                        if await run_in_threadpool(engine.log.who, token) is None:
                            return
                    yield text
            finally:
                stream.leave(queue)
        return StreamingResponse(lines(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # ---- guests
    @app.get("/api/tickets/{code}")
    def ticket(code: str):
        return JSONResponse(engine.ticket(code))

    @app.get("/t/{code}")
    def ticket_page(code: str):
        page = WEB / "ticket.html"
        if not page.is_file():
            raise Refused(ErrorCode.NOT_FOUND, "The ticket page is not installed.")
        return FileResponse(page)

    app.mount("/", StaticFiles(directory=WEB, html=True, check_dir=False), name="web")
    return app


def _in_sandbox(chaos, name):
    """Run drills on throwaway hubs with their own solver, so the live one never waits for them."""
    solver, opened = Supervisor(), []

    def factory():
        opened.append(Engine(":memory:", solver))
        return opened[-1]
    try:
        return chaos.run_all(factory) if name == "all" else [chaos.run(factory(), name)]
    finally:
        for sandbox in opened:
            sandbox.close()
        solver.close()
