"""World-save download/replace for games with a single save file (Dragonwilds `.sav`).

Download streams the live file from disk once two stats agree, and aborts if the file changes while it is
being sent, so a save the game is writing is never handed out half-written. Replace backs up the current
file (+ the game's own `.backup`) into a uniquely named folder in `backup_dir`, swaps the new file in with
an atomic rename, and prunes old backup folders down to `keep_backups`.
"""
import os
import re
import shutil
import struct
import time


class SaveError(Exception):
    """A save could not be read or replaced; .code is the API error string."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


def check_spud(head, size):
    """Validate magic bytes and declared length: 4-byte magic, uint32 LE length of the rest, 4-byte tag."""
    if len(head) < 12 or head[:4] != b"SAVE" or head[8:12] != b"INFO":
        return False
    return struct.unpack("<I", head[4:8])[0] == size - 8


FORMATS = {"spud": check_spud, "any": lambda head, size: size > 0}
BACKUP_NAME = re.compile(r"(\d{8}-\d{6}-\d{6}Z)-upload(?:-(\d+))?")


class SaveSlot:
    def __init__(self, cfg):
        self.dir = cfg["dir"]
        self.file = cfg["file"]
        self.backup_dir = cfg["backup_dir"]
        self.format = cfg.get("format", "spud")
        if self.format not in FORMATS:
            raise ValueError(f"save.format must be one of {sorted(FORMATS)}")
        self.max_bytes = int(float(cfg.get("max_mb", 64)) * 1024 * 1024)
        self.keep_backups = int(cfg.get("keep_backups", 5))
        if self.keep_backups < 1:
            raise ValueError("save.keep_backups must be at least 1")
        self.min_interval_s = float(cfg.get("min_interval_s", 300))
        self.path = os.path.join(self.dir, self.file)

    def valid(self, head, size):
        return size <= self.max_bytes and FORMATS[self.format](head, size)

    def open_stable(self, tries=5, wait_s=1.0):
        """(open binary file, its stat) of the current save, once the file is not changing and looks
        complete. The caller streams from the file and closes it; see changed()."""
        for _ in range(tries):
            try:
                before = os.stat(self.path)
                f = open(self.path, "rb")
            except FileNotFoundError:
                raise SaveError("save_missing") from None
            except OSError as ex:
                raise SaveError("save_read_failed", type(ex).__name__) from None
            try:
                head = f.read(16)
                st = os.fstat(f.fileno())
                same = (before.st_ino, before.st_size, before.st_mtime_ns) == \
                       (st.st_ino, st.st_size, st.st_mtime_ns)
                if same and self.valid(head, st.st_size):
                    f.seek(0)
                    return f, st
            except OSError as ex:
                f.close()
                raise SaveError("save_read_failed", type(ex).__name__) from None
            f.close()
            time.sleep(wait_s)
        raise SaveError("save_in_progress")

    @staticmethod
    def changed(f, st):
        """True when the open file's size or mtime differs from `st` (written in place while streaming)."""
        now = os.fstat(f.fileno())
        return (now.st_size, now.st_mtime_ns) != (st.st_size, st.st_mtime_ns)

    def read(self, tries=5, wait_s=1.0):
        """(bytes, mtime) of the current save (small files / tests; the API streams with open_stable)."""
        f, st = self.open_stable(tries, wait_s)
        with f:
            data = f.read(st.st_size)
            if len(data) != st.st_size or self.changed(f, st):
                raise SaveError("save_in_progress")
        return data, st.st_mtime

    def temp_path(self):
        return os.path.join(self.dir, f".upload-{os.getpid()}-{time.monotonic_ns()}.tmp")

    def _new_backup_dir(self, now):
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + f"-{int(now * 1e6) % 1_000_000:06d}Z"
        for n in range(1, 1000):
            name = f"{stamp}-upload" if n == 1 else f"{stamp}-upload-{n}"
            try:
                os.makedirs(os.path.join(self.backup_dir, name), exist_ok=False)
                return name
            except FileExistsError:
                continue
        raise SaveError("backup_failed", "no free backup name")

    def backups(self):
        """Backup folder names made by replace(), oldest first."""
        found = []
        for name in os.listdir(self.backup_dir):
            m = BACKUP_NAME.fullmatch(name)
            if m and os.path.isdir(os.path.join(self.backup_dir, name)):
                found.append((m.group(1), int(m.group(2) or 1), name))
        return [name for *_, name in sorted(found)]

    def prune(self):
        """Delete the oldest backup folders beyond keep_backups. Returns the names removed."""
        old = self.backups()[:-self.keep_backups]
        for name in old:
            shutil.rmtree(os.path.join(self.backup_dir, name), ignore_errors=True)
        return old

    def replace(self, tmp, now=None):
        """Back up the current save, then move `tmp` into place. Returns the backup folder name."""
        name = self._new_backup_dir(time.time() if now is None else now)
        dest = os.path.join(self.backup_dir, name)
        backup = self.path + ".backup"
        for p in (self.path, backup):
            if os.path.exists(p):
                shutil.copy2(p, dest)
        os.replace(tmp, self.path)
        # The game's .backup is the old world; drop it (it's in `dest`) so a failed load can't fall back to it.
        try:
            os.remove(backup)
        except FileNotFoundError:
            pass
        self.prune()
        return name
