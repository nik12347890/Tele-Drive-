"""FastDrive core: Strict per-partition Telegram channel routing, live create/rename/delete,
clean disconnect(), dedicated Notifications & Recycle Bin channels, and live upload tracking."""
import asyncio, hashlib, json, os, random, socket, threading, time
from pathlib import Path
from telethon import TelegramClient, functions, types

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False

HOME = Path.home() / ".fastdrive"
CACHE = HOME / "cache"
INDEX_FILE = HOME / "index.json"

DEFAULT_CHANNEL = "FastDrive Storage"
NOTIFY_CHANNEL = "FastDrive Notifications"
TRASH_CHANNEL = "FastDrive Recycle Bin"

PART = 512 * 1024                 # 512 KB Telegram chunk
WORKERS = 12                      # Parallel upload/download workers
SPLIT_SIZE = 1900 * 1024 * 1024   # Auto-split threshold (~1.9 GB)
READ_AHEAD_PARTS = 16             # Prefetch 8 MB ahead

client = channel = notify_channel = trash_channel = loop = None
partition_channels = {}           # "G:" -> Telegram Channel entity
lock = threading.RLock()
files = {}                        # "/__partitions__/G/folder/name" -> Entry
trash_files = {}                  # "/__partitions__/G/folder/name" -> {"entry": Entry, "deleted_at": float}
folders = {"/"}

# Encryption & Bandwidth
encryption_enabled = False
encryption_password = ""
upload_limit_mbps = 0.0

# Pause / Stop controls
upload_paused = False
_stop_generation = 0

# Retention settings (hours)
trash_retention_hours = 7 * 24.0
activity_retention_hours = 7 * 24.0

# Live stats & speed tracking
stats_lock = threading.Lock()
queued_files = set()
uploading_files = set()
active_uploads = set()
active_upload_details = {}
completed_count = 0
bytes_up_window = []
bytes_down_window = []
last_completed_msg = ""
active_filename = ""

# Multi-Device sync state
DEVICE_NAME = os.environ.get("COMPUTERNAME") or socket.gethostname()
activity_log = []


def pause_all_uploads():
    global upload_paused
    upload_paused = True
    with stats_lock:
        for d in active_upload_details.values():
            if d["status"] == "Uploading":
                d["status"] = "Paused"
    print("[PAUSED] All uploads paused.")


def resume_all_uploads():
    global upload_paused
    upload_paused = False
    with stats_lock:
        for d in active_upload_details.values():
            if d["status"] == "Paused":
                d["status"] = "Uploading"
        for u in list(active_uploads):
            with u.cond:
                u.cond.notify_all()
    print("[RESUMED] Uploads resumed.")


def is_uploads_paused() -> bool:
    return upload_paused


def stop_all_uploads():
    global upload_paused, _stop_generation
    upload_paused = False
    _stop_generation += 1
    with stats_lock:
        targets = list(active_uploads)
        queued_files.clear()
        uploading_files.clear()
        active_upload_details.clear()
    for u in targets:
        u.abort()
    print(f"[STOPPED] Cancelled {len(targets)} active upload(s).")


def _derive_key(password: str) -> bytes:
    return hashlib.sha256(password.encode("utf-8")).digest()


def encrypt_chunk(data: bytes) -> bytes:
    if not (encryption_enabled and encryption_password and HAS_CRYPTO):
        return data
    aes = AESGCM(_derive_key(encryption_password))
    nonce = os.urandom(12)
    return b"FDE1" + nonce + aes.encrypt(nonce, data, None)


def decrypt_chunk(data: bytes) -> bytes:
    if not data.startswith(b"FDE1"):
        return data
    if not (encryption_password and HAS_CRYPTO):
        raise IOError("File is AES-256 encrypted. Enable encryption and enter your password.")
    aes = AESGCM(_derive_key(encryption_password))
    return aes.decrypt(data[4:16], data[16:], None)


def set_cache_dir(path):
    global CACHE
    if path:
        CACHE = Path(path).expanduser()
    purge_disk_cache()
    return CACHE


def purge_disk_cache():
    try:
        if CACHE and CACHE.exists():
            for item in CACHE.iterdir():
                if item.is_file():
                    item.unlink(missing_ok=True)
    except Exception:
        pass


def send_notification(text: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    msg = f"[{ts}] [{DEVICE_NAME}] {text}"
    if client and notify_channel and loop:
        asyncio.run_coroutine_threadsafe(
            client.send_message(notify_channel, msg, parse_mode=None), loop
        )


def channel_title_for(drive_letter: str, label: str) -> str:
    d = drive_letter.rstrip(":").upper()
    lbl = (label or f"FastDrive{d}").strip()
    return f"FastDrive [{d}:] {lbl}"


def get_channel_for_path(vpath: str):
    """Strictly route each file to its own partition's dedicated Telegram channel."""
    if vpath.startswith("/__partitions__/"):
        parts = vpath.split("/")
        if len(parts) >= 3:
            drv = parts[2].upper() + ":"
            if drv in partition_channels:
                return partition_channels[drv]
    return channel


async def _find_or_create_channel(title: str, about: str):
    async for dlg in client.iter_dialogs():
        if dlg.is_channel and getattr(dlg.entity, "creator", False) and dlg.name == title:
            return dlg.entity
    res = await client(functions.channels.CreateChannelRequest(
        title=title, about=about, broadcast=True
    ))
    ent = res.chats[0]
    try:
        await client.send_message(ent, f"Channel created for {title}", parse_mode=None)
    except Exception:
        pass
    return ent


async def ensure_partition_channel(drive_letter: str, label: str):
    d = drive_letter.rstrip(":").upper() + ":"
    target_title = channel_title_for(d, label)
    if d in partition_channels:
        ent = partition_channels[d]
        return ent
    async for dlg in client.iter_dialogs():
        if dlg.is_channel and getattr(dlg.entity, "creator", False):
            if dlg.name == target_title or dlg.name.startswith(f"FastDrive [{d}]"):
                partition_channels[d] = dlg.entity
                return dlg.entity
    res = await client(functions.channels.CreateChannelRequest(
        title=target_title,
        about=f"FastDrive partition {d} ({label})",
        broadcast=True,
    ))
    ent = res.chats[0]
    partition_channels[d] = ent
    # Send an initial message so Telegram immediately displays the channel at the top of the chat list
    try:
        await client.send_message(
            ent, f"FastDrive Partition Ready: {d} ({label})", parse_mode=None
        )
    except Exception:
        pass
    print(f"[CHANNEL CREATED] '{target_title}' is now live in Telegram.")
    send_notification(f"Partition CREATED: {d} ({label}) -> '{target_title}'")
    return ent


def create_partition_channel_sync(drive_letter: str, label: str):
    if not (client and loop):
        return None
    try:
        return run(ensure_partition_channel(drive_letter, label))
    except Exception as ex:
        print(f"Channel create error for {drive_letter}: {ex}")
        return None


def rename_partition_channel_sync(drive_letter: str, new_label: str):
    """Rename a partition's Telegram channel LIVE without disconnecting."""
    d = drive_letter.rstrip(":").upper() + ":"
    new_title = channel_title_for(d, new_label)
    if not (client and loop):
        return False
    ent = partition_channels.get(d)
    if not ent:
        # Look up or create if missing
        try:
            ent = run(ensure_partition_channel(d, new_label))
            return True
        except Exception as ex:
            print(f"Channel lookup error for {d}: {ex}")
            return False
    try:
        run(client(functions.channels.EditTitleRequest(channel=ent, title=new_title)))
        run(client.send_message(ent, f"Partition renamed live to: {new_label}", parse_mode=None))
        print(f"[RENAMED LIVE] {d} -> Telegram channel '{new_title}'")
        send_notification(f"Partition RENAMED: {d} -> '{new_label}'")
        return True
    except Exception as ex:
        print(f"Channel rename error for {d}: {ex}")
        return False


def delete_partition_both_ends(drive_letter: str):
    """Delete a partition's local index entries AND delete its Telegram channel live."""
    d = drive_letter.rstrip(":").upper() + ":"
    letter = d[0]
    prefix_slash = f"/__partitions__/{letter}/"
    with lock:
        to_remove = [p for p in list(files.keys()) if p.startswith(prefix_slash)]
        for p in to_remove:
            files.pop(p, None)
        for f in [f for f in list(folders) if f.startswith(prefix_slash)]:
            folders.discard(f)
        ent = partition_channels.pop(d, None)

    deleted_ch = False
    if ent and client and loop:
        try:
            run(client(functions.channels.DeleteChannelRequest(channel=ent)))
            deleted_ch = True
            print(f"[DELETED CHANNEL] Telegram channel for {d} deleted live.")
        except Exception as ex:
            print(f"DeleteChannelRequest error for {d}: {ex}")
    save_index_cache()
    send_notification(f"Partition DELETED: {d} ({len(to_remove)} files removed, channel deleted={deleted_ch})")
    return len(to_remove), deleted_ch


def disconnect_sync():
    """Cleanly disconnect Telegram client and stop all background tasks."""
    global client, loop, channel, notify_channel, trash_channel
    stop_all_uploads()
    send_notification("LOGOUT: Disconnected from FastDrive.")
    c = client
    lp = loop
    if c and lp:
        try:
            asyncio.run_coroutine_threadsafe(c.disconnect(), lp).result(timeout=5)
        except Exception:
            pass
    client = None
    channel = None
    notify_channel = None
    trash_channel = None
    partition_channels.clear()
    loop = None
    print("[DISCONNECTED] FastDrive disconnected from Telegram.")


class Entry:
    def __init__(self, size=0, msg=None, mtime=None, msgs=None, msg_ids=None, encrypted=False, ch=None):
        self.size = int(size)
        self.msg = msg
        self.msgs = msgs or ([msg] if msg else [])
        self.msg_ids = msg_ids or ([m.id for m in self.msgs if m])
        self.mtime = mtime or time.time()
        self.encrypted = encrypted
        self.ch = ch
        self.version = 0
        self.lock = threading.Lock()
        self._mem_parts = {}
        self._inflight = {}


def run(coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result()


def parent(path):
    return path.rsplit("/", 1)[0] or "/"


def add_folders(path):
    while path != "/":
        folders.add(path)
        path = parent(path)


def _record_up(nbytes: int):
    now = time.time()
    with stats_lock:
        bytes_up_window.append((now, nbytes))


def _record_down(nbytes: int):
    now = time.time()
    with stats_lock:
        bytes_down_window.append((now, nbytes))


def get_speed_mbps():
    now = time.time()
    cutoff = now - 2.0
    with stats_lock:
        while bytes_up_window and bytes_up_window[0][0] < cutoff:
            bytes_up_window.pop(0)
        while bytes_down_window and bytes_down_window[0][0] < cutoff:
            bytes_down_window.pop(0)
        up = sum(b for _, b in bytes_up_window) / (2.0 * 1024 * 1024)
        down = sum(b for _, b in bytes_down_window) / (2.0 * 1024 * 1024)
    return up, down


def get_stats():
    with stats_lock:
        return (
            len(queued_files),
            len(uploading_files),
            completed_count,
            active_filename,
            last_completed_msg,
        )


def get_active_upload_list():
    with stats_lock:
        return list(active_upload_details.items())


def reset_completed():
    global completed_count, last_completed_msg
    with stats_lock:
        completed_count = 0
        last_completed_msg = ""


def save_index_cache():
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        payload = {}
        with lock:
            for p, e in files.items():
                payload[p] = {
                    "size": e.size,
                    "mtime": e.mtime,
                    "msg_ids": e.msg_ids,
                    "encrypted": e.encrypted,
                }
        INDEX_FILE.write_text(json.dumps(payload), encoding="utf-8")
    except Exception:
        pass


# ---------- Corruption-Proof Direct RAM Uploader ----------

class DirectStreamUpload:
    def __init__(self, virtual_path, version):
        self.virtual_path = virtual_path
        self.filename = virtual_path.rsplit("/", 1)[1]
        self.target_channel = get_channel_for_path(virtual_path)
        self.version = version
        self.buf = bytearray()
        self.total_bytes = 0
        self.closed = False
        self.aborted = False
        self.error = None
        self.cond = threading.Condition()
        self.encrypted = bool(encryption_enabled and encryption_password and HAS_CRYPTO)
        self.sent_msgs = []
        self.gen = _stop_generation
        self.future = None

        with stats_lock:
            queued_files.add(self.virtual_path)
            active_uploads.add(self)
            active_upload_details[self.virtual_path] = {
                "name": self.filename,
                "size": 0,
                "status": "Queued",
            }

        self.future = asyncio.run_coroutine_threadsafe(self._run(), loop)

    def write(self, offset, data):
        if self.aborted or self.gen != _stop_generation:
            raise IOError("Upload stopped by user.")
        if self.error:
            raise self.error
        with self.cond:
            while upload_paused and not self.aborted and not self.error:
                self.cond.wait(timeout=0.15)
            if self.aborted or self.gen != _stop_generation:
                raise IOError("Upload stopped by user.")
            end = offset + len(data)
            if end > len(self.buf):
                self.buf.extend(b"\x00" * (end - len(self.buf)))
            self.buf[offset:end] = data
            if end > self.total_bytes:
                self.total_bytes = end
            with stats_lock:
                if self.virtual_path in active_upload_details:
                    active_upload_details[self.virtual_path]["size"] = self.total_bytes
            self.cond.notify_all()
        return len(data)

    def finish(self):
        with self.cond:
            self.closed = True
            self.cond.notify_all()
        return self.future.result()

    def abort(self):
        with self.cond:
            self.aborted = True
            self.closed = True
            self.cond.notify_all()

    async def _wait_if_paused(self):
        while upload_paused and not self.aborted and self.gen == _stop_generation:
            await asyncio.sleep(0.15)

    async def _throttle(self, nbytes):
        if upload_limit_mbps > 0:
            up, _ = get_speed_mbps()
            if up > upload_limit_mbps:
                delay = nbytes / (upload_limit_mbps * 1024 * 1024)
                await asyncio.sleep(min(delay, 0.5))

    async def _flush_segment(self, seg_idx, file_id, total_parts, seg_tasks, is_big, small_parts):
        await self._wait_if_paused()
        if self.aborted or self.gen != _stop_generation:
            for t in seg_tasks:
                t.cancel()
            return
        name = self.filename if seg_idx == 0 else f"{self.filename}.part{seg_idx:03d}"
        if is_big:
            if seg_tasks:
                await asyncio.gather(*seg_tasks)
            handle = types.InputFileBig(file_id, total_parts, name)
        else:
            raw = b"".join(small_parts)
            handle = await client.upload_file(raw, file_name=name)

        caption = self.virtual_path if seg_idx == 0 else f"{self.virtual_path}__fdpart__{seg_idx:03d}"
        dest_ch = self.target_channel or channel
        msg = await client.send_file(dest_ch, handle, caption=caption, force_document=True, parse_mode=None)
        self.sent_msgs.append(msg)

    async def _run(self):
        global completed_count, last_completed_msg, active_filename
        with stats_lock:
            queued_files.discard(self.virtual_path)
            uploading_files.add(self.virtual_path)
            active_filename = self.filename
            if self.virtual_path in active_upload_details:
                active_upload_details[self.virtual_path]["status"] = "Uploading"
        try:
            while not self.closed and not self.aborted and self.gen == _stop_generation:
                await asyncio.sleep(0.05)

            if self.aborted or self.gen != _stop_generation or self.total_bytes == 0:
                return []

            print(f"Uploading {self.virtual_path} ({self.total_bytes / (1024*1024):.2f} MB)...")
            sem = asyncio.Semaphore(WORKERS)
            parts_per_split = max(1, SPLIT_SIZE // PART)
            total_data = bytes(self.buf[:self.total_bytes])
            self.buf.clear()

            seg_idx = 0
            seg_part_idx = 0
            seg_file_id = random.getrandbits(62)
            seg_tasks = []
            seg_small_parts = []
            seg_is_big = False

            async def send_big_part(fid, idx, chunk):
                async with sem:
                    await self._wait_if_paused()
                    if self.aborted or self.gen != _stop_generation:
                        return
                    await self._throttle(len(chunk))
                    ok = await client(functions.upload.SaveBigFilePartRequest(fid, idx, -1, chunk))
                    if not ok:
                        raise IOError(f"Failed uploading part {idx}")
                    _record_up(len(chunk))

            pos = 0
            while pos < len(total_data):
                if self.aborted or self.gen != _stop_generation:
                    for t in seg_tasks:
                        t.cancel()
                    return []
                raw_chunk = total_data[pos:pos + PART]
                pos += len(raw_chunk)
                chunk = encrypt_chunk(raw_chunk) if self.encrypted else raw_chunk

                if seg_part_idx >= parts_per_split:
                    await self._flush_segment(
                        seg_idx, seg_file_id, seg_part_idx, seg_tasks, seg_is_big, seg_small_parts
                    )
                    seg_idx += 1
                    seg_part_idx = 0
                    seg_file_id = random.getrandbits(62)
                    seg_tasks = []
                    seg_small_parts = []
                    seg_is_big = False

                if not seg_is_big and seg_part_idx < 20:
                    seg_small_parts.append(chunk)
                    if seg_part_idx == 19:
                        seg_is_big = True
                        for s_i, s_c in enumerate(seg_small_parts):
                            seg_tasks.append(asyncio.create_task(send_big_part(seg_file_id, s_i, s_c)))
                        seg_small_parts.clear()
                    else:
                        _record_up(len(chunk))
                else:
                    seg_is_big = True
                    seg_tasks.append(asyncio.create_task(send_big_part(seg_file_id, seg_part_idx, chunk)))

                seg_part_idx += 1

            if seg_part_idx > 0:
                await self._flush_segment(
                    seg_idx, seg_file_id, seg_part_idx, seg_tasks, seg_is_big, seg_small_parts
                )

            mb = self.total_bytes / (1024 * 1024)
            msg_text = f"✓ Completed: {self.filename} ({mb:.2f} MB)"
            with stats_lock:
                completed_count += 1
                last_completed_msg = msg_text
            print(f"[COMPLETED] {self.virtual_path} ({mb:.2f} MB)")
            return self.sent_msgs
        except Exception as ex:
            self.error = ex
            with self.cond:
                self.cond.notify_all()
            if not self.aborted:
                print(f"[FAILED] {self.virtual_path}: {ex}")
            raise
        finally:
            with stats_lock:
                queued_files.discard(self.virtual_path)
                uploading_files.discard(self.virtual_path)
                active_uploads.discard(self)
                active_upload_details.pop(self.virtual_path, None)
                if not uploading_files:
                    active_filename = ""


# ---------- Zero-Disk In-Memory Reader ----------

async def _fetch_mem_part(e, global_part_idx, version):
    if not e.msgs:
        return b""
    parts_per_split = max(1, SPLIT_SIZE // PART)
    msg_idx = min(global_part_idx // parts_per_split, len(e.msgs) - 1)
    local_part = global_part_idx % parts_per_split
    target_msg = e.msgs[msg_idx]
    file_size = target_msg.file.size if target_msg.file else e.size

    data = b""
    async for chunk in client.iter_download(
        target_msg.media, offset=local_part * PART, limit=1,
        request_size=PART, file_size=file_size
    ):
        data += chunk

    _record_down(len(data))
    if e.encrypted and data.startswith(b"FDE1"):
        data = decrypt_chunk(data)

    with e.lock:
        if version == e.version:
            if len(e._mem_parts) >= 128:
                oldest = next(iter(e._mem_parts))
                e._mem_parts.pop(oldest, None)
            e._mem_parts[global_part_idx] = data
    return data


async def read_range_ram(e, offset, size):
    if not e.msgs or size <= 0 or offset >= e.size:
        return b""
    end = min(offset + size, e.size)
    first_part = offset // PART
    last_part = (end - 1) // PART
    total_parts = max(1, (e.size + PART - 1) // PART)

    tasks = []
    for p in range(first_part, last_part + 1):
        with e.lock:
            if p in e._mem_parts:
                continue
            t = e._inflight.get(p)
            if not t:
                t = e._inflight[p] = asyncio.ensure_future(_fetch_mem_part(e, p, e.version))
                t.add_done_callback(lambda fut, idx=p: e._inflight.pop(idx, None))
            tasks.append(t)

    for p in range(last_part + 1, min(last_part + 1 + READ_AHEAD_PARTS, total_parts)):
        with e.lock:
            if p not in e._mem_parts and p not in e._inflight:
                t = e._inflight[p] = asyncio.ensure_future(_fetch_mem_part(e, p, e.version))
                t.add_done_callback(lambda fut, idx=p: e._inflight.pop(idx, None))

    if tasks:
        await asyncio.gather(*tasks)

    out = bytearray()
    for p in range(first_part, last_part + 1):
        with e.lock:
            chunk = e._mem_parts.get(p, b"")
        p_start = p * PART
        s = max(0, offset - p_start)
        e_off = min(len(chunk), end - p_start)
        if e_off > s:
            out.extend(chunk[s:e_off])
    return bytes(out)


# ---------- Recycle Bin ('FastDrive Recycle Bin' Channel) ----------

def move_to_trash(vpath: str):
    with lock:
        e = files.pop(vpath, None)
        if e is None:
            return False
        ts = time.time()
        trash_files[vpath] = {"entry": e, "deleted_at": ts}

    src_ch = e.ch or get_channel_for_path(vpath) or channel
    new_msgs = []
    if client and trash_channel and e.msgs:
        for idx, m in enumerate(e.msgs):
            cap = f"#FDTRASH|{int(ts)}|{vpath}" if idx == 0 else f"#FDTRASH|{int(ts)}|{vpath}__fdpart__{idx:03d}"
            try:
                if m.media:
                    sent = run(client.send_file(trash_channel, m.media, caption=cap, parse_mode=None))
                    new_msgs.append(sent)
            except Exception as ex:
                print(f"Trash move error: {ex}")
        if src_ch and e.msg_ids:
            try:
                run(client.delete_messages(src_ch, e.msg_ids))
            except Exception:
                pass
        if new_msgs:
            e.msgs = new_msgs
            e.msg = new_msgs[0]
            e.msg_ids = [m.id for m in new_msgs]
            e.ch = trash_channel

    save_index_cache()
    print(f"[RECYCLE BIN] {vpath} moved to FastDrive Recycle Bin.")
    send_notification(f"File moved to Recycle Bin: {vpath}")
    return True


def restore_from_trash(vpath: str):
    with lock:
        rec = trash_files.pop(vpath, None)
        if not rec:
            return False
        e = rec["entry"]
        files[vpath] = e
        add_folders(parent(vpath))

    dest_ch = get_channel_for_path(vpath) or channel
    new_msgs = []
    if client and dest_ch and e.msgs:
        for idx, m in enumerate(e.msgs):
            cap = vpath if idx == 0 else f"{vpath}__fdpart__{idx:03d}"
            try:
                if m.media:
                    sent = run(client.send_file(dest_ch, m.media, caption=cap, parse_mode=None))
                    new_msgs.append(sent)
            except Exception as ex:
                print(f"Restore error: {ex}")
        if trash_channel and e.msg_ids:
            try:
                run(client.delete_messages(trash_channel, e.msg_ids))
            except Exception:
                pass
        if new_msgs:
            e.msgs = new_msgs
            e.msg = new_msgs[0]
            e.msg_ids = [m.id for m in new_msgs]
            e.ch = dest_ch

    save_index_cache()
    send_notification(f"File restored from Recycle Bin: {vpath}")
    return True


def purge_expired_trash():
    cutoff = time.time() - (trash_retention_hours * 3600.0)
    with lock:
        expired = [p for p, r in list(trash_files.items()) if r["deleted_at"] <= cutoff]
    for p in expired:
        permanently_delete_trash_item(p)
    return len(expired)


def permanently_delete_trash_item(vpath: str):
    with lock:
        rec = trash_files.pop(vpath, None)
    if not rec:
        return False
    e = rec["entry"]
    ch = e.ch or trash_channel or channel
    if ch and e.msg_ids:
        try:
            run(client.delete_messages(ch, e.msg_ids))
        except Exception as ex:
            print("Trash permanent delete error:", ex)
    return True


def empty_trash():
    with lock:
        all_paths = list(trash_files.keys())
    for p in all_paths:
        permanently_delete_trash_item(p)
    send_notification(f"Recycle Bin emptied ({len(all_paths)} files)")
    return len(all_paths)


def move_file(src, dest):
    with lock:
        e = files.pop(src)
        old = files.pop(dest, None)
        files[dest] = e
    ch = e.ch or get_channel_for_path(src) or channel
    if old and old.msg_ids:
        run(client.delete_messages(old.ch or ch, old.msg_ids))
    if e.msgs:
        for idx, m in enumerate(e.msgs):
            cap = dest if idx == 0 else f"{dest}__fdpart__{idx:03d}"
            run(client.edit_message(ch, m.id, cap, parse_mode=None))
    save_index_cache()


def format_partition_both_ends(drive_letter: str):
    letter = drive_letter.rstrip(":").upper()
    prefix_slash = f"/__partitions__/{letter}/"
    with lock:
        to_delete_paths = [p for p in list(files.keys()) if p.startswith(prefix_slash)]
        by_ch = {}
        for p in to_delete_paths:
            e = files.pop(p, None)
            if e and e.msg_ids:
                ch = e.ch or get_channel_for_path(p) or channel
                by_ch.setdefault(ch, []).extend(e.msg_ids)
        for f in [f for f in list(folders) if f.startswith(prefix_slash)]:
            folders.discard(f)

    deleted_count = 0
    for ch, ids in by_ch.items():
        if not ch:
            continue
        for i in range(0, len(ids), 100):
            batch = ids[i:i + 100]
            try:
                run(client.delete_messages(ch, batch))
                deleted_count += len(batch)
            except Exception as ex:
                print(f"Format delete error: {ex}")
    save_index_cache()
    send_notification(f"Partition FORMATTED: {letter}: ({len(to_delete_paths)} files, {deleted_count} Telegram msgs)")
    return len(to_delete_paths), deleted_count


# ---------- Device Activity ----------

def log_device_event(drive_letter: str, action: str):
    now_ts = time.time()
    ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now_ts))
    entry = {"device": DEVICE_NAME, "drive": drive_letter, "action": action, "time": ts_str, "ts": now_ts}
    with lock:
        activity_log.insert(0, entry)
        if len(activity_log) > 200:
            activity_log.pop()
    if client and channel and loop:
        payload = f"#FDSYNC|{DEVICE_NAME}|{drive_letter}|{action}|{ts_str}|{int(now_ts)}"
        asyncio.run_coroutine_threadsafe(client.send_message(channel, payload, parse_mode=None), loop)
    send_notification(f"{action}: Drive {drive_letter}")


def sync_device_events_from_telegram():
    if not (client and channel and loop):
        return

    async def _fetch():
        cutoff = time.time() - (activity_retention_hours * 3600.0)
        found = []
        expired_ids = []
        async for m in client.iter_messages(channel, limit=100):
            txt = m.raw_text or ""
            if txt.startswith("#FDSYNC|"):
                parts = txt.split("|")
                if len(parts) >= 5:
                    dev, drv, act, ts_str = parts[1], parts[2], parts[3], parts[4]
                    msg_ts = float(parts[5]) if (len(parts) >= 6 and parts[5].isdigit()) else m.date.timestamp()
                    if msg_ts < cutoff:
                        expired_ids.append(m.id)
                    else:
                        found.append({"device": dev, "drive": drv, "action": act, "time": ts_str, "ts": msg_ts})
        if expired_ids:
            try:
                await client.delete_messages(channel, expired_ids)
            except Exception:
                pass
        with lock:
            activity_log.clear()
            activity_log.extend(found)

    try:
        run(_fetch())
    except Exception as ex:
        print("Device sync error:", ex)


def clear_all_device_activity():
    with lock:
        activity_log.clear()
    if not (client and channel and loop):
        return 0

    async def _wipe():
        ids = []
        async for m in client.iter_messages(channel, limit=500):
            if (m.raw_text or "").startswith("#FDSYNC|"):
                ids.append(m.id)
        for i in range(0, len(ids), 100):
            await client.delete_messages(channel, ids[i:i + 100])
        return len(ids)

    try:
        return run(_wipe())
    except Exception:
        return 0


# ---------- Startup & Index ----------

async def _scan_channel_messages(ch, is_trash=False):
    split_groups = {}
    trash_groups = {}
    async for m in client.iter_messages(ch):
        raw = m.raw_text or ""
        if not m.file:
            continue
        if is_trash or raw.startswith("#FDTRASH|"):
            if raw.startswith("#FDTRASH|"):
                parts = raw.split("|", 2)
                ts = float(parts[1]) if (len(parts) >= 2 and parts[1].isdigit()) else m.date.timestamp()
                path_raw = parts[2] if len(parts) >= 3 else f"/__partitions__/G/{m.file.name}"
            else:
                ts = m.date.timestamp()
                path_raw = raw if raw.startswith("/") else f"/__partitions__/G/{m.file.name}"
            if "__fdpart__" in path_raw:
                base, ps = path_raw.rsplit("__fdpart__", 1)
                pnum = int(ps) if ps.isdigit() else 1
            else:
                base, pnum = path_raw, 0
            trash_groups.setdefault(base, (ts, []))[1].append((pnum, m))
            continue

        if raw.startswith("/"):
            if "__fdpart__" in raw:
                base, ps = raw.rsplit("__fdpart__", 1)
                pnum = int(ps) if ps.isdigit() else 1
            else:
                base, pnum = raw, 0
            if not base.startswith("/__partitions__/"):
                base = "/__partitions__/G" + base
            split_groups.setdefault(base, []).append((pnum, m))

    for base, items in split_groups.items():
        items.sort(key=lambda x: x[0])
        ordered = [m for _, m in items]
        total_size = sum(m.file.size for m in ordered if m.file)
        files[base] = Entry(
            size=total_size, msg=ordered[0], msgs=ordered,
            msg_ids=[m.id for m in ordered],
            mtime=ordered[0].date.timestamp(), ch=ch
        )
        add_folders(parent(base))

    for base, (ts, items) in trash_groups.items():
        items.sort(key=lambda x: x[0])
        ordered = [m for _, m in items]
        total_size = sum(m.file.size for m in ordered if m.file)
        trash_files[base] = {
            "deleted_at": ts,
            "entry": Entry(
                size=total_size, msg=ordered[0], msgs=ordered,
                msg_ids=[m.id for m in ordered],
                mtime=ordered[0].date.timestamp(), ch=ch
            ),
        }


async def load_index(partitions_cfg=None):
    global channel, notify_channel, trash_channel
    files.clear()
    trash_files.clear()
    folders.clear()
    folders.add("/")
    partition_channels.clear()

    async for d in client.iter_dialogs():
        if not (d.is_channel and getattr(d.entity, "creator", False)):
            continue
        if d.name == DEFAULT_CHANNEL:
            channel = d.entity
        elif d.name == NOTIFY_CHANNEL:
            notify_channel = d.entity
        elif d.name == TRASH_CHANNEL:
            trash_channel = d.entity
        elif d.name.startswith("FastDrive [") and ":]" in d.name:
            drv = d.name.split("[", 1)[1].split("]", 1)[0].strip().upper()
            partition_channels[drv] = d.entity

    if not channel:
        channel = await _find_or_create_channel(DEFAULT_CHANNEL, "FastDrive system & sync channel")
    if not notify_channel:
        notify_channel = await _find_or_create_channel(NOTIFY_CHANNEL, "FastDrive login, logout, mount & software notifications")
    if not trash_channel:
        trash_channel = await _find_or_create_channel(TRASH_CHANNEL, "FastDrive Recycle Bin (deleted files)")

    for p in (partitions_cfg or []):
        await ensure_partition_channel(p["letter"], p.get("label", ""))

    seen_ids = set()
    for ch in [channel] + list(partition_channels.values()):
        if ch and ch.id not in seen_ids:
            seen_ids.add(ch.id)
            await _scan_channel_messages(ch, is_trash=False)

    if trash_channel:
        await _scan_channel_messages(trash_channel, is_trash=True)

    save_index_cache()


async def connect(api_id, api_hash, partitions_cfg=None, **login):
    global client, loop
    HOME.mkdir(parents=True, exist_ok=True)
    purge_disk_cache()
    loop = asyncio.get_running_loop()
    client = TelegramClient(str(HOME / "session"), api_id, api_hash)
    await client.start(**login)
    await load_index(partitions_cfg)
    send_notification("LOGIN: FastDrive connected and ready.")