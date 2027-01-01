#!/usr/bin/env python3
# Copyright 2025-2026 Chris Yang (yangwhale)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""讲课投屏：把书（单文件 HTML）里的一张图 / 一张表 / 一段动画弹到 CloseCrab App 上。

    lecture-show.py <html> --list            # 列出能投的元素：id、类型、所在节、标题
    lecture-show.py <html> <元素 id>          # 产出一段标签，原样贴进回复

元素 id：图和动画是 `<figure id="…">` 的 id（`fig-…` / `anim-…`）；表格没有 id 的按文档顺序叫 `tbl-1`、`tbl-2`…；
没 id 的 figure 叫 `figure-1`…（都以 `--list` 为准）。

产出（stdout，两行，原样贴进回复）：

    <send-file id="ls…" caption="图 3 · …">/home/…/.cache/closecrab/lecture-show/fig-at-cost.<hash>.png</send-file>
    <ui-card>{"template":"show","data":{"kind":"image","title":…,"src":"cc-file://ls…"}}</ui-card>

- 图：本机 playwright 自带的无头 Chromium（不碰桌面上的 Chrome）截这个 figure，2× 清晰度、白底、带图里的标题和加粗图注；
  页面里所有非 file:/data: 的请求一律拦掉 —— 截图过程不发任何网络请求。
- 表：解析成 columns ＋ rows（超过 12 行 × 6 列截断，note 里写明），不出文件，只有 `<ui-card>`。
- 动画：把内联的 base64 mp4 解出来。
- 产物只写到 `~/.cache/closecrab/lecture-show/`（0700）。推到 App 走 `<send-file>` 的私有通道（LiveKit 字节流），
  卡片用 `cc-file://<att id>` 引用同一份附件。**不生成任何 URL**。
- App 还不认 `cc-file://` 时：卡上那块是占位，但 `<send-file>` 照样把图 / 动画作为普通附件发进聊天，照样看得到。

stderr 打一行提示：卡片放在讲它的那段话之前（一张卡＝一节的开头），这一节开头口头带一句「我给你弹了张……」。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

OUT_DIR = os.path.expanduser("~/.cache/closecrab/lecture-show")
ROWS_MAX, COLS_MAX = 12, 6
CELL_MAX = 60
VIEW_W = 1000           # CSS px；×2 设备像素比


def _soup(path: str):  # noqa: ANN202
    from bs4 import BeautifulSoup, FeatureNotFound
    with open(path, encoding="utf-8") as f:
        raw = f.read()
    try:
        soup = BeautifulSoup(raw, "lxml")
    except FeatureNotFound:
        soup = BeautifulSoup(raw, "html.parser")
    for sup in soup.find_all("sup"):         # 2<sup>20</sup> → 2^20（引用角标 sup.ref 不动，图注里另外删掉）
        if "ref" not in (sup.get("class") or []):
            sup.insert(0, "^")
    return soup


def _txt(el) -> str:  # noqa: ANN001
    """元素文字：不在标签之间硬塞空格（中文里 `<b>` 两边会多出空格），只把连续空白并成一个。"""
    return " ".join(el.get_text("").split()) if el is not None else ""


def _clip(s: str, n: int) -> str:
    s = " ".join((s or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


_FIGNO_RE = re.compile(r"^\s*((?:图|表)\s*\d+[a-z]?)[\s　:：.、]*")


def _first_sentence(s: str) -> str:
    s = " ".join((s or "").split())
    m = re.search(r"^(.+?[。！？!?])", s)
    return (m.group(1) if m else s).strip()


#: 标题里的装饰角标（「为什么」「主线」这类徽章、节号小标签）：不是标题正文，拼进来就成了「为什么为什么要投机解码」
_HEAD_DECOR = "span.badge, span.tag, span.num, span.no, span.secno, span.kicker"


def _section(el) -> str:  # noqa: ANN001
    h = el.find_previous(["h2", "h3"])
    if h is None:
        return ""
    h = h.__copy__()
    for bad in h.select(_HEAD_DECOR):
        bad.decompose()
    return _clip(_txt(h), 40)


#: 引用编号：`[I462]` / `[P12]` / `[I462, I467]`（角标 `sup.ref` 在 `_txt` 之前就删；这条兜住写成正文的）
_REF_RE = re.compile(r"\[\s*[IP]\d+(?:\s*[,，、]\s*[IP]?\d+)*\s*\]")
TABLE_CAP_MAX = 60


def _last_sentence(s: str) -> str:
    """一段话里最后一句（表格前紧挨着的那句，常是「下表按一张算：」）；去掉句末冒号。"""
    s = " ".join((s or "").split())
    parts = [x.strip() for x in re.split(r"(?<=[。！？!?；;])", s) if x.strip()]
    last = parts[-1] if parts else ""
    return re.sub(r"[：:，,\s]+$", "", last)


def _drop_refs(s: str) -> str:
    s = _REF_RE.sub("", s or "")
    return re.sub(r"\s+([。！？!?；;，,：:])", r"\1", s)


def _table_caption(tbl) -> str:  # noqa: ANN001
    """表格的图注：有 `<caption>` 用它；没有就取表格前紧挨着的那一句短句。只要一句、≤ 60 字、不带引用编号。"""
    cap_el = tbl.find("caption")
    if cap_el is not None:
        cap_el = cap_el.__copy__()
        for bad in cap_el.select("sup.ref"):
            bad.decompose()
        cap = _first_sentence(_drop_refs(_txt(cap_el)))
    else:
        p = tbl.find_previous("p")
        if p is None:
            return ""
        p = p.__copy__()
        for bad in p.select("sup.ref, span.tag"):
            bad.decompose()
        cap = _last_sentence(_drop_refs(_txt(p)))
    return _clip(cap, TABLE_CAP_MAX)


def _short_section(sec: str) -> str:
    """「一、先算账：1M 时注意力贵在哪」→「一、先算账」（标题里用短的）。"""
    return re.split(r"[：:（(]", sec, maxsplit=1)[0].strip() or sec


def _fig_caption(fig) -> tuple[str, str]:  # noqa: ANN001
    """→ (图号或空, 图注第一句)。图注不含出处、补充说明（capmore / sub / 引用角标）。"""
    fc = fig.find("figcaption")
    if fc is None:
        return "", ""
    fc = fc.__copy__()
    for bad in fc.select("span.capmore, span.sub, sup, details"):
        bad.decompose()
    t = _txt(fc)
    no = ""
    m = _FIGNO_RE.match(t)
    if m:
        no, t = re.sub(r"\s+", " ", m.group(1)), t[m.end():]
    return no, _first_sentence(t)


def _elements(soup) -> list[dict]:  # noqa: ANN001
    """文档里所有可投元素，按出现顺序。"""
    out: list[dict] = []
    n_fig = n_tbl = 0
    for el in soup.find_all(["figure", "table"]):
        if el.name == "figure":
            n_fig += 1
            if el.find_parent("figure") is not None:
                continue
            fid = el.get("id") or f"figure-{n_fig}"
            vid = el.find("video")
            kind = "video" if vid is not None and str(vid.get("src") or "").startswith("data:video/") else "image"
            if vid is not None and kind == "image":
                src = vid.find("source")
                if src is not None and str(src.get("src") or "").startswith("data:video/"):
                    kind = "video"
            if kind == "image" and el.find(["svg", "img", "canvas"]) is None:
                continue
            no, cap = _fig_caption(el)
            out.append({"id": fid, "kind": kind, "el": el, "no": no, "caption": cap, "section": _section(el)})
        else:
            n_tbl += 1
            if el.find_parent("figure") is not None:
                continue
            tid = el.get("id") or f"tbl-{n_tbl}"
            cap = _table_caption(el)
            out.append({"id": tid, "kind": "table", "el": el, "no": f"表 {n_tbl}", "caption": cap,
                        "section": _section(el)})
    return out


def _title(e: dict) -> str:
    head = e["no"] or {"video": "动画", "image": "图", "table": "表"}[e["kind"]]
    sec = _short_section(e["section"])
    return _clip(f"{head} · {sec}" if sec else head, 40)


def _private_dir() -> str:
    os.makedirs(OUT_DIR, mode=0o700, exist_ok=True)
    os.chmod(OUT_DIR, 0o700)
    return OUT_DIR


def _att_id(data: bytes) -> str:
    return "ls" + hashlib.sha256(data).hexdigest()[:24]


def _write(name: str, ext: str, data: bytes) -> str:
    h = hashlib.sha256(data).hexdigest()[:10]
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", name)[:60] or "el"
    p = os.path.join(_private_dir(), f"{safe}.{h}.{ext}")
    if not os.path.exists(p):
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    return p


# ── 图：无头 Chromium 截一个 figure ──────────────────────────────────────────

_SHOT_CSS = """
html, body { background: #ffffff !important; }
figure .capmore, figure .sub, figure sup, figure details, figure .figsrc { display: none !important; }
"""


_ISOLATE_JS = """([sel, idx, w]) => {
    const f = sel ? document.querySelector(sel) : document.querySelectorAll('figure')[idx];
    if (!f) return null;
    const box = document.createElement('div');
    box.id = '__lshow';
    box.style.cssText = `width:${w}px;padding:20px;background:#fff;box-sizing:border-box`;
    const c = f.cloneNode(true);
    c.style.cssText += ';margin:0;width:auto;max-width:none;transform:none;position:static;background:#fff';
    box.appendChild(c);
    document.body.innerHTML = '';
    document.body.style.cssText = 'margin:0;padding:0;background:#fff';
    document.body.className = document.body.className;
    document.body.appendChild(box);
    const r = box.getBoundingClientRect();
    return {x: r.x, y: r.y, width: r.width, height: r.height};
}"""


def _find_chrome() -> str:
    for p in (
        os.environ.get("LECTURE_SHOW_CHROME", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        shutil.which("google-chrome") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    raise SystemExit("找不到 playwright 也找不到本机 Chrome，无法截 figure 图")


class _CDPClient:
    """仅靠标准库实现的本地回环 WebSocket 客户端，用于无 playwright 时的离线 CDP 截图。"""

    def __init__(self, port: int, ws_path: str, timeout: float = 30.0):
        self._sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        self._buf = bytearray()
        self._id = 0
        self._events: list[dict] = []
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {ws_path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode()
        self._sock.sendall(req)
        while b"\r\n\r\n" not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake closed")
            self._buf.extend(chunk)
        head, rest = self._buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise RuntimeError(f"CDP handshake failed: {head[:120]!r}")
        self._buf = bytearray(rest)

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise RuntimeError("CDP WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_msg(self) -> dict:
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._read_exact(2)
            fin, op = (b0 & 0x80) != 0, b0 & 0x0F
            masked, ln = (b1 & 0x80) != 0, b1 & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", self._read_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", self._read_exact(8))[0]
            mkey = self._read_exact(4) if masked else b""
            data = self._read_exact(ln)
            if masked:
                data = bytes(b ^ mkey[i & 3] for i, b in enumerate(data))
            if op == 0x8:
                raise RuntimeError("CDP WebSocket closed by peer")
            if op == 0x9:
                continue
            if op in (0x0, 0x1, 0x2):
                chunks.append(data)
                if fin:
                    return json.loads(b"".join(chunks).decode("utf-8"))

    def call(self, method: str, params: dict | None = None, session_id: str | None = None) -> dict:
        self._id += 1
        cid = self._id
        msg: dict = {"id": cid, "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._send_text(json.dumps(msg))
        while True:
            rec = self._recv_msg()
            if rec.get("id") == cid:
                if "error" in rec:
                    raise RuntimeError(f"CDP {method} failed: {rec['error']}")
                return rec.get("result") or {}
            self._events.append(rec)

    def wait_event(self, method: str, session_id: str, timeout: float = 30.0) -> None:
        for i, ev in enumerate(self._events):
            if ev.get("method") == method and ev.get("sessionId") == session_id:
                del self._events[i]
                return
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rec = self._recv_msg()
            if rec.get("method") == method and rec.get("sessionId") == session_id:
                return
            self._events.append(rec)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _shot_figure_cdp(html_path: str, fid: str, idx: int) -> bytes:
    """无 playwright 时直接调本机 Chrome 无头离线截图。"""
    chrome = _find_chrome()
    url = "file://" + os.path.abspath(html_path)
    tmpdir = tempfile.mkdtemp(prefix="lshow-", dir="/tmp")
    proc = None
    cdp = None
    try:
        env = os.environ.copy()
        env["TMPDIR"] = "/tmp"
        proc = subprocess.Popen(
            [
                chrome,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--remote-debugging-port=0",
                f"--user-data-dir={tmpdir}",
                "--host-resolver-rules=MAP * ~NOTFOUND",
                f"--window-size={VIEW_W},900",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        port_file = os.path.join(tmpdir, "DevToolsActivePort")
        for _ in range(100):
            if os.path.isfile(port_file) and os.path.getsize(port_file) > 0:
                break
            if proc.poll() is not None:
                raise RuntimeError(f"Chrome headless exited early: {proc.returncode}")
            time.sleep(0.1)
        with open(port_file, encoding="utf-8") as f:
            lines = [ln.strip() for ln in f if ln.strip()]
        port, ws_path = int(lines[0]), lines[1]
        cdp = _CDPClient(port, ws_path)
        tid = cdp.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        sid = cdp.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
        cdp.call("Page.enable", {}, sid)
        cdp.call("Network.enable", {}, sid)
        cdp.call("Network.setBlockedURLs", {"urls": ["http://*", "https://*"]}, sid)
        cdp.call("Emulation.setDeviceMetricsOverride", {
            "width": VIEW_W, "height": 900, "deviceScaleFactor": 2, "mobile": False,
        }, sid)
        cdp.call("Emulation.setEmulatedMedia", {
            "features": [{"name": "prefers-color-scheme", "value": "light"}],
        }, sid)
        cdp.call("Page.navigate", {"url": url}, sid)
        cdp.wait_event("Page.loadEventFired", sid, timeout=60.0)
        sel = f"figure[id='{fid}']" if not fid.startswith("figure-") else ""
        js = (
            f"(() => {{"
            f"const s = document.createElement('style'); s.textContent = {json.dumps(_SHOT_CSS)};"
            f"document.head.appendChild(s);"
            f"return ({_ISOLATE_JS})({json.dumps([sel, idx, VIEW_W - 40])});"
            f"}})()"
        )
        res = cdp.call("Runtime.evaluate", {"expression": js, "returnByValue": True}, sid)
        rect = (res.get("result") or {}).get("value")
        if not rect:
            raise SystemExit(f"页面里找不到 {fid}")
        time.sleep(0.3)
        shot = cdp.call("Page.captureScreenshot", {
            "format": "png",
            "captureBeyondViewport": True,
            "clip": {
                "x": rect["x"], "y": rect["y"],
                "width": rect["width"], "height": rect["height"],
                "scale": 1,
            },
        }, sid)
        return base64.b64decode(shot["data"])
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)


def _shot_figure(html_path: str, fid: str, idx: int) -> bytes:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return _shot_figure_cdp(html_path, fid, idx)
    url = "file://" + os.path.abspath(html_path)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--disable-gpu", "--no-first-run"])
        try:
            ctx = browser.new_context(viewport={"width": VIEW_W, "height": 900}, device_scale_factor=2,
                                      color_scheme="light", offline=True)

            def _route(route):  # noqa: ANN001, ANN202 —— 只放本地文件和 data:，别的一律拦（不出网）
                u = route.request.url
                if u.startswith(("file:", "data:")):
                    return route.continue_()
                return route.abort()
            ctx.route("**/*", _route)
            page = ctx.new_page()
            page.goto(url, wait_until="load", timeout=60_000)
            page.add_style_tag(content=_SHOT_CSS)
            # 把这个 figure 单独拎出来放进一个白底、定宽的容器（页面原来的版式 —— 侧栏、加宽图的负边距、
            # 动画格子 —— 会把元素截歪），样式表原样保留
            sel = f"figure[id='{fid}']" if not fid.startswith("figure-") else ""
            ok = page.evaluate(_ISOLATE_JS, [sel, idx, VIEW_W - 40])
            if not ok:
                raise SystemExit(f"页面里找不到 {fid}")
            page.wait_for_timeout(300)
            loc = page.locator("#__lshow")
            return loc.screenshot(type="png", omit_background=False, animations="disabled")
        finally:
            browser.close()


# ── 表 ───────────────────────────────────────────────────────────────────

def _table_data(tbl) -> dict:  # noqa: ANN001
    rows = []
    for tr in tbl.find_all("tr"):
        if tr.find_parent("table") is not tbl:
            continue
        cells = [_txt(c) for c in tr.find_all(["th", "td"], recursive=False)]
        if any(cells):
            rows.append(cells)
    if not rows:
        raise SystemExit("这张表是空的")
    first = tbl.find("tr")
    has_head = first is not None and first.find("th") is not None and first.find("td") is None
    cols = rows[0] if has_head else [f"列{i + 1}" for i in range(max(len(r) for r in rows))]
    body = rows[1:] if has_head else rows
    n_rows, n_cols = len(body), max([len(cols)] + [len(r) for r in body])
    cols = (cols + [""] * n_cols)[:min(n_cols, COLS_MAX)]
    cols = [c or f"列{i + 1}" for i, c in enumerate(cols)]
    body = [[_clip(r[j], CELL_MAX) if j < len(r) else "" for j in range(len(cols))] for r in body[:ROWS_MAX]]
    note = ""
    if n_rows > ROWS_MAX or n_cols > COLS_MAX:
        note = (f"原表 {n_rows} 行 × {n_cols} 列，卡上只放前 {min(n_rows, ROWS_MAX)} 行 × {min(n_cols, COLS_MAX)} 列，"
                f"完整的在书里")
    return {"columns": [_clip(c, 30) for c in cols], "rows": body, "note": note}


# ── 动画 ─────────────────────────────────────────────────────────────────

def _video_bytes(fig) -> bytes:  # noqa: ANN001
    v = fig.find("video")
    src = str(v.get("src") or "") if v is not None else ""
    if not src.startswith("data:video/") and v is not None and v.find("source") is not None:
        src = str(v.find("source").get("src") or "")
    m = re.match(r"data:video/[a-z0-9.+-]+;base64,", src)
    if not m:
        raise SystemExit("这段动画不是内联 mp4")
    return base64.b64decode(src[m.end():])


# ── 主流程 ───────────────────────────────────────────────────────────────

def _attr(s: str) -> str:
    return s.replace('"', "”").replace("<", "‹").replace(">", "›")


def show(html: str, eid: str) -> tuple[str, str]:
    """→ (贴进回复的标签, 给 stderr 的提示)。"""
    soup = _soup(html)
    els = _elements(soup)
    hit = next((e for e in els if e["id"] == eid), None)
    if hit is None:
        raise SystemExit(f"找不到 {eid!r}；用 --list 看有哪些")
    title, cap, sec = _title(hit), _clip(hit["caption"], 160), hit["section"]
    data: dict = {"kind": hit["kind"], "title": title, "caption": cap, "section": sec}
    lines: list[str] = []
    if hit["kind"] == "table":
        data.update(_table_data(hit["el"]))
    else:
        if hit["kind"] == "video":
            blob, ext = _video_bytes(hit["el"]), "mp4"
        else:
            idx = [i for i, f in enumerate(soup.find_all("figure")) if f is hit["el"]][0]
            blob, ext = _shot_figure(html, eid, idx), "png"
        path = _write(eid, ext, blob)
        aid = _att_id(blob)
        data["src"] = f"cc-file://{aid}"
        lines.append(f'<send-file id="{aid}" caption="{_attr(title)}">{path}</send-file>')
    card = json.dumps({"template": "show", "data": data}, ensure_ascii=False, separators=(",", ":"))
    card = card.replace("</", "<\\/")
    lines.append(f"<ui-card>{card}</ui-card>")
    say = {"image": "图", "video": "动画", "table": "表"}[hit["kind"]]
    hint = (f"卡片放在讲这张{say}的那段话之前（一张卡＝一节的开头，卡后面到下一张卡的文字就是讲它的这一节）。"
            f"这一节开头口头带一句：我给你弹了张{say}（{title}）。卡片内容不用念。")
    return "\n".join(lines), hint


def list_elements(html: str) -> str:
    out = []
    for e in _elements(_soup(html)):
        out.append("\t".join([e["id"], e["kind"], _short_section(e["section"]) or "-", _title(e),
                              _clip(e["caption"], 50) or "-"]))
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="讲课投屏：书里的图 / 表 / 动画 → <send-file> ＋ <ui-card show>")
    ap.add_argument("html", help="书的 HTML 路径")
    ap.add_argument("eid", nargs="?", help="元素 id（--list 里第一列）")
    ap.add_argument("--list", action="store_true", help="列出全部可投的元素：id、类型、所在节、标题、图注")
    a = ap.parse_args(argv)
    if not os.path.isfile(a.html):
        print(f"没有这个文件: {a.html}", file=sys.stderr)
        return 1
    if a.list or not a.eid:
        print(list_elements(a.html))
        return 0
    tags, hint = show(a.html, a.eid)
    print(tags)
    print(hint, file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
