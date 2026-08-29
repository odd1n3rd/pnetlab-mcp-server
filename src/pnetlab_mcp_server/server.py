"""MCP server exposing PNETLab network-lab operations as tools.

A drop-in-compatible fork of ``eveng-mcp-server``: same tool names and shapes,
but the client talks to PNETLab's session-bound API (see :mod:`.client`).

Environment variables:

    PNETLAB_HOST        Base URL of the PNETLab server (default ``https://pnetlab.example``)
    PNETLAB_USERNAME    Local (offline) username (default ``admin``)
    PNETLAB_PASSWORD    Local (offline) password (default ``pnet``)
    PNETLAB_VERIFY_SSL  ``true``/``false`` — verify TLS cert (default ``true``)
    PNETLAB_HTML_CONSOLE ``1`` HTML5 console, ``0`` native (default ``1``)
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from mcp.server.fastmcp import FastMCP, Image

from .client import PNetLabClient, PNetLabClientError, iol_interface_index
from .models import AddNodeInput

logger = logging.getLogger(__name__)

mcp = FastMCP(
    "pnetlab-mcp-server",
    instructions=(
        "MCP server for programmatic control of a PNETLab network-emulation "
        "server.  Create, wire, configure, and run virtual network topologies. "
        "PNETLab is session-bound: tools take a lab_path and the server opens "
        "that lab automatically before operating on it."
    ),
)

_client: PNetLabClient | None = None


def _get_client() -> PNetLabClient:
    global _client
    if _client is None:
        _client = PNetLabClient(
            base_url=os.environ.get("PNETLAB_HOST", "https://pnetlab.example"),
            username=os.environ.get("PNETLAB_USERNAME", "admin"),
            password=os.environ.get("PNETLAB_PASSWORD", "pnet"),
            verify_ssl=os.environ.get("PNETLAB_VERIFY_SSL", "true").lower() != "false",
            html_console=int(os.environ.get("PNETLAB_HTML_CONSOLE", "1")),
        )
    return _client


def _fmt(data: Any) -> str:
    if isinstance(data, str):
        return data
    return json.dumps(data, indent=2, default=str)


# --- Lab management --------------------------------------------------------


@mcp.tool(
    name="list_labs",
    description=(
        "List labs and subfolders in a workspace folder (default '/'). Returns "
        "each lab's name, full path (use with open_lab/get_lab), and last-modified "
        "time. Pass a folder path to list a subfolder."
    ),
)
async def list_labs(folder: str = "/") -> str:
    client = _get_client()
    try:
        return _fmt(await client.list_labs(folder)) or "No labs found."
    except PNetLabClientError as exc:
        return f"Error listing labs: {exc}"


@mcp.tool(
    name="list_running_labs",
    description=(
        "List every currently-running lab session on the server (across all users): "
        "lab path, session id, pod, and running-node count. A lab shows here whenever "
        "it has an open pod — that's what blocks deleting its .unl ('error_lab_running')."
    ),
)
async def list_running_labs() -> str:
    client = _get_client()
    try:
        rows = await client.list_running_labs()
        return _fmt(rows) if rows else "No labs are currently running."
    except PNetLabClientError as exc:
        return f"Error listing running labs: {exc}"


@mcp.tool(
    name="get_lab",
    description=(
        "Get a lab's full topology: metadata, all nodes (with status and the "
        "interface index->name map you need for connect_nodes), and networks."
    ),
)
async def get_lab(lab_path: str) -> str:
    client = _get_client()
    try:
        result = {
            "lab": await client.get_lab(lab_path),
            "nodes": await client.list_nodes(lab_path),
            "networks": await client.list_networks(lab_path),
        }
        return _fmt(result)
    except PNetLabClientError as exc:
        return f"Error getting lab: {exc}"


@mcp.tool(
    name="create_lab",
    description="Create a new lab and open it as the active session lab.",
)
async def create_lab(
    name: str,
    description: str = "",
    path: str = "/",
    author: str = "",
    version: str = "1",
    body: str = "",
) -> str:
    client = _get_client()
    try:
        result = await client.create_lab(
            name=name, path=path, description=description,
            version=version, author=author, body=body,
        )
        return f"Lab '{name}' created and opened.\n{_fmt(result)}"
    except PNetLabClientError as exc:
        return f"Error creating lab: {exc}"


@mcp.tool(
    name="open_lab",
    description=(
        "Bind an existing lab to the session so subsequent tools operate on it. "
        "Usually unnecessary — every tool auto-opens its lab_path — but useful to "
        "switch the active lab explicitly."
    ),
)
async def open_lab(lab_path: str) -> str:
    client = _get_client()
    try:
        return f"Opened '{lab_path}'.\n{_fmt(await client.open_lab(lab_path))}"
    except PNetLabClientError as exc:
        return f"Error opening lab: {exc}"


@mcp.tool(
    name="delete_lab",
    description=(
        "Tear down a lab's running session — stops and wipes its nodes and "
        "unbinds it (PNETLab factory/destroy). By default the .unl file is KEPT "
        "on disk. Pass delete_file=true to ALSO permanently delete the .unl file "
        "from disk (irreversible). Works for labs at the workspace root or in a "
        "subfolder, and is not blocked by other running labs."
    ),
)
async def delete_lab(lab_path: str, delete_file: bool = False) -> str:
    client = _get_client()
    try:
        result = await client.delete_lab(lab_path, remove_file=delete_file)
        what = (
            "deleted (session + .unl file removed)"
            if delete_file else "session destroyed (.unl kept)"
        )
        return f"Lab '{lab_path}' {what}.\n{_fmt(result)}"
    except PNetLabClientError as exc:
        return f"Error deleting lab: {exc}"


# --- Images / templates ----------------------------------------------------


@mcp.tool(
    name="list_images",
    description="List installed node templates/images (missing/uninstalled ones filtered out).",
)
async def list_images() -> str:
    client = _get_client()
    try:
        return _fmt(await client.list_node_templates()) or "No templates found."
    except PNetLabClientError as exc:
        return f"Error listing images: {exc}"


# --- Node management -------------------------------------------------------


@mcp.tool(
    name="add_node",
    description=(
        "Add a node to a lab. Common templates: 'vpcs' (type vpcs), "
        "'i86bi_linux_l3' Cisco IOL router / 'i86bi_linux_l2' IOL switch (type iol), "
        "'c3725' etc. (type dynamips). Use list_images for what's installed. "
        "Nodes are created with startup-config ENABLED so push_config loads on boot. "
        "Note: VPCS ignores startup-config — set its IP on the live console."
    ),
)
async def add_node(
    lab_path: str,
    template: str,
    name: str = "",
    node_type: str = "iol",
    ram: int = 1024,
    cpu: int = 1,
    ethernet: int = 1,
    serial: int = 0,
    image: str = "",
    icon: str = "Router.png",
    console: str = "telnet",
    left: int = 100,
    top: int = 200,
    config: str = "1",
    delay: int = 0,
) -> str:
    client = _get_client()
    node_input = AddNodeInput(
        lab_path=lab_path, template=template, name=name, node_type=node_type,
        ram=ram, cpu=cpu, ethernet=ethernet, serial=serial, image=image,
        icon=icon, console=console, left=left, top=top, config=config, delay=delay,
    )
    try:
        return f"Node added.\n{_fmt(await client.add_node(lab_path, node_input))}"
    except PNetLabClientError as exc:
        return f"Error adding node: {exc}"


@mcp.tool(
    name="rename_node",
    description=(
        "Rename a node's display name. Safe to call even after the node has "
        "links wired up — unlike a naive nodes/edit call, this sends ONLY the "
        "id and new name (verified against PNETLab's own server source: a "
        "field absent from the edit payload is left untouched server-side, and "
        "the only field that can drop interface bindings — ethernet — is never "
        "included). Use find_node or get_lab to look up the node_id first."
    ),
)
async def rename_node(lab_path: str, node_id: int, name: str) -> str:
    client = _get_client()
    try:
        res = await client.rename_node(lab_path, node_id, name)
        return f"Node {node_id} renamed to '{name}'.\n{_fmt(res)}"
    except PNetLabClientError as exc:
        return f"Error renaming node {node_id}: {exc}"


@mcp.tool(
    name="start_node",
    description=(
        "Start a single node in a lab. Pass wait=True to block until the node "
        "reports status 'running' (up to timeout seconds, default 60) instead of "
        "returning as soon as the start is accepted — use this instead of a "
        "guessed sleep before console/GUI tools need the node up."
    ),
)
async def start_node(
    lab_path: str,
    node_id: int,
    wait: bool = False,
    timeout: float = 60.0,
) -> str:
    client = _get_client()
    try:
        res = await client.start_node(lab_path, node_id, wait=wait, timeout=timeout)
        return f"Node {node_id} started.\n{_fmt(res)}"
    except PNetLabClientError as exc:
        return f"Error starting node {node_id}: {exc}"


@mcp.tool(name="stop_node", description="Stop a single node in a lab.")
async def stop_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    try:
        return f"Node {node_id} stopped.\n{_fmt(await client.stop_node(lab_path, node_id))}"
    except PNetLabClientError as exc:
        return f"Error stopping node {node_id}: {exc}"


@mcp.tool(
    name="start_all",
    description=(
        "Start all nodes in a lab. Pass wait=True to block until every started "
        "node reports 'running' (up to timeout seconds, default 90) — the result "
        "then splits nodes into 'running' vs 'still_starting' instead of just "
        "acknowledging the start requests."
    ),
)
async def start_all(lab_path: str, wait: bool = False, timeout: float = 90.0) -> str:
    client = _get_client()
    try:
        res = await client.start_all_nodes(lab_path, wait=wait, timeout=timeout)
        return f"Starting all nodes.\n{_fmt(res)}"
    except PNetLabClientError as exc:
        return f"Error starting all nodes: {exc}"


@mcp.tool(name="stop_all", description="Stop all nodes in a lab.")
async def stop_all(lab_path: str) -> str:
    client = _get_client()
    try:
        return f"Stopping all nodes.\n{_fmt(await client.stop_all_nodes(lab_path))}"
    except PNetLabClientError as exc:
        return f"Error stopping all nodes: {exc}"


@mcp.tool(
    name="delete_node",
    description=(
        "Delete a single node from a lab (and its links). Prefer deleting a node "
        "BEFORE re-wiring its neighbors — on PNETLab, editing links after the fact "
        "can drop interface bindings. Use get_lab to find the node_id."
    ),
)
async def delete_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    try:
        return f"Node {node_id} deleted.\n{_fmt(await client.delete_node(lab_path, node_id))}"
    except PNetLabClientError as exc:
        return f"Error deleting node {node_id}: {exc}"


@mcp.tool(
    name="wipe_node",
    description=(
        "Wipe a node — clear its NVRAM/runtime state so it reboots fresh from the "
        "stored startup-config (PNETLab 'Wipe'). Use to factory-reset a device or "
        "force a pushed config to reload. Also frees a stuck console line."
    ),
)
async def wipe_node(lab_path: str, node_id: int) -> str:
    client = _get_client()
    try:
        return f"Node {node_id} wiped.\n{_fmt(await client.wipe_node(lab_path, node_id))}"
    except PNetLabClientError as exc:
        return f"Error wiping node {node_id}: {exc}"


@mcp.tool(
    name="get_node_status",
    description=(
        "Get a node's status (0=stopped,1=building,2=running), console URL, and interfaces."
    ),
)
async def get_node_status(lab_path: str, node_id: int) -> str:
    client = _get_client()
    try:
        node = await client.get_node_status(lab_path, node_id)
        status_map = {0: "stopped", 1: "building", 2: "running"}
        if isinstance(node, dict):
            node["status_text"] = status_map.get(int(node.get("status", 0)), "unknown")
        return _fmt(node)
    except PNetLabClientError as exc:
        return f"Error getting node status: {exc}"


@mcp.tool(
    name="find_node",
    description=(
        "Find a node's id by display name, without parsing full get_lab output. "
        "Case-insensitive substring match by default; pass exact=True for a "
        "full-name match. Names aren't unique in PNETLab, so this can return "
        "multiple matches — check the count before assuming there's only one."
    ),
)
async def find_node(lab_path: str, name: str, exact: bool = False) -> str:
    client = _get_client()
    try:
        matches = await client.find_node(lab_path, name, exact=exact)
        if not matches:
            return f"No node matching '{name}' found."
        return _fmt(matches)
    except PNetLabClientError as exc:
        return f"Error finding node: {exc}"


# --- Configuration ---------------------------------------------------------


@mcp.tool(
    name="push_config",
    description=(
        "Push a startup-config to a node (stored; loads on next boot). "
        "For IOL L2 switches, include 'vtp mode transparent' before 'vlan N' or "
        "the VLAN won't persist. VPCS nodes ignore startup-config — configure "
        "their IP on the live console instead."
    ),
)
async def push_config(lab_path: str, node_id: int, config: str) -> str:
    client = _get_client()
    try:
        await client.push_node_config(lab_path, node_id, config)
        return f"Configuration pushed to node {node_id}."
    except PNetLabClientError as exc:
        return f"Error pushing config to node {node_id}: {exc}"


@mcp.tool(name="get_node_config", description="Get a node's current startup-config text.")
async def get_node_config(lab_path: str, node_id: int) -> str:
    client = _get_client()
    try:
        cfg = await client.get_node_config(lab_path, node_id)
        return cfg or f"Node {node_id} has no startup configuration."
    except PNetLabClientError as exc:
        return f"Error getting config for node {node_id}: {exc}"


@mcp.tool(
    name="export_config",
    description=(
        "Save a RUNNING node's live running-config into its stored startup-config "
        "(PNETLab 'Export CFG'), so changes made on the device (write mem) survive "
        "a wipe/reopen. The node must be running. Pass node_id=0 to export ALL "
        "running nodes at once. Also refreshes what get_node_config returns."
    ),
)
async def export_config(lab_path: str, node_id: int = 0) -> str:
    client = _get_client()
    try:
        if node_id == 0:
            return f"Exported all running nodes.\n{_fmt(await client.export_all_configs(lab_path))}"
        await client.export_node_config(lab_path, node_id)
        return f"Node {node_id}: running-config exported to startup-config."
    except PNetLabClientError as exc:
        return f"Error exporting config: {exc}"


# --- Connectivity ----------------------------------------------------------


@mcp.tool(
    name="send_console",
    description=(
        "Type commands on a node's LIVE console via the Guacamole tunnel — for "
        "what push_config CAN'T do: VPCS IPs, IOL dot1Q subinterface IPs (dropped "
        "from startup-config), live 'write mem', etc. Node must be running. Pass "
        "commands as a list of lines (each sent + Enter); for IOS include 'enable' "
        "and 'configure terminal' as needed, e.g. ['enable','configure terminal',"
        "'interface e0/0.10','ip address 10.1.10.1 255.255.255.0','end','write memory']. "
        "For VPCS: ['ip 10.1.10.10/24 10.1.10.1','save']. This is write-only (no "
        "output is read back) — verify with export_config/get_node_config. Close any "
        "open browser console tab for the node first (one connection allowed). "
        "On a GUI console (Windows/Linux desktop), pass press_enter=False to avoid "
        "submitting a form prematurely — e.g. a login screen: use one line like "
        "'myuser\\tmypassword' (the embedded \\t moves focus to the next field) "
        "instead of Enter-per-field, then a separate mouse_click or a final call "
        "with press_enter=True (the default) to actually submit."
    ),
)
async def send_console(
    lab_path: str, node_id: int, commands: list[str], press_enter: bool = True
) -> str:
    client = _get_client()
    try:
        res = await client.send_console(lab_path, node_id, commands, press_enter=press_enter)
        return (
            f"Sent {res['lines_sent']} line(s) to node {node_id} console. "
            f"Verify with export_config/get_node_config."
        )
    except Exception as exc:
        return f"Error sending to console: {exc}"


@mcp.tool(
    name="read_console",
    description=(
        "Read a node's LIVE console as a screenshot (the read side send_console "
        "lacks). Returns a PNG image of the current terminal for you to read. "
        "Optionally pass 'commands' (list of lines) to type first, then it captures "
        "the output — do type+read in ONE call to avoid console contention. Node "
        "must be running; close any open browser console tab for it. Great for "
        "verifying 'show' commands, ping results, and boot state. Screenshots are "
        "800x600 by default — cheap for routine checks. Pass hi_res=true for a "
        "shot you're actually keeping (a report figure, fine print you need to "
        "zoom into): full 1024x768, same call otherwise. Don't default to "
        "hi_res for every call — that defeats the point."
    ),
)
async def read_console(
    lab_path: str, node_id: int, commands: list[str] | None = None, hi_res: bool = False
):
    client = _get_client()
    try:
        png = await client.read_console(lab_path, node_id, commands or [], hi_res=hi_res)
        return Image(data=png, format="png")
    except Exception as exc:
        return f"Error reading console: {exc}"


@mcp.tool(
    name="mouse_click",
    description=(
        "Move the mouse and optionally click/scroll on a node's LIVE console via "
        "the Guacamole tunnel — for GUI nodes (Windows/Linux desktops) where "
        "send_console's keyboard-only input can't reach a button or icon. "
        "Coordinates are pixels in the console's 800x600 screenshot — call "
        "read_console first to get a screenshot and find where to click. For a "
        "multi-step form (click field, type, click Save, ...), prefer gui_batch "
        "instead — one screenshot for the whole sequence instead of one per step. "
        "button is 'left'/'middle'/'right' (pass None/'' to just move the cursor "
        "without clicking); clicks=2 for a double-click. scroll is wheel notches: "
        "positive scrolls up, negative scrolls down. Node must be running; close "
        "any open browser console tab for it first (one connection allowed). "
        "By default (capture=True) this captures the resulting screen in the SAME "
        "tunnel session and returns it as a PNG — act and verify in one call, no "
        "separate read_console needed. Pass capture=False for a faster, ack-only "
        "call when you don't need to see the result. That capture is 800x600 by "
        "default; pass hi_res=true for the one you're keeping (report figure) — "
        "full 1024x768, click coordinates unaffected either way."
    ),
)
async def mouse_click(
    lab_path: str,
    node_id: int,
    x: int,
    y: int,
    button: str | None = "left",
    clicks: int = 1,
    scroll: int = 0,
    capture: bool = True,
    hi_res: bool = False,
):
    client = _get_client()
    try:
        res, png = await client.send_mouse(
            lab_path, node_id, x, y, button=button, clicks=clicks, scroll=scroll,
            capture=capture, hi_res=hi_res,
        )
        if png is not None:
            return Image(data=png, format="png")
        return f"Mouse action sent to node {node_id} at ({x},{y}).\n{_fmt(res)}"
    except Exception as exc:
        return f"Error sending mouse action: {exc}"


@mcp.tool(
    name="gui_batch",
    description=(
        "Run a sequence of click/type/scroll/wait steps on a node's LIVE console "
        "in ONE tunnel session, returning a SINGLE screenshot at the end — for "
        "filling a multi-field GUI form (e.g. pfSense's Web GUI in a Kali "
        "browser) without paying for a screenshot after every field. Steps: "
        "{\"click\": {\"x\",\"y\",\"button\"?,\"clicks\"?}}, "
        "{\"type\": {\"commands\": [...], \"press_enter\"?}} (same rules as "
        "send_console — \\t moves focus, \\b backspaces, press_enter defaults "
        "true), {\"scroll\": {\"x\",\"y\",\"amount\"}} (+up/-down), or "
        "{\"wait_ms\": N}. Coordinates are the same 800x600 space as "
        "read_console/mouse_click. Example — click a field, clear it, type, tab "
        "to the next, save: [{\"click\":{\"x\":400,\"y\":300}}, "
        "{\"type\":{\"commands\":[\"\\b\\b\\b\\b\\bnew-value\\tnext-value\"], "
        "\"press_enter\":false}}, {\"click\":{\"x\":600,\"y\":500}}]. "
        "If a step fails, remaining steps are skipped but you still get a "
        "screenshot of the failure state plus which step number failed. For a "
        "single click or type where you need to see the result before deciding "
        "the next action, use mouse_click/send_console/read_console instead — "
        "gui_batch trades that mid-sequence visibility for fewer round trips. "
        "The final screenshot is 800x600 by default; pass hi_res=true when this "
        "batch's last step leaves the state you actually want to keep (e.g. a "
        "completed form for a report) — full 1024x768, no other change."
    ),
)
async def gui_batch(
    lab_path: str, node_id: int, steps: list[dict[str, Any]], hi_res: bool = False
):
    client = _get_client()
    try:
        info, png = await client.run_gui_batch(lab_path, node_id, steps, hi_res=hi_res)
        if info.get("error"):
            return [
                f"gui_batch stopped at step {info['failed_step']}/{info['steps_total']}: "
                f"{info['error']}",
                Image(data=png, format="png"),
            ]
        return Image(data=png, format="png")
    except Exception as exc:
        return f"Error running gui_batch: {exc}"


@mcp.tool(
    name="wait_console_stable",
    description=(
        "Poll a node's LIVE console until its picture stops changing, WITHOUT "
        "returning an image — for when you only need to know 'did my last "
        "action finish rendering / did anything happen', not what it looks "
        "like. Costs no screenshot tokens at all. Returns {\"stable\": bool, "
        "\"waited_s\": float}; stable=False on timeout means it was still "
        "actively redrawing — follow up with read_console/mouse_click to "
        "actually look. Good after a click that triggers a page load or a "
        "slow-drawing dialog, before deciding whether to capture a screenshot."
    ),
)
async def wait_console_stable(lab_path: str, node_id: int, timeout: float = 3.0) -> str:
    client = _get_client()
    try:
        res = await client.wait_console_stable(lab_path, node_id, timeout=timeout)
        return _fmt(res)
    except Exception as exc:
        return f"Error waiting for console: {exc}"


@mcp.tool(
    name="connect_nodes",
    description=(
        "Create a point-to-point link between two node interfaces. "
        "Interfaces may be given as an index or an interface name. "
        "IMPORTANT: IOL interfaces are indexed 0/16/32/48 (e0/0=0, e0/1=16, "
        "e0/2=32, e0/3=48); VPCS uses 0. You can pass 'e0/1' and it is converted "
        "automatically. Use get_lab to see each node's interface map. "
        "Do NOT connect nodes after editing them — wire the topology, then start."
    ),
)
async def connect_nodes(
    lab_path: str,
    node1_id: int,
    node1_interface: str,
    node2_id: int,
    node2_interface: str,
    network_name: str = "",
    network_type: str = "bridge",
) -> str:
    client = _get_client()
    try:
        if1 = iol_interface_index(node1_interface)
        if2 = iol_interface_index(node2_interface)
        await client.connect_p2p(lab_path, node1_id, if1, node2_id, if2)
        return (
            f"Connected node {node1_id} (if {node1_interface}->{if1}) to "
            f"node {node2_id} (if {node2_interface}->{if2})."
        )
    except (PNetLabClientError, ValueError) as exc:
        return f"Error connecting nodes: {exc}"


@mcp.tool(
    name="disconnect_nodes",
    description=(
        "Remove the link on a node's interface (deletes the underlying network). "
        "For a point-to-point link this disconnects BOTH ends, so you only pass one "
        "side. Interface may be an index or an 'e0/1'-style name (IOL 0/16/32/48). "
        "Use get_lab to see which interfaces are connected."
    ),
)
async def disconnect_nodes(lab_path: str, node_id: int, node_interface: str) -> str:
    client = _get_client()
    try:
        idx = iol_interface_index(node_interface)
        await client.disconnect(lab_path, node_id, idx)
        return f"Disconnected node {node_id} interface {node_interface} (->{idx})."
    except (PNetLabClientError, ValueError) as exc:
        return f"Error disconnecting: {exc}"


# --- Templates / folders ---------------------------------------------------


@mcp.tool(
    name="get_template_options",
    description=(
        "Get a node template's add-node option schema — the valid/default fields "
        "for that image (e.g. ram, ethernet count, image filename, nvram). Use "
        "before add_node to pick correct parameters. Get template keys from list_images."
    ),
)
async def get_template_options(template: str) -> str:
    client = _get_client()
    try:
        return _fmt(await client.get_template(template)) or f"No options for '{template}'."
    except PNetLabClientError as exc:
        return f"Error getting template options: {exc}"


@mcp.tool(
    name="create_folder",
    description="Create a workspace subfolder for organizing labs. path='/' for the root.",
)
async def create_folder(name: str, path: str = "/") -> str:
    client = _get_client()
    try:
        result = await client.create_folder(path, name)
        return f"Folder '{name}' created in '{path}'.\n{_fmt(result)}"
    except PNetLabClientError as exc:
        return f"Error creating folder: {exc}"


@mcp.tool(
    name="delete_folder",
    description=(
        "Delete a workspace folder AND everything inside it (irreversible). "
        "Blocked with 'error_folder_running' if any lab under it is running."
    ),
)
async def delete_folder(folder_path: str) -> str:
    client = _get_client()
    try:
        return f"Folder '{folder_path}' deleted.\n{_fmt(await client.delete_folder(folder_path))}"
    except PNetLabClientError as exc:
        return f"Error deleting folder: {exc}"


@mcp.tool(
    name="download_lab",
    description=(
        "Export a lab to a .zip backup and save it to a local file. Pass save_path "
        "as a file or directory (defaults to the current directory). Returns the "
        "saved path. Round-trips with upload_lab."
    ),
)
async def download_lab(lab_path: str, save_path: str = "") -> str:
    client = _get_client()
    try:
        filename, content = await client.download_lab(lab_path)
        target = save_path or os.path.join(os.getcwd(), filename)
        if save_path and os.path.isdir(save_path):
            target = os.path.join(save_path, filename)
        with open(target, "wb") as fh:
            fh.write(content)
        return f"Lab '{lab_path}' exported to {target} ({len(content)} bytes)."
    except (PNetLabClientError, OSError) as exc:
        return f"Error downloading lab: {exc}"


@mcp.tool(
    name="upload_lab",
    description=(
        "Import a lab from a local .zip (previously produced by download_lab) into "
        "a workspace folder. Pass the local zip path and the destination folder "
        "(default '/'). The folder must already exist."
    ),
)
async def upload_lab(zip_file_path: str, folder: str = "/") -> str:
    client = _get_client()
    try:
        with open(zip_file_path, "rb") as fh:
            content = fh.read()
        name = os.path.basename(zip_file_path)
        result = await client.upload_lab(content, folder, name)
        return f"Imported '{name}' into '{folder}'.\n{_fmt(result)}"
    except (PNetLabClientError, OSError) as exc:
        return f"Error uploading lab: {exc}"


@mcp.tool(
    name="clone_lab",
    description=(
        "Clone an existing lab into the same folder under a new name (copies the "
        "whole topology + configs). Great for templating — duplicate a base lab N "
        "times. 'name' is the clone's new name (no .unl needed)."
    ),
)
async def clone_lab(source_lab_path: str, name: str) -> str:
    client = _get_client()
    try:
        return f"Lab cloned to '{name}'.\n{_fmt(await client.clone_lab(source_lab_path, name))}"
    except PNetLabClientError as exc:
        return f"Error cloning lab: {exc}"


@mcp.tool(
    name="move_lab",
    description=(
        "Move a lab into another workspace folder. The destination folder must "
        "already exist (use create_folder first). Pass folder='/' for the root."
    ),
)
async def move_lab(lab_path: str, folder: str) -> str:
    client = _get_client()
    try:
        return f"Lab moved to '{folder}'.\n{_fmt(await client.move_lab(lab_path, folder))}"
    except PNetLabClientError as exc:
        return f"Error moving lab: {exc}"


@mcp.tool(
    name="rename_lab",
    description=(
        "Rename a lab (changes its .unl filename). PNETLab sanitizes the new name "
        "(special characters are stripped). Pass the new name without .unl."
    ),
)
async def rename_lab(lab_path: str, new_name: str) -> str:
    client = _get_client()
    try:
        return f"Lab renamed to '{new_name}'.\n{_fmt(await client.rename_lab(lab_path, new_name))}"
    except PNetLabClientError as exc:
        return f"Error renaming lab: {exc}"


@mcp.tool(
    name="stop_lab",
    description=(
        "Fully stop a running lab across ALL its open sessions/pods (stops nodes "
        "and destroys the pods). Use this to clear 'error_lab_running' before "
        "deleting a lab that's still open — including one running under another "
        "user's session. Find running labs with list_running_labs."
    ),
)
async def stop_lab(lab_path: str) -> str:
    client = _get_client()
    try:
        return f"Stopped lab '{lab_path}'.\n{_fmt(await client.stop_lab(lab_path))}"
    except PNetLabClientError as exc:
        return f"Error stopping lab: {exc}"
