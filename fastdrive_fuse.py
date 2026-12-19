"""FastDrive FUSE Layer (WinFsp) — Fast Instant Folder & File Opening:
- Instant in-memory directory & metadata cache (fixes 5-6 min folder load delay)
- Read-ahead RAM cache per file (prevents repeated Telegram calls on tiny Explorer reads)
- Clean unmount via fuse_exit() even when only ONE drive is mounted
- Reliable unlink() -> moves deleted files to 'FastDrive Recycle Bin' channel
- Corruption-proof random-position writes via DirectStreamUpload
"""
import errno
import stat
import threading
import time
from collections import OrderedDict

from fuse import FuseOSError, Operations, fuse_exit
import fastdrive as fd

# Read-ahead chunk size (2 MB) — serves Windows Explorer header/probe reads from RAM
READ_AHEAD_BYTES = 2 * 1024 * 1024
MAX_READ_CACHE_ENTRIES = 64  # ~128 MB max RAM cache


class FastDriveFS(Operations):
    def __init__(self, drive_letter="G:", capacity_bytes=512 * (1024 ** 4)):
        self.drive_letter = drive_letter.rstrip(":").upper()
        self.prefix = f"/__partitions__/{self.drive_letter}"
        self.capacity_bytes = int(capacity_bytes)
        self.stop_requested = False

        self._fh_lock = threading.Lock()
        self._next_fh = 1
        self._uploads = {}

        # Fast RAM read-ahead cache: OrderedDict[(vpath, block_index)] -> bytes
        self._read_lock = threading.Lock()
        self._read_cache = OrderedDict()

        # Fast directory listing cache: vpath -> (timestamp, list_of_entries)
        self._dir_lock = threading.Lock()
        self._dir_cache = {}
        self._dir_cache_ttl = 5.0  # seconds

    def _invalidate_dir_cache(self, vpath: str = None):
        with self._dir_lock:
            if not vpath:
                self._dir_cache.clear()
                return
            p = vpath.rstrip("/")
            self._dir_cache.pop(p, None)
            if "/" in p:
                self._dir_cache.pop(p.rsplit("/", 1)[0], None)

    def _invalidate_read_cache(self, vpath: str):
        with self._read_lock:
            stale = [k for k in self._read_cache if k[0] == vpath]
            for k in stale:
                self._read_cache.pop(k, None)

    def _check_stop(self):
        if self.stop_requested:
            try:
                fuse_exit()
            except Exception:
                pass
            raise FuseOSError(errno.EIO)

    def _vpath(self, path: str) -> str:
        clean = path.replace("\\", "/").lstrip("/")
        return self.prefix if not clean else f"{self.prefix}/{clean}"

    def _is_dir(self, vpath: str) -> bool:
        vp = vpath.rstrip("/")
        if vp == self.prefix:
            return True
        with fd.lock:
            if vp in fd.folders:
                return True
            prefix_slash = vp + "/"
            # Quick check with early exit
            for p in fd.files:
                if p.startswith(prefix_slash):
                    return True
            for f in fd.folders:
                if f.startswith(prefix_slash):
                    return True
        return False

    def statfs(self, path):
        self._check_stop()
        bsize = 4096
        total_blocks = self.capacity_bytes // bsize
        with fd.lock:
            prefix_slash = self.prefix + "/"
            used_bytes = sum(e.size for p, e in fd.files.items() if p.startswith(prefix_slash))
        used_blocks = used_bytes // bsize
        free_blocks = max(0, total_blocks - used_blocks)
        return {
            "f_bsize": bsize, "f_frsize": bsize,
            "f_blocks": total_blocks, "f_bfree": free_blocks, "f_bavail": free_blocks,
            "f_files": 1000000, "f_ffree": 999000, "f_favail": 999000, "f_namemax": 255,
        }

    def getattr(self, path, fh=None):
        self._check_stop()
        vpath = self._vpath(path)
        now = time.time()
        # Fast-path: check file dictionary first (O(1) lookup)
        with fd.lock:
            e = fd.files.get(vpath)
        if e is not None:
            return {
                "st_mode": stat.S_IFREG | 0o666, "st_nlink": 1,
                "st_size": e.size, "st_ctime": e.mtime, "st_mtime": e.mtime, "st_atime": e.mtime,
            }
        # Then check if directory
        if vpath == self.prefix or self._is_dir(vpath):
            return {
                "st_mode": stat.S_IFDIR | 0o777, "st_nlink": 2,
                "st_size": 0, "st_ctime": now, "st_mtime": now, "st_atime": now,
            }
        raise FuseOSError(errno.ENOENT)

    def readdir(self, path, fh):
        self._check_stop()
        vpath = self._vpath(path).rstrip("/")
        now = time.time()
        with self._dir_lock:
            cached = self._dir_cache.get(vpath)
            if cached and (now - cached[0]) < self._dir_cache_ttl:
                return cached[1]

        prefix_slash = vpath + "/"
        items = {".", ".."}
        plen = len(prefix_slash)
        with fd.lock:
            for p in fd.files:
                if p.startswith(prefix_slash):
                    rest = p[plen:]
                    if rest:
                        slash_idx = rest.find("/")
                        items.add(rest if slash_idx == -1 else rest[:slash_idx])
            for f in fd.folders:
                if f.startswith(prefix_slash):
                    rest = f[plen:]
                    if rest:
                        slash_idx = rest.find("/")
                        items.add(rest if slash_idx == -1 else rest[:slash_idx])

        result = list(items)
        with self._dir_lock:
            self._dir_cache[vpath] = (now, result)
        return result

    def mkdir(self, path, mode):
        self._check_stop()
        vpath = self._vpath(path).rstrip("/")
        with fd.lock:
            fd.add_folders(vpath)
        self._invalidate_dir_cache(vpath)
        return 0

    def rmdir(self, path):
        self._check_stop()
        vpath = self._vpath(path).rstrip("/")
        prefix_slash = vpath + "/"
        with fd.lock:
            if any(p.startswith(prefix_slash) for p in fd.files):
                raise FuseOSError(errno.ENOTEMPTY)
            fd.folders.discard(vpath)
        self._invalidate_dir_cache(vpath)
        return 0

    def open(self, path, flags):
        self._check_stop()
        vpath = self._vpath(path)
        with fd.lock:
            if vpath not in fd.files:
                raise FuseOSError(errno.ENOENT)
        with self._fh_lock:
            fh = self._next_fh
            self._next_fh += 1
        return fh

    def create(self, path, mode, fi=None):
        self._check_stop()
        vpath = self._vpath(path)
        with fd.lock:
            fd.add_folders(fd.parent(vpath))
            e = fd.files.get(vpath) or fd.Entry()
            e.version += 1
            ver = e.version
            e.size = 0
            e.mtime = time.time()
            fd.files[vpath] = e
        self._invalidate_dir_cache(vpath)
        self._invalidate_read_cache(vpath)
        streamer = fd.DirectStreamUpload(vpath, ver)
        with self._fh_lock:
            fh = self._next_fh
            self._next_fh += 1
            self._uploads[fh] = {"vpath": vpath, "streamer": streamer, "entry": e}
        return fh

    def _read_block_cached(self, vpath: str, e, block_idx: int) -> bytes:
        key = (vpath, block_idx)
        with self._read_lock:
            data = self._read_cache.get(key)
            if data is not None:
                self._read_cache.move_to_end(key)
                return data

        block_start = block_idx * READ_AHEAD_BYTES
        fetch_size = min(READ_AHEAD_BYTES, max(0, e.size - block_start))
        if fetch_size <= 0:
            return b""
        data = fd.run(fd.read_range_ram(e, block_start, fetch_size))

        with self._read_lock:
            self._read_cache[key] = data
            self._read_cache.move_to_end(key)
            while len(self._read_cache) > MAX_READ_CACHE_ENTRIES:
                self._read_cache.popitem(last=False)
        return data

    def read(self, path, size, offset, fh):
        self._check_stop()
        vpath = self._vpath(path)
        with fd.lock:
            e = fd.files.get(vpath)
        if not e:
            raise FuseOSError(errno.ENOENT)
        if offset >= e.size or size <= 0:
            return b""

        end = min(e.size, offset + size)
        out = bytearray()
        pos = offset
        try:
            while pos < end:
                block_idx = pos // READ_AHEAD_BYTES
                block_off = pos % READ_AHEAD_BYTES
                block_data = self._read_block_cached(vpath, e, block_idx)
                if not block_data:
                    break
                take = min(end - pos, len(block_data) - block_off)
                if take <= 0:
                    break
                out.extend(block_data[block_off:block_off + take])
                pos += take
            return bytes(out)
        except Exception as ex:
            print(f"[READ ERROR] {vpath}: {ex}")
            raise FuseOSError(errno.EIO)

    def write(self, path, data, offset, fh):
        self._check_stop()
        with self._fh_lock:
            up = self._uploads.get(fh)
        if not up:
            vpath = self._vpath(path)
            with fd.lock:
                e = fd.files.get(vpath) or fd.Entry()
                e.version += 1
                ver = e.version
                fd.files[vpath] = e
            streamer = fd.DirectStreamUpload(vpath, ver)
            with self._fh_lock:
                up = self._uploads[fh] = {"vpath": vpath, "streamer": streamer, "entry": e}
        try:
            written = up["streamer"].write(offset, data)
            with fd.lock:
                up["entry"].size = max(up["entry"].size, up["streamer"].total_bytes)
                up["entry"].mtime = time.time()
            return written
        except Exception as ex:
            print(f"[WRITE ERROR] {up['vpath']}: {ex}")
            raise FuseOSError(errno.EIO)

    def truncate(self, path, length, fh=None):
        self._check_stop()
        vpath = self._vpath(path)
        with fd.lock:
            e = fd.files.get(vpath)
            if e:
                e.size = length
                e.mtime = time.time()
        self._invalidate_read_cache(vpath)
        return 0

    def release(self, path, fh):
        with self._fh_lock:
            up = self._uploads.pop(fh, None)
        if up:
            streamer = up["streamer"]
            e = up["entry"]
            vpath = up["vpath"]
            try:
                sent_msgs = streamer.finish()
                with fd.lock:
                    if sent_msgs:
                        e.msgs = sent_msgs
                        e.msg = sent_msgs[0]
                        e.msg_ids = [m.id for m in sent_msgs]
                        e.encrypted = streamer.encrypted
                        e.ch = streamer.target_channel
                    e.size = streamer.total_bytes
                    e.mtime = time.time()
                self._invalidate_dir_cache(vpath)
                self._invalidate_read_cache(vpath)
                fd.save_index_cache()
            except Exception as ex:
                print(f"[RELEASE ERROR] {vpath}: {ex}")
                raise FuseOSError(errno.EIO)
        return 0

    def unlink(self, path):
        self._check_stop()
        vpath = self._vpath(path)
        if not fd.move_to_trash(vpath):
            raise FuseOSError(errno.ENOENT)
        self._invalidate_dir_cache(vpath)
        self._invalidate_read_cache(vpath)
        return 0

    def rename(self, old, new):
        self._check_stop()
        src = self._vpath(old)
        dest = self._vpath(new)
        with fd.lock:
            if src in fd.files:
                is_file = True
            elif src in fd.folders or self._is_dir(src):
                is_file = False
            else:
                raise FuseOSError(errno.ENOENT)
        if is_file:
            fd.move_file(src, dest)
            self._invalidate_dir_cache(src)
            self._invalidate_dir_cache(dest)
            self._invalidate_read_cache(src)
            self._invalidate_read_cache(dest)
        else:
            src_prefix = src.rstrip("/") + "/"
            dest_prefix = dest.rstrip("/") + "/"
            with fd.lock:
                to_move = [p for p in list(fd.files.keys()) if p.startswith(src_prefix)]
                fd.folders.discard(src)
                fd.add_folders(dest)
                for f in [f for f in list(fd.folders) if f.startswith(src_prefix)]:
                    fd.folders.discard(f)
                    fd.folders.add(dest_prefix + f[len(src_prefix):])
            for p in to_move:
                fd.move_file(p, dest_prefix + p[len(src_prefix):])
                self._invalidate_read_cache(p)
            self._invalidate_dir_cache()
        return 0

    def utimens(self, path, times=None):
        with fd.lock:
            e = fd.files.get(self._vpath(path))
            if e:
                e.mtime = times[1] if times else time.time()
        return 0

    def chmod(self, path, mode):
        return 0

    def chown(self, path, uid, gid):
        return 0