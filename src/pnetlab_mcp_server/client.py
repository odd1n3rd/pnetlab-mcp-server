"""Async HTTP client for PNETLab (a fork of EVE-NG).

PNETLab does **not** expose EVE-NG's path-addressed REST API.  Instead it is
**session-bound**: you log in, "open" exactly one lab (which binds it to the
server-side session), and then every operation targets that open lab through
``/api/labs/session/*`` endpoints.  Lab/folder management lives in the separate
Laravel admin API under ``/store/public/admin/*``.

This client hides that model behind an EVE-NG-shaped interface so the MCP tools
can keep taking a ``lab_path`` argument: every call runs :meth:`_ensure_lab`,
which opens the requested lab (via ``factory/create``) only if it isn't already
the bound session lab.

Hard-won PNETLab gotchas encoded here (all discovered against a live 5.3.x box):

* **Login** is ``POST /store/public/auth/login/login`` with a *plaintext*
  password and an empty ``captcha`` (offline/local login — no cloud captcha).
* **Opening a lab** is ``POST /api/labs/session/factory/create {"path": ...}``.
* **IOL interface indices are 0, 16, 32, 48** (portgroup*16), *not* 0/1/2/3.
  ``e0/0``->0, ``e0/1``->16, ``e0/2``->32, ``e0/3``->48.  See
  :func:`iol_interface_index`.
* **Never call ``nodes/edit`` after wiring links** — a partial edit silently
  drops the node's interface bindings.  We therefore create nodes with
  ``config=1`` up front so startup-configs load without a later edit.
* **VPCS ignores injected startup-config** — its IP must be set on the live
  console; pushing a VPCS "config" stores it but the node won't apply it at boot.
* **IOL L2 defaults to VTP server mode**, so VLANs live in ``vlan.dat`` and an
  injected ``vlan N`` line is ignored.  Add ``vtp mode transparent`` to switch
  configs so VLANs persist in the running/startup config.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import ssl
import time
import urllib.parse
from typing import Any

import httpx

from .guac_screen import GuacScreen, parse_instructions

logger = logging.getLogger(__name__)

_ENTER_KEYSYM = 65293  # X11 keysym for Return
_SHIFT_L_KEYSYM = 0xFFE1
_MOUSE_BUTTON_MASK = {"left": 1, "middle": 2, "right": 4}  # Guacamole mouse button bits

# The Guacamole tunnel is opened at this real resolution (GUAC_WIDTH/HEIGHT in
# _open_console_ws) — unchanged, so guacd/QEMU/the guest never see anything
# different. Everything callers see (screenshots) and send (click/scroll
# coordinates) instead uses this smaller "logical" resolution: read_console
# and mouse_click's capture both downscale the composited PNG to this size,
# and send_mouse scales incoming x/y UP to the real resolution before
# forwarding to guacd. Callers therefore always click on what they just saw
# — no separate scale-factor math — while paying for ~40% fewer image
# tokens per screenshot than the uncompressed 1024x768 original. Same aspect
# ratio (4:3) as the real resolution, so nothing gets stretched.
_REAL_SIZE = (1024, 768)
_LOGICAL_SIZE = (800, 600)


def _to_real(x: int, y: int) -> tuple[int, int]:
    """Scale a click/scroll coordinate from logical to real tunnel pixels."""
    rw, rh = _REAL_SIZE
    lw, lh = _LOGICAL_SIZE
    return round(x * rw / lw), round(y * rh / lh)

# C0 control characters whose ord() is NOT their X11 keysym. _send_char's
# identity mapping (keysym = ord(ch)) only holds for printable Latin-1
# (0x20-0xFF) — '\t' (0x09) and '\b' (0x08) need their own dedicated
# function-key keysym (0xFF09 / 0xFF08), same idea as _ENTER_KEYSYM above.
# Sending the raw ord() instead (as the code used to) delivers an inert
# control byte: '\t' gets typed as a literal tab character instead of
# moving focus to the next field, and '\b' does nothing predictable instead
# of deleting a character.
_CONTROL_KEYSYMS = {"\t": 0xFF09, "\b": 0xFF08}

# Characters that need Shift on a standard US keyboard, mapped to their
# unshifted base key. Only used when shift_wrap=True (see _send_char) —
# for VNC-backed consoles (QEMU GUI nodes), guacd forwards the X11 keysym
# to the VNC server pretty much as-is, and QEMU's built-in VNC server has
# a hardcoded, incomplete keysym->scancode table that's known to drop
# 'extended' symbol keysyms outside plain unshifted ASCII — '@' (X11
# keysym 0x40 'at') is the textbook case. Sending Shift-down + base-key +
# Shift-up instead only needs Shift_L and a plain digit/letter keysym,
# both of which are always present in that table.
#
# For telnet/SSH-backed terminal consoles (IOL, dynamips, docker), guacd's
# OWN terminal emulator maps an incoming X11 keysym straight to a Latin-1
# character for the pty — it does NOT track modifier state the way a VNC
# server does. Shift-wrapping there is actively wrong: verified against a
# live IOL console that Shift-down + '2' + Shift-up is inserted as a bare
# '2', silently dropping the '@' — the raw 'at' keysym must be sent
# directly instead, which this same terminal emulator already handles
# correctly (Latin-1 keysyms 0x20-0xFF map 1:1 to their codepoint).
_SHIFTED_TO_BASE = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "-", "+": "=",
    "{": "[", "}": "]", "|": "\\", ":": ";", '"': "'",
    "<": ",", ">": ".", "?": "/", "~": "`",
}


async def _send_char(ws, ch: str, *, shift_wrap: bool) -> None:
    """Send one character to a Guacamole tunnel as a key down/up pair.

    ``shift_wrap`` must be true only for VNC-backed consoles — see
    ``_SHIFTED_TO_BASE`` for why telnet-backed terminal consoles need the
    opposite handling.
    """
    control = _CONTROL_KEYSYMS.get(ch)
    if control is not None:
        await ws.send(_guac_instr("key", control, 1))
        await ws.send(_guac_instr("key", control, 0))
        return
    if shift_wrap:
        # Defensively clear Shift before EVERY character, not just once at
        # the start of a type call — a stray Shift-up dropped in transit
        # (see the gap comment below) can leave it stuck "on" at the guest
        # for the rest of THIS character stream too, not only across calls.
        # A key-up when Shift is already up is a harmless no-op, so this
        # costs nothing when everything's already in the expected state.
        # (Independently arrived at and confirmed by a fork of this project
        # hitting the same stuck-Shift bug: github.com/wannacry39/
        # pnetlab-mcp-server, branch fix/vnc-shift-input.)
        await ws.send(_guac_instr("key", _SHIFT_L_KEYSYM, 0))
    base = _SHIFTED_TO_BASE.get(ch) if shift_wrap else None
    if base is not None:
        # Small gaps around the modifier so a loaded guacd/QEMU can't
        # coalesce or reorder the down/up pair — observed in the field as a
        # Shift that gets stuck "on" at the guest, scrambling the case of
        # everything typed afterwards (sometimes across unrelated later
        # calls) until something clears it. See _release_shift.
        await ws.send(_guac_instr("key", _SHIFT_L_KEYSYM, 1))
        await asyncio.sleep(0.015)
        await ws.send(_guac_instr("key", ord(base), 1))
        await ws.send(_guac_instr("key", ord(base), 0))
        await asyncio.sleep(0.015)
        await ws.send(_guac_instr("key", _SHIFT_L_KEYSYM, 0))
    else:
        await ws.send(_guac_instr("key", ord(ch), 1))
        await ws.send(_guac_instr("key", ord(ch), 0))


def _char_settle(ch: str) -> float:
    """Delay to hold after typing ``ch`` before sending the next character.

    Tab moves keyboard focus to a different widget — verified live that
    characters sent within the normal 0.02s cadence right after it land
    nowhere (the guest hasn't finished the focus transition yet) or get
    silently dropped. A longer settle specifically after Tab fixes this
    without slowing down plain typing.
    """
    return 0.15 if ch == "\t" else 0.02


async def _release_shift(ws) -> None:
    """Defensively force Shift_L up on a console tunnel.

    Self-heals a Shift left stuck "on" at the guest from a previous call
    whose Shift-up event was lost in transit (see ``_send_char``) — send it
    before typing (so this call starts from a clean slate even if a prior
    one desynced) and after (so the console isn't left in a shifted state
    for whoever uses it next).
    """
    with contextlib.suppress(Exception):
        await ws.send(_guac_instr("key", _SHIFT_L_KEYSYM, 0))

try:
    from websockets.exceptions import ConnectionClosed as _ConnectionClosed
except ImportError:  # pragma: no cover - surfaced by _open_console_ws with a clear message
    _ConnectionClosed = None

# except-clause tuple for send_console/send_mouse's contention retry — empty when
# 'websockets' isn't installed, so those calls fail fast via _open_console_ws instead.
_WS_CLOSED_EXC: tuple = (_ConnectionClosed,) if _ConnectionClosed is not None else ()


def _guac_instr(*elements: Any) -> str:
    """Build a Guacamole protocol instruction: ``LEN.VALUE,LEN.VALUE,...;``."""
    return ",".join(f"{len(str(e))}.{e}" for e in elements) + ";"


class PNetLabClientError(Exception):
    """Raised when a PNETLab API call fails."""

    def __init__(self, message: str, code: int = 0, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.detail = detail


# --- IOL interface helpers -------------------------------------------------

def iol_interface_index(port: str | int) -> int:
    """Return the PNETLab interface index for an IOL port.

    IOL groups interfaces in fours and indexes them ``portgroup * 16 + port``,
    so ``Ethernet0/0`` is 0, ``0/1`` is 16, ``0/2`` is 32, ``0/3`` is 48,
    ``1/0`` is 1, ``1/1`` is 17, and so on.

    Accepts an int (returned unchanged), a ``"g/p"`` string like ``"0/1"``, or a
    bare port number string.
    """
    if isinstance(port, int):
        return port
    port = str(port).strip().lower()
    if port.startswith("ethernet"):
        port = port[len("ethernet"):]
    elif port.startswith("e"):
        port = port[1:]
    if "/" in port:
        group, num = port.split("/", 1)
        return int(num) * 16 + int(group)
    return int(port)


class PNetLabClient:
    """Session-cookie based async client for a PNETLab server.

    Call :meth:`login` before anything else.  The client keeps the httpx
    session (and its cookies) open across calls, and tracks which lab is
    currently bound to the session so it only re-opens when the target changes.
    """

    def __init__(
        self,
        base_url: str = "https://pnetlab.example",
        username: str = "admin",
        password: str = "pnet",
        html_console: int = 1,
        verify_ssl: bool = True,
        timeout: float = 60.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.html_console = html_console
        self._verify_ssl = verify_ssl
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            verify=verify_ssl,
            timeout=timeout,
            follow_redirects=True,
            headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"},
        )
        self._authenticated = False
        self._current_lab: str | None = None
        self._node_locks: dict[int, asyncio.Lock] = {}

    def _node_lock(self, node_id: int) -> asyncio.Lock:
        """Per-node lock serializing console access within this process.

        A node's telnet/VNC console allows only ONE connection at a time
        server-side; without this, two concurrent calls from this same
        process (e.g. an agent firing mouse_click and read_console back to
        back) would race for it and burn through send_console/send_mouse's
        retry-with-backoff on each other instead of just queuing.
        """
        lock = self._node_locks.get(node_id)
        if lock is None:
            lock = asyncio.Lock()
            self._node_locks[node_id] = lock
        return lock

    # --- lifecycle ---------------------------------------------------------

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> PNetLabClient:
        await self.login()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.close()

    # --- low-level helpers -------------------------------------------------

    @staticmethod
    def _parse(resp: httpx.Response) -> Any:
        """Validate a PNETLab JSON response and return its useful payload.

        PNETLab wraps most responses as ``{"code", "status", "message", ...}``.
        Success codes are 2xx; anything else (including a JSON ``code`` >= 400)
        raises :class:`PNetLabClientError`.
        """
        try:
            body = resp.json()
        except Exception as exc:
            if resp.status_code >= 400:
                raise PNetLabClientError(
                    f"HTTP {resp.status_code}", code=resp.status_code, detail=resp.text[:500]
                ) from exc
            return resp.text

        code = body.get("code", resp.status_code) if isinstance(body, dict) else resp.status_code
        status = body.get("status") if isinstance(body, dict) else None
        if int(code) >= 400 or status in {"fail", "unauthorized", "error"}:
            default_msg = "request failed"
            msg = body.get("message", default_msg) if isinstance(body, dict) else default_msg
            raise PNetLabClientError(str(msg), code=int(code), detail=str(body)[:500])
        # Prefer the data/update payload when present, else the whole body.
        if isinstance(body, dict):
            for key in ("data", "update"):
                if key in body and body[key] not in (None, ""):
                    return body[key]
        return body

    async def _request(self, method: str, path: str, *, retry: bool = True, **kw: Any) -> Any:
        """Issue a request, transparently re-authenticating once on session expiry.

        PNETLab returns ``90001`` (as 401/412/404) when the session cookie has
        expired or been rotated (single-session-per-account).  We re-login and,
        if a lab was bound, re-open it, then retry the original call once.
        """
        await self._ensure_auth()
        resp = await self._client.request(method, path, **kw)
        try:
            return self._parse(resp)
        except PNetLabClientError as exc:
            expired = exc.code in (401, 412) or "90001" in f"{exc.message}{exc.detail}"
            if not (expired and retry):
                raise
            logger.info("Session expired; re-authenticating and retrying %s %s", method, path)
            self._authenticated = False
            await self.login()
            if self._current_lab:
                lab = self._current_lab
                self._current_lab = None
                await self._client.post(
                    "/api/labs/session/factory/create", json={"path": lab}
                )
                self._current_lab = lab
            resp = await self._client.request(method, path, **kw)
            return self._parse(resp)

    async def _api_post(self, path: str, json: dict | None = None) -> Any:
        return await self._request("POST", path, json=json or {})

    async def _api_get(self, path: str, params: dict | None = None) -> Any:
        return await self._request("GET", path, params=params)

    # --- authentication ----------------------------------------------------

    async def login(self) -> None:
        """Authenticate via PNETLab's offline (local) login.

        Uses ``POST /store/public/auth/login/login`` with a plaintext password
        and empty captcha — the offline path skips the pnetlab.com cloud
        captcha.  On success the session cookie is stored on the httpx client.
        """
        resp = await self._client.post(
            "/store/public/auth/login/login",
            json={
                "username": self.username,
                "password": self.password,
                "html": str(self.html_console),
                "captcha": "",
            },
        )
        ok = False
        try:
            body = resp.json()
            ok = bool(body.get("result", False)) or body.get("status") == "success"
            if isinstance(body, dict):
                msg = body.get("message") or (body.get("data") or {}).get("data")
            else:
                msg = ""
        except Exception:
            # Some builds 302-redirect on success instead of returning JSON.
            ok = resp.status_code in (200, 302)
            msg = f"HTTP {resp.status_code}"
        if not ok:
            raise PNetLabClientError(f"Login failed: {msg}")
        self._authenticated = True
        self._current_lab = None
        logger.info("Authenticated with PNETLab as %s", self.username)

    async def _ensure_auth(self) -> None:
        if not self._authenticated:
            await self.login()

    # --- lab session binding ----------------------------------------------

    @staticmethod
    def _normalize_lab_path(lab_path: str) -> str:
        """Normalise a lab path: leading slash, ``.unl`` suffix."""
        p = lab_path.strip()
        if not p.startswith("/"):
            p = "/" + p
        if not p.lower().endswith(".unl"):
            p += ".unl"
        return p

    async def open_lab(self, lab_path: str) -> Any:
        """Bind a lab to the server-side session so ``/api/labs/session/*`` targets it."""
        path = self._normalize_lab_path(lab_path)
        result = await self._api_post("/api/labs/session/factory/create", {"path": path})
        self._current_lab = path
        logger.info("Opened lab %s", path)
        return result

    async def _ensure_lab(self, lab_path: str) -> None:
        """Open ``lab_path`` only if it isn't already the bound session lab."""
        path = self._normalize_lab_path(lab_path)
        if self._current_lab != path:
            await self.open_lab(path)

    # --- templates / images ------------------------------------------------

    async def list_node_templates(self) -> dict[str, Any]:
        """Return installed node templates (``{key: display_name}``, .missing filtered out)."""
        data = await self._api_get("/api/list/templates/")
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not str(v).endswith(".missing")}
        return data

    async def get_template(self, template: str) -> dict[str, Any]:
        """Return the add-node option schema for a template (defaults for each field)."""
        data = await self._api_get(f"/api/list/templates/{template}")
        opts = data.get("options", {}) if isinstance(data, dict) else {}
        shape: dict[str, Any] = {}
        for key, val in opts.items():
            shape[key] = val.get("value") if isinstance(val, dict) and "value" in val else val
        return shape

    # --- topology reads ----------------------------------------------------

    async def _topology(self, lab_path: str) -> dict[str, Any]:
        await self._ensure_lab(lab_path)
        data = await self._api_get("/api/labs/session/topology")
        return data if isinstance(data, dict) else {}

    async def get_lab(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("labinfo", {"path": self._normalize_lab_path(lab_path)})

    async def list_nodes(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("nodes", {})

    async def list_networks(self, lab_path: str) -> dict[str, Any]:
        topo = await self._topology(lab_path)
        return topo.get("networks", {})

    async def get_node(self, lab_path: str, node_id: int) -> dict[str, Any]:
        nodes = await self.list_nodes(lab_path)
        node = None
        if isinstance(nodes, dict):
            node = nodes.get(str(node_id)) or nodes.get(int(node_id))
        if not node:
            raise PNetLabClientError(f"Node {node_id} not found in lab", code=404)
        # Surface the interface index->name map (critical for IOL wiring).
        eths = node.get("ethernets", {}) if isinstance(node, dict) else {}
        node["interfaces"] = {idx: e.get("name", f"if{idx}") for idx, e in eths.items()}
        return node

    async def get_node_status(self, lab_path: str, node_id: int) -> dict[str, Any]:
        return await self.get_node(lab_path, node_id)

    async def find_node(
        self, lab_path: str, name: str, *, exact: bool = False
    ) -> list[dict[str, Any]]:
        """Find nodes by display name, without the caller parsing full get_lab output.

        Case-insensitive substring match by default (``exact=True`` for an
        exact, still case-insensitive, match). Names aren't unique in
        PNETLab, so this returns every match — check the count before
        assuming a single result.
        """
        nodes = await self.list_nodes(lab_path)
        name_l = name.lower()
        matches = []
        for nid, node in (nodes or {}).items():
            node_name = str(node.get("name", ""))
            hit = node_name.lower() == name_l if exact else name_l in node_name.lower()
            if hit:
                matches.append({
                    "id": int(node.get("id", nid)),
                    "name": node_name,
                    "status": node.get("status"),
                    "template": node.get("template"),
                })
        return matches

    # --- node lifecycle ----------------------------------------------------

    async def add_node(self, lab_path: str, node: Any) -> Any:
        """Add a node.  ``node`` is an AddNodeInput; we build the PNETLab body from it.

        Nodes are created with ``config=1`` (startup-config enabled) so configs
        can be pushed later without a link-destroying ``nodes/edit``.
        """
        await self._ensure_lab(lab_path)
        body: dict[str, Any] = {
            "type": node.node_type,
            "template": node.template,
            "name": node.name or node.template.upper(),
            "icon": getattr(node, "icon", "") or "Router.png",
            "image": node.image,
            "ram": node.ram,
            "cpu": node.cpu,
            "cpulimit": 1,
            "ethernet": node.ethernet,
            "serial": node.serial,
            "config": str(getattr(node, "config", "1") or "1"),
            "config_script": "embedded",
            "delay": node.delay,
            "left": str(node.left),
            "top": str(node.top),
        }
        if node.node_type == "iol":
            body["nvram"] = getattr(node, "nvram", 1024)
        if not node.image:
            body.pop("image")
        result = await self._api_post("/api/labs/session/nodes/add", body)
        # PNETLab echoes the whole topology on add; return only the new node
        # (highest id) as a compact summary instead of the full dump.
        nodes = result.get("nodes", {}) if isinstance(result, dict) else {}
        if nodes:
            new = max(nodes.values(), key=lambda n: int(n.get("id", 0)))
            return {
                "id": int(new.get("id", 0)),
                "name": new.get("name"),
                "template": new.get("template"),
                "type": new.get("type"),
                "console_port": new.get("port"),
                "interfaces": {
                    idx: e.get("name", f"if{idx}")
                    for idx, e in (new.get("ethernets") or {}).items()
                },
            }
        return result

    async def rename_node(self, lab_path: str, node_id: int, name: str) -> Any:
        """Rename a node in place, safely — even after it has links wired up.

        PNETLab's ``nodes/edit`` endpoint (``Node::editParams`` server-side)
        applies each field independently via ``isset($p[<field>])`` — a field
        absent from the payload is left untouched. The one destructive field
        is ``ethernet``: if present AND different from the node's current
        count, the server rebuilds its interface array, which drops any
        interface index beyond the new (smaller) count and severs its link.
        Sending ONLY ``id`` and ``name`` — never ``ethernet``, ``serial``, or
        any other field — guarantees that branch is never reached, so this is
        safe to call regardless of existing wiring. (Verified against the
        upstream server source: github.com/pnetlab/pnetlab_main
        devices/device.php's editParams/createEthernets.)
        """
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/nodes/edit", {"id": node_id, "name": name}
        )

    async def _poll_node_status(
        self, lab_path: str, node_id: int, target: int, timeout: float, interval: float
    ) -> int:
        """Poll a node's status until it reaches ``target`` or ``timeout`` elapses.

        Returns the last observed status — may differ from ``target`` on timeout.
        """
        deadline = time.monotonic() + timeout
        status = -1
        while True:
            node = await self.get_node(lab_path, node_id)
            status = int(node.get("status", -1))
            if status == target or time.monotonic() >= deadline:
                return status
            await asyncio.sleep(interval)

    async def start_node(
        self,
        lab_path: str,
        node_id: int,
        *,
        wait: bool = False,
        timeout: float = 60.0,
        poll_interval: float = 2.0,
    ) -> Any:
        """Start a node. With ``wait=True``, polls status until it reaches
        'running' (2) or ``timeout`` seconds elapse, instead of returning as
        soon as the start request is accepted — avoids callers guessing a
        fixed sleep before the console/GUI is actually usable.
        """
        await self._ensure_lab(lab_path)
        result = await self._api_post("/api/labs/session/nodes/start", {"id": node_id})
        if not wait:
            return result
        status = await self._poll_node_status(lab_path, node_id, 2, timeout, poll_interval)
        return {
            "start_result": result, "status": status,
            "running": status == 2, "timed_out": status != 2,
        }

    async def stop_node(self, lab_path: str, node_id: int) -> Any:
        await self._ensure_lab(lab_path)
        return await self._api_post("/api/labs/session/nodes/stop", {"id": node_id})

    async def start_all_nodes(
        self,
        lab_path: str,
        *,
        wait: bool = False,
        timeout: float = 90.0,
        poll_interval: float = 2.0,
    ) -> Any:
        """Start every node in the lab. With ``wait=True``, polls the lab's
        topology until all started nodes report 'running' (2) or ``timeout``
        elapses, batching one topology fetch per poll tick rather than one
        status call per node.
        """
        nodes = await self.list_nodes(lab_path)
        ids = [int(n["id"]) for n in nodes.values()] if isinstance(nodes, dict) else []
        for nid in ids:
            await self._api_post("/api/labs/session/nodes/start", {"id": nid})
        if not wait or not ids:
            return {"started": ids}

        deadline = time.monotonic() + timeout
        pending = set(ids)
        running: set[int] = set()
        while pending and time.monotonic() < deadline:
            await asyncio.sleep(poll_interval)
            current = await self.list_nodes(lab_path)
            for nid in list(pending):
                node = None
                if isinstance(current, dict):
                    node = current.get(str(nid)) or current.get(nid)
                if node and int(node.get("status", -1)) == 2:
                    running.add(nid)
                    pending.discard(nid)
        return {"started": ids, "running": sorted(running), "still_starting": sorted(pending)}

    async def stop_all_nodes(self, lab_path: str) -> Any:
        nodes = await self.list_nodes(lab_path)
        ids = [int(n["id"]) for n in nodes.values()] if isinstance(nodes, dict) else []
        for nid in ids:
            await self._api_post("/api/labs/session/nodes/stop", {"id": nid})
        return {"stopped": ids}

    async def delete_node(self, lab_path: str, node_id: int) -> Any:
        await self._ensure_lab(lab_path)
        return await self._api_post("/api/labs/session/nodes/delete", {"id": node_id})

    async def wipe_node(self, lab_path: str, node_id: int) -> Any:
        """Wipe a node — clear its NVRAM/runtime so it reboots from the stored
        startup-config (PNETLab 'Wipe'). Returns 'Node cleared (80053)'."""
        await self._ensure_lab(lab_path)
        return await self._api_post("/api/labs/session/nodes/wipe", {"id": node_id})

    # --- connectivity ------------------------------------------------------

    async def connect_p2p(
        self,
        lab_path: str,
        node1_id: int,
        node1_interface: int,
        node2_id: int,
        node2_interface: int,
    ) -> Any:
        """Create a point-to-point link between two node interfaces.

        Uses PNETLab's ``networks/p2p`` endpoint, which auto-creates the bridge
        network.  For IOL nodes remember interface indices are 0/16/32/48 — pass
        them through :func:`iol_interface_index` if you have ``e0/x`` names.
        """
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/networks/p2p",
            {
                "name": "",
                "src_id": node1_id,
                "src_if": node1_interface,
                "dest_id": node2_id,
                "dest_if": node2_interface,
            },
        )

    async def delete_network(self, lab_path: str, network_id: int) -> Any:
        """Delete a network (bridge). For a point-to-point link this removes the
        auto-created bridge and disconnects both attached interfaces."""
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/networks/delete", {"id": network_id}
        )

    async def disconnect(self, lab_path: str, node_id: int, interface: int) -> Any:
        """Disconnect a node interface by deleting the network attached to it.

        Looks up the ``network_id`` bound to ``node_id``'s ``interface`` (IOL
        indices 0/16/32/48) and deletes that network; for a p2p link this frees
        both ends. Raises if the interface isn't currently connected.
        """
        await self._ensure_lab(lab_path)
        node = await self.get_node(lab_path, node_id)
        eth = (node.get("ethernets") or {}).get(str(interface)) or {}
        net_id = int(eth.get("network_id") or 0)
        if not net_id:
            raise PNetLabClientError(
                f"Node {node_id} interface {interface} is not connected", code=400
            )
        return await self.delete_network(lab_path, net_id)

    # --- configuration -----------------------------------------------------

    async def push_node_config(self, lab_path: str, node_id: int, config: str) -> Any:
        """Store a startup-config for a node (``configs/edit``).

        The config *loads at boot* only if the node was created with ``config=1``
        (which :meth:`add_node` does by default).  This does **not** call
        ``nodes/edit`` — that would drop the node's links.
        """
        await self._ensure_lab(lab_path)
        return await self._api_post(
            "/api/labs/session/configs/edit", {"id": node_id, "data": config}
        )

    async def get_node_config(self, lab_path: str, node_id: int) -> str:
        await self._ensure_lab(lab_path)
        data = await self._api_get("/api/labs/session/configs", params={"id": node_id})
        if isinstance(data, dict):
            return str(data.get("data", ""))
        return str(data or "")

    async def export_node_config(self, lab_path: str, node_id: int) -> Any:
        """Scrape a running node's live running-config into its stored startup-config.

        The programmatic equivalent of the UI's "Export CFG" — makes runtime
        changes (``write mem``) permanent so they survive a wipe/reopen. The node
        must be **running** (PNETLab reads it via the console server-side).
        """
        await self._ensure_lab(lab_path)
        return await self._api_post("/api/labs/session/nodes/export", {"id": node_id})

    async def export_all_configs(self, lab_path: str) -> Any:
        """Export every *running* node's config to startup-config (per-node loop)."""
        nodes = await self.list_nodes(lab_path)
        ids = (
            [int(n["id"]) for n in nodes.values() if int(n.get("status", 0)) == 2]
            if isinstance(nodes, dict)
            else []
        )
        done, failed = [], []
        for nid in ids:
            try:
                await self._api_post("/api/labs/session/nodes/export", {"id": nid})
                done.append(nid)
            except PNetLabClientError:
                failed.append(nid)
        return {"exported": done, "failed": failed}

    # --- live console (Guacamole WebSocket tunnel) -------------------------

    async def _open_console_ws(self, node_id: int):
        """Open a Guacamole WebSocket tunnel to a node's live console.

        The node's telnet console allows only ONE connection at a time — close
        any open browser console tab for the node first, or this will be refused.
        """
        try:
            import websockets  # optional dependency, only needed for console
        except ImportError as exc:  # pragma: no cover
            raise PNetLabClientError(
                "The 'websockets' package is required for send_console. Install with "
                "'pip install websockets'."
            ) from exc

        link = await self._api_get(
            "/api/labs/session/console_guac_link", params={"node_id": node_id}
        )
        link = link if isinstance(link, str) else str(link)
        try:
            b64 = link.split("/client/")[1].split("?")[0]
            token = link.split("token=")[1]
            guac_id, gtype, ds = base64.b64decode(b64).decode().split("\x00")
        except (IndexError, ValueError) as exc:
            raise PNetLabClientError(f"Unexpected console link format: {link!r}") from exc

        cookies = "; ".join(f"{k}={v}" for k, v in self._client.cookies.items())
        host = self.base_url.split("://", 1)[1]
        scheme = "wss" if self.base_url.startswith("https") else "ws"
        qs = urllib.parse.urlencode({
            "token": token, "GUAC_DATA_SOURCE": ds, "GUAC_ID": guac_id, "GUAC_TYPE": gtype,
            "GUAC_WIDTH": 1024, "GUAC_HEIGHT": 768, "GUAC_DPI": 96, "GUAC_TIMEZONE": "UTC",
            "GUAC_AUDIO": "audio/L16", "GUAC_IMAGE": "image/png",
        })
        ctx = None
        if scheme == "wss":
            ctx = ssl.create_default_context()
            if not self._verify_ssl:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
        return await websockets.connect(
            f"{scheme}://{host}/html5/websocket-tunnel?{qs}",
            subprotocols=["guacamole"],
            additional_headers={"Cookie": cookies},
            ssl=ctx,
            max_size=None,
        )

    async def _console_shift_wrap(self, lab_path: str, node_id: int) -> bool:
        """True if this node's console is VNC-backed (needs Shift-wrapping).

        See ``_SHIFTED_TO_BASE`` for why VNC (QEMU GUI nodes) and telnet
        (IOL/dynamips/docker terminal nodes) need opposite handling. Falls
        back to False (telnet-style, the more common node type in a typical
        lab) if the node's console field can't be read.
        """
        try:
            node = await self.get_node(lab_path, node_id)
            return str(node.get("console", "")).strip().lower() == "vnc"
        except Exception:
            return False

    async def _send_console_once(
        self, node_id: int, commands: list[str], settle: float, per_line: float,
        *, shift_wrap: bool, press_enter: bool,
    ) -> None:
        """Single console attempt: open the tunnel, echo sync, type the lines.

        Raises the underlying ``websockets`` ConnectionClosed if the node console
        is contested (guacd closes with 1000/797) — the caller retries.
        """
        ws = await self._open_console_ws(node_id)

        async def _pump_sync() -> None:
            # guacd disconnects (~15s) unless every 'sync' is echoed back.
            try:
                async for msg in ws:
                    m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    for part in m.split(";"):
                        if part.startswith("4.sync,"):
                            await ws.send(part + ";")
            except Exception:
                pass

        reader = asyncio.create_task(_pump_sync())
        try:
            await asyncio.sleep(settle)  # let the console settle / draw its prompt
            if shift_wrap:
                await _release_shift(ws)  # self-heal a Shift stuck from a prior call
                await asyncio.sleep(0.1)  # let it land before real typing starts
            for line in commands:
                for ch in line:
                    await _send_char(ws, ch, shift_wrap=shift_wrap)
                    await asyncio.sleep(_char_settle(ch))
                if press_enter:
                    # The guest can still be processing the last character(s)
                    # (worst case: a shift-wrapped symbol, a 4-message burst)
                    # when Enter arrives — verified live that submitting
                    # immediately can lose the tail of the line instead of
                    # just delaying it. This settle is cheap next to that.
                    await asyncio.sleep(0.2)
                    await ws.send(_guac_instr("key", _ENTER_KEYSYM, 1))
                    await ws.send(_guac_instr("key", _ENTER_KEYSYM, 0))
                await asyncio.sleep(per_line)
            if shift_wrap:
                await _release_shift(ws)  # leave the console unshifted for next use
            await asyncio.sleep(1.5)
        finally:
            reader.cancel()
            with contextlib.suppress(Exception):
                await ws.close()

    async def send_console(
        self,
        lab_path: str,
        node_id: int,
        commands: list[str],
        *,
        press_enter: bool = True,
        settle: float = 2.5,
        per_line: float = 0.7,
        retries: int = 3,
        retry_wait: float = 8.0,
    ) -> dict[str, Any]:
        """Type command lines on a node's LIVE console via the Guacamole tunnel.

        Each string in ``commands`` is typed followed by Enter, unless
        ``press_enter=False`` — pass that when typing into a GUI field (a
        browser/login form) where Enter would submit it prematurely; embed
        ``\\t`` inside a line to move focus between fields instead of making
        multiple calls. Write-side only (the terminal is graphical) — verify
        effects with :meth:`export_node_config` / :meth:`get_node_config`.
        Use for what push_config can't do: VPCS IPs, IOL dot1Q subinterface
        IPs, live ``write mem``, etc.  Node must be running.

        A node's telnet console is single-connection; if it's held elsewhere (an
        open browser console tab, or a stuck line from prior use) guacd closes
        the tunnel with 1000/797.  This retries a few times with backoff so
        transient contention self-heals.

        Also serialized by :meth:`_node_lock` against other console/mouse calls
        to the same node from this process, so concurrent calls queue instead
        of contesting the single server-side connection with each other.
        """
        await self._ensure_lab(lab_path)
        shift_wrap = await self._console_shift_wrap(lab_path, node_id)
        async with self._node_lock(node_id):
            last: Exception | None = None
            for attempt in range(1, max(1, retries) + 1):
                try:
                    await self._send_console_once(
                        node_id, commands, settle, per_line,
                        shift_wrap=shift_wrap, press_enter=press_enter,
                    )
                    return {"node_id": node_id, "lines_sent": len(commands), "attempts": attempt}
                except _WS_CLOSED_EXC as exc:  # console contested — back off and retry
                    last = exc
                    logger.info(
                        "Console for node %s closed (%s); attempt %d/%d, retrying in %.0fs",
                        node_id, exc, attempt, retries, retry_wait,
                    )
                    if attempt < retries:
                        await asyncio.sleep(retry_wait)
            raise PNetLabClientError(
                f"Console for node {node_id} was unavailable after {retries} attempts "
                f"(single-connection — close any open browser console tab for it, or "
                f"reload the node for a fresh console). Last: {last}"
            )

    async def _send_mouse_once(
        self,
        node_id: int,
        x: int,
        y: int,
        button: str | None,
        clicks: int,
        scroll: int,
        *,
        capture: bool,
        capture_wait: float,
        hi_res: bool = False,
    ) -> bytes | None:
        """Single mouse attempt: open the tunnel, move, click, and/or scroll.

        Mirrors :meth:`_send_console_once` but emits Guacamole ``mouse``
        instructions (``mouse,x,y,button_mask``) instead of ``key`` pairs. A
        click is a button-down mask immediately followed by a button-up
        (mask 0), same down/up shape as keyboard keys. Scrolling reuses the
        wheel bits (8=up, 16=down) the same way.

        When ``capture`` is set, the incoming draw instructions are also fed
        into a :class:`GuacScreen` (same trick as :meth:`read_console`'s
        type-then-capture) so the resulting frame can be returned as PNG —
        one tunnel session for both the action and its verification, instead
        of a second call re-opening a single-connection console.

        ``x``/``y`` arrive in the logical (downscaled) coordinate space —
        same one the returned/last-seen screenshot is in — and are scaled up
        to the tunnel's real resolution here, once, before anything is sent.
        """
        x, y = _to_real(x, y)
        ws = await self._open_console_ws(node_id)
        screen = GuacScreen(*_REAL_SIZE) if capture else None
        leftover = ""

        async def _pump() -> None:
            nonlocal leftover
            try:
                async for msg in ws:
                    m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    if screen is not None:
                        instrs, leftover = parse_instructions(leftover + m)
                        for instr in instrs:
                            if instr and instr[0] == "sync":
                                await ws.send(_guac_instr(*instr))
                            screen.handle(instr)
                    else:
                        for part in m.split(";"):
                            if part.startswith("4.sync,"):
                                await ws.send(part + ";")
            except Exception:
                pass

        reader = asyncio.create_task(_pump())
        try:
            await asyncio.sleep(0.3)  # let the console settle
            await ws.send(_guac_instr("mouse", x, y, 0))  # move cursor into place
            await asyncio.sleep(0.05)
            if button:
                mask = _MOUSE_BUTTON_MASK.get(button, _MOUSE_BUTTON_MASK["left"])
                # Short, tight down/up/gap so a double/triple-click lands
                # comfortably inside the guest's multi-click window (typically
                # 250-500ms) even after network jitter — a slower cadence here
                # was observed to sometimes register as separate single
                # clicks instead of one double/triple-click.
                for _ in range(max(1, clicks)):
                    await ws.send(_guac_instr("mouse", x, y, mask))
                    await asyncio.sleep(0.03)
                    await ws.send(_guac_instr("mouse", x, y, 0))
                    await asyncio.sleep(0.08)
            if scroll:
                mask = 8 if scroll > 0 else 16
                for _ in range(abs(scroll)):
                    await ws.send(_guac_instr("mouse", x, y, mask))
                    await asyncio.sleep(0.03)
                    await ws.send(_guac_instr("mouse", x, y, 0))
                    await asyncio.sleep(0.03)
            await asyncio.sleep(capture_wait if capture else 0.8)  # let the redraw settle
        finally:
            reader.cancel()
            with contextlib.suppress(Exception):
                await ws.close()
        return screen.png(size=_REAL_SIZE if hi_res else _LOGICAL_SIZE) if screen is not None else None

    async def send_mouse(
        self,
        lab_path: str,
        node_id: int,
        x: int,
        y: int,
        button: str | None = "left",
        clicks: int = 1,
        scroll: int = 0,
        *,
        capture: bool = True,
        capture_wait: float = 1.0,
        hi_res: bool = False,
        retries: int = 3,
        retry_wait: float = 8.0,
    ) -> tuple[dict[str, Any], bytes | None]:
        """Move the mouse and optionally click/scroll on a node's LIVE console.

        ``button`` is ``"left"``/``"middle"``/``"right"``, or ``None``/``""`` to
        just move the cursor without clicking. ``clicks`` repeats the click
        (2 for a double-click). ``scroll`` is wheel notches: positive scrolls
        up, negative scrolls down. Coordinates are pixels in the 800x600
        logical framebuffer — matching what :meth:`read_console` and this
        call's own capture return — scaled up to the real tunnel resolution
        internally. ``hi_res`` returns the capture at the full 1024x768
        instead (click coordinates are unaffected either way).

        When ``capture`` is true (default), the resulting frame is captured
        in the same tunnel session and returned as the second tuple element
        — act and verify in one round trip, mirroring how :meth:`read_console`
        combines typing and capture. Pass ``capture=False`` to skip this and
        get a faster, ack-only call.

        Same single-connection contention as :meth:`send_console` — retries
        with backoff if guacd closes the tunnel (1000/797). Also serialized by
        :meth:`_node_lock` against other console/mouse calls to this node from
        this process.
        """
        await self._ensure_lab(lab_path)
        async with self._node_lock(node_id):
            last: Exception | None = None
            for attempt in range(1, max(1, retries) + 1):
                try:
                    png = await self._send_mouse_once(
                        node_id, x, y, button or None, clicks, scroll,
                        capture=capture, capture_wait=capture_wait, hi_res=hi_res,
                    )
                    info = {
                        "node_id": node_id, "x": x, "y": y, "button": button,
                        "clicks": clicks, "scroll": scroll, "attempts": attempt,
                    }
                    return info, png
                except _WS_CLOSED_EXC as exc:  # console contested — back off and retry
                    last = exc
                    logger.info(
                        "Console for node %s closed (%s) during mouse action; attempt %d/%d, "
                        "retrying in %.0fs", node_id, exc, attempt, retries, retry_wait,
                    )
                    if attempt < retries:
                        await asyncio.sleep(retry_wait)
            raise PNetLabClientError(
                f"Console for node {node_id} was unavailable after {retries} attempts "
                f"(single-connection — close any open browser console tab for it, or "
                f"reload the node for a fresh console). Last: {last}"
            )

    async def _run_gui_batch_once(
        self, node_id: int, steps: list[dict[str, Any]], *,
        settle: float, capture_wait: float, shift_wrap: bool, hi_res: bool = False,
    ) -> tuple[dict[str, Any], bytes]:
        """Single batch attempt: one tunnel, N actions, one screenshot at the end.

        This is the cost fix for GUI form-filling: a typical "click a field,
        check focus, type, check the value, click Save, check the result"
        dance was 4-6 separate ``mouse_click``/``read_console`` round trips —
        4-6 full screenshots — for one logical operation. Steps run back to
        back in the SAME tunnel session (same trick ``send_mouse(capture=True)``
        already uses) and only the final state is captured.

        A step failing aborts the remaining steps but still captures a
        best-effort screenshot of the failure state — the caller sees what
        went wrong instead of getting nothing.
        """
        ws = await self._open_console_ws(node_id)
        screen = GuacScreen(*_REAL_SIZE)
        leftover = ""
        shift_released = False

        async def _pump() -> None:
            nonlocal leftover
            try:
                async for msg in ws:
                    m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                    instrs, leftover = parse_instructions(leftover + m)
                    for instr in instrs:
                        if instr and instr[0] == "sync":
                            await ws.send(_guac_instr(*instr))
                        screen.handle(instr)
            except Exception:
                pass

        async def _do_click(spec: dict[str, Any]) -> None:
            rx, ry = _to_real(int(spec["x"]), int(spec["y"]))
            await ws.send(_guac_instr("mouse", rx, ry, 0))
            await asyncio.sleep(0.05)
            button = spec.get("button", "left")
            if button:
                mask = _MOUSE_BUTTON_MASK.get(button, _MOUSE_BUTTON_MASK["left"])
                for _ in range(max(1, int(spec.get("clicks", 1)))):
                    await ws.send(_guac_instr("mouse", rx, ry, mask))
                    await asyncio.sleep(0.03)
                    await ws.send(_guac_instr("mouse", rx, ry, 0))
                    await asyncio.sleep(0.08)

        async def _do_scroll(spec: dict[str, Any]) -> None:
            rx, ry = _to_real(int(spec["x"]), int(spec["y"]))
            amount = int(spec.get("amount", 1))
            mask = 8 if amount > 0 else 16
            for _ in range(abs(amount)):
                await ws.send(_guac_instr("mouse", rx, ry, mask))
                await asyncio.sleep(0.03)
                await ws.send(_guac_instr("mouse", rx, ry, 0))
                await asyncio.sleep(0.03)

        async def _do_type(spec: dict[str, Any]) -> None:
            nonlocal shift_released
            if shift_wrap and not shift_released:
                await _release_shift(ws)  # self-heal a Shift stuck from a prior call
                await asyncio.sleep(0.1)
                shift_released = True
            press_enter = spec.get("press_enter", True)
            for line in spec.get("commands", []):
                for ch in line:
                    await _send_char(ws, ch, shift_wrap=shift_wrap)
                    await asyncio.sleep(_char_settle(ch))
                if press_enter:
                    await asyncio.sleep(0.2)  # let the tail land before submitting
                    await ws.send(_guac_instr("key", _ENTER_KEYSYM, 1))
                    await ws.send(_guac_instr("key", _ENTER_KEYSYM, 0))
                await asyncio.sleep(0.3)

        reader = asyncio.create_task(_pump())
        error: str | None = None
        failed_step = -1
        steps_run = 0
        try:
            await asyncio.sleep(settle)
            for i, step in enumerate(steps):
                try:
                    if "click" in step:
                        await _do_click(step["click"])
                    elif "scroll" in step:
                        await _do_scroll(step["scroll"])
                    elif "type" in step:
                        await _do_type(step["type"])
                    elif "wait_ms" in step:
                        await asyncio.sleep(float(step["wait_ms"]) / 1000)
                    else:
                        raise ValueError(f"unknown step kind: {list(step)!r}")
                    steps_run += 1
                    # A click immediately followed by keystrokes with no gap
                    # was observed to drop the first few characters — the
                    # guest is still processing the focus-change/redraw from
                    # the click when typing starts. One settle gap between
                    # every step (cheap; this never touches the wire) instead
                    # of trying to special-case which step pairs need it.
                    await asyncio.sleep(0.15)
                except _WS_CLOSED_EXC:
                    raise  # contention — let the caller's retry loop handle it
                except Exception as exc:  # noqa: BLE001 - reported to the caller, not swallowed
                    error = str(exc)
                    failed_step = i
                    break
            if shift_wrap and shift_released:
                await _release_shift(ws)  # leave the console unshifted for next use
            await asyncio.sleep(capture_wait)
        finally:
            reader.cancel()
            with contextlib.suppress(Exception):
                await ws.close()
        info = {
            "node_id": node_id, "steps_total": len(steps), "steps_run": steps_run,
            "error": error, "failed_step": failed_step if error else None,
        }
        return info, screen.png(size=_REAL_SIZE if hi_res else _LOGICAL_SIZE)

    async def run_gui_batch(
        self,
        lab_path: str,
        node_id: int,
        steps: list[dict[str, Any]],
        *,
        settle: float = 1.0,
        capture_wait: float = 1.0,
        hi_res: bool = False,
        retries: int = 3,
        retry_wait: float = 8.0,
    ) -> tuple[dict[str, Any], bytes]:
        """Run a sequence of click/type/scroll/wait steps in ONE tunnel session.

        Each ``step`` is one of ``{"click": {"x","y","button"?,"clicks"?}}``,
        ``{"type": {"commands": [...], "press_enter"?}}``,
        ``{"scroll": {"x","y","amount"}}``, or ``{"wait_ms": N}`` — same shapes
        and coordinate space (logical, see :func:`_to_real`) as
        :meth:`send_mouse`/:meth:`send_console`. Returns one screenshot after
        the last step (or after whichever step failed), instead of the
        per-step screenshot a hand-rolled click/check/type/check/save/check
        sequence would cost. ``hi_res`` returns that final screenshot at the
        full 1024x768 instead of 800x600 — for a batch whose last step is the
        state you actually want to keep (e.g. a completed form, for a report).

        Use this for a multi-field GUI form; use ``send_mouse``/``send_console``
        directly for a single action where you need to inspect the result
        before deciding the next step.
        """
        await self._ensure_lab(lab_path)
        shift_wrap = await self._console_shift_wrap(lab_path, node_id)
        async with self._node_lock(node_id):
            last: Exception | None = None
            for attempt in range(1, max(1, retries) + 1):
                try:
                    info, png = await self._run_gui_batch_once(
                        node_id, steps, settle=settle, capture_wait=capture_wait,
                        shift_wrap=shift_wrap, hi_res=hi_res,
                    )
                    info["attempts"] = attempt
                    return info, png
                except _WS_CLOSED_EXC as exc:
                    last = exc
                    logger.info(
                        "Console for node %s closed (%s) during gui_batch; attempt %d/%d, "
                        "retrying in %.0fs", node_id, exc, attempt, retries, retry_wait,
                    )
                    if attempt < retries:
                        await asyncio.sleep(retry_wait)
            raise PNetLabClientError(
                f"Console for node {node_id} was unavailable after {retries} attempts "
                f"(single-connection — close any open browser console tab for it, or "
                f"reload the node for a fresh console). Last: {last}"
            )

    async def wait_console_stable(
        self,
        lab_path: str,
        node_id: int,
        *,
        timeout: float = 3.0,
        poll_interval: float = 0.15,
        min_stable_ms: float = 300,
        change_threshold: float = 0.02,
    ) -> dict[str, Any]:
        """Poll the console until its picture stops changing — no image returned.

        For the common case where an agent only needs to know "did my last
        action finish rendering" or "did anything happen at all", not what it
        looks like. Compares small (128px-wide) grayscale snapshots of the
        composited frame at ``poll_interval`` — cheap server-side pixel-diff
        math, never encoded to PNG or sent anywhere — until no snapshot pair
        differs by more than ``change_threshold`` (fraction of pixels changed,
        0-1) for ``min_stable_ms`` straight, or ``timeout`` elapses.

        Returns ``{"stable": bool, "waited_s": float}``. ``stable=False`` on
        timeout means the screen was still actively changing — worth an actual
        ``read_console``/``mouse_click`` capture to see what's going on.
        """
        from PIL import ImageChops  # local import: only needed by this path

        await self._ensure_lab(lab_path)
        async with self._node_lock(node_id):
            ws = await self._open_console_ws(node_id)
            screen = GuacScreen(*_REAL_SIZE)
            leftover = ""

            async def _pump() -> None:
                nonlocal leftover
                try:
                    async for msg in ws:
                        m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                        instrs, leftover = parse_instructions(leftover + m)
                        for instr in instrs:
                            if instr and instr[0] == "sync":
                                await ws.send(_guac_instr(*instr))
                            screen.handle(instr)
                except Exception:
                    pass

            reader = asyncio.create_task(_pump())
            sample_size = (128, 96)
            try:
                started = time.monotonic()
                await asyncio.sleep(poll_interval)
                last = screen.snapshot(size=sample_size, grayscale=True)
                stable_for = 0.0
                while True:
                    elapsed = time.monotonic() - started
                    if elapsed >= timeout:
                        return {"stable": False, "waited_s": round(elapsed, 2)}
                    await asyncio.sleep(poll_interval)
                    now = screen.snapshot(size=sample_size, grayscale=True)
                    diff = ImageChops.difference(last, now)
                    changed_px = sum(1 for p in diff.getdata() if p > 16)
                    frac = changed_px / (sample_size[0] * sample_size[1])
                    last = now
                    if frac <= change_threshold:
                        stable_for += poll_interval
                        if stable_for * 1000 >= min_stable_ms:
                            return {"stable": True, "waited_s": round(time.monotonic() - started, 2)}
                    else:
                        stable_for = 0.0
            finally:
                reader.cancel()
                with contextlib.suppress(Exception):
                    await ws.close()

    async def read_console(
        self,
        lab_path: str,
        node_id: int,
        commands: list[str] | None = None,
        *,
        settle: float = 2.5,
        per_line: float = 0.7,
        capture: float = 3.0,
        hi_res: bool = False,
    ) -> bytes:
        """Capture a node's LIVE console as a PNG screenshot (the read side).

        Opens the Guacamole tunnel, lets guacd replay the current terminal, then
        (optionally) types ``commands`` and captures the resulting output. The
        terminal is drawn as image tiles, so we reconstruct the framebuffer with
        :class:`GuacScreen` and return PNG bytes — a vision model reads the text.

        Doing type-then-read in one tunnel session avoids the single-connection
        contention of ``send_console`` followed by a separate read. Node must be
        running; close any open browser console tab first.

        ``hi_res`` returns the full 1024x768 capture instead of the default
        800x600 — for the one screenshot you're keeping (a report figure, a
        detail you need to zoom into), not the routine "did that work" check.

        Also serialized by :meth:`_node_lock` against other console/mouse calls
        to this node from this process.
        """
        await self._ensure_lab(lab_path)
        shift_wrap = await self._console_shift_wrap(lab_path, node_id)
        async with self._node_lock(node_id):
            ws = await self._open_console_ws(node_id)
            screen = GuacScreen(*_REAL_SIZE)
            leftover = ""

            async def _pump() -> None:
                nonlocal leftover
                try:
                    async for msg in ws:
                        m = msg if isinstance(msg, str) else msg.decode("utf-8", "replace")
                        instrs, leftover = parse_instructions(leftover + m)
                        for instr in instrs:
                            if instr and instr[0] == "sync":
                                await ws.send(_guac_instr(*instr))
                            screen.handle(instr)
                except Exception:
                    pass

            async def _type(line: str) -> None:
                for ch in line:
                    await _send_char(ws, ch, shift_wrap=shift_wrap)
                    await asyncio.sleep(_char_settle(ch))
                await asyncio.sleep(0.2)  # let the tail land before submitting
                await ws.send(_guac_instr("key", _ENTER_KEYSYM, 1))
                await ws.send(_guac_instr("key", _ENTER_KEYSYM, 0))

            reader = asyncio.create_task(_pump())
            try:
                await asyncio.sleep(settle)  # let guacd replay the current screen
                if shift_wrap:
                    await _release_shift(ws)  # self-heal a Shift stuck from a prior call
                    await asyncio.sleep(0.1)  # let it land before real typing starts
                if commands:
                    for line in commands:
                        await _type(line)
                        await asyncio.sleep(per_line)
                elif not shift_wrap:
                    # Nudge so a fresh prompt is drawn even on an idle CLI
                    # console. Skipped on VNC/GUI consoles: a bare Enter
                    # there can submit whatever form/dialog happens to be
                    # focused (e.g. a login screen) instead of just
                    # refreshing the display.
                    await _type("")
                if shift_wrap:
                    await _release_shift(ws)  # leave the console unshifted for next use
                await asyncio.sleep(capture)  # collect the resulting draws
            finally:
                reader.cancel()
                with contextlib.suppress(Exception):
                    await ws.close()
            return screen.png(size=_REAL_SIZE if hi_res else _LOGICAL_SIZE)

    # --- lab management (Laravel /store admin API) -------------------------

    async def create_lab(
        self,
        name: str,
        path: str = "/",
        description: str = "",
        version: str = "1",
        author: str = "",
        body: str = "",
    ) -> Any:
        """Create a new lab and bind it to the session.

        ``factory/create`` instantiates a session from the given lab path; on
        PNETLab this doubles as lab creation when the path does not yet exist.
        """
        folder = path if path.endswith("/") else path + "/"
        lab_path = self._normalize_lab_path(f"{folder}{name}")
        result = await self._api_post(
            "/api/labs/session/factory/create",
            {
                "path": lab_path,
                "name": name,
                "version": version,
                "author": author,
                "description": description,
                "body": body,
            },
        )
        self._current_lab = lab_path
        return result

    async def list_running_labs(self) -> list[dict[str, Any]]:
        """List currently-running lab sessions across the box (store-admin).

        Uses ``POST /store/public/admin/lab_sessions/filter`` — a paginated
        endpoint that (confirmed) requires a nested ``data`` object with
        ``page_number``/``page_quantity``/``page_total``/``flag_filter_change``.
        Returns one entry per running pod: lab path, session id, pod, and the
        count of running nodes. A lab appears here (blocking file-delete with
        ``error_lab_running``) whenever it has an open pod, even with 0 running nodes.

        ``running_nodes`` is ``lab_session_running`` straight from PNETLab's
        own admin API — observed to read 0 for a pod with nodes that
        ``get_node_status`` confirms are actually running (a stale/lazily
        updated counter on the server side, not something this client
        computes). Don't trust it as a "nothing is running" signal; check
        ``get_node_status``/``find_node`` per node instead.
        """
        data = await self._api_post(
            "/store/public/admin/lab_sessions/filter",
            {"data": {"page_number": 1, "page_quantity": 500,
                      "page_total": 0, "flag_filter_change": 1}},
        )
        rows = (data or {}).get("data_table", []) if isinstance(data, dict) else []
        return [
            {
                "session_id": r.get("lab_session_id"),
                "lab_path": r.get("lab_session_path"),
                "lab_id": r.get("lab_session_lid"),
                "pod": r.get("lab_session_pod"),
                "running_nodes": r.get("lab_session_running"),
            }
            for r in rows
        ]

    async def get_session_info(self) -> dict[str, Any]:
        """Return the authenticated session context (``/api/auth`` data).

        Includes ``lab`` (the running lab-session/pod id used by factory ops),
        ``folder`` (current workspace folder), ``username``, ``role``, etc.
        """
        data = await self._api_get("/api/auth")
        return data if isinstance(data, dict) else {}

    async def list_labs(self, folder: str = "/") -> Any:
        """List labs and subfolders in a workspace folder.

        Uses ``/api/folders`` (root) or ``/api/folders/<path>`` (subfolder) — note
        the endpoint has **no trailing slash** (``/api/folders/`` returns 60038).
        Returns each lab's name, full path (for open_lab/get_lab), and mtime.
        """
        path = (folder or "/").strip()
        if path in ("", "/"):
            endpoint = "/api/folders"
        else:
            if not path.startswith("/"):
                path = "/" + path
            endpoint = "/api/folders" + "/".join(
                urllib.parse.quote(seg) for seg in path.split("/")
            )
        data = await self._api_get(endpoint)
        labs = data.get("labs", []) if isinstance(data, dict) else []
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return {
            "folder": path,
            "labs": [
                {"name": lab.get("file"), "path": lab.get("path"), "modified": lab.get("mtime")}
                for lab in labs
            ],
            "subfolders": [
                f.get("path") for f in folders if f.get("name") not in ("", "..")
            ],
        }

    async def delete_lab(self, lab_path: str, remove_file: bool = False) -> Any:
        """Tear down a lab's running session (stop + wipe its nodes, unbind).

        On this PNETLab build the confirmed call is ``factory/destroy`` keyed by
        the running lab-session id (from ``/api/auth`` ``data.lab``), which clears
        the running instance.

        When ``remove_file`` is True, the ``.unl`` file is then also deleted from
        disk via :meth:`delete_lab_file` (``DELETE /api/labs {path}``). That works
        for labs at the workspace root or in a subfolder and is not blocked by
        other running labs.
        """
        await self._ensure_lab(lab_path)
        info = await self.get_session_info()
        lab_session = info.get("lab")
        if not lab_session:
            raise PNetLabClientError("No active lab session to destroy", code=400)
        result = await self._api_post(
            "/api/labs/session/factory/destroy", {"lab_session": lab_session}
        )
        self._current_lab = None
        if remove_file:
            file_result = await self.delete_lab_file(lab_path)
            return {"destroyed": result, "file_deleted": file_result}
        return result

    async def delete_lab_file(self, lab_path: str) -> Any:
        """Delete a lab's ``.unl`` file from disk.

        Uses ``DELETE /api/labs`` with a **JSON** body of ``{"path": <lab path>}``
        (path including the ``.unl`` suffix) — the call PNETLab's own file
        manager makes. Confirmed against a live 5.3.x box:

        * The path goes in the JSON **body**, not the URL. The legacy EVE-NG
          ``DELETE /api/labs/<path>`` (path-in-URL) form was removed (60038).
        * The ``.unl`` suffix is required — without it PNETLab returns
          "Lab File is not founded".
        * This is a per-lab delete: it works for labs at the workspace root **or**
          in a subfolder, and — unlike the file-manager's folder delete — it is
          **not** blocked by other running labs (no ``error_folder_running``).

        Works whether or not the lab is currently the bound session; callers that
        also want the running instance torn down should :meth:`delete_lab` (which
        runs ``factory/destroy`` first).
        """
        path = self._normalize_lab_path(lab_path)
        if self._current_lab == path:
            self._current_lab = None
        return await self._request("DELETE", "/api/labs", json={"path": path})

    async def download_lab(self, lab_path: str) -> tuple[str, bytes]:
        """Export a lab to a ``.zip`` and download it. Returns ``(filename, bytes)``.

        Two steps: ``POST /api/export {"0": <lab path>, "path": <parent folder>}``
        returns ``{"data": "/Exports/pnetlab_export-….zip"}``; then GET that path
        for the zip bytes.
        """
        path = self._normalize_lab_path(lab_path)
        idx = path.rfind("/")
        folder = path[:idx] or "/"
        data = await self._api_post("/api/export", {"0": path, "path": folder})
        zip_path = data if isinstance(data, str) else (
            data.get("data", "") if isinstance(data, dict) else ""
        )
        if not zip_path:
            raise PNetLabClientError("Export returned no zip path", detail=str(data)[:200])
        if not zip_path.startswith("/"):
            zip_path = "/" + zip_path
        resp = await self._client.get(zip_path)
        if resp.status_code >= 400:
            raise PNetLabClientError(
                f"Zip download failed (HTTP {resp.status_code})", code=resp.status_code
            )
        return zip_path.rsplit("/", 1)[-1], resp.content

    async def upload_lab(
        self, zip_bytes: bytes, folder: str = "/", filename: str = "import.zip"
    ) -> Any:
        """Import a lab from an exported ``.zip`` into ``folder``.

        ``POST /api/import`` multipart: the file part (any field name — PHP reads
        the first ``$_FILES`` entry) plus a form field ``path`` = destination
        folder (required, else "Import path is not set"). Returns "UNetLab file
        imported (80080)".
        """
        fld = folder.strip() or "/"
        if not fld.startswith("/"):
            fld = "/" + fld
        fld = fld.rstrip("/") or "/"
        return await self._request(
            "POST",
            "/api/import",
            files={"file": (filename, zip_bytes, "application/zip")},
            data={"path": fld},
        )

    async def create_folder(self, path: str, name: str) -> Any:
        """Create a workspace subfolder (``folders/add {path, name}``)."""
        return await self._api_post(
            "/api/folders/add", {"path": path or "/", "name": name}
        )

    async def delete_folder(self, folder_path: str) -> Any:
        """Delete a workspace folder and everything under it (``folders/delete {path}``).

        ``path`` must be the folder itself (not a lab file). Blocked with
        ``error_folder_running`` if any lab under it is running.
        """
        p = folder_path.strip()
        if not p.startswith("/"):
            p = "/" + p
        p = p.rstrip("/") or "/"
        return await self._api_post("/api/folders/delete", {"path": p})

    async def clone_lab(self, source_path: str, name: str) -> Any:
        """Clone a lab into the same folder under a new name.

        ``POST /api/labs {"source": <lab path>, "name": <new name>}`` — the call
        PNETLab's file manager makes (returns "Lab cloned (60036)"). ``name`` is
        required and is the clone's new (extension-less) name.
        """
        src = self._normalize_lab_path(source_path)
        return await self._request("POST", "/api/labs", json={"source": src, "name": name})

    async def move_lab(self, lab_path: str, folder: str) -> Any:
        """Move a lab into another workspace folder.

        ``POST /api/labs/move {"path": <lab path>, "new_path": <dest folder>}`` —
        ``new_path`` is the destination *folder* (not a full file path). The
        folder must already exist (see :meth:`create_folder`).
        """
        src = self._normalize_lab_path(lab_path)
        dst = folder.strip()
        if not dst.startswith("/"):
            dst = "/" + dst
        dst = dst.rstrip("/") or "/"
        if self._current_lab == src:
            self._current_lab = None
        return await self._request(
            "POST", "/api/labs/move", json={"path": src, "new_path": dst}
        )

    async def rename_lab(self, lab_path: str, new_name: str) -> Any:
        """Rename a lab (changes its ``.unl`` filename).

        ``POST /api/labs/edit {"path": <lab path>, "data": {"name": <new name>}}``
        — the new name is nested under ``data``. PNETLab sanitizes it into the new
        filename (special characters are stripped).
        """
        src = self._normalize_lab_path(lab_path)
        if self._current_lab == src:
            self._current_lab = None
        return await self._request(
            "POST", "/api/labs/edit", json={"path": src, "data": {"name": new_name}}
        )

    async def stop_lab(self, lab_path: str) -> Any:
        """Fully stop a running lab so it can be deleted.

        A lab blocks deletion (``error_lab_running``) while it has any open pod,
        even with 0 running nodes. This finds every running session for the lab
        (via :meth:`list_running_labs`), stops its nodes
        (``factory/stopNodes``), and destroys the pod (``factory/destroy``) —
        clearing the running flag across all sessions/users. No-op if not running.
        """
        path = self._normalize_lab_path(lab_path)
        running = await self.list_running_labs()
        sessions = [r for r in running if r.get("lab_path") == path]
        stopped: list[Any] = []
        for s in sessions:
            sid = s.get("session_id")
            with contextlib.suppress(PNetLabClientError):
                await self._api_post(
                    "/api/labs/session/factory/stopNodes", {"lab_session": sid}
                )
            with contextlib.suppress(PNetLabClientError):
                await self._api_post(
                    "/api/labs/session/factory/destroy", {"lab_session": sid}
                )
            stopped.append(sid)
        self._current_lab = None
        return {"lab_path": path, "stopped_sessions": stopped}
