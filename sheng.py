#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Sheng — Minecraft 启动器
制作者：陆士圣-灵灵
从零自研，Python 3 + tkinter + Pillow。UI：居中卡片式。
"""
import concurrent.futures
import hashlib
import json
import os
import platform
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zipfile
from pathlib import Path

APP_NAME = "Sheng"
APP_VERSION = "0.3.0"
MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
ASSETS_BASE = "https://resources.download.minecraft.net"
ADOPTIUM_URL = "https://adoptium.net/zh-CN/temurin/releases/"

# ---------- 路径 ----------
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "sheng-data"
VERSIONS_DIR = DATA_DIR / "versions"
LIBRARIES_DIR = DATA_DIR / "libraries"
ASSETS_DIR = DATA_DIR / "assets"
CONFIG_PATH = DATA_DIR / "config.json"


def resource_path(name):
    """打包内资源路径：PyInstaller 用 _MEIPASS，源码运行用脚本目录。"""
    base = Path(getattr(sys, "_MEIPASS", BASE_DIR))
    p = base / name
    return p if p.exists() else BASE_DIR / name


def ensure_dirs():
    for d in (DATA_DIR, VERSIONS_DIR, LIBRARIES_DIR, ASSETS_DIR):
        d.mkdir(parents=True, exist_ok=True)


# ---------- 网络 ----------
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": f"Sheng/{APP_VERSION}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def http_get_json(url, timeout=30):
    return json.loads(http_get(url, timeout).decode("utf-8"))


def sha1_of(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_file(url, dest, sha1=None, retries=3):
    """下载到 dest，校验 sha1（若提供）。已存在且校验通过则跳过。返回 True/False。"""
    dest = Path(dest)
    if dest.exists() and dest.stat().st_size > 0:
        if not sha1 or sha1_of(dest) == sha1:
            return True
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": f"Sheng/{APP_VERSION}"})
            with urllib.request.urlopen(req, timeout=60) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            if sha1 and sha1_of(tmp) != sha1:
                tmp.unlink(missing_ok=True)
                continue
            tmp.replace(dest)
            return True
        except Exception:
            tmp.unlink(missing_ok=True)
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    return False


# ---------- 配置 ----------
DEFAULT_CONFIG = {"username": "Sheng", "memory_gb": 4, "java_path": "", "version": "", "show_snapshot": False, "background": ""}


def load_config():
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return cfg


def save_config(cfg):
    ensure_dirs()
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------- 版本清单 ----------
def fetch_manifest():
    return http_get_json(MANIFEST_URL)


def installed_versions():
    ensure_dirs()
    out = set()
    for d in VERSIONS_DIR.iterdir():
        if d.is_dir() and (d / f"{d.name}.json").exists() and (d / f"{d.name}.jar").exists():
            out.add(d.name)
    return out


# ---------- rules 过滤 ----------
def os_name():
    s = platform.system().lower()
    return {"windows": "windows", "darwin": "osx", "linux": "linux"}.get(s, s)


def rules_allow(rules):
    if not rules:
        return True
    allowed = False
    for rule in rules:
        action = rule.get("action", "allow")
        os_cond = rule.get("os")
        match = True
        if os_cond:
            if "name" in os_cond and os_cond["name"] != os_name():
                match = False
            if "arch" in os_cond:
                arch = platform.machine().lower()
                want = os_cond["arch"]
                if want == "x86" and arch not in ("x86", "i386", "i686"):
                    match = False
                elif want not in ("x86",) and want != arch:
                    match = False
        if "features" in rule:
            match = False  # 不启用任何可选 feature（如 demo、自定义分辨率）
        if match:
            allowed = action == "allow"
    return allowed


# ---------- 下载计划 ----------
def build_download_plan(vjson):
    """返回 (files, natives)：files=[(url,dest,sha1)], natives=[(jar_path,)]"""
    files, natives = [], []
    vid = vjson["id"]
    client = vjson.get("downloads", {}).get("client")
    if client:
        files.append((client["url"], VERSIONS_DIR / vid / f"{vid}.jar", client.get("sha1")))
    for lib in vjson.get("libraries", []):
        if not rules_allow(lib.get("rules")):
            continue
        downloads = lib.get("downloads", {})
        artifact = downloads.get("artifact")
        if artifact:
            files.append((artifact["url"], LIBRARIES_DIR / artifact["path"], artifact.get("sha1")))
        # natives classifier（旧式）
        natives_map = lib.get("natives", {})
        classifier_key = natives_map.get(os_name())
        if classifier_key:
            classifier_key = classifier_key.replace("${arch}", "64" if platform.machine().endswith("64") else "32")
            cls = downloads.get("classifiers", {}).get(classifier_key)
            if cls:
                dest = LIBRARIES_DIR / cls["path"]
                files.append((cls["url"], dest, cls.get("sha1")))
                natives.append(dest)
        # 新式：artifact 本身是 natives（name 含 :natives-）
        if artifact and ":natives-" in lib.get("name", ""):
            natives.append(LIBRARIES_DIR / artifact["path"])
    return files, natives


def asset_plan(vjson):
    """返回 (index_file_tuple, objects) 需先下载 index 才能列 objects。"""
    ai = vjson.get("assetIndex")
    if not ai:
        return None
    dest = ASSETS_DIR / "indexes" / f"{ai['id']}.json"
    return (ai["url"], dest, ai.get("sha1")), ai["id"]


def asset_objects(index_id):
    idx = json.loads((ASSETS_DIR / "indexes" / f"{index_id}.json").read_text(encoding="utf-8"))
    files = []
    for name, obj in idx.get("objects", {}).items():
        h = obj["hash"]
        files.append((f"{ASSETS_BASE}/{h[:2]}/{h}", ASSETS_DIR / "objects" / h[:2] / h, h))
    return files


# ---------- Java 检测 ----------
def java_version_of(java_path):
    try:
        p = subprocess.run([str(java_path), "-version"], capture_output=True, text=True, timeout=10)
        text = (p.stderr or "") + (p.stdout or "")
        m = re.search(r'version "([^"]+)"', text)
        if m:
            v = m.group(1)
            parts = v.split(".")
            major = int(parts[1]) if parts[0] == "1" and len(parts) > 1 else int(re.match(r"\d+", parts[0]).group())
            return v, major
    except Exception:
        pass
    return None, None


def detect_java():
    candidates = []
    jh = os.environ.get("JAVA_HOME")
    exe = "javaw.exe" if os_name() == "windows" else "java"
    if jh:
        candidates.append(Path(jh) / "bin" / exe)
    found = shutil.which(exe) or shutil.which("java")
    if found:
        candidates.append(Path(found))
    if os_name() == "windows":
        for root in (r"C:\Program Files\Java", r"C:\Program Files\Eclipse Adoptium",
                     r"C:\Program Files\Microsoft", r"C:\Program Files (x86)\Java"):
            rp = Path(root)
            if rp.exists():
                for d in sorted(rp.iterdir(), reverse=True):
                    candidates.append(d / "bin" / exe)
    seen = set()
    for c in candidates:
        s = str(c)
        if s in seen:
            continue
        seen.add(s)
        if c.exists():
            v, major = java_version_of(c)
            if v:
                return s, v, major
    return "", None, None


# ---------- 启动命令 ----------
def offline_uuid(username):
    # 与 Minecraft 离线模式一致的 UUID 生成（MD5 + version 3 变体位）
    digest = bytearray(hashlib.md5(f"OfflinePlayer:{username}".encode("utf-8")).digest())
    digest[6] = (digest[6] & 0x0F) | 0x30
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


def classpath_of(vjson):
    paths = []
    for lib in vjson.get("libraries", []):
        if not rules_allow(lib.get("rules")):
            continue
        if ":natives-" in lib.get("name", ""):
            continue
        artifact = lib.get("downloads", {}).get("artifact")
        if artifact:
            paths.append(str(LIBRARIES_DIR / artifact["path"]))
    paths.append(str(VERSIONS_DIR / vjson["id"] / f"{vjson['id']}.jar"))
    return os.pathsep.join(paths)


def expand_args(arg_list, variables):
    out = []
    for item in arg_list:
        if isinstance(item, str):
            out.append(_subst(item, variables))
        elif isinstance(item, dict):
            if rules_allow(item.get("rules")):
                val = item.get("value")
                if isinstance(val, list):
                    out.extend(_subst(v, variables) for v in val)
                elif val:
                    out.append(_subst(val, variables))
    return out


def _subst(s, variables):
    for k, v in variables.items():
        s = s.replace("${" + k + "}", str(v))
    return s


def build_launch_command(vjson, java_path, username, memory_gb):
    vid = vjson["id"]
    natives_dir = VERSIONS_DIR / vid / "natives"
    natives_dir.mkdir(parents=True, exist_ok=True)
    variables = {
        "auth_player_name": username,
        "version_name": vid,
        "game_directory": str(DATA_DIR),
        "assets_root": str(ASSETS_DIR),
        "assets_index_name": vjson.get("assetIndex", {}).get("id", vid),
        "auth_uuid": offline_uuid(username),
        "auth_access_token": "0",
        "clientid": "0",
        "auth_xuid": "0",
        "user_type": "legacy",
        "version_type": vjson.get("type", "release"),
        "natives_directory": str(natives_dir),
        "launcher_name": "sheng",
        "launcher_version": APP_VERSION,
        "classpath": classpath_of(vjson),
    }
    cmd = [java_path, f"-Xmx{memory_gb}G", f"-Xms{min(memory_gb, 1)}G"]
    args = vjson.get("arguments")
    if args:
        cmd += expand_args(args.get("jvm", []), variables)
        cmd.append(vjson["mainClass"])
        cmd += expand_args(args.get("game", []), variables)
    else:
        # 旧版本 minecraftArguments
        cmd += [f"-Djava.library.path={natives_dir}", "-cp", variables["classpath"], vjson["mainClass"]]
        cmd += _subst(vjson.get("minecraftArguments", ""), variables).split()
    return cmd, natives_dir


def extract_natives(natives, natives_dir):
    natives_dir.mkdir(parents=True, exist_ok=True)
    for jar in natives:
        if not Path(jar).exists():
            continue
        with zipfile.ZipFile(jar) as z:
            for name in z.namelist():
                if name.startswith("META-INF/") or name.endswith("/"):
                    continue
                target = natives_dir / Path(name).name
                with z.open(name) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)


# ---------- 安装 ----------
def install_version(version_entry, log, progress):
    """下载并安装一个版本。log(str), progress(done,total,label)。返回 vjson 或抛异常。"""
    vid = version_entry["id"]
    vdir = VERSIONS_DIR / vid
    vdir.mkdir(parents=True, exist_ok=True)
    vjson_path = vdir / f"{vid}.json"
    log(f"获取版本信息 {vid} …")
    if not download_file(version_entry["url"], vjson_path, version_entry.get("sha1")):
        raise RuntimeError("版本信息下载失败，请检查网络后重试")
    vjson = json.loads(vjson_path.read_text(encoding="utf-8"))

    files, natives = build_download_plan(vjson)
    ap = asset_plan(vjson)
    index_id = None
    if ap:
        idx_tuple, index_id = ap
        log("下载资源索引 …")
        if not download_file(*idx_tuple):
            raise RuntimeError("资源索引下载失败")
        files += asset_objects(index_id)

    total = len(files)
    log(f"共 {total} 个文件待校验/下载（国内网络可能较慢，请耐心等待）")
    done = 0
    failed = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        futs = {pool.submit(download_file, url, dest, sha): (url, dest) for url, dest, sha in files}
        for fut in concurrent.futures.as_completed(futs):
            done += 1
            if not fut.result():
                failed.append(futs[fut][0])
            if done % 20 == 0 or done == total:
                progress(done, total, f"下载中 {done}/{total}")
    if failed:
        raise RuntimeError(f"{len(failed)} 个文件下载失败，例：{failed[0]}（可重试安装补齐）")
    log("解压本地库（natives）…")
    extract_natives(natives, vdir / "natives")
    log(f"版本 {vid} 安装完成 ✅")
    return vjson


def load_vjson(vid):
    return json.loads((VERSIONS_DIR / vid / f"{vid}.json").read_text(encoding="utf-8"))


# ================= 界面（C 居中卡片式）=================
C_TEXT = "#14406e"         # 深蓝文字（浅色系）
C_SUB = "#3d6ea5"
C_FAINT = "#7fa3c8"
C_ACCENT = "#29a7ff"
C_ACCENT_HOVER = "#54bcff"
C_ACCENT_PRESS = "#148fe6"
C_CARD_BG = "#f2f8ff"      # 白/浅蓝卡片近似色，控件底色与之统一
C_FIELD = "#ffffff"
C_EDGE = "#a9cdec"
C_LOG_BG = "#eaf4ff"
C_BTN = "#dcefff"
C_BTN_HOVER = "#c4e4ff"
C_BTN_ACTIVE = "#a9d6ff"
FONT = "Microsoft YaHei UI"


def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    cfg = load_config()
    root = tk.Tk()
    root.title("sheng — Minecraft 启动器")
    root.geometry("980x680")
    root.minsize(760, 600)
    root.configure(bg="#bfe3ff")
    try:
        ico = resource_path("icon.ico")
        if os_name() == "windows" and ico.exists():
            root.iconbitmap(str(ico))
        png = resource_path("icon.png")
        if png.exists():
            root._icon_photo = tk.PhotoImage(file=str(png))
            root.iconphoto(True, root._icon_photo)
    except Exception:
        pass

    F_TITLE = (FONT, 34, "bold")
    F_SUB = (FONT, 10)
    F_LABEL = (FONT, 9)
    F_BODY = (FONT, 11)
    F_SMALL = (FONT, 9)
    F_BTN = (FONT, 16, "bold")

    bg = tk.Canvas(root, highlightthickness=0, bd=0)
    bg.place(x=0, y=0, relwidth=1, relheight=1)
    random.seed(20261227)
    sparkles = [(random.random(), random.random(), random.choice([1, 1, 2, 2, 3]),
                 random.choice([(255, 255, 255), (180, 220, 255), (140, 200, 255)]))
                for _ in range(90)]
    clouds = [(random.random(), random.random() * 0.85, random.uniform(0.7, 1.6))
              for _ in range(9)]
    state = {"photo": None, "size": None, "card": (0, 0, 460, 600)}

    def render_bg(w, h, card):
        """Pillow 预渲染：背景（自定义图裁切柔光 / 默认浅蓝天空）+ 半透明圆角卡片。"""
        from PIL import Image, ImageDraw, ImageEnhance, ImageTk
        path = cfg.get("background", "")
        if path and Path(path).exists():
            img = Image.open(path).convert("RGB")
            scale = max(w / img.width, h / img.height)
            img = img.resize((max(w, int(img.width * scale)), max(h, int(img.height * scale))))
            x, y = (img.width - w) // 2, (img.height - h) // 2
            img = img.crop((x, y, x + w, y + h))
            # 自适应柔光：越暗的图片叠越多白色，保证深蓝文字可读
            gray = img.convert("L").resize((64, 64))
            mean = sum(gray.getdata()) / (64 * 64)
            alpha = 0.25 if mean > 170 else (0.45 if mean > 100 else 0.62)
            img = Image.blend(img, Image.new("RGB", (w, h), (235, 246, 255)), alpha)
            img = ImageEnhance.Brightness(img).enhance(1.04)
        else:
            top, bot = (140, 205, 255), (226, 244, 255)  # 浅天蓝渐变
            img = Image.new("RGB", (w, h))
            d = ImageDraw.Draw(img, "RGBA")
            for i in range(h):
                t = i / max(h - 1, 1)
                d.line([(0, i), (w, i)], fill=tuple(int(top[j] + (bot[j] - top[j]) * t) for j in range(3)))
            for sx, sy, r, col in sparkles:  # 闪光点
                d.ellipse([sx * w - r, sy * h - r, sx * w + r, sy * h + r], fill=col + (200,))
            mx, my, mr = w - 120, 92, 30  # 月亮 + 柔光晕
            for gr, ga in ((mr + 34, 46), (mr + 20, 70), (mr + 10, 100)):
                d.ellipse([mx - gr, my - gr, mx + gr, my + gr], fill=(255, 246, 200, ga))
            d.ellipse([mx - mr, my - mr, mx + mr, my + mr], fill=(255, 243, 196, 255))
            d.ellipse([mx - mr + 17, my - mr - 4, mx + mr + 15, my + mr - 2], fill=(158, 213, 255, 255))
            for cxr, cyr, cs in clouds:  # 白云
                cx0, cy0 = cxr * w, cyr * h
                for ox, oy, rr in ((-46, 8, 30), (0, -6, 42), (48, 8, 32), (0, 14, 46)):
                    r_ = rr * cs
                    d.ellipse([cx0 + ox * cs - r_, cy0 + oy * cs - r_ * 0.62,
                               cx0 + ox * cs + r_, cy0 + oy * cs + r_ * 0.62],
                              fill=(255, 255, 255, 205))
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        cx, cy, cw, ch = card
        od.rounded_rectangle([cx, cy, cx + cw, cy + ch], radius=24,
                             fill=(255, 255, 255, 218), outline=(140, 190, 235, 190), width=1)
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
        return ImageTk.PhotoImage(img)

    # ---------- 卡片内控件（绝对定位，随窗口居中）----------
    widgets = []  # (widget, dx, dy, w, h) 相对卡片左上角

    def place(wd, dx, dy, w=None, h=None):
        widgets.append((wd, dx, dy, w, h))
        return wd

    def label(text, font, fg=C_TEXT):
        return tk.Label(root, text=text, font=font, fg=fg, bg=C_CARD_BG)

    place(label("sheng", F_TITLE), 0, 34, 460, 52)
    place(label("Minecraft 启动器", F_SUB, C_SUB), 0, 90, 460, 20)
    place(label("制作者：陆士圣-灵灵", F_SMALL, C_FAINT), 0, 112, 460, 18)

    place(label("游戏版本", F_LABEL, C_SUB), 40, 152, 120, 18)
    version_var = tk.StringVar()
    style = ttk.Style()
    style.theme_use("clam")
    style.configure("Sheng.TCombobox", fieldbackground=C_FIELD, background=C_CARD_BG,
                    foreground=C_TEXT, arrowcolor=C_TEXT, bordercolor=C_EDGE,
                    lightcolor=C_EDGE, darkcolor=C_EDGE, selectbackground=C_FIELD,
                    selectforeground=C_TEXT)
    style.map("Sheng.TCombobox", fieldbackground=[("readonly", C_FIELD)],
              foreground=[("readonly", C_TEXT)])
    style.configure("Sheng.Horizontal.TProgressbar", troughcolor=C_FIELD, background=C_ACCENT,
                    bordercolor=C_EDGE, lightcolor=C_ACCENT, darkcolor=C_ACCENT, thickness=10)
    version_box = ttk.Combobox(root, textvariable=version_var, state="readonly",
                               style="Sheng.TCombobox", font=F_BODY)
    place(version_box, 40, 174, 380, 36)

    place(label("玩家名（离线模式）", F_LABEL, C_SUB), 40, 228, 180, 18)
    username_var = tk.StringVar(value=cfg.get("username", "Sheng"))
    place(tk.Entry(root, textvariable=username_var, font=F_BODY, bg=C_FIELD, fg=C_TEXT, bd=0,
                   insertbackground=C_TEXT, highlightthickness=1, highlightbackground=C_EDGE,
                   highlightcolor=C_ACCENT), 40, 250, 380, 38)

    progress = ttk.Progressbar(root, style="Sheng.Horizontal.TProgressbar", maximum=100)
    place(progress, 40, 312, 380, 12)
    progress_label = label("", F_SMALL, C_SUB)
    place(progress_label, 40, 328, 380, 18)

    # 发光启动按钮（Canvas）
    btn_cv = tk.Canvas(root, width=380, height=72, bg=C_CARD_BG, highlightthickness=0, bd=0, cursor="hand2")
    place(btn_cv, 40, 356, 380, 72)
    btn_state = {"hover": False, "press": False, "enabled": True}

    def draw_launch():
        btn_cv.delete("all")
        w, h = 380, 72
        if not btn_state["enabled"]:
            fill, fg = "#c7ddef", C_FAINT
        elif btn_state["press"]:
            fill, fg = C_ACCENT_PRESS, "#ffffff"
        elif btn_state["hover"]:
            fill, fg = C_ACCENT_HOVER, "#ffffff"
        else:
            fill, fg = C_ACCENT, "#ffffff"
        if btn_state["enabled"]:  # 光晕
            for pad, col in ((2, "#8fd0ff"), (6, "#b5e0ff"), (10, "#d6efff")):
                btn_cv.create_oval(pad, pad + 4, w - pad, h - pad + 2, fill=col, outline="")
        r = 30
        pts = [r, 8, w - r, 8, w - 8, 8, w - 8, r, w - 8, h - r, w - 8, h - 8, w - r, h - 8,
               r, h - 8, 8, h - 8, 8, h - r, 8, r, 8, 8]
        btn_cv.create_polygon(pts, smooth=True, fill=fill, outline="")
        btn_cv.create_text(w // 2, h // 2, text="▶  启动游戏", font=F_BTN, fill=fg)
    btn_cv.bind("<Enter>", lambda e: (btn_state.update(hover=True), draw_launch()))
    btn_cv.bind("<Leave>", lambda e: (btn_state.update(hover=False, press=False), draw_launch()))
    btn_cv.bind("<ButtonPress-1>", lambda e: (btn_state.update(press=True), draw_launch()))
    btn_cv.bind("<ButtonRelease-1>", lambda e: (btn_state.update(press=False), draw_launch(),
                                                on_launch() if btn_state["enabled"] else None))
    draw_launch()

    def small_btn(text, cmd):
        b = tk.Button(root, text=text, font=F_SMALL, bg=C_BTN, fg=C_TEXT, bd=0, relief="flat",
                      activebackground=C_BTN_ACTIVE, activeforeground=C_TEXT, cursor="hand2", command=cmd)
        b.bind("<Enter>", lambda e: b.config(bg=C_BTN_HOVER))
        b.bind("<Leave>", lambda e: b.config(bg=C_BTN))
        return b

    place(small_btn("⬇ 安装 / 修复", lambda: on_install()), 40, 446, 118, 34)
    place(small_btn("⚙ 设置", lambda: open_settings()), 171, 446, 118, 34)
    log_btn = small_btn("日志 ▾", lambda: toggle_log())
    place(log_btn, 302, 446, 118, 34)

    place(label("联机功能后续接入 EasyTier · 正版登录即将推出", F_SMALL, C_FAINT), 0, 494, 460, 18)

    # 日志（默认收起）
    log_frame = tk.Frame(root, bg=C_CARD_BG)
    log_scroll = tk.Scrollbar(log_frame, troughcolor=C_FIELD, bg=C_EDGE, activebackground=C_ACCENT)
    log_scroll.pack(side="right", fill="y")
    log_text = tk.Text(log_frame, font=(FONT, 8), bg=C_LOG_BG, fg="#24507e", bd=0, wrap="word",
                       highlightthickness=1, highlightbackground=C_EDGE,
                       yscrollcommand=log_scroll.set, state="disabled")
    log_text.pack(side="left", fill="both", expand=True)
    log_scroll.config(command=log_text.yview)
    log_open = {"on": False}

    def toggle_log():
        log_open["on"] = not log_open["on"]
        log_btn.config(text="日志 ▴" if log_open["on"] else "日志 ▾")
        layout()

    log_queue = queue.Queue()
    def log(msg):
        log_queue.put(str(msg))
    def pump_log():
        while not log_queue.empty():
            log_text.config(state="normal")
            log_text.insert("end", log_queue.get() + "\n")
            log_text.see("end")
            log_text.config(state="disabled")
        root.after(120, pump_log)
    pump_log()

    # ---------- 布局：卡片居中 ----------
    def layout(event=None):
        w, h = root.winfo_width(), root.winfo_height()
        if w < 50:
            return
        cw = 460
        ch = 640 if log_open["on"] else 540
        ch = min(ch, h - 24)
        cx, cy = (w - cw) // 2, max((h - ch) // 2, 8)
        state["card"] = (cx, cy, cw, ch)
        try:
            photo = render_bg(w, h, state["card"])
            state["photo"] = photo
            bg.delete("all")
            bg.create_image(0, 0, anchor="nw", image=photo)
        except Exception:
            bg.delete("all")
            bg.create_rectangle(0, 0, w, h, fill="#cfeaff", outline="")
            bg.create_rectangle(cx, cy, cx + cw, cy + ch, fill=C_CARD_BG, outline=C_EDGE)
        for wd, dx, dy, ww, hh in widgets:
            kw = {"x": cx + dx, "y": cy + dy}
            if ww:
                kw["width"] = ww
            if hh:
                kw["height"] = hh
            wd.place(**kw)
        if log_open["on"]:
            log_frame.place(x=cx + 40, y=cy + 522, width=380, height=max(ch - 540, 60))
        else:
            log_frame.place_forget()
    root.bind("<Configure>", layout)

    # ---------- 数据与操作 ----------
    manifest = {"versions": []}
    entries_by_label = {}
    java_var = tk.StringVar(value=cfg.get("java_path", ""))
    mem_var = tk.IntVar(value=int(cfg.get("memory_gb", 4)))
    show_snap = tk.BooleanVar(value=bool(cfg.get("show_snapshot")))

    def selected_entry():
        return entries_by_label.get(version_var.get())

    def refresh_versions():
        entries_by_label.clear()
        installed = installed_versions()
        labels = []
        for v in manifest.get("versions", []):
            if v["type"] != "release" and not show_snap.get():
                continue
            lab = v["id"] + ("   ● 已安装" if v["id"] in installed else "")
            entries_by_label[lab] = v
            labels.append(lab)
        version_box.config(values=labels)
        target = cfg.get("version") or manifest.get("latest", {}).get("release")
        for lab in labels:
            if lab.split()[0] == target:
                version_var.set(lab)
                return
        if labels:
            version_var.set(labels[0])

    def save_cfg():
        e = selected_entry()
        cfg.update(username=username_var.get().strip() or "Sheng", memory_gb=int(mem_var.get()),
                   java_path=java_var.get().strip(), show_snapshot=bool(show_snap.get()))
        if e:
            cfg["version"] = e["id"]
        save_config(cfg)

    busy = {"on": False}
    def set_busy(on):
        busy["on"] = on
        btn_state["enabled"] = not on
        draw_launch()

    def on_progress(done, total, label_text):
        root.after(0, lambda: (progress.config(value=done * 100 / max(total, 1)),
                               progress_label.config(text=label_text)))

    def do_install(entry, then_launch=False):
        def work():
            try:
                vjson = install_version(entry, log, on_progress)
                root.after(0, refresh_versions)
                if then_launch:
                    launch_game(vjson)
            except Exception as e:
                log(f"❌ {e}")
            finally:
                root.after(0, lambda: set_busy(False))
                root.after(0, lambda: progress_label.config(text=""))
        set_busy(True)
        threading.Thread(target=work, daemon=True).start()

    def launch_game(vjson):
        java_path = java_var.get().strip()
        if not java_path:
            log("❌ 未找到 Java，请在设置里选择 Java 路径。")
            log(f"   下载（Adoptium Temurin）：{ADOPTIUM_URL}")
            if not log_open["on"]:
                toggle_log()
            return
        need = vjson.get("javaVersion", {}).get("majorVersion")
        v, major = java_version_of(java_path)
        if need and major and major < need:
            log(f"⚠ 该版本需要 Java {need}，当前 Java {major}，可能启动失败")
        cmd, natives_dir = build_launch_command(vjson, java_path,
                                                username_var.get().strip() or "Sheng", int(mem_var.get()))
        _, natives = build_download_plan(vjson)
        extract_natives(natives, natives_dir)
        log(f"启动 Minecraft {vjson['id']}（离线模式）…")
        def run():
            try:
                proc = subprocess.Popen(cmd, cwd=str(DATA_DIR), stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT, text=True, errors="replace")
                for line in proc.stdout:
                    log(line.rstrip())
                log(f"游戏已退出（代码 {proc.wait()}）")
            except Exception as e:
                log(f"❌ 启动失败：{e}")
        threading.Thread(target=run, daemon=True).start()

    def on_install():
        e = selected_entry()
        if e and not busy["on"]:
            save_cfg()
            do_install(e)

    def on_launch():
        e = selected_entry()
        if not e or busy["on"]:
            return
        save_cfg()
        if e["id"] in installed_versions():
            try:
                launch_game(load_vjson(e["id"]))
            except Exception as ex:
                log(f"❌ {ex}")
        else:
            log(f"版本 {e['id']} 未安装，先自动安装…")
            do_install(e, then_launch=True)

    # ---------- 设置弹窗 ----------
    def open_settings():
        win = tk.Toplevel(root)
        win.title("sheng 设置")
        win.geometry("460x520")
        win.configure(bg=C_CARD_BG)
        win.transient(root)
        win.grab_set()

        def s_label(text, y, fg=C_SUB, font=F_LABEL):
            tk.Label(win, text=text, font=font, fg=fg, bg=C_CARD_BG).place(x=28, y=y)
        def s_btn(text, cmd, x, y, w=120, state_="normal"):
            b = tk.Button(win, text=text, font=F_SMALL, bg=C_BTN, fg=C_TEXT, bd=0, relief="flat",
                          activebackground=C_BTN_ACTIVE, activeforeground=C_TEXT, cursor="hand2",
                          state=state_, command=cmd)
            b.place(x=x, y=y, width=w, height=34)
            return b

        s_label("Java 路径", 22)
        tk.Entry(win, textvariable=java_var, font=F_SMALL, bg=C_FIELD, fg=C_TEXT, bd=0,
                 insertbackground=C_TEXT, highlightthickness=1, highlightbackground=C_EDGE,
                 highlightcolor=C_ACCENT).place(x=28, y=44, width=300, height=32)
        def pick_java():
            p = filedialog.askopenfilename(parent=win, title="选择 java / javaw 程序",
                                           filetypes=[("Java", "javaw.exe java.exe java"), ("所有文件", "*.*")])
            if p:
                java_var.set(p)
                refresh_java_info()
        s_btn("选择…", pick_java, 340, 44, 92)
        java_info = tk.Label(win, text="", font=F_SMALL, fg=C_SUB, bg=C_CARD_BG, anchor="w")
        java_info.place(x=28, y=82, width=404)
        def refresh_java_info():
            p = java_var.get().strip()
            if p:
                v, major = java_version_of(p)
                java_info.config(text=f"Java {v}（大版本 {major}）" if v else "⚠ 该路径无法运行")
            else:
                java_info.config(text=f"未检测到 Java，下载：{ADOPTIUM_URL}")
        refresh_java_info()

        s_label("分配内存", 122)
        mem_lab = tk.Label(win, text=f"{mem_var.get()} GB", font=F_BODY, fg=C_TEXT, bg=C_CARD_BG)
        mem_lab.place(x=380, y=118)
        tk.Scale(win, from_=1, to=8, orient="horizontal", variable=mem_var, showvalue=False,
                 bg=C_CARD_BG, fg=C_TEXT, troughcolor=C_FIELD, highlightthickness=0, bd=0,
                 sliderrelief="flat", activebackground=C_ACCENT,
                 command=lambda v: mem_lab.config(text=f"{int(float(v))} GB")).place(x=28, y=144, width=340)

        s_label("背景图片", 196)
        def change_bg():
            p = filedialog.askopenfilename(parent=win, title="选择背景图片",
                                           filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.webp"),
                                                      ("所有文件", "*.*")])
            if not p:
                return
            dest_dir = DATA_DIR / "backgrounds"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / ("background" + Path(p).suffix.lower())
            shutil.copyfile(p, dest)
            cfg["background"] = str(dest)
            save_config(cfg)
            layout()
            log(f"背景已更换：{Path(p).name}（下次打开自动加载）")
        def reset_bg():
            cfg["background"] = ""
            save_config(cfg)
            layout()
            log("已恢复默认天空背景")
        s_btn("🖼 更换背景", change_bg, 28, 218, 150)
        s_btn("恢复默认天空", reset_bg, 190, 218, 150)

        tk.Checkbutton(win, text="版本列表显示快照", variable=show_snap, font=F_SMALL, fg=C_TEXT,
                       bg=C_CARD_BG, selectcolor=C_FIELD, activebackground=C_CARD_BG,
                       activeforeground=C_TEXT,
                       command=lambda: (refresh_versions(), save_cfg())).place(x=28, y=272)

        s_label("账号", 314)
        s_btn("正版登录（即将推出）", lambda: None, 28, 336, 190, state_="disabled")
        s_label("正版登录需要微软应用授权，后续版本接入；现在使用离线模式。", 378, C_FAINT)

        s_label("联机", 410)
        s_label("局域网联机后续接入 EasyTier：一键开房、输房间码和朋友联机。", 432, C_FAINT)
        s_label("现在可在同一局域网内用游戏自带的「对局域网开放」。", 452, C_FAINT)

        def close():
            save_cfg()
            win.destroy()
        s_btn("保存并关闭", close, 300, 466, 132)
        win.protocol("WM_DELETE_WINDOW", close)

    # ---------- 初始化 ----------
    log(f"sheng {APP_VERSION} · 制作者：陆士圣-灵灵")
    log(f"数据目录：{DATA_DIR}")
    if not java_var.get().strip():
        p, v, major = detect_java()
        if p:
            java_var.set(p)
            log(f"检测到 Java {v}：{p}")
        else:
            log(f"未检测到 Java，启动前请安装：{ADOPTIUM_URL}")

    def load_manifest():
        try:
            m = fetch_manifest()
            manifest.update(m)
            root.after(0, refresh_versions)
            log(f"版本清单已更新，最新正式版 {m['latest']['release']}")
        except Exception as e:
            log(f"❌ 获取版本清单失败：{e}（检查网络后重启）")
            for vid in sorted(installed_versions(), reverse=True):
                manifest["versions"].append({"id": vid, "type": "release", "url": "", "sha1": None})
            root.after(0, refresh_versions)
    threading.Thread(target=load_manifest, daemon=True).start()

    root.protocol("WM_DELETE_WINDOW", lambda: (save_cfg(), root.destroy()))
    root.after(50, layout)
    root.mainloop()


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        m = fetch_manifest()
        latest = m["latest"]["release"]
        entry = next(v for v in m["versions"] if v["id"] == latest)
        print("latest release:", latest)
        vjson = http_get_json(entry["url"])
        print("mainClass:", vjson["mainClass"], "java:", vjson.get("javaVersion"))
        files, natives = build_download_plan(vjson)
        print("download files (client+libraries):", len(files), "natives jars:", len(natives))
        ap = asset_plan(vjson)
        print("asset index:", ap[1], ap[0][0])
        cmd, _ = build_launch_command(vjson, "java", "Sheng", 4)
        print("launch cmd head:", cmd[:8])
        print("offline uuid Sheng:", offline_uuid("Sheng"))
        print("SELFTEST OK")
    else:
        run_gui()
