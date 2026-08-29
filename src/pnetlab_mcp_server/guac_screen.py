"""Minimal Guacamole-protocol screen compositor.

PNETLab's live console is a Guacamole terminal: guacd renders the telnet
terminal to a display and streams drawing instructions over the WebSocket
tunnel.  There is no text on the wire — characters are drawn as PNG tiles.  To
*read* the console we therefore reconstruct the framebuffer from the draw
instructions and emit a PNG screenshot (which a vision model can read).

Only the handful of opcodes a terminal actually uses are implemented:
``size``, ``rect`` + ``cfill`` (fills), ``img`` + ``blob`` + ``end`` (draw a PNG
at a point), ``copy`` (blit/scroll), and ``dispose``.  Everything else
(``cursor``, ``move``, ``argv``, ``name``, ``sync`` …) is ignored.

The Guacamole wire format is ``LENGTH.VALUE`` elements joined by ``,`` and
terminated by ``;`` — length-prefixed so values may contain commas/semicolons.
"""

from __future__ import annotations

import base64
import io
from collections.abc import Iterator

try:
    from PIL import Image
except ImportError:  # pragma: no cover - surfaced by the tool with a clear message
    Image = None  # type: ignore


def parse_instructions(buf: str) -> tuple[list[list[str]], str]:
    """Parse complete Guacamole instructions from ``buf``.

    Returns ``(instructions, leftover)`` where each instruction is a list of its
    string elements and ``leftover`` is the incomplete tail to prepend next time.
    """
    out: list[list[str]] = []
    i, n = 0, len(buf)
    while i < n:
        start = i
        elements: list[str] = []
        ok = True
        while True:
            dot = buf.find(".", i)
            if dot == -1:
                ok = False
                break
            try:
                length = int(buf[i:dot])
            except ValueError:
                ok = False
                break
            vstart = dot + 1
            vend = vstart + length
            if vend >= n + 1 and vend > n:
                ok = False
                break
            value = buf[vstart:vend]
            elements.append(value)
            sep = buf[vend] if vend < n else ""
            if sep == ";":
                out.append(elements)
                i = vend + 1
                break
            elif sep == ",":
                i = vend + 1
                continue
            else:
                ok = False
                break
        if not ok:
            return out, buf[start:]
    return out, ""


class GuacScreen:
    """Reconstructs the terminal framebuffer from Guacamole draw instructions."""

    def __init__(self, width: int = 1024, height: int = 768) -> None:
        if Image is None:
            raise RuntimeError(
                "Pillow is required for read_console. Install with 'pip install pillow'."
            )
        self.default_size = (width, height)
        # layer 0 = visible screen (black, opaque); negatives/positives = buffers
        self._layers: dict[int, Image.Image] = {
            0: Image.new("RGBA", (width, height), (0, 0, 0, 255))
        }
        self._streams: dict[int, dict] = {}
        self._rects: dict[int, tuple[int, int, int, int]] = {}
        # layer -> (parent, x, y, z) from `move` — the display hierarchy. The
        # terminal draws glyphs onto a child layer that is composited onto
        # layer 0 for display; without this the screen looks blank.
        self._moves: dict[int, tuple[int, int, int, int]] = {}

    def _layer(self, lid: int) -> Image.Image:
        img = self._layers.get(lid)
        if img is None:
            img = Image.new("RGBA", self.default_size, (0, 0, 0, 0))
            self._layers[lid] = img
        return img

    def handle(self, instr: list[str]) -> None:
        if not instr:
            return
        op = instr[0]
        a = instr[1:]
        try:
            if op == "size" and len(a) >= 3:
                lid, w, h = int(a[0]), int(a[1]), int(a[2])
                if w > 0 and h > 0:
                    base = (0, 0, 0, 255) if lid == 0 else (0, 0, 0, 0)
                    new = Image.new("RGBA", (w, h), base)
                    old = self._layers.get(lid)
                    if old is not None:
                        new.paste(old, (0, 0))
                    self._layers[lid] = new
            elif op == "rect" and len(a) >= 5:
                lid, x, y, w, h = (int(v) for v in a[:5])
                self._rects[lid] = (x, y, w, h)
            elif op == "cfill" and len(a) >= 6:
                lid = int(a[1])
                r, g, b, al = (int(v) for v in a[2:6])
                rect = self._rects.get(lid)
                layer = self._layer(lid)
                if rect:
                    x, y, w, h = rect
                    patch = Image.new("RGBA", (max(w, 0), max(h, 0)), (r, g, b, al))
                    layer.alpha_composite(patch, (x, y))
            elif op == "img" and len(a) >= 6:
                # img,<stream>,<mask>,<layer>,<mime>,<x>,<y>
                sid = int(a[0])
                self._streams[sid] = {
                    "layer": int(a[2]),
                    "x": int(a[4]),
                    "y": int(a[5]),
                    "data": bytearray(),
                }
            elif op == "blob" and len(a) >= 2:
                sid = int(a[0])
                st = self._streams.get(sid)
                if st is not None:
                    st["data"] += base64.b64decode(a[1])
            elif op == "end" and len(a) >= 1:
                sid = int(a[0])
                st = self._streams.pop(sid, None)
                if st and st["data"]:
                    tile = Image.open(io.BytesIO(bytes(st["data"]))).convert("RGBA")
                    self._layer(st["layer"]).alpha_composite(tile, (st["x"], st["y"]))
            elif op == "copy" and len(a) >= 9:
                # copy,<src>,<sx>,<sy>,<w>,<h>,<mask>,<dst>,<dx>,<dy>
                src, sx, sy, w, h = (int(v) for v in a[:5])
                dst, dx, dy = int(a[6]), int(a[7]), int(a[8])
                region = self._layer(src).crop((sx, sy, sx + w, sy + h))
                self._layer(dst).alpha_composite(region, (dx, dy))
            elif op == "move" and len(a) >= 5:
                # move,<layer>,<parent>,<x>,<y>,<z>
                lid, parent, x, y, z = (int(v) for v in a[:5])
                self._moves[lid] = (parent, x, y, z)
            elif op == "dispose" and len(a) >= 1:
                lid = int(a[0])
                self._layers.pop(lid, None)
                self._moves.pop(lid, None)
        except Exception:
            # A single malformed/unsupported instruction must not abort the render.
            pass

    def _abs_pos(self, lid: int) -> tuple[int, int]:
        """Absolute (x, y) of a layer by walking its parent chain to the root."""
        x = y = 0
        seen: set[int] = set()
        cur = lid
        while cur in self._moves and cur not in seen and cur != 0:
            seen.add(cur)
            parent, mx, my, _z = self._moves[cur]
            x += mx
            y += my
            cur = parent
        return x, y

    def _compose(self) -> Image.Image:
        """Composite layer 0 with all its child layers, in z-order at position."""
        screen = self._layers[0].copy()
        children = [lid for lid in self._layers if lid > 0]

        def z_of(lid: int) -> int:
            return self._moves[lid][3] if lid in self._moves else 0

        for lid in sorted(children, key=lambda lid: (z_of(lid), lid)):
            ax, ay = self._abs_pos(lid)
            screen.alpha_composite(self._layers[lid], (ax, ay))
        return screen

    def snapshot(self, *, size: tuple[int, int] | None = None, grayscale: bool = False) -> Image.Image:
        """Return the composited screen flattened onto black, optionally resized/grayscaled.

        ``size`` resizes to an exact (w, h) — used both for the outgoing
        "logical resolution" screenshots (see client.py's coordinate
        scaling) and for cheap same-scale frame-to-frame comparisons in
        :meth:`PNetLabClient.wait_console_stable`. ``grayscale`` drops color
        for the latter case, where only "did pixels change" matters and RGB
        precision would just be wasted comparison work.
        """
        screen = self._compose()
        flat = Image.new("RGB", screen.size, (0, 0, 0))
        flat.paste(screen, (0, 0), screen)
        if size is not None and size != flat.size:
            flat = flat.resize(size, Image.BILINEAR)
        if grayscale:
            flat = flat.convert("L")
        return flat

    def png(self, *, size: tuple[int, int] | None = None) -> bytes:
        """Return the composited visible screen flattened onto black as PNG bytes."""
        buf = io.BytesIO()
        self.snapshot(size=size).save(buf, format="PNG")
        return buf.getvalue()


def instructions_from(chunks: Iterator[str]) -> Iterator[list[str]]:
    """Convenience: parse a sequence of raw WS text chunks into instructions."""
    leftover = ""
    for chunk in chunks:
        instrs, leftover = parse_instructions(leftover + chunk)
        yield from instrs
