"""FastDrive GUI (Complete):
- Permanent runtime patch for Telethon SaveBigFilePartRequest (eliminates 'file part size is invalid')
- Fast FUSE mount flags + non-blocking UI lock to open folders & files quickly
- Username / Password + Windows Hello Fingerprint login gate
- Forgot Password? -> Verify Security Question -> Reset Password
- Security button in top bar to set/update Security Question, Answer, or Password anytime
- Uses native Windows Explorer copy/paste dialog (no custom copy popup)
- Floating Upload Meter live-synced with actual upload state, progress & failed file list
- Auto-continues to the next file on error while recording failed file name + reason
- 'Error Files' tab in the app showing failed items, exact reason, and timestamp
- Close Confirmation Warning Popup (Yes to close / No to continue) when Run in Background is off
- System Tray + Auto-start + Run in Background
- Connect & Disconnect buttons
- Live partition create, rename & delete reflected immediately in Telegram
- Strict per-partition routing with live real-used space updates
- Recycle Bin & Device Activity retention (Hours/Days) + Live Uploads / Preview tab
"""
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

import asyncio, concurrent.futures, ctypes, hashlib, json, queue, subprocess, threading, time
import tkinter as tk
from tkinter import filedialog, messagebox, simpledialog, ttk

# ---------- FIX 1: Permanent Telegram SaveBigFilePartRequest Patch ----------
# Applied BEFORE fastdrive is imported so any 'from telethon... import SaveBigFilePartRequest'
# inside fastdrive.py receives the safe 512 KB version automatically.
TG_PART_SIZE = 512 * 1024

try:
    import telethon.tl.functions.upload as _tg_upload
    _OrigSaveBig = _tg_upload.SaveBigFilePartRequest

    class _SafeSaveBigFilePartRequest(_OrigSaveBig):
        def __init__(self, file_id, file_part, file_total_parts, bytes):
            data = bytes
            if data is not None:
                if len(data) > TG_PART_SIZE:
                    data = data[:TG_PART_SIZE]
                elif len(data) > 0 and (TG_PART_SIZE % len(data) != 0):
                    if file_part + 1 < file_total_parts:
                        data = data.ljust(TG_PART_SIZE, b"\x00")
            super().__init__(
                file_id=file_id,
                file_part=file_part,
                file_total_parts=file_total_parts,
                bytes=data,
            )

    _tg_upload.SaveBigFilePartRequest = _SafeSaveBigFilePartRequest
except Exception:
    pass

import fastdrive as fd
from fastdrive_fuse import FastDriveFS

fd.PART = TG_PART_SIZE
for _attr in ("CHUNK_SIZE", "PART_SIZE", "UPLOAD_PART_SIZE", "MAX_PART_SIZE"):
    if hasattr(fd, _attr):
        try:
            setattr(fd, _attr, TG_PART_SIZE)
        except Exception:
            pass

try:
    if hasattr(fd, "SaveBigFilePartRequest"):
        fd.SaveBigFilePartRequest = _tg_upload.SaveBigFilePartRequest
except Exception:
    pass

try:
    import pystray
    from PIL import Image, ImageDraw
    HAS_TRAY = True
except ImportError:
    HAS_TRAY = False

CONFIG = fd.HOME / "config.json"
AUTH_FILE = fd.HOME / "auth.json"
GB_BYTES = 1024 ** 3
POOL_TOTAL_GB = 1024 * 1024

ui = queue.Queue()
mounted_drives = {}
partitions = []
tray_icon = None
float_win = None
dark_mode = True
_last_sync_ts = 0.0
_last_backup_ts = 0.0
_last_trash_check_ts = 0.0
_last_used_refresh_ts = 0.0
_last_error_msg = ""
_last_error_ts = 0.0

# Track failed uploads: list of dicts {"drive", "name", "reason", "time"}
failed_uploads = []
_failed_lock = threading.Lock()


def record_failed_upload(drive: str, filename: str, reason: str):
    """Record a failed upload item so both the Error Files tab and Floating Meter display it live."""
    global _last_error_msg, _last_error_ts
    ts_str = time.strftime("%H:%M:%S")
    clean_reason = str(reason).strip().replace("\n", " ")[:180]
    _last_error_msg = f"{filename}: {clean_reason}"
    _last_error_ts = time.time()
    with _failed_lock:
        if failed_uploads and failed_uploads[0]["name"] == filename and failed_uploads[0]["reason"] == clean_reason:
            failed_uploads[0]["time"] = ts_str
        else:
            failed_uploads.insert(0, {
                "drive": drive,
                "name": filename,
                "reason": clean_reason,
                "time": ts_str,
            })
        if len(failed_uploads) > 200:
            del failed_uploads[200:]
    ui.put(refresh_error_files_ui)


def clear_failed_uploads():
    global _last_error_msg, _last_error_ts
    with _failed_lock:
        failed_uploads.clear()
    _last_error_msg = ""
    _last_error_ts = 0.0
    refresh_error_files_ui()


def refresh_error_files_ui():
    if "error_tree" not in globals():
        return
    for row in error_tree.get_children():
        error_tree.delete(row)
    with _failed_lock:
        items = list(failed_uploads)
    for item in items:
        error_tree.insert("", "end", values=(item["drive"], item["name"], item["reason"], item["time"]))
    error_count_var.set(f"Failed Files: {len(items)}")

    if float_win and "float_err_list" in globals():
        float_err_list.delete(0, "end")
        for item in items[:5]:
            short_reason = item["reason"][:44] + ("..." if len(item["reason"]) > 44 else "")
            float_err_list.insert("end", f"X [{item['time']}] {item['name']} - {short_reason}")


def copy_selected_error():
    sel = error_tree.selection()
    if not sel:
        return
    vals = error_tree.item(sel[0])["values"]
    txt = f"Drive: {vals[0]} | File: {vals[1]} | Reason: {vals[2]} | Time: {vals[3]}"
    root.clipboard_clear()
    root.clipboard_append(txt)


# ---------- Login Gate: Username + Password + Security Question + Fingerprint ----------

def _hash_val(val: str) -> str:
    return hashlib.sha256(f"fastdrive_salt::{val.strip()}".encode("utf-8")).hexdigest()


def verify_windows_hello() -> bool:
    ps_script = (
        "$ErrorActionPreference='Stop';"
        "Add-Type -AssemblyName System.Runtime.WindowsRuntime;"
        "$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | ? { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0];"
        "Function Await($WinRtTask, $ResultType) { $asTask = $asTaskGeneric.MakeGenericMethod($ResultType); $netTask = $asTask.Invoke($null, @($WinRtTask)); $netTask.Wait(-1) | Out-Null; $netTask.Result };"
        "[Windows.Security.Credentials.UI.UserConsentVerifier,Windows.Security.Credentials.UI,ContentType=WindowsRuntime] | Out-Null;"
        "$res = Await ([Windows.Security.Credentials.UI.UserConsentVerifier]::RequestVerificationAsync('Verify identity to unlock FastDrive')) ([Windows.Security.Credentials.UI.UserConsentVerificationResult]);"
        "if ($res -eq 'Verified') { exit 0 } else { exit 1 }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            timeout=60
        )
        return proc.returncode == 0
    except Exception:
        return False


def show_login_gate() -> bool:
    fd.HOME.mkdir(parents=True, exist_ok=True)
    is_setup = not AUTH_FILE.exists()
    auth_data = {}
    if not is_setup:
        try:
            auth_data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        except Exception:
            is_setup = True

    gate = tk.Tk()
    gate.title("FastDrive — Security Login")
    gate.geometry("400x410" if is_setup else "400x325")
    gate.configure(bg="#0f172a")
    gate.resizable(False, False)
    result = {"ok": False}

    tk.Label(
        gate,
        text="Create FastDrive Login" if is_setup else "FastDrive Locked",
        bg="#0f172a", fg="#38bdf8", font=("Segoe UI", 13, "bold")
    ).pack(pady=(16, 4))
    tk.Label(
        gate,
        text="Set credentials & security question" if is_setup else "Enter credentials or verify fingerprint",
        bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 9)
    ).pack(pady=(0, 10))

    frm = tk.Frame(gate, bg="#0f172a")
    frm.pack(padx=30, fill="x")

    tk.Label(frm, text="Username:", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    u_var = tk.StringVar(value=auth_data.get("username", ""))
    tk.Entry(frm, textvariable=u_var, bg="#1e293b", fg="white", insertbackground="white").pack(fill="x", pady=(2, 8))

    tk.Label(frm, text="Password:", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    p_var = tk.StringVar()
    p_entry = tk.Entry(frm, textvariable=p_var, show="*", bg="#1e293b", fg="white", insertbackground="white")
    p_entry.pack(fill="x", pady=(2, 8))

    sq_var = tk.StringVar(value=auth_data.get("security_question", "What is your favorite movie or pet name?"))
    sa_var = tk.StringVar()
    if is_setup:
        tk.Label(frm, text="Security Question (for password reset):", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
        tk.Entry(frm, textvariable=sq_var, bg="#1e293b", fg="white", insertbackground="white").pack(fill="x", pady=(2, 8))
        tk.Label(frm, text="Security Answer:", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
        tk.Entry(frm, textvariable=sa_var, bg="#1e293b", fg="white", insertbackground="white").pack(fill="x", pady=(2, 8))

    err_var = tk.StringVar(value="")
    tk.Label(gate, textvariable=err_var, bg="#0f172a", fg="#f87171", font=("Segoe UI", 8, "bold")).pack(pady=(2, 4))

    def submit_pw(_e=None):
        u = u_var.get().strip()
        p = p_var.get()
        if not u or not p:
            err_var.set("Username and password are required.")
            return
        if is_setup:
            sq = sq_var.get().strip()
            sa = sa_var.get().strip()
            if not sq or not sa:
                err_var.set("Please set a security question and answer.")
                return
            AUTH_FILE.write_text(json.dumps({
                "username": u,
                "password_hash": _hash_val(p),
                "security_question": sq,
                "security_answer_hash": _hash_val(sa.lower()),
            }, indent=2), encoding="utf-8")
            result["ok"] = True
            gate.destroy()
        else:
            if u == auth_data.get("username") and _hash_val(p) == auth_data.get("password_hash"):
                result["ok"] = True
                gate.destroy()
            else:
                err_var.set("Invalid username or password. Access denied.")

    def try_fingerprint():
        err_var.set("Waiting for Windows Hello fingerprint...")
        gate.update()
        if verify_windows_hello():
            result["ok"] = True
            gate.destroy()
        else:
            err_var.set("Fingerprint mismatch or cancelled. Access denied.")

    def forgot_password():
        sq = auth_data.get("security_question")
        ans_hash = auth_data.get("security_answer_hash")
        if not sq or not ans_hash:
            messagebox.showwarning("Forgot Password", "No security question was configured.", parent=gate)
            return
        given = simpledialog.askstring("Security Verification", f"Security Question:\n{sq}", parent=gate)
        if not given:
            return
        if _hash_val(given.strip().lower()) == ans_hash:
            new_pw = simpledialog.askstring("Reset Password", "Answer verified! Enter a new password:", show="*", parent=gate)
            if new_pw and new_pw.strip():
                auth_data["password_hash"] = _hash_val(new_pw)
                AUTH_FILE.write_text(json.dumps(auth_data, indent=2), encoding="utf-8")
                messagebox.showinfo("Password Reset", "Password updated successfully! You can now log in.", parent=gate)
                err_var.set("Password reset! Enter your new password.")
        else:
            err_var.set("Incorrect security answer. Reset denied.")

    p_entry.bind("<Return>", submit_pw)
    btns = tk.Frame(gate, bg="#0f172a")
    btns.pack(pady=8)
    tk.Button(
        btns, text="Save & Enter" if is_setup else "Login", command=submit_pw,
        bg="#2563eb", fg="white", relief="flat", padx=18, pady=5, font=("Segoe UI", 9, "bold")
    ).pack(side="left", padx=4)
    if not is_setup:
        tk.Button(
            btns, text="Fingerprint (Hello)", command=try_fingerprint,
            bg="#0f766e", fg="white", relief="flat", padx=14, pady=5, font=("Segoe UI", 9, "bold")
        ).pack(side="left", padx=4)
        tk.Button(
            gate, text="Forgot Password?", command=forgot_password,
            bg="#0f172a", fg="#38bdf8", relief="flat", font=("Segoe UI", 9, "underline"), cursor="hand2"
        ).pack(pady=(2, 0))

    gate.mainloop()
    return result["ok"]


def open_security_settings():
    """Let the user configure/update their security question, answer, or password anytime."""
    fd.HOME.mkdir(parents=True, exist_ok=True)
    auth_data = {}
    if AUTH_FILE.exists():
        try:
            auth_data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass

    win = tk.Toplevel(root)
    win.title("FastDrive — Security Question & Password")
    win.geometry("400x360")
    win.configure(bg="#0f172a")
    win.resizable(False, False)

    tk.Label(win, text="Security Settings", bg="#0f172a", fg="#38bdf8",
             font=("Segoe UI", 12, "bold")).pack(pady=(14, 6))

    frm = tk.Frame(win, bg="#0f172a")
    frm.pack(padx=26, fill="x")

    tk.Label(frm, text="Current Password (required):", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    cur_pw = tk.StringVar()
    tk.Entry(frm, textvariable=cur_pw, show="*", bg="#1e293b", fg="white",
             insertbackground="white").pack(fill="x", pady=(2, 8))

    tk.Label(frm, text="Security Question:", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    sq_var = tk.StringVar(value=auth_data.get("security_question", "What is your favorite movie or pet name?"))
    tk.Entry(frm, textvariable=sq_var, bg="#1e293b", fg="white",
             insertbackground="white").pack(fill="x", pady=(2, 8))

    tk.Label(frm, text="Security Answer:", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    sa_var = tk.StringVar()
    tk.Entry(frm, textvariable=sa_var, bg="#1e293b", fg="white",
             insertbackground="white").pack(fill="x", pady=(2, 8))

    tk.Label(frm, text="New Password (leave blank to keep current):", bg="#0f172a", fg="#f8fafc").pack(anchor="w")
    new_pw = tk.StringVar()
    tk.Entry(frm, textvariable=new_pw, show="*", bg="#1e293b", fg="white",
             insertbackground="white").pack(fill="x", pady=(2, 8))

    msg_var = tk.StringVar(value="")
    tk.Label(win, textvariable=msg_var, bg="#0f172a", fg="#f87171",
             font=("Segoe UI", 8, "bold")).pack(pady=(0, 4))

    def save_security():
        if auth_data.get("password_hash") and _hash_val(cur_pw.get()) != auth_data.get("password_hash"):
            msg_var.set("Current password is incorrect.")
            return
        sq = sq_var.get().strip()
        sa = sa_var.get().strip()
        if not sq or not sa:
            msg_var.set("Security question and answer are required.")
            return
        auth_data["security_question"] = sq
        auth_data["security_answer_hash"] = _hash_val(sa.lower())
        if new_pw.get().strip():
            auth_data["password_hash"] = _hash_val(new_pw.get())
        AUTH_FILE.write_text(json.dumps(auth_data, indent=2), encoding="utf-8")
        messagebox.showinfo("Saved", "Security question & settings updated!", parent=win)
        win.destroy()

    tk.Button(win, text="Save Security Settings", command=save_security,
              bg="#2563eb", fg="white", relief="flat", padx=16, pady=5,
              font=("Segoe UI", 9, "bold")).pack(pady=6)


# ---------- Helper Functions ----------

def _part_gb(p: dict) -> float:
    if "gb" in p:
        return float(p["gb"])
    return float(p.get("tb", 512)) * 1024.0


def _fmt_size_gb(gb: float) -> str:
    if gb >= 1024.0:
        return f"{gb / 1024.0:.2f} TB" if (gb % 1024) else f"{int(gb // 1024)} TB"
    return f"{int(gb)} GB" if gb.is_integer() else f"{gb:.1f} GB"


def get_windows_used_letters():
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        return {f"{c}:" for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ") if bitmask & (1 << i)}
    except Exception:
        return {"C:"}


def set_windows_autostart(enabled: bool):
    startup_dir = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
    vbs_path = os.path.join(startup_dir, "FastDrive_AutoStart.vbs")
    try:
        import winreg
        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                pyw = sys.executable.replace("python.exe", "pythonw.exe")
                if not os.path.exists(pyw):
                    pyw = sys.executable
                script = os.path.abspath(__file__)
                vbs = (
                    'WScript.Sleep 5000\r\n'
                    'Set WshShell = CreateObject("WScript.Shell")\r\n'
                    f'WshShell.CurrentDirectory = "{APP_DIR}"\r\n'
                    f'WshShell.Run """{pyw}"" ""{script}"" --autostart", 0, False\r\n'
                )
                if os.path.isdir(startup_dir):
                    with open(vbs_path, "w", encoding="utf-8") as f:
                        f.write(vbs)
                winreg.SetValueEx(key, "FastDriveVirtualDrive", 0, winreg.REG_SZ, f'wscript.exe "{vbs_path}"')
                return True
            else:
                try:
                    winreg.DeleteValue(key, "FastDriveVirtualDrive")
                except FileNotFoundError:
                    pass
                if os.path.exists(vbs_path):
                    os.remove(vbs_path)
                return True
    except Exception as ex:
        print("Auto-start error:", ex)
        return False


def is_autostart_active():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "FastDriveVirtualDrive")
            return bool(val)
    except Exception:
        return False


def load_config():
    if CONFIG.exists():
        try:
            return json.loads(CONFIG.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_config():
    fd.HOME.mkdir(parents=True, exist_ok=True)
    data = {
        "api_id": api_id.get().strip(),
        "api_hash": api_hash.get().strip(),
        "cache_dir": cache_dir.get().strip(),
        "autostart": autostart_var.get(),
        "run_in_bg": run_in_bg_var.get(),
        "enc_enabled": enc_var.get(),
        "bw_limit": bw_limit_var.get(),
        "dark_mode": dark_mode,
        "sync_interval": sync_interval_var.get(),
        "activity_val": act_val_var.get(),
        "activity_unit": act_unit_var.get(),
        "trash_value": trash_val_var.get(),
        "trash_unit": trash_unit_var.get(),
        "backup_enabled": backup_enabled_var.get(),
        "backup_folder": backup_folder_var.get(),
        "backup_drive": backup_drive_var.get(),
        "backup_interval_min": backup_interval_var.get(),
        "partitions": partitions,
    }
    CONFIG.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _fmt_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024.0
        if n < 1024.0:
            return f"{n:.2f} {unit}"
    return f"{n:.2f} PB"


def get_real_used_bytes(drive_letter: str) -> int:
    letter = drive_letter.rstrip(":").upper()
    prefix = f"/__partitions__/{letter}/"
    try:
        if fd.lock.acquire(timeout=0.05):
            try:
                return sum(e.size for p, e in fd.files.items() if p.startswith(prefix))
            finally:
                fd.lock.release()
    except Exception:
        pass
    return 0


# ---------- Theme ----------

def apply_theme():
    style = ttk.Style(root)
    style.theme_use("clam")
    if dark_mode:
        bg, fg, card, accent, entry_bg = "#0f172a", "#f8fafc", "#1e293b", "#38bdf8", "#0f172a"
        log_bg, log_fg, hdr_bg = "#0b1120", "#e2e8f0", "#1e293b"
        theme_btn.config(text="Light Mode")
    else:
        bg, fg, card, accent, entry_bg = "#f1f5f9", "#0f172a", "#ffffff", "#0284c7", "#ffffff"
        log_bg, log_fg, hdr_bg = "#ffffff", "#0f172a", "#e2e8f0"
        theme_btn.config(text="Dark Mode")

    root.configure(bg=bg)
    style.configure("TFrame", background=bg)
    style.configure("TLabelframe", background=bg, foreground=accent)
    style.configure("TLabelframe.Label", background=bg, foreground=accent, font=("Segoe UI", 9, "bold"))
    style.configure("TLabel", background=bg, foreground=fg)
    style.configure("TCheckbutton", background=bg, foreground=fg)
    style.configure("TButton", background=card, foreground=fg, padding=4)
    style.map("TButton", background=[("active", "#334155" if dark_mode else "#cbd5e1")])
    style.configure("TEntry", fieldbackground=entry_bg, foreground=fg, insertcolor=fg)
    style.configure("TCombobox", fieldbackground=entry_bg, foreground=fg)
    style.configure("TNotebook", background=bg, borderwidth=0)
    style.configure("TNotebook.Tab", background=card, foreground=fg, padding=[8, 4])
    style.map("TNotebook.Tab", background=[("selected", "#2563eb")], foreground=[("selected", "white")])
    style.configure("Treeview", background=card, foreground=fg, fieldbackground=card, rowheight=22)
    style.configure("Treeview.Heading", background=hdr_bg, foreground=fg, font=("Segoe UI", 9, "bold"))
    style.map("Treeview", background=[("selected", "#2563eb")])

    log_header.configure(bg=hdr_bg)
    live_queue_lbl.configure(bg=hdr_bg, fg=fg)
    log.configure(bg=log_bg, fg=log_fg, insertbackground=fg)
    drop_label.configure(bg=card, fg=accent)


def toggle_theme():
    global dark_mode
    dark_mode = not dark_mode
    apply_theme()
    save_config()


# ---------- Pause / Resume / Stop ----------

def toggle_pause_uploads():
    if fd.is_uploads_paused():
        fd.resume_all_uploads()
        pause_btn.config(text="Pause Upload")
    else:
        fd.pause_all_uploads()
        pause_btn.config(text="Resume Upload")


def stop_uploads_action():
    global _last_error_msg, _last_error_ts
    _last_error_msg = ""
    _last_error_ts = 0.0
    fd.stop_all_uploads()
    pause_btn.config(text="Pause Upload")


# ---------- System Tray & Upgraded Floating Meter ----------

def _make_tray_image():
    img = Image.new("RGB", (64, 64), "#0f172a")
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([8, 16, 56, 48], radius=6, fill="#2563eb")
    d.ellipse([16, 26, 28, 38], fill="#38bdf8")
    d.rectangle([34, 29, 48, 35], fill="white")
    return img


def setup_tray():
    global tray_icon
    if not HAS_TRAY or tray_icon:
        return
    menu = pystray.Menu(
        pystray.MenuItem("Show FastDrive", lambda: ui.put(root.deiconify), default=True),
        pystray.MenuItem("Toggle Floating Meter", lambda: ui.put(toggle_float_meter)),
        pystray.MenuItem("Pause / Resume Upload", lambda: ui.put(toggle_pause_uploads)),
        pystray.MenuItem("Stop All Uploads", lambda: ui.put(stop_uploads_action)),
        pystray.MenuItem("Mount All", lambda: ui.put(lambda: mount_all_partitions(False))),
        pystray.MenuItem("Unmount All", lambda: ui.put(unmount_all)),
        pystray.MenuItem("Exit FastDrive", lambda: ui.put(real_exit)),
    )
    tray_icon = pystray.Icon("FastDrive", _make_tray_image(), "FastDrive 1 PB", menu)
    tray_icon.run_detached()


def create_floating_meter():
    global float_win, float_title_lbl, float_done_lbl, float_err_list
    float_win = tk.Toplevel(root)
    float_win.title("FastDrive Upload Meter")
    float_win.geometry("420x250+20+20")
    float_win.attributes("-topmost", True)
    float_win.configure(bg="#0f172a")
    float_win.protocol("WM_DELETE_WINDOW", float_win.withdraw)

    float_title_lbl = tk.Label(float_win, textvariable=float_title_var, bg="#0f172a", fg="#38bdf8",
                               font=("Segoe UI", 9, "bold"), anchor="w")
    float_title_lbl.pack(fill="x", padx=10, pady=(6, 0))
    tk.Label(float_win, textvariable=float_speed_var, bg="#0f172a", fg="white",
             font=("Consolas", 9), anchor="w").pack(fill="x", padx=10, pady=2)
    tk.Label(float_win, textvariable=float_counts_var, bg="#0f172a", fg="#facc15",
             font=("Consolas", 9, "bold"), anchor="w").pack(fill="x", padx=10, pady=1)
    float_done_lbl = tk.Label(float_win, textvariable=float_done_var, bg="#0f172a", fg="#4ade80",
                              font=("Segoe UI", 8, "bold"), anchor="w")
    float_done_lbl.pack(fill="x", padx=10, pady=(0, 3))

    tk.Label(float_win, text="Failed / Error Files (auto-continues to next file):",
             bg="#0f172a", fg="#f87171", font=("Segoe UI", 8, "bold"), anchor="w").pack(fill="x", padx=10)
    float_err_list = tk.Listbox(
        float_win, height=4, bg="#1e293b", fg="#fca5a5",
        selectbackground="#991b1b", relief="flat", font=("Consolas", 8)
    )
    float_err_list.pack(fill="both", expand=True, padx=10, pady=(2, 4))

    f_btns = tk.Frame(float_win, bg="#0f172a")
    f_btns.pack(fill="x", padx=10, pady=(0, 6))
    tk.Button(f_btns, text="Pause / Resume", command=toggle_pause_uploads,
              bg="#1e293b", fg="white", relief="flat", padx=8, pady=2).pack(side="left")
    tk.Button(f_btns, text="Stop Upload", command=stop_uploads_action,
              bg="#991b1b", fg="white", relief="flat", padx=8, pady=2).pack(side="left", padx=6)
    tk.Button(f_btns, text="Clear Errors", command=clear_failed_uploads,
              bg="#334155", fg="white", relief="flat", padx=8, pady=2).pack(side="left")
    tk.Button(f_btns, text="View Error Tab", command=lambda: (root.deiconify(), part_nb.select(err_tab)),
              bg="#0f766e", fg="white", relief="flat", padx=8, pady=2).pack(side="right")
    float_win.withdraw()


def toggle_float_meter():
    if float_win.state() == "withdrawn":
        float_win.deiconify()
    else:
        float_win.withdraw()


# ---------- Upload Queue & Auto-Backup (Auto-continues on error) ----------

def _upload_local_file_with_retry(local_path: str, target_drive: str, rel_subpath: str, max_retries=3):
    global _last_error_msg, _last_error_ts
    letter = target_drive.rstrip(":").upper()
    fname = os.path.basename(local_path)
    vpath = f"/__partitions__/{letter}/{rel_subpath.replace(os.sep, '/').lstrip('/')}"
    start_gen = fd._stop_generation
    fd.PART = TG_PART_SIZE
    last_ex = None

    for attempt in range(1, max_retries + 1):
        if fd._stop_generation != start_gen:
            return False
        try:
            with fd.lock:
                fd.add_folders(fd.parent(vpath))
                e = fd.files.get(vpath) or fd.Entry()
                e.version += 1
                ver = e.version
                fd.files[vpath] = e

            streamer = fd.DirectStreamUpload(vpath, ver)
            offset = 0
            with open(local_path, "rb") as f:
                while True:
                    if fd._stop_generation != start_gen:
                        streamer.abort()
                        return False
                    buf = bytearray()
                    while len(buf) < TG_PART_SIZE:
                        piece = f.read(TG_PART_SIZE - len(buf))
                        if not piece:
                            break
                        buf.extend(piece)
                    if not buf:
                        break
                    chunk = bytes(buf)
                    streamer.write(offset, chunk)
                    offset += len(chunk)
            sent_msgs = streamer.finish()
            with fd.lock:
                if sent_msgs:
                    e.msgs = sent_msgs
                    e.msg = sent_msgs[0]
                    e.msg_ids = [m.id for m in sent_msgs]
                    e.encrypted = streamer.encrypted
                    e.ch = streamer.target_channel
                e.size = offset
                e.mtime = os.path.getmtime(local_path)
            fd.save_index_cache()
            _last_error_msg = ""
            ui.put(refresh_partition_ui)
            return True
        except Exception as ex:
            last_ex = ex
            if fd._stop_generation != start_gen:
                return False
            print(f"[FAILED] [RETRY {attempt}/{max_retries}] {fname}: {ex}")
            if attempt < max_retries:
                time.sleep(2)

    if last_ex is not None:
        record_failed_upload(f"{letter}:", fname, str(last_ex))
    return False


def _selected_drive_letter():
    sel = part_tree.selection()
    if sel:
        return part_tree.item(sel[0])["values"][0]
    return partitions[0]["letter"] if partitions else None


def queue_files_dialog():
    if fd.client is None:
        return messagebox.showwarning("FastDrive", "Please click Connect first.")
    drv = _selected_drive_letter()
    if not drv:
        return messagebox.showwarning("FastDrive", "Add a partition first.")
    paths = filedialog.askopenfilenames(title=f"Select files to upload to {drv}")
    if not paths:
        return

    def worker():
        for p in paths:
            try:
                _upload_local_file_with_retry(p, drv, os.path.basename(p))
            except Exception as ex:
                record_failed_upload(drv, os.path.basename(p), str(ex))

    threading.Thread(target=worker, daemon=True).start()


def queue_folder_dialog():
    if fd.client is None:
        return messagebox.showwarning("FastDrive", "Please click Connect first.")
    drv = _selected_drive_letter()
    if not drv:
        return messagebox.showwarning("FastDrive", "Add a partition first.")
    folder = filedialog.askdirectory(title=f"Select folder to upload to {drv}")
    if not folder:
        return
    base = os.path.basename(folder.rstrip("\\/"))

    def worker():
        for r, _, fnames in os.walk(folder):
            for fn in fnames:
                full = os.path.join(r, fn)
                rel = os.path.join(base, os.path.relpath(full, folder))
                try:
                    _upload_local_file_with_retry(full, drv, rel)
                except Exception as ex:
                    record_failed_upload(drv, fn, str(ex))

    threading.Thread(target=worker, daemon=True).start()


def choose_backup_folder():
    sel = filedialog.askdirectory(title="Select local folder to auto-backup")
    if sel:
        backup_folder_var.set(sel)
        save_config()


def run_auto_backup_now():
    if not fd.client:
        return
    src = backup_folder_var.get().strip()
    drv = backup_drive_var.get().strip() or _selected_drive_letter()
    if not (src and os.path.isdir(src) and drv):
        return

    def worker():
        letter = drv.rstrip(":").upper()
        for r, _, fnames in os.walk(src):
            for fn in fnames:
                full = os.path.join(r, fn)
                rel = os.path.join("AutoBackup", os.path.relpath(full, src))
                vpath = f"/__partitions__/{letter}/{rel.replace(os.sep, '/').lstrip('/')}"
                local_mtime = os.path.getmtime(full)
                with fd.lock:
                    existing = fd.files.get(vpath)
                if existing and existing.mtime >= local_mtime - 1:
                    continue
                try:
                    _upload_local_file_with_retry(full, drv, rel)
                except Exception as ex:
                    record_failed_upload(drv, fn, str(ex))

    threading.Thread(target=worker, daemon=True).start()


# ---------- Live Uploads / Preview Tab ----------

def refresh_live_uploads_ui():
    items = fd.get_active_upload_list()
    for row in live_up_tree.get_children():
        live_up_tree.delete(row)
    for vpath, info in items:
        clean = vpath.replace("/__partitions__/", "")
        drv = clean[0] + ":"
        live_up_tree.insert("", "end", values=(drv, info["name"], _fmt_bytes(info["size"]), info["status"]))
    q_cnt, u_cnt, c_cnt, _, _ = fd.get_stats()
    with _failed_lock:
        f_cnt = len(failed_uploads)
    live_up_summary_var.set(f"Active / Remaining: {q_cnt + u_cnt}   |   Completed: {c_cnt}   |   Failed: {f_cnt}")


def preview_file_dialog():
    drv = _selected_drive_letter()
    if not drv or drv not in mounted_drives:
        return messagebox.showinfo("Preview", "Mount the selected partition first to preview files.")
    path = filedialog.askopenfilename(initialdir=drv + "\\", title=f"Select a file on {drv} to Preview / Play")
    if path and os.path.exists(path):
        os.startfile(path)


# ---------- Recycle Bin & Activity ----------

def apply_retention_settings():
    try:
        tval = float(trash_val_var.get().strip())
        fd.trash_retention_hours = tval * 24.0 if trash_unit_var.get() == "Days" else tval
    except ValueError:
        pass
    try:
        aval = float(act_val_var.get().strip())
        fd.activity_retention_hours = aval * 24.0 if act_unit_var.get() == "Days" else aval
    except ValueError:
        pass


def refresh_trash_ui():
    for row in trash_tree.get_children():
        trash_tree.delete(row)
    with fd.lock:
        items = list(fd.trash_files.items())
    for vpath, rec in items:
        e = rec["entry"]
        ts_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(rec["deleted_at"]))
        trash_tree.insert("", "end", iid=vpath, values=(vpath, _fmt_bytes(e.size), ts_str))


def restore_selected_trash():
    for vp in trash_tree.selection():
        fd.restore_from_trash(vp)
    refresh_trash_ui()
    refresh_partition_ui()


def delete_selected_trash_permanently():
    sel = trash_tree.selection()
    if not sel or not messagebox.askyesno("Permanent Delete", "Permanently delete selected file(s) from Telegram?"):
        return
    for vp in sel:
        fd.permanently_delete_trash_item(vp)
    refresh_trash_ui()


def empty_trash_ui():
    if messagebox.askyesno("Empty Recycle Bin", "Permanently delete ALL Recycle Bin files from Telegram?"):
        fd.empty_trash()
        refresh_trash_ui()


def refresh_activity_ui():
    for row in activity_tree.get_children():
        activity_tree.delete(row)
    with fd.lock:
        items = list(fd.activity_log)
    for item in items:
        activity_tree.insert("", "end", values=(item["device"], item["drive"], item["action"], item["time"]))


def manual_sync_devices():
    def worker():
        fd.sync_device_events_from_telegram()
        ui.put(refresh_activity_ui)
    threading.Thread(target=worker, daemon=True).start()


def clear_all_activity_ui():
    if messagebox.askyesno("Clear Activity", "Delete ALL device activity logs?"):
        threading.Thread(target=lambda: (fd.clear_all_device_activity(), ui.put(refresh_activity_ui)), daemon=True).start()


# ---------- Connect / Disconnect (with Live Log -> Error Files & Meter Sync) ----------

class LogRedirector:
    def write(self, text):
        global _last_error_msg, _last_error_ts
        if text:
            stripped = text.strip()
            if stripped:
                upper = stripped.upper()
                if "[FAILED]" in upper or "[RELEASE ERROR]" in upper or "[ERROR]" in upper or "INVALID" in upper:
                    drv = "-"
                    fname = "Upload"
                    reason = stripped
                    if "/__partitions__/" in stripped:
                        try:
                            after = stripped.split("/__partitions__/", 1)[1]
                            drv = after[0] + ":"
                            rest = after[2:]
                            if ":" in rest:
                                fname, reason = rest.split(":", 1)
                            else:
                                fname = rest
                            fname = fname.strip()
                            reason = reason.strip()
                        except Exception:
                            pass
                    record_failed_upload(drv, fname, reason)
                elif "UPLOADED" in upper or "COMPLETED" in upper:
                    _last_error_msg = ""
                    _last_error_ts = 0.0
            ui.put(lambda t=text: (log.insert("end", t), log.see("end")))
    def flush(self):
        pass


def clear_completed_logs():
    global _last_error_msg, _last_error_ts
    _last_error_msg = ""
    _last_error_ts = 0.0
    fd.reset_completed()
    log.delete("1.0", "end")


def ask(prompt, secret=False):
    async def wait():
        answer = concurrent.futures.Future()
        ui.put(lambda: (
            root.deiconify(),
            answer.set_result(
                simpledialog.askstring("Telegram Login", prompt, show="*" if secret else "", parent=root) or "")
        ))
        return await asyncio.wrap_future(answer)
    return wait


def apply_runtime_settings():
    fd.encryption_enabled = enc_var.get()
    fd.encryption_password = enc_pass_var.get()
    val = int(round(bw_limit_var.get()))
    fd.upload_limit_mbps = float(val)
    bw_val_var.set("Unlimited" if val == 0 else f"{val} MB/s")
    apply_retention_settings()


async def backend(api_id_value, api_hash_value, auto_mount_all=False):
    try:
        phone = ask("Phone number with country code")
        code = ask("Login code")
        password = ask("2-step password", True)
        await fd.connect(api_id_value, api_hash_value, partitions_cfg=partitions,
                         phone=phone, code_callback=code, password=password)
        fd.PART = TG_PART_SIZE
        print(f"Connected as [{fd.DEVICE_NAME}]. Indexed {len(fd.files)} files, {len(fd.trash_files)} in Recycle Bin.")
        threading.Thread(target=manual_sync_devices, daemon=True).start()
        ui.put(lambda: (
            connect_btn.config(state="disabled"),
            disconnect_btn.config(state="normal"),
            mount_single_btn.config(state="normal"),
            mount_all_btn.config(state="normal"),
            format_btn.config(state="normal"),
            status.set("Connected"),
            refresh_partition_ui(),
            refresh_trash_ui(),
            mount_all_partitions(open_explorer=False) if auto_mount_all else None
        ))
        await asyncio.Event().wait()
    except Exception as ex:
        print("Backend error:", ex)
        ui.put(lambda: (
            status.set("Not connected"),
            connect_btn.config(state="normal"),
            disconnect_btn.config(state="disabled"),
        ))


def connect(auto_mount_all=False):
    try:
        number = int(api_id.get().strip())
    except ValueError:
        if not auto_mount_all:
            messagebox.showerror("FastDrive", "API ID must be a number.")
        return
    secret = api_hash.get().strip()
    apply_runtime_settings()
    fd.set_cache_dir(cache_dir.get().strip())
    save_config()
    connect_btn.config(state="disabled")
    status.set("Connecting...")
    threading.Thread(target=lambda: asyncio.run(backend(number, secret, auto_mount_all)), daemon=True).start()


def disconnect():
    if mounted_drives:
        unmount_all()
    disconnect_btn.config(state="disabled")
    mount_single_btn.config(state="disabled")
    mount_all_btn.config(state="disabled")
    format_btn.config(state="disabled")
    status.set("Disconnecting...")

    def worker():
        fd.disconnect_sync()
        ui.put(lambda: (
            status.set("Disconnected"),
            connect_btn.config(state="normal"),
            refresh_partition_ui(),
        ))

    threading.Thread(target=worker, daemon=True).start()


# ---------- FIX 2: Fast FUSE Mount (stops Explorer 'Not Responding' freeze) ----------

def _run_fuse(drive, label, fs):
    try:
        from fuse import FUSE
        print(f"Mounted {drive} ({label}) on {fd.DEVICE_NAME}")
        fd.log_device_event(drive, "MOUNTED")
        ui.put(refresh_activity_ui)
        FUSE(
            fs, drive, foreground=True, nothreads=False,
            volname=label, FileSystemName="NTFS",
            VolumeInfoTimeout=60000, DirInfoTimeout=60000, FileInfoTimeout=60000,
            EaTimeout=60000, StreamInfoTimeout=60000,
            KeepFileCache=True,
            uid=-1, gid=-1, umask=0, allow_other=False
        )
    except Exception as ex:
        print(f"Drive {drive} error:", ex)
    finally:
        mounted_drives.pop(drive, None)
        fd.log_device_event(drive, "UNMOUNTED")
        ui.put(lambda: (
            refresh_partition_ui(),
            refresh_activity_ui(),
            status.set("Connected" if fd.client else "Disconnected") if not mounted_drives else None
        ))


def _wake_and_unmount(drv: str):
    info = mounted_drives.get(drv)
    if not info:
        return
    info["fs"].stop_requested = True
    for _ in range(4):
        try:
            os.stat(drv + "\\")
        except Exception:
            pass
        try:
            os.listdir(drv + "\\")
        except Exception:
            pass
        time.sleep(0.15)
        if drv not in mounted_drives:
            break
    if drv in mounted_drives:
        mounted_drives.pop(drv, None)
        fd.log_device_event(drv, "UNMOUNTED")
        ui.put(lambda: (refresh_partition_ui(), refresh_activity_ui()))


def mount_partition(part, open_explorer=True):
    if fd.client is None:
        return messagebox.showwarning("FastDrive", "Please click Connect first.")
    drive = part["letter"]
    if drive in mounted_drives:
        return
    if drive in get_windows_used_letters():
        return messagebox.showerror("FastDrive", f"Drive {drive} is already in use by Windows.")
    cap_bytes = int(_part_gb(part) * GB_BYTES)
    label = part.get("label") or f"FastDrive_{drive[0]}"
    fs = FastDriveFS(drive_letter=drive, capacity_bytes=cap_bytes)
    t = threading.Thread(target=_run_fuse, args=(drive, label, fs), daemon=True)
    mounted_drives[drive] = {"thread": t, "fs": fs}
    t.start()
    status.set("Mounted & Active")
    refresh_partition_ui()
    if open_explorer:
        root.after(1200, lambda d=drive: os.startfile(d + "\\") if d in mounted_drives else None)


def mount_selected_partition():
    sel = part_tree.selection()
    drv = part_tree.item(sel[0])["values"][0] if sel else (partitions[0]["letter"] if partitions else None)
    if drv:
        part = next((p for p in partitions if p["letter"] == drv), None)
        if part:
            mount_partition(part, open_explorer=True)


def unmount_selected_partition():
    sel = part_tree.selection()
    if sel:
        drv = part_tree.item(sel[0])["values"][0]
    elif len(mounted_drives) == 1:
        drv = next(iter(mounted_drives.keys()))
    else:
        return messagebox.showinfo("FastDrive", "Select a mounted partition to unmount.")
    if drv in mounted_drives:
        threading.Thread(target=lambda: _wake_and_unmount(drv), daemon=True).start()


def format_selected_partition():
    if fd.client is None:
        return
    sel = part_tree.selection()
    if not sel:
        return
    drv = part_tree.item(sel[0])["values"][0]
    if messagebox.askyesno("Format Drive", f"PERMANENTLY DELETE ALL files in {drv}?", icon="warning"):
        threading.Thread(target=lambda: (fd.format_partition_both_ends(drv), ui.put(refresh_partition_ui)), daemon=True).start()


def mount_all_partitions(open_explorer=True):
    for idx, p in enumerate(partitions):
        if p["letter"] not in mounted_drives:
            mount_partition(p, open_explorer=(open_explorer and idx == 0))


def unmount_all():
    for drv in list(mounted_drives.keys()):
        threading.Thread(target=lambda d=drv: _wake_and_unmount(d), daemon=True).start()


def allocated_gb() -> float:
    return sum(_part_gb(p) for p in partitions)


def remaining_gb() -> float:
    return max(0.0, POOL_TOTAL_GB - allocated_gb())


def add_single_partition():
    rem = remaining_gb()
    if rem <= 0:
        return messagebox.showwarning("FastDrive", "Full 1 PB is allocated.")
    drv = new_letter.get().strip().upper()
    if not drv.endswith(":"):
        drv += ":"
    if drv in get_windows_used_letters() or any(p["letter"] == drv for p in partitions):
        return messagebox.showerror("FastDrive", f"Drive {drv} is unavailable.")
    try:
        raw_val = float(new_size_val.get().strip())
    except ValueError:
        return messagebox.showerror("FastDrive", "Enter a valid number.")
    size_gb = raw_val * 1024.0 if new_size_unit.get() == "TB" else raw_val
    if size_gb <= 0 or size_gb > rem:
        return messagebox.showerror("FastDrive", f"Size must be 1 GB to {_fmt_size_gb(rem)}.")
    lbl = new_label.get().strip() or f"FastDrive{drv[0]}"
    partitions.append({"letter": drv, "gb": size_gb, "label": lbl})
    save_config()
    refresh_partition_ui(select_letter=drv)
    if fd.client:
        threading.Thread(target=lambda: fd.create_partition_channel_sync(drv, lbl), daemon=True).start()


def rename_selected_partition():
    sel = part_tree.selection()
    if not sel:
        return messagebox.showinfo("Rename", "Select a partition first.")
    drv = part_tree.item(sel[0])["values"][0]
    part = next((p for p in partitions if p["letter"] == drv), None)
    if not part:
        return
    new_name = simpledialog.askstring("Rename Partition (Live)", f"Enter new name for {drv}:", initialvalue=part["label"], parent=root)
    if not new_name or not new_name.strip():
        return
    part["label"] = new_name.strip()
    save_config()
    refresh_partition_ui(select_letter=drv)
    if fd.client:
        threading.Thread(target=lambda: fd.rename_partition_channel_sync(drv, part["label"]), daemon=True).start()


def delete_partition():
    sel = part_tree.selection()
    if not sel:
        return
    drv = part_tree.item(sel[0])["values"][0]
    if drv in mounted_drives:
        return messagebox.showwarning("FastDrive", f"Unmount {drv} before deleting.")
    if not messagebox.askyesno("Delete Partition & Channel", f"Delete {drv} and its Telegram channel permanently?", icon="warning"):
        return
    global partitions
    partitions = [p for p in partitions if p["letter"] != drv]
    save_config()
    refresh_partition_ui()
    if fd.client:
        threading.Thread(target=lambda: fd.delete_partition_both_ends(drv), daemon=True).start()


def refresh_partition_ui(select_letter=None):
    prev_sel = select_letter or (part_tree.item(part_tree.selection()[0])["values"][0] if part_tree.selection() else None)
    for row in part_tree.get_children():
        part_tree.delete(row)
    occupied = {p["letter"] for p in partitions} | (get_windows_used_letters() - set(mounted_drives.keys()))
    avail = [f"{c}:" for c in "EFGHIJKLMNOPQRSTUVWXYZ" if f"{c}:" not in occupied]
    letter_combo["values"] = avail
    if avail and new_letter.get() not in avail:
        new_letter.set(avail[0])
    backup_drive_combo["values"] = [p["letter"] for p in partitions]

    sel_item = None
    total_used = 0
    for p in partitions:
        used_b = get_real_used_bytes(p["letter"])
        total_used += used_b
        st = "Mounted (Active)" if p["letter"] in mounted_drives else "Ready"
        iid = part_tree.insert("", "end", values=(p["letter"], p["label"], _fmt_size_gb(_part_gb(p)), _fmt_bytes(used_b), st))
        if p["letter"] == prev_sel:
            sel_item = iid
    if sel_item:
        part_tree.selection_set(sel_item)
    elif part_tree.get_children():
        part_tree.selection_set(part_tree.get_children()[0])

    rem, alloc = remaining_gb(), allocated_gb()
    pool_label.set(f"1 PB Pool:  Allocated: {_fmt_size_gb(alloc)}  |  Free: {_fmt_size_gb(rem)}  |  Real Used: {_fmt_bytes(total_used)}  |  PC: {fd.DEVICE_NAME}")


def choose_cache():
    sel = filedialog.askdirectory(title="Choose FastDrive folder", initialdir=cache_dir.get() or str(fd.HOME))
    if sel:
        cache_dir.set(sel)


def on_autostart_toggle():
    set_windows_autostart(autostart_var.get())
    save_config()


def tick():
    global _last_sync_ts, _last_backup_ts, _last_trash_check_ts, _last_used_refresh_ts
    while not ui.empty():
        try:
            ui.get_nowait()()
        except queue.Empty:
            break

    now = time.time()
    if fd.client and (now - _last_used_refresh_ts >= 3.0):
        _last_used_refresh_ts = now
        refresh_partition_ui()

    try:
        sync_sec = max(5, int(sync_interval_var.get()))
    except ValueError:
        sync_sec = 20
    if fd.client and (now - _last_sync_ts >= sync_sec):
        _last_sync_ts = now
        threading.Thread(target=manual_sync_devices, daemon=True).start()

    if fd.client and (now - _last_trash_check_ts >= 60.0):
        _last_trash_check_ts = now
        threading.Thread(target=lambda: (fd.purge_expired_trash(), ui.put(refresh_trash_ui)), daemon=True).start()

    if fd.client and backup_enabled_var.get():
        try:
            b_sec = max(60, int(backup_interval_var.get()) * 60)
        except ValueError:
            b_sec = 3600
        if now - _last_backup_ts >= b_sec:
            _last_backup_ts = now
            run_auto_backup_now()

    q_cnt, u_cnt, c_cnt, active_name, last_done = fd.get_stats()
    up_s, down_s = fd.get_speed_mbps()
    apply_runtime_settings()
    refresh_live_uploads_ui()

    with _failed_lock:
        f_cnt = len(failed_uploads)

    paused_tag = " [PAUSED]" if fd.is_uploads_paused() else ""
    has_recent_err = bool(_last_error_msg) and (now - _last_error_ts < 30.0)
    err_tag = f" [FAILED: {f_cnt}]" if f_cnt > 0 else ""
    live_queue_var.set(
        f"Queue: {q_cnt} | Uploading: {u_cnt} | Completed: {c_cnt}{paused_tag}{err_tag}  |  Up {up_s:.1f} MB/s  Down {down_s:.1f} MB/s"
    )

    if float_win:
        rem = q_cnt + u_cnt
        float_counts_var.set(f"Total: {c_cnt + rem + f_cnt}  |  Uploaded: {c_cnt}  |  Remaining: {rem}  |  Failed: {f_cnt}")
        if rem > 0:
            float_win.deiconify()
            float_title_lbl.config(fg="#38bdf8")
            float_done_lbl.config(fg="#f87171" if has_recent_err else "#4ade80")
            float_title_var.set(f"{'Paused:' if fd.is_uploads_paused() else 'Uploading:'} {active_name or '...'}")
            float_speed_var.set(f"Speed: {up_s:.2f} MB/s  |  Queue: {q_cnt}  |  Active: {u_cnt}")
            float_done_var.set(f"Last Error: {_last_error_msg[:54]}" if has_recent_err else (last_done or "Continuing upload..."))
        elif has_recent_err:
            float_win.deiconify()
            float_title_lbl.config(fg="#f87171")
            float_done_lbl.config(fg="#f87171")
            float_title_var.set("Upload Error - See Error Files")
            float_speed_var.set(f"Speed: 0.00 MB/s  |  Queue: {q_cnt}  |  Active: 0")
            float_done_var.set(_last_error_msg[:60])
        elif last_done:
            float_title_lbl.config(fg="#38bdf8")
            float_done_lbl.config(fg="#4ade80")
            float_title_var.set("FastDrive - Idle")
            float_speed_var.set("Speed: 0.00 MB/s  |  Queue: 0  |  Active: 0")
            float_done_var.set(last_done)

    root.after(400, tick)


def confirm_close_warning() -> bool:
    """Show a data-saving warning popup before closing FastDrive."""
    q_cnt, u_cnt, _, _, _ = fd.get_stats()
    pending = q_cnt + u_cnt
    if pending > 0:
        msg = (
            f"Warning: {pending} file(s) are currently uploading or queued!\n\n"
            "Closing FastDrive now will disconnect your mounted drives and may interrupt data saving.\n\n"
            "Press YES to close anyway, or NO to continue running."
        )
    else:
        msg = (
            "Are you sure you want to close FastDrive?\n\n"
            "Your mounted drives will be unmounted and disconnected.\n"
            "Make sure all data is saved before closing.\n\n"
            "Press YES to close, or NO to continue."
        )
    return messagebox.askyesno("Data Saving Warning - Close FastDrive?", msg, icon="warning", parent=root)


def on_window_close():
    save_config()
    if run_in_bg_var.get() and HAS_TRAY:
        root.withdraw()
    else:
        if confirm_close_warning():
            real_exit(skip_confirm=True)


def real_exit(skip_confirm=False):
    if not skip_confirm:
        root.deiconify()
        if not confirm_close_warning():
            return
    save_config()
    fd.disconnect_sync()
    if mounted_drives:
        unmount_all()
    if tray_icon:
        try:
            tray_icon.stop()
        except Exception:
            pass
    root.after(300, root.destroy)


# ---------- Enforce Security Login Gate BEFORE Opening Main App ----------
if not show_login_gate():
    sys.exit(0)

# ---------- Build Main GUI ----------
root = tk.Tk()
root.title("FastDrive — 1 PB Telegram Virtual Drive")
root.geometry("920x880")
frame = ttk.Frame(root, padding=10)
frame.pack(fill="both", expand=True)

saved = load_config()
dark_mode = saved.get("dark_mode", True)
partitions = saved.get("partitions") or [{"letter": "G:", "gb": 512 * 1024, "label": "FastDrive1"}]

api_id = tk.StringVar(value=saved.get("api_id", ""))
api_hash = tk.StringVar(value=saved.get("api_hash", ""))
cache_dir = tk.StringVar(value=saved.get("cache_dir", r"D:\FastDriveCache"))
autostart_var = tk.BooleanVar(value=saved.get("autostart", False) or is_autostart_active())
run_in_bg_var = tk.BooleanVar(value=saved.get("run_in_bg", True))
enc_var = tk.BooleanVar(value=saved.get("enc_enabled", False))
enc_pass_var = tk.StringVar(value="")
bw_limit_var = tk.DoubleVar(value=saved.get("bw_limit", 0.0))
bw_val_var = tk.StringVar(value="Unlimited")
sync_interval_var = tk.StringVar(value=str(saved.get("sync_interval", "20")))
act_val_var = tk.StringVar(value=str(saved.get("activity_val", "7")))
act_unit_var = tk.StringVar(value=saved.get("activity_unit", "Days"))
trash_val_var = tk.StringVar(value=str(saved.get("trash_value", "7")))
trash_unit_var = tk.StringVar(value=saved.get("trash_unit", "Days"))
backup_enabled_var = tk.BooleanVar(value=saved.get("backup_enabled", False))
backup_folder_var = tk.StringVar(value=saved.get("backup_folder", ""))
backup_drive_var = tk.StringVar(value=saved.get("backup_drive", partitions[0]["letter"]))
backup_interval_var = tk.StringVar(value=str(saved.get("backup_interval_min", "60")))

status = tk.StringVar(value="Not connected")
pool_label = tk.StringVar()
live_queue_var = tk.StringVar(value="Queue: 0 | Uploading: 0 | Completed: 0  |  Up 0.0 MB/s  Down 0.0 MB/s")
live_up_summary_var = tk.StringVar(value="Active / Remaining: 0   |   Completed: 0   |   Failed: 0")
error_count_var = tk.StringVar(value="Failed Files: 0")
float_title_var = tk.StringVar(value="FastDrive Ready")
float_speed_var = tk.StringVar(value="Speed: 0.00 MB/s")
float_counts_var = tk.StringVar(value="Total: 0  |  Uploaded: 0  |  Remaining: 0  |  Failed: 0")
float_done_var = tk.StringVar(value="")

new_letter = tk.StringVar(value="Z:")
new_size_val = tk.StringVar(value="512")
new_size_unit = tk.StringVar(value="TB")
new_label = tk.StringVar(value="FastDrive2")

for row, (name, var, mask) in enumerate([("API ID", api_id, ""), ("API hash", api_hash, "*")]):
    ttk.Label(frame, text=name).grid(row=row, column=0, sticky="w")
    ttk.Entry(frame, textvariable=var, show=mask).grid(row=row, column=1, columnspan=2, sticky="ew", pady=2)

ttk.Label(frame, text="Temp directory").grid(row=2, column=0, sticky="w")
ttk.Entry(frame, textvariable=cache_dir).grid(row=2, column=1, sticky="ew", pady=2)
ttk.Button(frame, text="Browse...", command=choose_cache).grid(row=2, column=2, padx=5)

top_actions = ttk.Frame(frame)
top_actions.grid(row=3, column=0, columnspan=3, sticky="ew", pady=4)
ttk.Checkbutton(top_actions, text="Auto-start on boot", variable=autostart_var, command=on_autostart_toggle).pack(side="left")
ttk.Checkbutton(top_actions, text="Run in background on close", variable=run_in_bg_var, command=save_config).pack(side="left", padx=8)
ttk.Button(top_actions, text="Floating Meter", command=toggle_float_meter).pack(side="left", padx=4)
theme_btn = ttk.Button(top_actions, text="Light Mode", command=toggle_theme)
theme_btn.pack(side="left", padx=2)
ttk.Button(top_actions, text="Security", command=open_security_settings).pack(side="left", padx=2)
disconnect_btn = ttk.Button(top_actions, text="Disconnect", command=disconnect, state="disabled")
disconnect_btn.pack(side="right", padx=(4, 0))
connect_btn = ttk.Button(top_actions, text="Connect", command=lambda: connect(False))
connect_btn.pack(side="right")

opt_box = ttk.LabelFrame(frame, text="Security & Speed Controls", padding=6)
opt_box.grid(row=4, column=0, columnspan=3, sticky="ew", pady=4)
ttk.Checkbutton(opt_box, text="AES-256 Encrypt", variable=enc_var).pack(side="left")
ttk.Label(opt_box, text="Pass:").pack(side="left", padx=(6, 2))
ttk.Entry(opt_box, textvariable=enc_pass_var, show="*", width=15).pack(side="left")
ttk.Label(opt_box, text="   Upload Cap:").pack(side="left", padx=(10, 4))
ttk.Scale(opt_box, from_=0, to=100, variable=bw_limit_var, length=120).pack(side="left")
ttk.Label(opt_box, textvariable=bw_val_var, width=10, font=("Segoe UI", 9, "bold")).pack(side="left", padx=(6, 0))

part_nb = ttk.Notebook(frame)
part_nb.grid(row=5, column=0, columnspan=3, sticky="ew", pady=4)

# Tab 1: Partitions
part_tab = ttk.Frame(part_nb, padding=6)
part_nb.add(part_tab, text=" Partitions (1 PB) ")
ttk.Label(part_tab, textvariable=pool_label, font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(0, 3))
part_tree = ttk.Treeview(part_tab, columns=("drive", "label", "size", "used", "state"), show="headings", height=3, selectmode="browse")
for col, txt, w in [("drive", "Drive", 55), ("label", "Volume Label", 190), ("size", "Allocated", 90), ("used", "Real Used", 95), ("state", "Status", 125)]:
    part_tree.heading(col, text=txt)
    part_tree.column(col, width=w, anchor="center" if col != "label" else "w")
part_tree.pack(fill="x", pady=3)
p_ctrl = ttk.Frame(part_tab)
p_ctrl.pack(fill="x", pady=2)
ttk.Label(p_ctrl, text="Drive:").pack(side="left")
letter_combo = ttk.Combobox(p_ctrl, textvariable=new_letter, width=4, state="readonly")
letter_combo.pack(side="left", padx=3)
ttk.Label(p_ctrl, text="Size:").pack(side="left")
ttk.Entry(p_ctrl, textvariable=new_size_val, width=6).pack(side="left", padx=2)
ttk.Combobox(p_ctrl, textvariable=new_size_unit, values=["GB", "TB"], width=4, state="readonly").pack(side="left", padx=2)
ttk.Label(p_ctrl, text="Label:").pack(side="left")
ttk.Entry(p_ctrl, textvariable=new_label, width=11).pack(side="left", padx=3)
ttk.Button(p_ctrl, text="+ Add", command=add_single_partition).pack(side="left", padx=2)
ttk.Button(p_ctrl, text="Rename", command=rename_selected_partition).pack(side="left", padx=2)
ttk.Button(p_ctrl, text="Delete", command=delete_partition).pack(side="left", padx=2)
ttk.Button(p_ctrl, text="Refresh", command=refresh_partition_ui).pack(side="right")

# Tab 2: Device Activity
act_tab = ttk.Frame(part_nb, padding=6)
part_nb.add(act_tab, text=" Device Activity ")
act_top = ttk.Frame(act_tab)
act_top.pack(fill="x", pady=(0, 3))
ttk.Label(act_top, text="Sync (sec):").pack(side="left")
ttk.Entry(act_top, textvariable=sync_interval_var, width=4).pack(side="left", padx=3)
ttk.Label(act_top, text="  Auto-clear after:").pack(side="left")
ttk.Entry(act_top, textvariable=act_val_var, width=4).pack(side="left", padx=2)
ttk.Combobox(act_top, textvariable=act_unit_var, values=["Hours", "Days"], width=6, state="readonly").pack(side="left", padx=2)
ttk.Button(act_top, text="Clear All Activity", command=clear_all_activity_ui).pack(side="right", padx=2)
ttk.Button(act_top, text="Sync Now", command=manual_sync_devices).pack(side="right", padx=2)
activity_tree = ttk.Treeview(act_tab, columns=("device", "drive", "action", "time"), show="headings", height=4)
for col, txt, w in [("device", "Device Name", 210), ("drive", "Drive", 65), ("action", "Action", 110), ("time", "Date & Time", 170)]:
    activity_tree.heading(col, text=txt)
    activity_tree.column(col, width=w, anchor="center" if col != "device" else "w")
activity_tree.pack(fill="x", pady=2)

# Tab 3: Recycle Bin
trash_tab = ttk.Frame(part_nb, padding=6)
part_nb.add(trash_tab, text=" Recycle Bin ")
t_top = ttk.Frame(trash_tab)
t_top.pack(fill="x", pady=(0, 3))
ttk.Label(t_top, text="Auto-delete after:").pack(side="left")
ttk.Entry(t_top, textvariable=trash_val_var, width=5).pack(side="left", padx=3)
ttk.Combobox(t_top, textvariable=trash_unit_var, values=["Hours", "Days"], width=6, state="readonly").pack(side="left", padx=2)
ttk.Button(t_top, text="Restore", command=restore_selected_trash).pack(side="right", padx=2)
ttk.Button(t_top, text="Delete Forever", command=delete_selected_trash_permanently).pack(side="right", padx=2)
ttk.Button(t_top, text="Empty Bin", command=empty_trash_ui).pack(side="right", padx=2)
trash_tree = ttk.Treeview(trash_tab, columns=("path", "size", "deleted"), show="headings", height=4)
for col, txt, w in [("path", "Deleted File Path", 340), ("size", "Size", 90), ("deleted", "Deleted At", 140)]:
    trash_tree.heading(col, text=txt)
    trash_tree.column(col, width=w, anchor="center" if col != "path" else "w")
trash_tree.pack(fill="x", pady=2)

# Tab 4: Auto-Backup
bk_tab = ttk.Frame(part_nb, padding=8)
part_nb.add(bk_tab, text=" Auto-Backup ")
bk_r1 = ttk.Frame(bk_tab)
bk_r1.pack(fill="x", pady=3)
ttk.Checkbutton(bk_r1, text="Enable Scheduled Auto-Backup", variable=backup_enabled_var, command=save_config).pack(side="left")
ttk.Label(bk_r1, text="   Every (min):").pack(side="left")
ttk.Entry(bk_r1, textvariable=backup_interval_var, width=6).pack(side="left", padx=4)
ttk.Label(bk_r1, text="   Target Drive:").pack(side="left")
backup_drive_combo = ttk.Combobox(bk_r1, textvariable=backup_drive_var, width=5, state="readonly")
backup_drive_combo.pack(side="left", padx=4)
bk_r2 = ttk.Frame(bk_tab)
bk_r2.pack(fill="x", pady=4)
ttk.Label(bk_r2, text="Local Folder:").pack(side="left")
ttk.Entry(bk_r2, textvariable=backup_folder_var).pack(side="left", fill="x", expand=True, padx=6)
ttk.Button(bk_r2, text="Browse...", command=choose_backup_folder).pack(side="left", padx=2)
ttk.Button(bk_r2, text="Run Backup Now", command=run_auto_backup_now).pack(side="left", padx=4)

# Tab 5: Preview / Play & Live Uploads
live_up_tab = ttk.Frame(part_nb, padding=6)
part_nb.add(live_up_tab, text=" Preview / Live Uploads ")
lu_top = ttk.Frame(live_up_tab)
lu_top.pack(fill="x", pady=(0, 3))
ttk.Label(lu_top, textvariable=live_up_summary_var, font=("Segoe UI", 9, "bold")).pack(side="left")
ttk.Button(lu_top, text="Preview / Open File from Drive...", command=preview_file_dialog).pack(side="right")
live_up_tree = ttk.Treeview(live_up_tab, columns=("drive", "name", "size", "status"), show="headings", height=4)
for col, txt, w in [("drive", "Drive", 60), ("name", "File Name", 340), ("size", "Buffered Size", 120), ("status", "Status", 120)]:
    live_up_tree.heading(col, text=txt)
    live_up_tree.column(col, width=w, anchor="center" if col != "name" else "w")
live_up_tree.pack(fill="x", pady=2)

# Tab 6: Error Files (Failed Uploads & Exact Reasons)
err_tab = ttk.Frame(part_nb, padding=6)
part_nb.add(err_tab, text=" Error Files ")
err_top = ttk.Frame(err_tab)
err_top.pack(fill="x", pady=(0, 3))
ttk.Label(err_top, textvariable=error_count_var, font=("Segoe UI", 9, "bold")).pack(side="left")
ttk.Button(err_top, text="Clear Error List", command=clear_failed_uploads).pack(side="right", padx=2)
ttk.Button(err_top, text="Copy Selected Error", command=copy_selected_error).pack(side="right", padx=2)
error_tree = ttk.Treeview(err_tab, columns=("drive", "name", "reason", "time"), show="headings", height=4)
for col, txt, w in [("drive", "Drive", 55), ("name", "Failed File Name", 210), ("reason", "Reason / Error", 380), ("time", "Time", 80)]:
    error_tree.heading(col, text=txt)
    error_tree.column(col, width=w, anchor="center" if col in ("drive", "time") else "w")
error_tree.pack(fill="x", pady=2)

# Mount / Unmount / Format Controls
bar = ttk.Frame(frame)
bar.grid(row=6, column=0, columnspan=3, sticky="ew", pady=4)
mount_single_btn = ttk.Button(bar, text="Mount Selected", command=mount_selected_partition, state="disabled")
mount_single_btn.pack(side="left")
ttk.Button(bar, text="Unmount Selected", command=unmount_selected_partition).pack(side="left", padx=3)
format_btn = ttk.Button(bar, text="Format Drive", command=format_selected_partition, state="disabled")
format_btn.pack(side="left", padx=6)
ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=6)
mount_all_btn = ttk.Button(bar, text="Mount All", command=lambda: mount_all_partitions(True), state="disabled")
mount_all_btn.pack(side="left")
ttk.Button(bar, text="Unmount All", command=unmount_all).pack(side="left", padx=3)
ttk.Label(bar, textvariable=status, font=("Segoe UI", 9, "bold")).pack(side="right")

# Direct Upload Queue Bar
drop_bar = tk.Frame(frame, bd=1, relief="solid")
drop_bar.grid(row=7, column=0, columnspan=3, sticky="ew", pady=3)
drop_label = tk.Label(drop_bar, text="  Direct Upload Queue -> Selected Partition:", font=("Segoe UI", 9, "bold"), anchor="w", padx=6, pady=5)
drop_label.pack(side="left", fill="x", expand=True)
pause_btn = ttk.Button(drop_bar, text="Pause Upload", command=toggle_pause_uploads)
pause_btn.pack(side="right", padx=3, pady=3)
ttk.Button(drop_bar, text="Stop Upload", command=stop_uploads_action).pack(side="right", padx=3, pady=3)
ttk.Button(drop_bar, text="+ Queue Folder", command=queue_folder_dialog).pack(side="right", padx=3, pady=3)
ttk.Button(drop_bar, text="+ Queue Files", command=queue_files_dialog).pack(side="right", padx=3, pady=3)

# Log Box
log_frame = ttk.Frame(frame, relief="solid", borderwidth=1)
log_frame.grid(row=8, column=0, columnspan=3, sticky="nsew", pady=4)
log_header = tk.Frame(log_frame, padx=6, pady=4)
log_header.pack(fill="x")
live_queue_lbl = tk.Label(log_header, textvariable=live_queue_var, font=("Segoe UI", 9, "bold"))
live_queue_lbl.pack(side="left")
ttk.Button(log_header, text="Clear Completed Logs", command=clear_completed_logs).pack(side="right")
log = tk.Text(log_frame, height=10, wrap="word", relief="flat")
log.pack(fill="both", expand=True, padx=4, pady=4)

frame.columnconfigure(1, weight=1)
frame.rowconfigure(8, weight=1)

sys.stdout = sys.stderr = LogRedirector()
apply_theme()
refresh_partition_ui()
create_floating_meter()
setup_tray()
root.protocol("WM_DELETE_WINDOW", on_window_close)
tick()

if "--autostart" in sys.argv and api_id.get() and api_hash.get():
    root.withdraw()
    root.after(500, lambda: connect(auto_mount_all=True))

root.mainloop()