"""
ShareCast - wireless presentation server.

Serves two pages over HTTPS on your local network:
  /          presenter page (laptop: enter passcode, share screen)
  /display   receiver page (open on the TV / projector PC)

Video goes peer-to-peer over WebRTC between presenter and display.
This server only does signaling (passcode check + relaying WebRTC
offer/answer/ICE messages). It never sees the screen content.
"""

import argparse
import asyncio
import datetime
import ipaddress
import json
import logging
import secrets
import socket
import ssl
import time
from pathlib import Path

import segno
from aiohttp import WSMsgType, web

BASE = Path(__file__).resolve().parent
STATIC = BASE / "static"
CERT_DIR = BASE / "certs"

MAX_PRESENTERS = 4          # simultaneous screens on one display (quad view)
FAIL_LIMIT = 5              # wrong passcodes allowed per IP...
FAIL_WINDOW = 60            # ...within this many seconds
BLOCK_SECONDS = 120         # then blocked for this long

log = logging.getLogger("sharecast")


# --------------------------------------------------------------------------
# Networking helpers
# --------------------------------------------------------------------------
def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packet is sent
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def all_ipv4() -> list[str]:
    ips = {"127.0.0.1", lan_ip()}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ips)


def ensure_cert() -> tuple[Path, Path]:
    """Create a self-signed certificate covering localhost and this PC's LAN IPs.
    Browsers only allow screen capture on HTTPS pages (or localhost)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    CERT_DIR.mkdir(exist_ok=True)
    cert_p, key_p, ips_p = CERT_DIR / "cert.pem", CERT_DIR / "key.pem", CERT_DIR / "ips.json"
    ips = all_ipv4()
    if cert_p.exists() and key_p.exists() and ips_p.exists():
        if set(ips) <= set(json.loads(ips_p.read_text())):
            return cert_p, key_p

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ShareCast local")])
    san = [x509.DNSName("localhost"), x509.DNSName(socket.gethostname())]
    san += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_p.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_p.write_bytes(key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    ips_p.write_text(json.dumps(ips))
    log.info("Generated self-signed certificate for %s", ", ".join(ips))
    return cert_p, key_p


# --------------------------------------------------------------------------
# Rooms
# --------------------------------------------------------------------------
# Browsers throttle or briefly drop background tabs' connections (e.g. when
# switching tabs a lot). The screen video is peer-to-peer and keeps flowing,
# so a dropped signaling socket must NOT end the share. Both sides get a
# resume token and a grace period to reconnect into the same session.
PRESENTER_GRACE = 45        # seconds a presenter may be offline before removal
DISPLAY_GRACE = 60          # seconds a display may be offline before the room closes


class Room:
    def __init__(self, display_ws: web.WebSocketResponse, name: str, rotate: bool):
        self.display: web.WebSocketResponse | None = display_ws
        self.token = secrets.token_urlsafe(18)
        self.name = name
        self.rotate = rotate          # new passcode after every session
        self.locked = False           # display can block new presenters
        self.code = ""
        self.closed = False
        self.close_task: asyncio.Task | None = None
        # id -> {"ws", "name", "token", "task"}
        self.presenters: dict[str, dict] = {}


rooms: dict[str, Room] = {}           # passcode -> Room
by_pid: dict[str, Room] = {}          # presenter id -> Room
by_token: dict[str, Room] = {}        # display token -> Room
failures: dict[str, list[float]] = {} # ip -> timestamps of wrong passcodes
blocked: dict[str, float] = {}        # ip -> unblock time


def new_code() -> str:
    while True:
        code = f"{secrets.randbelow(1_000_000):06d}"
        if code not in rooms:
            return code


async def send(ws: web.WebSocketResponse | None, msg: dict) -> None:
    if ws is not None and not ws.closed:
        try:
            await ws.send_str(json.dumps(msg))
        except (ConnectionError, RuntimeError):
            pass


def presenter_url(request: web.Request, code: str | None = None) -> str:
    host = request.app["public_host"]
    url = f"https://{host}/"
    return f"{url}?code={code}" if code else url


async def send_room(room: Room, request: web.Request, resumed: bool = False) -> None:
    qr = segno.make(presenter_url(request, room.code), error="m")
    await send(room.display, {
        "type": "room",
        "code": room.code,
        "token": room.token,
        "resumed": resumed,
        "url": presenter_url(request),
        "qr": qr.svg_data_uri(scale=8, border=2, dark="#0b1020", light="#ffffff"),
        "locked": room.locked,
        "rotate": room.rotate,
        "presenters": [{"id": k, "name": v["name"]} for k, v in room.presenters.items()],
    })


async def assign_code(room: Room, request: web.Request) -> None:
    if room.code:
        rooms.pop(room.code, None)
    room.code = new_code()
    rooms[room.code] = room
    await send_room(room, request)


async def remove_presenter(room: Room, pid: str, request: web.Request) -> None:
    p = room.presenters.pop(pid, None)
    by_pid.pop(pid, None)
    if p is None:
        return
    if p.get("task") and p["task"] is not asyncio.current_task():
        p["task"].cancel()
    await send(room.display, {"type": "presenter-left", "id": pid})
    log.info("%s left '%s'", p["name"], room.name)
    if room.rotate and not room.presenters and not room.closed:
        await assign_code(room, request)   # fresh passcode for next session


async def close_room(room: Room) -> None:
    room.closed = True
    rooms.pop(room.code, None)
    by_token.pop(room.token, None)
    for pid, p in list(room.presenters.items()):
        by_pid.pop(pid, None)
        if p.get("task"):
            p["task"].cancel()
        await send(p["ws"], {"type": "display-gone"})
        if p["ws"] is not None:
            await p["ws"].close()
    room.presenters.clear()
    log.info("Display '%s' closed", room.name)


async def presenter_grace(room: Room, pid: str, request: web.Request) -> None:
    await asyncio.sleep(PRESENTER_GRACE)
    p = room.presenters.get(pid)
    if p and p["ws"] is None:
        await remove_presenter(room, pid, request)


async def display_grace(room: Room) -> None:
    await asyncio.sleep(DISPLAY_GRACE)
    if room.display is None and not room.closed:
        await close_room(room)


def client_ip(request: web.Request) -> str:
    return request.remote or "?"


def is_blocked(ip: str) -> float:
    until = blocked.get(ip, 0)
    return max(0.0, until - time.time())


def record_failure(ip: str) -> None:
    now = time.time()
    hist = [t for t in failures.get(ip, []) if now - t < FAIL_WINDOW]
    hist.append(now)
    failures[ip] = hist
    if len(hist) >= FAIL_LIMIT:
        blocked[ip] = now + BLOCK_SECONDS
        failures.pop(ip, None)
        log.warning("Blocked %s for %ss after repeated wrong passcodes", ip, BLOCK_SECONDS)


# --------------------------------------------------------------------------
# WebSocket handler
# --------------------------------------------------------------------------
async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=1 << 20)
    await ws.prepare(request)
    ip = client_ip(request)

    role = None           # "display" | "presenter"
    room: Room | None = None
    pid: str | None = None

    try:
        async for raw in ws:
            if raw.type != WSMsgType.TEXT:
                continue
            try:
                msg = json.loads(raw.data)
            except ValueError:
                continue
            t = msg.get("type")

            # ---------------- display (receiver) ----------------
            if t == "display-hello" and role is None:
                role = "display"
                old = by_token.get(str(msg.get("token") or ""))
                if old and not old.closed:
                    # same display reconnecting: keep passcode and presenters
                    room = old
                    if room.close_task:
                        room.close_task.cancel()
                        room.close_task = None
                    if room.display is not None and room.display is not ws:
                        await room.display.close()
                    room.display = ws
                    await send_room(room, request, resumed=True)
                    log.info("Display '%s' reconnected", room.name)
                else:
                    name = str(msg.get("name") or "Meeting Room")[:40]
                    room = Room(ws, name, bool(msg.get("rotate", True)))
                    by_token[room.token] = room
                    await assign_code(room, request)
                    log.info("Display '%s' online from %s, passcode %s", name, ip, room.code)

            elif role == "display" and room:
                if room.display is not ws:
                    break     # superseded by a newer connection
                if t == "signal":
                    p = room.presenters.get(msg.get("to"))
                    if p:
                        await send(p["ws"], {"type": "signal", "data": msg.get("data")})
                elif t == "kick":
                    target_id = str(msg.get("id"))
                    p = room.presenters.get(target_id)
                    if p:
                        log.info("Host removed %s from '%s'", p["name"], room.name)
                        ws_p = p["ws"]
                        await remove_presenter(room, target_id, request)
                        await send(ws_p, {"type": "kicked"})
                        if ws_p is not None:
                            await ws_p.close()
                elif t == "new-code":
                    await assign_code(room, request)
                elif t == "lock":
                    room.locked = bool(msg.get("locked"))
                    await send(ws, {"type": "lock", "locked": room.locked})
                elif t == "rotate":
                    room.rotate = bool(msg.get("rotate"))

            # ---------------- presenter (sender) ----------------
            elif t == "resume" and role is None:
                rid = str(msg.get("id") or "")
                target = by_pid.get(rid)
                p = target.presenters.get(rid) if target else None
                if not p or not secrets.compare_digest(p["token"], str(msg.get("token") or "")):
                    await send(ws, {"type": "expired"})
                    continue
                if p.get("task"):
                    p["task"].cancel()
                    p["task"] = None
                if p["ws"] is not None and p["ws"] is not ws:
                    await p["ws"].close()
                p["ws"] = ws
                role, room, pid = "presenter", target, rid
                await send(ws, {"type": "resumed", "room": room.name})
                log.info("%s reconnected to '%s'", p["name"], room.name)

            elif t == "join" and role is None:
                wait = is_blocked(ip)
                if wait:
                    await send(ws, {"type": "error", "message":
                                    f"Too many wrong passcodes. Try again in {int(wait) + 1}s."})
                    continue
                code = "".join(ch for ch in str(msg.get("code", "")) if ch.isdigit())
                target = rooms.get(code)
                if not target:
                    record_failure(ip)
                    await send(ws, {"type": "error", "message": "Wrong passcode. Check the code on the screen."})
                    continue
                if target.locked:
                    await send(ws, {"type": "error", "message": "This display is locked by the room host."})
                    continue
                if len(target.presenters) >= MAX_PRESENTERS:
                    await send(ws, {"type": "error", "message":
                                    f"The display is full ({MAX_PRESENTERS} screens). Ask someone to stop sharing."})
                    continue
                failures.pop(ip, None)
                role, room = "presenter", target
                pid = secrets.token_hex(6)
                token = secrets.token_urlsafe(18)
                pname = str(msg.get("name") or "Guest").strip()[:32] or "Guest"
                room.presenters[pid] = {"ws": ws, "name": pname, "token": token, "task": None}
                by_pid[pid] = room
                await send(ws, {"type": "joined", "id": pid, "token": token, "room": room.name})
                await send(room.display, {"type": "presenter-joined", "id": pid, "name": pname})
                log.info("%s (%s) joined '%s'", pname, ip, room.name)

            elif role == "presenter" and room and pid:
                p = room.presenters.get(pid)
                if not p or p["ws"] is not ws:
                    break     # removed, or superseded by a newer connection
                if t == "signal":
                    await send(room.display, {"type": "signal", "from": pid, "data": msg.get("data")})
                elif t == "paused":
                    await send(room.display, {"type": "paused", "id": pid, "paused": bool(msg.get("paused"))})
                elif t == "leave":
                    await remove_presenter(room, pid, request)
                    break
    finally:
        if role == "display" and room and room.display is ws and not room.closed:
            room.display = None
            room.close_task = asyncio.ensure_future(display_grace(room))
            log.info("Display '%s' connection dropped, waiting %ss for it", room.name, DISPLAY_GRACE)
        elif role == "presenter" and room and pid:
            p = room.presenters.get(pid)
            if p and p["ws"] is ws:
                p["ws"] = None
                p["task"] = asyncio.ensure_future(presenter_grace(room, pid, request))
    return ws


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------
def page(name: str):
    async def handler(_request):
        return web.FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})
    return handler


def build_app(public_host: str) -> web.Application:
    app = web.Application()
    app["public_host"] = public_host
    app.router.add_get("/", page("presenter.html"))
    app.router.add_get("/display", page("display.html"))
    app.router.add_get("/ws", ws_handler)
    app.router.add_static("/static", STATIC)
    return app


def main() -> None:
    ap = argparse.ArgumentParser(description="ShareCast wireless presentation server")
    ap.add_argument("--port", type=int, default=8443)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--public-host", help="host[:port] shown to presenters (default: this PC's LAN IP)")
    ap.add_argument("--no-tls", action="store_true",
                    help="serve plain HTTP (only if a reverse proxy adds HTTPS in front)")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s  %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((args.host, args.port))
    except OSError:
        print(f"\n  ShareCast is already running (port {args.port} is in use).")
        print("  Close the other ShareCast window first, or use another port:")
        print(f"      python server.py --port {args.port + 1}\n")
        return
    finally:
        probe.close()

    ip = lan_ip()
    public_host = args.public_host or (ip if args.port == 443 else f"{ip}:{args.port}")
    ssl_ctx = None
    if not args.no_tls:
        cert, key = ensure_cert()
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(cert, key)

    scheme = "http" if args.no_tls else "https"
    print("\n  ShareCast is running\n")
    print(f"  Display (TV / projector):  {scheme}://{public_host}/display")
    print(f"  Presenters (laptops):      {scheme}://{public_host}/")
    print("\n  First visit on each device: accept the self-signed certificate warning.")
    print("  Press Ctrl+C to stop.\n")

    web.run_app(build_app(public_host), host=args.host, port=args.port,
                ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
