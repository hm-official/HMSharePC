"""HM Share for Windows - PC companion of the HM Share Android app.

* Receive / Share: PC runs a small server + QR code. The phone app (Send -> scan QR)
  or any browser on the same network can send files to this PC, and can download
  the files you add here.
* Connect to phone: type the address/PIN shown in the phone app (Receive screen) to
  download the phone's shared files or send files from the PC to the phone.

No internet is needed. Both devices only have to be on the same Wi-Fi / hotspot.
"""
import http.client
import io
import json
import os
import queue
import random
import re
import socket
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

try:
    import tkinter as tk
    from tkinter import filedialog, ttk
except ImportError:  # allows headless tests of the network code
    tk = None

SAVE_DIR = Path.home() / "Downloads" / "HMShare"
CFG = Path.home() / ".hmshare.json"
CHUNK = 256 * 1024

BLUE, BLUE2 = "#1456D6", "#3AA8FF"
BG, CARD, TEXT, MUTED = "#F2F5FB", "#FFFFFF", "#16202E", "#6B7A90"
GREEN, RED, SOFT, LINE = "#22A06B", "#E5484D", "#EAF1FF", "#E6ECF5"

TR = {
    "en": {
        "sub": "Fast & simple file sharing",
        "tab_recv": "Receive / Share", "tab_conn": "Connect to phone",
        "ready": "● Ready — waiting for connection", "fail": "● Could not start the server",
        "scan": "Phone: open HM Share → Send → scan this QR",
        "browser": "Or open in any browser:", "pin": "PIN",
        "open_folder": "Open received folder", "fw": "If Windows asks, allow access on Private networks.",
        "shared": "Files shared from this PC", "add": "Add files…", "remove": "Remove",
        "received": "Received files", "name": "Name", "size": "Size", "status": "Status",
        "addr": "Phone address", "connect": "Connect", "connected": "Connected ✔",
        "wrong_pin": "Wrong PIN", "cannot": "Cannot connect. Check the address and that both devices are on the same network.",
        "phone_files": "Files on phone", "dl_sel": "Download selected", "dl_all": "Download all",
        "refresh": "Refresh", "transfers": "Transfers", "send_phone": "Send files to phone…",
        "waiting": "Waiting", "sending": "Sending", "downloading": "Downloading", "done": "✔ Done", "failed": "✘ Failed",
        "need_conn": "Connect to a phone first.",
    },
    "bn": {
        "sub": "দ্রুত ও সহজ ফাইল শেয়ার",
        "tab_recv": "গ্রহণ / শেয়ার", "tab_conn": "ফোনের সাথে যুক্ত হন",
        "ready": "● প্রস্তুত — সংযোগের অপেক্ষায়", "fail": "● সার্ভার চালু করা যায়নি",
        "scan": "ফোন: HM Share খুলুন → পাঠান → এই QR স্ক্যান করুন",
        "browser": "অথবা যেকোনো ব্রাউজারে খুলুন:", "pin": "পিন",
        "open_folder": "প্রাপ্ত ফাইলের ফোল্ডার খুলুন", "fw": "Windows জিজ্ঞেস করলে Private নেটওয়ার্কে অনুমতি দিন।",
        "shared": "এই পিসি থেকে শেয়ার করা ফাইল", "add": "ফাইল যোগ করুন…", "remove": "সরান",
        "received": "প্রাপ্ত ফাইল", "name": "নাম", "size": "সাইজ", "status": "অবস্থা",
        "addr": "ফোনের ঠিকানা", "connect": "যুক্ত হন", "connected": "যুক্ত হয়েছে ✔",
        "wrong_pin": "ভুল পিন", "cannot": "যুক্ত হওয়া যায়নি। ঠিকানা ঠিক আছে কি না এবং দুই ডিভাইস একই নেটওয়ার্কে আছে কি না দেখুন।",
        "phone_files": "ফোনের ফাইল", "dl_sel": "নির্বাচিত ডাউনলোড", "dl_all": "সব ডাউনলোড",
        "refresh": "রিফ্রেশ", "transfers": "ট্রান্সফার", "send_phone": "ফোনে ফাইল পাঠান…",
        "waiting": "অপেক্ষায়", "sending": "পাঠানো হচ্ছে", "downloading": "ডাউনলোড হচ্ছে", "done": "✔ সম্পন্ন", "failed": "✘ ব্যর্থ",
        "need_conn": "আগে একটি ফোনের সাথে যুক্ত হন।",
    },
}
LANG = "en"


def t(key):
    return TR[LANG][key]


def load_lang():
    try:
        v = json.loads(CFG.read_text(encoding="utf-8")).get("lang", "en")
        return v if v in TR else "en"
    except Exception:
        return "en"


def save_lang():
    try:
        CFG.write_text(json.dumps({"lang": LANG}), encoding="utf-8")
    except Exception:
        pass


def res(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def fmt(b):
    b = float(b)
    for unit in ("B", "KB", "MB", "GB"):
        if b < 1024 or unit == "GB":
            return f"{b:.0f} {unit}" if unit == "B" else f"{b:.1f} {unit}"
        b /= 1024


def safe_name(name):
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return name or "file"


def unique_path(p):
    p = Path(p)
    if not p.exists():
        return p
    i = 1
    while True:
        q = p.with_name(f"{p.stem} ({i}){p.suffix}")
        if not q.exists():
            return q
        i += 1


# ------------------------------------------------------------------ server

class State:
    pin = ""
    shared = {}                 # id -> {"name", "path"}
    events = queue.Queue()      # ("recv", name, size)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", close=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if close:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        q = parse_qs(urlparse(self.path).query)
        pin = self.headers.get("X-Pin") or (q.get("pin") or [""])[0]
        return pin == State.pin

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(res("index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if not self._auth():
            return self._send(401, b'{"error":"pin"}')
        if path == "/api/files":
            files = []
            for fid, d in list(State.shared.items()):
                if os.path.exists(d["path"]):
                    files.append({"id": fid, "name": d["name"], "size": os.path.getsize(d["path"])})
            return self._send(200, json.dumps({"files": files}).encode())
        if path.startswith("/dl/"):
            d = State.shared.get(unquote(path[4:]))
            if not d or not os.path.exists(d["path"]):
                return self._send(404, b"not found", "text/plain")
            size = os.path.getsize(d["path"])
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(d["name"]))
            self.end_headers()
            with open(d["path"], "rb") as f:
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = urlparse(self.path).path
        if path != "/api/upload":
            return self._send(404, b"not found", "text/plain", close=True)
        if not self._auth():
            return self._send(401, b'{"error":"pin"}', close=True)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self._send(400, b'{"error":"length"}', close=True)
        name = safe_name(unquote(self.headers.get("X-File-Name", "file")))
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        target = unique_path(SAVE_DIR / name)
        remaining = length
        with open(target, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(CHUNK, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        if remaining > 0:
            try:
                target.unlink()
            except OSError:
                pass
            return self._send(400, b'{"error":"incomplete"}', close=True)
        State.events.put(("recv", target.name, length))
        self._send(200, b'{"ok":true}')


class Server:
    port = 0
    httpd = None

    def start(self, ports=range(8080, 8091)):
        for p in ports:
            try:
                self.httpd = ThreadingHTTPServer(("0.0.0.0", p), Handler)
            except OSError:
                continue
            self.port = p
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
            return True
        return False


def local_ips():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.append(info[4][0])
    except OSError:
        pass
    out = []
    for ip in ips:
        if ip.startswith(("127.", "169.254.")) or ip in out:
            continue
        out.append(ip)

    def rank(ip):
        return 0 if ip.startswith(("192.168.", "10.")) or re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip) else 1
    return sorted(out, key=rank)


# ------------------------------------------------------------------ client

def parse_addr(text):
    text = text.strip()
    if not text:
        return None, None, None
    if "://" not in text:
        text = "http://" + text
    u = urlparse(text)
    return u.hostname, u.port or 80, (parse_qs(u.query).get("pin") or [None])[0]


def api_files(host, port, pin):
    c = http.client.HTTPConnection(host, port, timeout=8)
    try:
        c.request("GET", "/api/files", headers={"X-Pin": pin})
        r = c.getresponse()
        data = r.read()
    finally:
        c.close()
    if r.status == 401:
        raise PermissionError
    if r.status != 200:
        raise OSError(r.status)
    return json.loads(data)["files"]


def download(host, port, pin, fid, name, progress):
    c = http.client.HTTPConnection(host, port, timeout=30)
    try:
        c.request("GET", "/dl/" + quote(fid, safe=""), headers={"X-Pin": pin})
        r = c.getresponse()
        if r.status != 200:
            raise OSError(r.status)
        total = int(r.getheader("Content-Length") or 0)
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        target = unique_path(SAVE_DIR / safe_name(name))
        got = 0
        with open(target, "wb") as f:
            while True:
                chunk = r.read(CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                progress(got, total)
        return target
    finally:
        c.close()


def upload(host, port, pin, path, progress):
    size = os.path.getsize(path)
    c = http.client.HTTPConnection(host, port, timeout=60)
    try:
        c.putrequest("POST", "/api/upload")
        c.putheader("X-Pin", pin)
        c.putheader("X-File-Name", quote(os.path.basename(path), safe=""))
        c.putheader("Content-Length", str(size))
        c.endheaders()
        sent = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                c.send(chunk)
                sent += len(chunk)
                progress(sent, size)
        r = c.getresponse()
        r.read()
        return r.status == 200
    finally:
        c.close()


# --------------------------------------------------------------------- GUI

class App:
    def __init__(self, root):
        self.root = root
        root.title("HM Share")
        root.geometry("1000x660")
        root.minsize(900, 580)
        root.configure(bg=BG)
        self.q = queue.Queue()
        self.texts = []      # (widget, key)
        self.heads = []      # (tree, column, key)
        self.conn = None
        self.qr_img = None
        self.server = Server()
        State.pin = str(random.randint(1000, 9999))
        self.started = self.server.start()
        self.style()
        self.build()
        self.apply_text()
        self.show("recv")
        self.refresh_recv()
        root.after(80, self.pump)

    # ---- helpers
    def style(self):
        s = ttk.Style()
        s.theme_use("clam")
        s.configure("Treeview", rowheight=30, font=("Segoe UI", 10), background=CARD, fieldbackground=CARD,
                    foreground=TEXT, borderwidth=0)
        s.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), background=SOFT, foreground=BLUE, relief="flat")
        s.map("Treeview", background=[("selected", BLUE)], foreground=[("selected", "white")])

    def ui(self, fn):
        self.q.put(fn)

    def card(self, parent):
        return tk.Frame(parent, bg=CARD, highlightbackground=LINE, highlightthickness=1)

    def label(self, parent, key=None, bold=False, fg=TEXT, size=10, **kw):
        w = tk.Label(parent, bg=parent["bg"], fg=fg, font=("Segoe UI", size, "bold" if bold else "normal"), **kw)
        if key:
            self.texts.append((w, key))
        return w

    def button(self, parent, key, cmd, light=False):
        bg, fg = (SOFT, BLUE) if light else (BLUE, "white")
        b = tk.Button(parent, command=cmd, bg=bg, fg=fg, activebackground=BLUE2, activeforeground="white",
                      bd=0, relief="flat", font=("Segoe UI", 10, "bold"), padx=14, pady=7, cursor="hand2")
        self.texts.append((b, key))
        return b

    def tree(self, parent, cols, height=6, select="browse"):
        tv = ttk.Treeview(parent, columns=[c for c, _, _ in cols], show="headings", height=height, selectmode=select)
        for c, key, w in cols:
            tv.column(c, width=w, anchor="w", stretch=(c == "name"))
            self.heads.append((tv, c, key))
        return tv

    # ---- layout
    def build(self):
        self.header = tk.Canvas(self.root, height=92, highlightthickness=0, bd=0)
        self.header.pack(fill="x")
        self.lang_btn = tk.Label(self.header, bg="#4A86E8", fg="white", font=("Segoe UI", 10, "bold"),
                                 padx=14, pady=6, cursor="hand2")
        self.lang_btn.bind("<Button-1>", lambda e: self.toggle_lang())
        self.header.bind("<Configure>", self.draw_header)

        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=20, pady=(14, 0))
        self.tabs = {}
        for key in ("recv", "conn"):
            b = tk.Button(bar, command=lambda k=key: self.show(k), bd=0, relief="flat",
                          font=("Segoe UI", 11, "bold"), padx=20, pady=9, cursor="hand2")
            b.pack(side="left", padx=(0, 8))
            self.tabs[key] = b

        self.body = tk.Frame(self.root, bg=BG)
        self.body.pack(fill="both", expand=True, padx=20, pady=14)
        self.pages = {"recv": self.build_recv(), "conn": self.build_conn()}

    def draw_header(self, _e=None):
        c = self.header
        w = max(c.winfo_width(), 400)
        c.delete("all")
        r1, g1, b1 = (0x14, 0x56, 0xD6)
        r2, g2, b2 = (0x3A, 0xA8, 0xFF)
        step = 4
        for x in range(0, w, step):
            f = x / w
            col = "#%02x%02x%02x" % (int(r1 + (r2 - r1) * f), int(g1 + (g2 - g1) * f), int(b1 + (b2 - b1) * f))
            c.create_rectangle(x, 0, x + step, 92, fill=col, outline="")
        c.create_text(28, 36, text="HM Share", anchor="w", fill="white", font=("Segoe UI", 22, "bold"))
        c.create_text(28, 64, text=t("sub"), anchor="w", fill="#DCEBFF", font=("Segoe UI", 10))
        c.create_window(w - 24, 46, window=self.lang_btn, anchor="e")

    def build_recv(self):
        page = tk.Frame(self.body, bg=BG)
        page.columnconfigure(1, weight=1)
        page.rowconfigure(0, weight=1)

        left = self.card(page)
        left.grid(row=0, column=0, sticky="ns", padx=(0, 14))
        self.status = tk.Label(left, bg=CARD, font=("Segoe UI", 10, "bold"))
        self.status.pack(padx=26, pady=(18, 10))
        self.qr_lbl = tk.Label(left, bg=CARD)
        self.qr_lbl.pack(padx=26)
        self.label(left, "scan", fg=MUTED, wraplength=250, justify="center").pack(padx=20, pady=(10, 14))
        self.label(left, "browser", fg=MUTED, size=9).pack()
        self.url_lbl = tk.Label(left, bg=CARD, fg=BLUE, font=("Segoe UI", 13, "bold"))
        self.url_lbl.pack(pady=(2, 8))
        row = tk.Frame(left, bg=CARD)
        row.pack()
        self.label(row, "pin", fg=MUTED).pack(side="left", padx=(0, 8))
        self.pin_lbl = tk.Label(row, bg=CARD, fg=BLUE, font=("Segoe UI", 22, "bold"))
        self.pin_lbl.pack(side="left")
        self.button(left, "open_folder", self.open_folder, light=True).pack(pady=(16, 6))
        self.label(left, "fw", fg=MUTED, size=8, wraplength=250, justify="center").pack(padx=16, pady=(0, 14))

        right = self.card(page)
        right.grid(row=0, column=1, sticky="nsew")
        top = tk.Frame(right, bg=CARD)
        top.pack(fill="x", padx=16, pady=(14, 6))
        self.label(top, "shared", bold=True, size=11).pack(side="left")
        self.button(top, "add", self.add_shared).pack(side="right")
        self.button(top, "remove", self.remove_shared, light=True).pack(side="right", padx=8)
        self.shared_tv = self.tree(right, [("name", "name", 300), ("size", "size", 90)], height=5)
        self.shared_tv.pack(fill="x", padx=16)
        self.label(right, "received", bold=True, size=11).pack(anchor="w", padx=16, pady=(16, 6))
        self.recv_tv = self.tree(right, [("name", "name", 300), ("size", "size", 90)], height=8)
        self.recv_tv.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        return page

    def build_conn(self):
        page = tk.Frame(self.body, bg=BG)
        top = self.card(page)
        top.pack(fill="x")
        row = tk.Frame(top, bg=CARD)
        row.pack(fill="x", padx=18, pady=(16, 6))
        self.label(row, "addr", fg=MUTED).pack(side="left")
        self.addr = ttk.Entry(row, width=34, font=("Segoe UI", 11))
        self.addr.pack(side="left", padx=(8, 16))
        self.label(row, "pin", fg=MUTED).pack(side="left")
        self.pin_e = ttk.Entry(row, width=7, font=("Segoe UI", 11))
        self.pin_e.pack(side="left", padx=(8, 16))
        self.button(row, "connect", self.connect).pack(side="left")
        self.conn_status = tk.Label(top, bg=CARD, fg=MUTED, font=("Segoe UI", 10), anchor="w")
        self.conn_status.pack(fill="x", padx=18, pady=(0, 12))

        mid = tk.Frame(page, bg=BG)
        mid.pack(fill="both", expand=True, pady=(14, 0))
        mid.columnconfigure((0, 1), weight=1, uniform="c")
        mid.rowconfigure(0, weight=1)

        lc = self.card(mid)
        lc.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        self.label(lc, "phone_files", bold=True, size=11).pack(anchor="w", padx=16, pady=(14, 6))
        self.phone_tv = self.tree(lc, [("name", "name", 220), ("size", "size", 80)], height=10, select="extended")
        self.phone_tv.pack(fill="both", expand=True, padx=16)
        brow = tk.Frame(lc, bg=CARD)
        brow.pack(fill="x", padx=16, pady=12)
        self.button(brow, "dl_sel", self.dl_selected).pack(side="left")
        self.button(brow, "dl_all", self.dl_all, light=True).pack(side="left", padx=8)
        self.button(brow, "refresh", self.refresh_phone, light=True).pack(side="left")

        rc = self.card(mid)
        rc.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        trow = tk.Frame(rc, bg=CARD)
        trow.pack(fill="x", padx=16, pady=(14, 6))
        self.label(trow, "transfers", bold=True, size=11).pack(side="left")
        self.button(trow, "send_phone", self.send_files).pack(side="right")
        self.trans_tv = self.tree(rc, [("name", "name", 200), ("size", "size", 80), ("status", "status", 110)], height=10)
        self.trans_tv.pack(fill="both", expand=True, padx=16, pady=(0, 16))
        return page

    # ---- text / language
    def apply_text(self):
        for w, key in self.texts:
            w.config(text=t(key))
        for tv, col, key in self.heads:
            tv.heading(col, text=t(key))
        self.tabs["recv"].config(text=t("tab_recv"))
        self.tabs["conn"].config(text=t("tab_conn"))
        self.lang_btn.config(text="বাংলা" if LANG == "en" else "English")
        self.draw_header()
        if hasattr(self, "status"):
            self.status.config(text=t("ready") if self.started else t("fail"),
                               fg=GREEN if self.started else RED)

    def toggle_lang(self):
        global LANG
        LANG = "bn" if LANG == "en" else "en"
        save_lang()
        self.apply_text()
        self.refresh_recv()

    def show(self, key):
        for k, p in self.pages.items():
            p.pack_forget()
            self.tabs[k].config(bg=BLUE if k == key else SOFT, fg="white" if k == key else BLUE)
        self.pages[key].pack(fill="both", expand=True)

    # ---- receive / share page
    def refresh_recv(self):
        ips = local_ips()
        ip = ips[0] if ips else "127.0.0.1"
        url = f"http://{ip}:{self.server.port}"
        self.url_lbl.config(text=url)
        self.pin_lbl.config(text=State.pin)
        try:
            import qrcode
            from PIL import Image, ImageTk
            buf = io.BytesIO()
            qrcode.make(f"{url}/?pin={State.pin}&lang={LANG}").save(buf, format="PNG")
            buf.seek(0)
            img = Image.open(buf).convert("RGB").resize((230, 230))
            self.qr_img = ImageTk.PhotoImage(img)
            self.qr_lbl.config(image=self.qr_img)
        except Exception:
            pass

    def open_folder(self):
        SAVE_DIR.mkdir(parents=True, exist_ok=True)
        try:
            os.startfile(str(SAVE_DIR))
        except AttributeError:
            pass

    def add_shared(self):
        for p in filedialog.askopenfilenames():
            fid = uuid.uuid4().hex[:8]
            State.shared[fid] = {"name": os.path.basename(p), "path": p}
            self.shared_tv.insert("", "end", iid=fid, values=(os.path.basename(p), fmt(os.path.getsize(p))))

    def remove_shared(self):
        for iid in self.shared_tv.selection():
            State.shared.pop(iid, None)
            self.shared_tv.delete(iid)

    # ---- connect page
    def connect(self):
        host, port, pin = parse_addr(self.addr.get())
        if not host:
            return
        if pin and not self.pin_e.get().strip():
            self.pin_e.insert(0, pin)
        pin = self.pin_e.get().strip() or pin or ""

        def work():
            try:
                files = api_files(host, port, pin)
            except PermissionError:
                self.ui(lambda: self.conn_status.config(text=t("wrong_pin"), fg=RED))
                return
            except Exception:
                self.ui(lambda: self.conn_status.config(text=t("cannot"), fg=RED))
                return
            self.ui(lambda: self.on_connected((host, port, pin), files))
        threading.Thread(target=work, daemon=True).start()

    def on_connected(self, conn, files):
        self.conn = conn
        self.conn_status.config(text=t("connected"), fg=GREEN)
        self.phone_tv.delete(*self.phone_tv.get_children())
        for f in files:
            self.phone_tv.insert("", "end", iid=f["id"], values=(f["name"], fmt(f["size"])))

    def refresh_phone(self):
        if not self.conn:
            self.conn_status.config(text=t("need_conn"), fg=RED)
            return
        host, port, pin = self.conn

        def work():
            try:
                files = api_files(host, port, pin)
                self.ui(lambda: self.on_connected(self.conn, files))
            except Exception:
                self.ui(lambda: self.conn_status.config(text=t("cannot"), fg=RED))
        threading.Thread(target=work, daemon=True).start()

    def add_transfer(self, name, size):
        iid = uuid.uuid4().hex
        self.trans_tv.insert("", 0, iid=iid, values=(name, fmt(size), t("waiting")))
        return iid

    def set_status(self, iid, text):
        if self.trans_tv.exists(iid):
            self.trans_tv.set(iid, "status", text)

    def make_progress(self, iid, label):
        last = {"p": -1}

        def cb(done, total):
            p = int(done * 100 / total) if total else 0
            if p != last["p"]:
                last["p"] = p
                self.ui(lambda: self.set_status(iid, f"{label} {p}%"))
        return cb

    def dl_selected(self):
        self.start_downloads(list(self.phone_tv.selection()))

    def dl_all(self):
        self.start_downloads(list(self.phone_tv.get_children()))

    def start_downloads(self, ids):
        if not self.conn:
            self.conn_status.config(text=t("need_conn"), fg=RED)
            return
        host, port, pin = self.conn
        rows = []
        for fid in ids:
            name, size = self.phone_tv.item(fid, "values")
            iid = self.add_transfer(name, 0)
            self.trans_tv.set(iid, "size", size)
            rows.append((fid, name, iid, size))

        def work():
            for fid, name, iid, _ in rows:
                try:
                    download(host, port, pin, fid, name, self.make_progress(iid, t("downloading")))
                    self.ui(lambda i=iid: self.set_status(i, t("done")))
                except Exception:
                    self.ui(lambda i=iid: self.set_status(i, t("failed")))
        threading.Thread(target=work, daemon=True).start()

    def send_files(self):
        if not self.conn:
            self.conn_status.config(text=t("need_conn"), fg=RED)
            return
        paths = filedialog.askopenfilenames()
        if not paths:
            return
        host, port, pin = self.conn
        rows = [(p, self.add_transfer(os.path.basename(p), os.path.getsize(p))) for p in paths]

        def work():
            for p, iid in rows:
                try:
                    ok = upload(host, port, pin, p, self.make_progress(iid, t("sending")))
                except Exception:
                    ok = False
                self.ui(lambda i=iid, o=ok: self.set_status(i, t("done") if o else t("failed")))
        threading.Thread(target=work, daemon=True).start()

    # ---- event pump
    def pump(self):
        try:
            while True:
                fn = self.q.get_nowait()
                try:
                    fn()
                except Exception:
                    pass
        except queue.Empty:
            pass
        try:
            while True:
                ev = State.events.get_nowait()
                if ev[0] == "recv":
                    self.recv_tv.insert("", 0, values=(ev[1], fmt(ev[2])))
        except queue.Empty:
            pass
        self.root.after(80, self.pump)


def main():
    global LANG
    LANG = load_lang()
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
