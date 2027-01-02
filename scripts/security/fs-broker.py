#!/usr/bin/env python3
"""Local, unprivileged descriptor IO. stdin: one JSON line then optional bytes.
stdout: one JSON line then optional bytes. Never accepts code or shell commands.
Uses openat2, or a descriptor-only no-symlink walk on kernels without it.
"""
import ctypes
import fcntl
import hashlib
import re
import secrets
import errno
import json
import os
import stat
import sys
import time
import zipfile
import signal

BENEATH = 0x08
NO_MAGICLINKS = 0x02
NO_SYMLINKS = 0x04


class How(ctypes.Structure):
    _fields_ = [('flags', ctypes.c_ulonglong), ('mode', ctypes.c_ulonglong), ('resolve', ctypes.c_ulonglong)]


_openat2_available = True
_machine = os.uname().machine
_syscall = ctypes.CDLL(None, use_errno=True).syscall


def openat_compat(fd, name, flags, mode=0, resolve=BENEATH | NO_MAGICLINKS):
    """Conservative Linux <5.6 fallback: every component is opened relative to
    an owned directory descriptor, with O_NOFOLLOW. Never reopen a checked path.
    Files.locate already canonicalizes legitimate links inside authorized roots;
    links introduced during resolution are rejected instead of followed.
    """
    name = os.fsdecode(name)
    if not resolve & BENEATH or resolve & ~(BENEATH | NO_MAGICLINKS | NO_SYMLINKS):
        raise OSError(errno.EINVAL, 'unsupported resolution flags')
    if not name or name.startswith('/') or '..' in name.split('/') or '\x00' in name:
        raise OSError(errno.EXDEV, 'path outside descriptor root')
    parts = [part for part in name.split('/') if part not in ('', '.')]
    if name.endswith('/'):
        flags |= os.O_DIRECTORY
    parent = os.dup(fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            os.close(parent)
            parent = child
        result = os.open(parts[-1] if parts else '.', flags | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=parent)
        if stat.S_ISLNK(os.fstat(result).st_mode):
            os.close(result)
            raise OSError(errno.ELOOP, 'symlink changed during secure resolution')
        return result
    finally:
        os.close(parent)


def openat2(fd, name, flags, mode=0, resolve=BENEATH | NO_MAGICLINKS):
    global _openat2_available
    # SYS_openat2 is 437 on the supported x86_64/aarch64 Linux deployments.
    if _machine not in ('x86_64', 'aarch64'):
        raise PermissionError('unsupported secure filesystem architecture')
    if not _openat2_available:
        return openat_compat(fd, name, flags, mode, resolve)
    how = How(flags | os.O_CLOEXEC, mode, resolve)
    result = _syscall(437, fd, os.fsencode(name), ctypes.byref(how), ctypes.sizeof(how))
    if result < 0:
        code = ctypes.get_errno()
        if code == errno.ENOSYS:
            _openat2_available = False
            return openat_compat(fd, name, flags, mode, resolve)
        raise OSError(code, 'secure filesystem resolution failed')
    return result


def within(path, root):
    return path == root or path.startswith(root.rstrip('/') + '/')


def json_text(value):
    """True when the string can cross JSON to PHP unchanged. Non-UTF-8 names use
    surrogateescape and would become lone surrogates rejected by json_decode."""
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def display_text(value):
    """Escaped, reversible-looking view of a non-UTF-8 name (e.g. bad\\xffname).
    The entry stays visible in listings instead of forcing terminal inspection."""
    if json_text(value):
        return value
    return value.encode('utf-8', 'surrogateescape').decode('utf-8', 'backslashreplace')


def expiration(value):
    if isinstance(value, bool) or not (isinstance(value, int) or (isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 16)):
        return 0
    value = int(value)
    return value // 1000 if value > 9999999999 else value


class Files:
    def __init__(self, request):
        self.request = request
        self.token = request['token']
        self.token_file = request['tokenFile']
        self.base = request['base']
        self.roots = None
        self.fds = []
        self.authorize()
        self.rootfds = []
        slash = os.open('/', os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for root in self.roots:
                fd = openat2(slash, root.lstrip('/') or '.', os.O_PATH | os.O_DIRECTORY,
                             resolve=BENEATH | NO_MAGICLINKS | NO_SYMLINKS)
                self.fds.append(fd)
                self.rootfds.append((root, fd))
        finally:
            os.close(slash)

    def release(self, fd):
        self.fds.remove(fd)
        os.close(fd)

    def authorize(self):
        with open(self.token_file, encoding='utf8') as source:
            record = json.load(source).get(self.token)
        if not isinstance(record, dict) or record.get('revoked') or expiration(record.get('expire')) <= time.time():
            raise PermissionError('authorization expired')
        full = record.get('admin', 'allowedRoots' not in record and record.get('terminal', True) is True) is True
        scope = record['allowedRoots'] if 'allowedRoots' in record else (['/'] if full else self.request.get('fallbackRoots', []))
        if not isinstance(scope, list) or not scope or any(not isinstance(p, str) or not p.startswith('/') for p in scope):
            raise PermissionError('invalid filesystem scope')
        roots = sorted(set(os.path.realpath(p) for p in scope))
        if self.roots is not None and roots != self.roots:
            raise PermissionError('filesystem scope changed')
        self.roots = roots

    def normalize(self, path):
        if not isinstance(path, str) or not path or '://' in path or '\\' in path or any(ord(c) < 32 or ord(c) == 127 for c in path):
            raise PermissionError('invalid path')
        return os.path.normpath(path if path.startswith('/') else os.path.join(self.base, path))

    def locate(self, path, follow=True):
        self.authorize()
        path = self.normalize(path)
        # Canonicalization permits legitimate absolute links between allowed roots.
        # It is not the IO guard: openat2 below binds resolution to an open root.
        path = os.path.realpath(path) if follow else os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
        trash = self.request.get('trashDirectory')
        if trash and within(path, os.path.normpath(trash)):
            raise PermissionError('private recovery storage')
        for root, fd in sorted(self.rootfds, key=lambda item: -len(item[0])):
            if within(path, root):
                return root, fd, os.path.relpath(path, root), path
        raise PermissionError('path outside authorized roots')

    def open(self, path, flags=os.O_RDONLY, mode=0):
        _, rootfd, relative, _ = self.locate(path)
        fd = openat2(rootfd, relative, flags | os.O_NONBLOCK, mode)
        self.fds.append(fd)
        info = os.fstat(fd)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise PermissionError('unsupported file type')
        self.authorize()
        return fd

    def open_upload(self, path):
        directory = self.normalize(self.request['uploadDirectory'])
        path = self.normalize(path)
        if os.path.dirname(path) != directory:
            raise PermissionError('invalid upload provenance')
        slash = os.open('/', os.O_PATH | os.O_DIRECTORY)
        try:
            root = openat2(slash, directory.lstrip('/'), os.O_PATH | os.O_DIRECTORY, resolve=BENEATH | NO_MAGICLINKS | NO_SYMLINKS)
            self.fds.append(root)
        finally:
            os.close(slash)
        fd = openat2(root, os.path.basename(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        self.fds.append(fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PermissionError('invalid upload type')
        self.authorize()
        return fd

    def parent(self, path):
        root, rootfd, relative, _ = self.locate(path, follow=False)
        if relative == '.' or self.normalize(path) in self.roots:
            raise PermissionError('cannot modify authorized root')
        fd = openat2(rootfd, os.path.dirname(relative) or '.', os.O_PATH | os.O_DIRECTORY)
        self.fds.append(fd)
        return fd, os.path.basename(relative)

    def mkdir(self, path):
        fd, name = self.parent(path)
        self.authorize()
        os.mkdir(name, 0o750, dir_fd=fd)

    def write(self, path, source):
        # Open without O_TRUNC first. No path is looked up again after authorization.
        fd = self.open(path, os.O_WRONLY | os.O_CREAT, 0o640)
        self.authorize()
        os.ftruncate(fd, 0)
        while True:
            block = source.read(262144)
            if not block:
                break
            self.authorize()
            view = memoryview(block)
            while view:
                view = view[os.write(fd, view):]

    def upload(self, source, target):
        # Both ends remain pinned by confined descriptors, including on fallback.
        source_fd = self.open_upload(source)
        target_fd = None
        try:
            target_fd = self.open(target, os.O_WRONLY | os.O_CREAT, 0o640)
            self.authorize()
            os.ftruncate(target_fd, 0)
            native_copy = hasattr(os, 'copy_file_range')
            while True:
                self.authorize()
                if native_copy:
                    try:
                        if os.copy_file_range(source_fd, target_fd, 262144):
                            continue
                    except OSError as error:
                        if error.errno not in (errno.EXDEV, errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
                            raise
                    # Unsupported filesystems (and kernels returning zero early)
                    # continue at the current offsets without restarting the copy.
                    native_copy = False
                block = os.read(source_fd, 262144)
                if not block:
                    break
                self.authorize()
                view = memoryview(block)
                while view:
                    view = view[os.write(target_fd, view):]
        finally:
            if target_fd is not None:
                self.release(target_fd)
            self.release(source_fd)

    def upload_many(self, uploads):
        # Release all per-file descriptors: a large batch must use bounded FDs.
        for upload in uploads:
            start = len(self.fds)
            try:
                self.upload(upload['source'], upload['target'])
            finally:
                for fd in self.fds[start:][::-1]:
                    self.release(fd)

    def upload_directories(self, base, directories):
        # Walk beneath the pinned destination; never follow substituted links.
        for directory in directories:
            parts = directory.split('/')
            if any(not part or part in ('.', '..') or '\\' in part for part in parts):
                raise PermissionError('invalid upload directory')
            fd = self.open(base, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in parts:
                    self.authorize()
                    try:
                        os.mkdir(part, 0o750, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = openat2(fd, part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                    resolve=BENEATH | NO_MAGICLINKS | NO_SYMLINKS)
                    self.release(fd)
                    fd = child
                    self.fds.append(fd)
            finally:
                self.release(fd)

    def directory_size(self, fd, deadline, seen=None):
        if time.monotonic() > deadline:
            return None
        self.authorize()
        info = os.fstat(fd)
        seen = set() if seen is None else seen
        identity = (info.st_dev, info.st_ino)
        if identity in seen:
            return 0
        if len(seen) >= 128:
            return None
        seen = seen | {identity}
        size = info.st_size
        with os.scandir(fd) as entries:
            for entry in entries:
                if time.monotonic() > deadline:
                    return None
                item = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(item.st_mode):
                    child = openat2(fd, entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                    try:
                        amount = self.directory_size(child, deadline, seen)
                    finally:
                        os.close(child)
                    if amount is None:
                        return None
                    size += amount
                else:
                    # Count link bytes, never follow links.
                    size += item.st_size
        return size

    def entries(self, path):
        fd = self.open(path, os.O_RDONLY | os.O_DIRECTORY)
        result = []
        budget = self.request.get('directoryStatsSeconds', 0)
        deadline = time.monotonic() + min(budget * 3, 15)
        for name in os.listdir(fd):
            display = display_text(name)
            try:
                item = os.stat(name, dir_fd=fd, follow_symlinks=False)
                link = stat.S_ISLNK(item.st_mode)
                if link:
                    # Metadata through a separately confined open, never unguarded stat.
                    child = self.open(os.path.join(path, name))
                    item = os.fstat(child)
                    self.release(child)
                if not (stat.S_ISREG(item.st_mode) or stat.S_ISDIR(item.st_mode)):
                    continue
                count = None
                size = item.st_size
                if stat.S_ISDIR(item.st_mode) and budget > 0:
                    size = None
                if stat.S_ISDIR(item.st_mode) and budget > 0 and time.monotonic() < deadline:
                    child = None
                    try:
                        child = self.open(os.path.join(path, name), os.O_RDONLY | os.O_DIRECTORY) if link else openat2(fd, name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                        if link:
                            self.fds.remove(child)
                        folder_deadline = min(deadline, time.monotonic() + budget)
                        count = len(os.listdir(child))
                        size = self.directory_size(child, folder_deadline)
                    except OSError:
                        size = None
                    finally:
                        if child is not None:
                            os.close(child)
                result.append(dict(name=display, count=count, path=os.path.join(path.rstrip('/') or '/', display),
                                   directory=stat.S_ISDIR(item.st_mode), link=link, size=size,
                                   mtime=item.st_mtime, atime=item.st_atime, ctime=item.st_ctime,
                                   permissions=stat.filemode(item.st_mode)))
            except (OSError, ValueError):
                # Unreadable/broken/escaping individual links do not break navigation.
                result.append(dict(name=display, path=os.path.join(path, display), denied=True))
        return result

    def remove(self, path, seen=None):
        parent, name = self.parent(path)
        self.authorize()
        item = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(item.st_mode):
            fd = openat2(parent, name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            self.fds.append(fd)
            for child in os.listdir(fd):
                # Descend using this descriptor, not the original mutable pathname.
                self.remove_at(fd, child)
            self.authorize()
            os.rmdir(name, dir_fd=parent)
        else:
            os.unlink(name, dir_fd=parent)

    def remove_at(self, parent, name):
        self.authorize()
        item = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISDIR(item.st_mode):
            fd = openat2(parent, name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for child in os.listdir(fd):
                    self.remove_at(fd, child)
            finally:
                os.close(fd)
            self.authorize()
            os.rmdir(name, dir_fd=parent)
        else:
            os.unlink(name, dir_fd=parent)

    def open_target(self, target, flags, mode=0):
        try:
            link = stat.S_ISLNK(os.stat(target[1], dir_fd=target[0], follow_symlinks=False).st_mode)
        except FileNotFoundError:
            link = False
        if link:
            fd = self.open(os.path.realpath('/proc/self/fd/' + str(target[0]) + '/' + target[1]), flags, mode)
            self.fds.remove(fd)
            return fd
        return openat2(target[0], target[1], flags | os.O_NOFOLLOW | os.O_NONBLOCK, mode)

    def copy_at(self, source, target, seen):
        self.authorize()
        info = os.fstat(source)
        if stat.S_ISDIR(info.st_mode):
            identity = (info.st_dev, info.st_ino)
            if identity in seen or len(seen) >= 128:
                raise PermissionError('recursive link')
            seen = seen | {identity}
            try:
                os.mkdir(target[1], 0o750, dir_fd=target[0])
            except FileExistsError:
                pass
            out = self.open_target(target, os.O_RDONLY | os.O_DIRECTORY)
            try:
                if within(os.readlink('/proc/self/fd/' + str(out)), os.readlink('/proc/self/fd/' + str(source))):
                    raise PermissionError('recursive destination')
                for name in os.listdir(source):
                    # Links in recursive copy cannot safely establish a new root;
                    # copy the link itself only when explicitly supported by policy.
                    if stat.S_ISLNK(os.stat(name, dir_fd=source, follow_symlinks=False).st_mode):
                        child = self.open(os.path.realpath('/proc/self/fd/' + str(source) + '/' + name))
                        self.fds.remove(child)
                    else:
                        child = openat2(source, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                    try:
                        self.copy_at(child, (out, name), seen)
                    finally:
                        os.close(child)
            finally:
                os.close(out)
        elif stat.S_ISREG(info.st_mode):
            out = self.open_target(target, os.O_WRONLY | os.O_CREAT, 0o640)
            try:
                if not stat.S_ISREG(os.fstat(out).st_mode):
                    raise PermissionError('unsupported destination')
                if (os.fstat(out).st_dev, os.fstat(out).st_ino) == (info.st_dev, info.st_ino):
                    raise PermissionError('source and destination are the same object')
                self.authorize()
                os.ftruncate(out, 0)
                while True:
                    block = os.read(source, 262144)
                    if not block:
                        break
                    self.authorize()
                    view = memoryview(block)
                    while view:
                        view = view[os.write(out, view):]
            finally:
                os.close(out)
        else:
            raise PermissionError('unsupported copy type')

    def copy(self, source, target):
        if within(self.locate(target)[3], self.locate(source)[3]):
            raise PermissionError('recursive copy')
        self.copy_at(self.open(source), self.parent(target), set())

    def move(self, source, target):
        src, name = self.parent(source)
        dst, new = self.parent(target)
        self.authorize()
        try:
            os.rename(name, new, src_dir_fd=src, dst_dir_fd=dst)
        except OSError as error:
            if error.errno != errno.EXDEV:
                raise
            self.copy(source, target)
            self.remove(source)

    def close(self):
        for fd in reversed(self.fds):
            os.close(fd)



class TrashError(Exception):
    def __init__(self, code):
        self.code = code


def rename_exclusive(source, name, target, new):
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(source, os.fsencode(name), target, os.fsencode(new), 1) != 0:
        raise OSError(ctypes.get_errno(), 'exclusive move failed')


class Trash:
    """Private per-owner recovery records; user paths always pass Files confinement."""
    def __init__(self, files):
        self.files = files
        self.fds = []
        path = files.normalize(files.request['trashDirectory'])
        # Ancestors only need search permission. Shared hosts commonly forbid
        # listing /home or tenant parents while allowing access to known paths.
        # Keep descriptor-relative traversal and reject symlinks at every step.
        slash = os.open('/', os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        self.fds.append(slash)
        parent = slash
        parts = path.strip('/').split('/')
        for part in parts:
            try:
                os.mkdir(part, 0o700, dir_fd=parent)
            except FileExistsError:
                pass
            parent = openat2(parent, part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW,
                             resolve=BENEATH | NO_MAGICLINKS | NO_SYMLINKS)
            self.fds.append(parent)
        self.storage_path = path
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise PermissionError('trash storage must be private')
        owner = hashlib.sha256(files.token.encode()).hexdigest()
        try:
            os.mkdir(owner, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        self.owner = openat2(parent, owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.fds.append(self.owner)
        owner_info = os.fstat(self.owner)
        if owner_info.st_uid != os.geteuid() or owner_info.st_mode & 0o077:
            raise PermissionError('trash owner storage must be private')
        self.lock = openat2(self.owner, '.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.fds.append(self.lock)
        deadline = time.monotonic() + 5
        while True:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TrashError('busy')
                time.sleep(0.01)
        files.authorize()

    def close(self):
        for fd in reversed(self.fds):
            os.close(fd)
        self.fds.clear()

    def item(self, identifier):
        if not isinstance(identifier, str) or re.fullmatch('[a-f0-9]{32}', identifier) is None:
            raise TrashError('not_found')
        try:
            fd = openat2(self.owner, identifier, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except FileNotFoundError:
            raise TrashError('not_found')
        self.fds.append(fd)
        meta = openat2(fd, 'metadata.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(meta).st_mode) or os.fstat(meta).st_size > 65536:
                raise PermissionError('invalid recovery record')
            data = json.loads(os.read(meta, 65537))
        finally:
            os.close(meta)
        if not isinstance(data, dict) or data.get('id') != identifier or not isinstance(data.get('originalPath'), str) or not isinstance(data.get('deletedAt'), int):
            raise PermissionError('invalid recovery record')
        self.files.locate(data['originalPath'], follow=False)
        return fd, data

    def list(self):
        entries = []
        for identifier in os.listdir(self.owner):
            if re.fullmatch('[a-f0-9]{32}', identifier) is None:
                continue
            fd = None
            try:
                fd, data = self.item(identifier)
                os.stat('contents', dir_fd=fd, follow_symlinks=False)
                entries.append(data)
            except (OSError, ValueError, TrashError):
                # Preserve incomplete records for recovery; never erase evidence.
                continue
            finally:
                if fd is not None:
                    self.fds.remove(fd)
                    os.close(fd)
        return sorted(entries, key=lambda entry: entry['deletedAt'], reverse=True)

    def copy_entry(self, source, name, target, new, depth=0):
        self.files.authorize()
        if depth > 128:
            raise PermissionError('directory nesting limit')
        info = os.stat(name, dir_fd=source, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(name, dir_fd=source), new, dir_fd=target)
        elif stat.S_ISDIR(info.st_mode):
            src = openat2(source, name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            os.mkdir(new, 0o700, dir_fd=target)
            dst = openat2(target, new, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                for child in os.listdir(src):
                    self.copy_entry(src, child, dst, child, depth + 1)
                os.fchmod(dst, stat.S_IMODE(info.st_mode))
                os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.fsync(dst)
            finally:
                os.close(src)
                os.close(dst)
        elif stat.S_ISREG(info.st_mode):
            src = openat2(source, name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            dst = openat2(target, new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(src).st_mode):
                    raise PermissionError('unsupported trash type')
                while True:
                    self.files.authorize()
                    block = os.read(src, 262144)
                    if not block:
                        break
                    view = memoryview(block)
                    while view:
                        view = view[os.write(dst, view):]
                if os.fstat(src).st_mtime_ns != info.st_mtime_ns:
                    raise OSError('source changed during copy')
                os.fchmod(dst, stat.S_IMODE(info.st_mode))
                os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
                os.fsync(dst)
            finally:
                os.close(src)
                os.close(dst)
        else:
            raise PermissionError('unsupported trash type')

    def transfer(self, source, name, target, new):
        self.files.authorize()
        try:
            rename_exclusive(source, name, target, new)
            return
        except OSError as error:
            if error.errno == errno.EEXIST:
                raise TrashError('conflict')
            if error.errno != errno.EXDEV:
                raise
        # Stage on the source volume so a pathname replacement cannot be removed.
        stage = '.fm-trash-move-' + secrets.token_hex(16)
        rename_exclusive(source, name, source, stage)
        temporary = '.pending-' + secrets.token_hex(16)
        try:
            self.copy_entry(source, stage, target, temporary)
            self.files.authorize()
            rename_exclusive(target, temporary, target, new)
        except Exception as error:
            try:
                self.files.remove_at(target, temporary)
            except OSError:
                pass
            try:
                rename_exclusive(source, stage, source, name)
            except OSError:
                raise TrashError('partial')
            if isinstance(error, OSError) and error.errno == errno.EEXIST:
                raise TrashError('conflict')
            raise
        try:
            self.files.remove_at(source, stage)
        except OSError:
            raise TrashError('partial')

    def put(self, path):
        parent, name = self.files.parent(path)
        original = self.files.locate(path, follow=False)[3]
        if within(self.storage_path, original) or within(original, self.storage_path):
            raise PermissionError('cannot trash recovery storage')
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise PermissionError('unsupported trash type')
        identifier = secrets.token_hex(16)
        os.mkdir(identifier, 0o700, dir_fd=self.owner)
        fd = openat2(self.owner, identifier, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.fds.append(fd)
        data = dict(id=identifier, name=name, originalPath=original, deletedAt=int(time.time()),
                    kind='link' if stat.S_ISLNK(info.st_mode) else 'folder' if stat.S_ISDIR(info.st_mode) else 'file',
                    size=None if stat.S_ISDIR(info.st_mode) else info.st_size)
        meta = openat2(fd, 'metadata.json', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(meta, 'w', encoding='utf8') as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.fsync(fd)
        os.fsync(self.owner)
        self.transfer(parent, name, fd, 'contents')
        os.fsync(fd)
        return data

    def make_parents(self, path):
        try:
            fd = self.files.open(path, os.O_RDONLY | os.O_DIRECTORY)
            self.files.release(fd)
        except FileNotFoundError:
            self.make_parents(os.path.dirname(path))
            try:
                self.files.mkdir(path)
            except FileExistsError:
                pass

    def restore(self, identifier, rename=False):
        fd, data = self.item(identifier)
        original = data['originalPath']
        self.make_parents(os.path.dirname(original))
        parent, name = self.files.parent(original)
        os.stat('contents', dir_fd=fd, follow_symlinks=False)
        for attempt in range(1000):
            target = name if attempt == 0 else self.restored_name(name, attempt)
            try:
                self.transfer(fd, 'contents', parent, target)
                self.cleanup(identifier, fd)
                return dict(id=identifier, restoredPath=os.path.join(os.path.dirname(original), target))
            except TrashError as error:
                if error.code != 'conflict' or not rename:
                    raise
        raise TrashError('conflict')

    @staticmethod
    def restored_name(name, attempt):
        base, extension = os.path.splitext(name)
        suffix = ' (restaurado ' + str(attempt) + ')'
        limit = 255 - len((suffix + extension).encode())
        base = base.encode()[:max(1, limit)].decode('utf8', errors='ignore')
        return base + suffix + extension

    def cleanup(self, identifier, fd):
        os.unlink('metadata.json', dir_fd=fd)
        os.rmdir(identifier, dir_fd=self.owner)
        os.fsync(self.owner)

    def purge(self, identifier):
        fd, data = self.item(identifier)
        self.files.remove_at(fd, 'contents')
        self.cleanup(identifier, fd)
        return dict(id=identifier)



def reply(value):
    sys.stdout.buffer.write(json.dumps(value, ensure_ascii=True).encode() + b'\n')
    sys.stdout.buffer.flush()


def download_plan(info, range_header, if_range, head=False):
    # All metadata and bytes refer to the very same securely opened descriptor.
    size = info.st_size
    identity = (info.st_dev, info.st_ino, size, info.st_mtime_ns, info.st_ctime_ns)
    etag = '"' + hashlib.sha256(repr(identity).encode()).hexdigest() + '"'
    result = dict(status=200, start=0, length=size, etag=etag, mtime=int(info.st_mtime))
    if head or not range_header or (if_range and if_range != etag):
        return result
    match = re.fullmatch(r'bytes=([0-9]{0,20})-([0-9]{0,20})', range_header) if isinstance(range_header, str) else None
    if not match or not any(match.groups()) or size == 0:
        return dict(result, status=416, length=0)
    first, last = match.groups()
    if not first:
        suffix = int(last)
        if suffix == 0:
            return dict(result, status=416, length=0)
        start, end = max(0, size - suffix), size - 1
    else:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
        if start >= size or end < start:
            return dict(result, status=416, length=0)
    return dict(result, status=206, start=start, length=end - start + 1)


def download_bytes(files, fd, plan):
    # Bigger, bounded blocks amortize pipe and policy overhead. Keep the
    # descriptor guard and recheck scope/revocation before every block.
    os.lseek(fd, plan['start'], os.SEEK_SET)
    remaining = plan['length']
    while remaining:
        files.authorize()
        block = os.read(fd, min(1048576, remaining))
        if not block:
            raise OSError('download truncated')
        sys.stdout.buffer.write(block)
        remaining -= len(block)
    sys.stdout.buffer.flush()
    files.authorize()
    current = os.fstat(fd)
    if download_plan(current, '', '')['etag'] != plan['etag']:
        raise OSError('download changed during transfer')



ZIP_BLOCK = 1024 * 1024
ZIP_ALREADY_COMPRESSED = ('.zip', '.gz', '.tgz', '.bz2', '.xz', '.7z', '.rar', '.zst',
                          '.jpg', '.jpeg', '.png', '.webp', '.gif', '.mp3', '.mp4',
                          '.webm', '.opus', '.ogg', '.pdf', '.dump')


def zip_member(name):
    if (not isinstance(name, str) or not name or name.startswith('/') or ':' in name
            or '\\' in name or any(ord(c) < 32 or ord(c) == 127 for c in name)):
        raise PermissionError('archive path')
    parts = name.rstrip('/').split('/')
    if any(part in ('', '.', '..') for part in parts) or len(parts) > 128:
        raise PermissionError('archive path')
    return '/'.join(parts)


def zip_identity(info):
    return info.st_dev, info.st_ino


def zip_existing(parent, name):
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError('archive destination type')
    return info


def zip_atomic(files, parent, name, writer):
    # Stage only the final stream, on the same filesystem. Never reopen a
    # checked path or follow a target symlink; publish only a complete member.
    previous = zip_existing(parent, name)
    temporary = '.fm-archive-' + secrets.token_hex(16)
    fd = openat2(parent, temporary, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    published = False
    try:
        identity = zip_identity(os.fstat(fd))
        with os.fdopen(os.dup(fd), 'w+b') as output:
            writer(output, identity)
        files.authorize()
        if zip_identity(os.stat(temporary, dir_fd=parent, follow_symlinks=False)) != identity:
            raise PermissionError('archive staging changed')
        current = zip_existing(parent, name)
        if (current is None) != (previous is None) or (current is not None and
                (zip_identity(current), current.st_mtime_ns, current.st_ctime_ns) !=
                (zip_identity(previous), previous.st_mtime_ns, previous.st_ctime_ns)):
            raise PermissionError('archive destination changed')
        if current is not None:
            staged = os.fstat(fd)
            if (staged.st_uid, staged.st_gid) != (current.st_uid, current.st_gid):
                os.fchown(fd, current.st_uid, current.st_gid)
            os.fchmod(fd, stat.S_IMODE(current.st_mode) & 0o777)
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        else:
            os.fchmod(fd, 0o640)
            # Publish a brand-new file without overwriting a concurrent creator.
            os.link(temporary, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.unlink(temporary, dir_fd=parent)
        published = True
    finally:
        os.close(fd)
        if not published:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass


def zip_copy(files, source, destination, expected):
    written = 0
    while True:
        files.authorize()
        block = source.read(min(ZIP_BLOCK, expected - written + 1))
        if not block:
            break
        written += len(block)
        if written > expected:
            raise PermissionError('archive size changed')
        destination.write(block)
    if written != expected:
        raise PermissionError('archive truncated')
    files.authorize()


def zip_info(name, info, directory, level):
    stamp = time.localtime(info.st_mtime)[:6]
    if not 1980 <= stamp[0] <= 2107:
        stamp = (1980, 1, 1, 0, 0, 0)
    entry = zipfile.ZipInfo(name + ('/' if directory else ''), stamp)
    entry.create_system = 3
    entry.external_attr = ((stat.S_IFDIR if directory else stat.S_IFREG) | (stat.S_IMODE(info.st_mode) & 0o777)) << 16
    if directory:
        entry.external_attr |= 0x10
    entry.compress_type = (zipfile.ZIP_STORED if directory or level == 0 or name.lower().endswith(ZIP_ALREADY_COMPRESSED)
                           else zipfile.ZIP_DEFLATED)
    entry.file_size = 0 if directory else info.st_size
    # ZipInfo accepts a per-member compression level on all supported Python
    # versions; the public name was introduced in Python 3.13.
    if hasattr(entry, 'compress_level'):
        entry.compress_level = level
    else:
        entry._compresslevel = level
    return entry


def zip_add(files, archive, fd, name, level, seen, names, skip):
    files.authorize()
    name = zip_member(name)
    info = os.fstat(fd)
    identity = zip_identity(info)
    if identity in skip:
        return
    if name in names:
        raise PermissionError('duplicate archive member')
    names.add(name)
    if stat.S_ISDIR(info.st_mode):
        if identity in seen or len(seen) >= 128:
            raise PermissionError('recursive archive link')
        archive.writestr(zip_info(name, info, True, level), b'')
        for child in os.listdir(fd):
            # Also check the broker's private recovery scope for ordinary
            # children; the open itself remains relative to the original fd.
            candidate = os.path.join(os.readlink('/proc/self/fd/' + str(fd)), child)
            files.locate(candidate)
            if stat.S_ISLNK(os.stat(child, dir_fd=fd, follow_symlinks=False).st_mode):
                # Preserve the existing behavior for authorized symbolic links,
                # while revalidating and pinning the resolved target descriptor.
                child_fd = files.open(candidate)
                files.fds.remove(child_fd)
            else:
                child_fd = openat2(fd, child, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                zip_add(files, archive, child_fd, name + '/' + child, level, seen | {identity}, names, skip)
            finally:
                os.close(child_fd)
    elif stat.S_ISREG(info.st_mode):
        with os.fdopen(os.dup(fd), 'rb') as source, archive.open(zip_info(name, info, False, level), 'w', force_zip64=True) as output:
            zip_copy(files, source, output, info.st_size)
        updated = os.fstat(fd)
        if (updated.st_size, updated.st_mtime_ns, updated.st_ctime_ns) != (info.st_size, info.st_mtime_ns, info.st_ctime_ns):
            raise PermissionError('archive source changed')
    else:
        raise PermissionError('archive source type')


def zip_create(files, destination, paths, level):
    if not isinstance(paths, list) or not paths or any(not isinstance(p, str) or not p for p in paths):
        raise PermissionError('archive sources')
    if type(level) is not int or not 0 <= level <= 9:
        raise PermissionError('archive compression level')
    parent, name = files.parent(destination)
    previous = zip_existing(parent, name)
    # Acknowledge first so the short broker startup timeout is not a total
    # archive job deadline; proc_close obtains the actual completion status.
    reply({'ok': True})
    def write(output, temporary):
        skip = {temporary}
        if previous is not None:
            skip.add(zip_identity(previous))
        names = set()
        with zipfile.ZipFile(output, 'w', allowZip64=True) as archive:
            for source in paths:
                fd = files.open(source)
                try:
                    zip_add(files, archive, fd, os.path.basename(files.normalize(source)), level, set(), names, skip)
                finally:
                    files.release(fd)
    zip_atomic(files, parent, name, write)


def zip_directory(files, path):
    # Open/create each component relative to the authorized root descriptor.
    # Never follow a symlink introduced between validation and extraction.
    _, rootfd, relative, resolved = files.locate(path)
    if resolved != files.normalize(path):
        raise PermissionError('archive destination link')
    fd = os.dup(rootfd)
    try:
        for part in relative.split('/'):
            if part == '.':
                continue
            files.authorize()
            try:
                child = openat2(fd, part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o750, dir_fd=fd)
                except FileExistsError:
                    pass
                child = openat2(fd, part, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def zip_validate_destination(files, path, directory):
    _, _, _, resolved = files.locate(path)
    if resolved != files.normalize(path):
        raise PermissionError('archive destination link')
    # Preliminary metadata only: writes still use the confined descriptors.
    probe = resolved
    while not os.path.lexists(probe):
        probe = os.path.dirname(probe)
    info = os.lstat(probe)
    if probe != resolved or directory:
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError('archive destination type')
    elif not stat.S_ISREG(info.st_mode):
        raise PermissionError('archive destination type')


def zip_extract(files, source, target, maximum, entry_limit):
    if type(maximum) is not int or maximum <= 0 or type(entry_limit) is not int or entry_limit <= 0:
        raise PermissionError('archive limits')
    fd = files.open(source)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise PermissionError('archive source type')
    target = files.locate(target)[3]
    supported = {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA}
    if hasattr(zipfile, 'ZIP_ZSTANDARD'):
        supported.add(zipfile.ZIP_ZSTANDARD)
    with os.fdopen(os.dup(fd), 'rb') as stream, zipfile.ZipFile(stream) as archive:
        entries = archive.infolist()
        if len(entries) > entry_limit:
            raise PermissionError('archive entry limit')
        total = 0
        names = {}
        plan = []
        for member in entries:
            files.authorize()
            if member.orig_filename != member.filename or member.flag_bits & 1:
                raise PermissionError('archive member name or encryption')
            name = zip_member(member.filename)
            directory = member.is_dir()
            mode = (member.external_attr >> 16) & 0o170000
            if mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG):
                raise PermissionError('archive link or special file')
            if name in names or member.file_size < 0 or (directory and member.file_size != 0):
                raise PermissionError('duplicate or invalid archive member')
            names[name] = directory
            total += member.file_size
            if total > maximum:
                raise PermissionError('archive size limit')
            destination = os.path.join(target, name)
            zip_validate_destination(files, destination, directory)
            if os.path.lexists(destination) and zip_identity(os.lstat(destination)) == zip_identity(info):
                raise PermissionError('archive would overwrite itself')
            plan.append((member, destination, directory))
        for name in names:
            parent_name = os.path.dirname(name)
            while parent_name:
                if parent_name in names and not names[parent_name]:
                    raise PermissionError('conflicting archive members')
                parent_name = os.path.dirname(parent_name)
        # Keep the previous decoder for uncommon ZIP methods supported by
        # libzip but not Python. No destination has been touched yet.
        if any(member.compress_type not in supported for member in entries):
            reply({'ok': True, 'result': {'fallback': True}})
            return
        reply({'ok': True})
        for member, destination, directory in plan:
            files.authorize()
            parent = zip_directory(files, destination if directory else os.path.dirname(destination))
            try:
                if directory:
                    continue
                def write(output, _):
                    with archive.open(member, 'r') as contents:
                        zip_copy(files, contents, output, member.file_size)
                zip_atomic(files, parent, os.path.basename(destination), write)
            finally:
                os.close(parent)


def main():
    request = json.loads(sys.stdin.buffer.readline(1048576))
    files = None
    replied = False
    try:
        files = Files(request)
        op = request['op']
        path = request.get('path')
        if op in ('zip-create', 'zip-extract'):
            def cancel_archive(_signum, _frame):
                raise InterruptedError('archive canceled')
            signal.signal(signal.SIGTERM, cancel_archive)
        if op == 'zip-create':
            replied = True
            zip_create(files, path, request.get('paths'), request.get('level', 1))
        elif op == 'zip-extract':
            replied = True
            zip_extract(files, path, request.get('target'), request.get('maximum'), request.get('entryLimit'))
        elif op == 'download':
            fd = files.open(path)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise PermissionError('not a regular file')
            head = request.get('head', False)
            plan = download_plan(info, request.get('range', ''), request.get('ifRange', ''), head)
            reply({'ok': True, 'size': info.st_size, 'result': plan})
            replied = True
            if not head and plan['status'] != 416:
                download_bytes(files, fd, plan)
        elif op in ('read', 'read-upload'):
            fd = files.open_upload(path) if op == 'read-upload' else files.open(path)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise PermissionError('not a regular file')
            offset = request.get('offset', 0)
            remaining = request.get('length')
            if not isinstance(offset, int) or offset < 0 or (remaining is not None and (not isinstance(remaining, int) or remaining < 0)):
                raise PermissionError('invalid range')
            os.lseek(fd, offset, os.SEEK_SET)
            reply({'ok': True, 'size': info.st_size})
            replied = True
            while True:
                files.authorize()
                block = os.read(fd, min(262144, remaining) if remaining is not None else 262144)
                if remaining is not None:
                    remaining -= len(block)
                if not block:
                    break
                sys.stdout.buffer.write(block)
            sys.stdout.buffer.flush()
        elif op == 'search-files':
            # One authorized helper handles a bounded batch, avoiding one Python
            # process per file. Every file remains confined by Files.open().
            paths = request.get('paths')
            needle = request.get('needle')
            if (not isinstance(paths, list) or len(paths) > 64 or
                    any(not isinstance(item, str) or len(item) > 8192 for item in paths) or
                    not isinstance(needle, str) or not needle or len(needle.encode('utf8')) > 4096):
                raise PermissionError('invalid search batch')
            target = needle.encode('utf8').lower()
            overlap = max(0, len(target) - 1)
            matched = []
            for index, candidate in enumerate(paths):
                files.authorize()
                fd = None
                try:
                    fd = files.open(candidate)
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        continue
                    tail = b''
                    while True:
                        files.authorize()
                        data = os.read(fd, 262144)
                        if not data:
                            break
                        data = tail + data.lower()
                        if target in data:
                            matched.append(index)
                            break
                        tail = data[-overlap:] if overlap else b''
                except OSError:
                    # Listing can race with deletion or permission changes.
                    # Revoked credentials must still abort the entire batch.
                    files.authorize()
                finally:
                    if fd is not None:
                        files.release(fd)
            files.authorize()
            reply({'ok': True, 'result': {'matched': matched}})
        elif op in ('directory-size', 'directory-identity'):
            fd = files.open(path, os.O_RDONLY | os.O_DIRECTORY)
            info = os.fstat(fd)
            stamp = [info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns]
            if op == 'directory-identity':
                files.authorize()
                reply({'ok': True, 'result': {'stamp': stamp}})
                return 0
            deadline = time.monotonic() + min(45, max(1, request.get('sizeSeconds', 40)))
            try:
                size = files.directory_size(fd, deadline)
            except OSError:
                size = None
            files.authorize()
            reply({'ok': True, 'result': {'size': size, 'stamp': stamp}})
        elif op == 'list-many':
            paths = request.get('paths')
            if not isinstance(paths, list) or len(paths) > 64 or any(not isinstance(item, str) or len(item) > 8192 for item in paths):
                raise PermissionError('invalid directory batch')
            groups = []
            for candidate in paths:
                files.authorize()
                try:
                    groups.append({'entries': files.entries(candidate)})
                except OSError:
                    files.authorize()
                    groups.append({'entries': None})
                finally:
                    # Each directory's open descriptor must be reclaimed before
                    # processing the next path, otherwise root-wide scans grow FDs.
                    while len(files.fds) > len(files.rootfds):
                        files.release(files.fds[-1])
            files.authorize()
            reply({'ok': True, 'result': {'groups': groups}})
        elif op == 'list':
            entries = files.entries(path)
            files.authorize()
            reply({'ok': True, 'entries': entries})
        elif op in ('trash-put', 'trash-list', 'trash-restore', 'trash-purge'):
            trash = Trash.__new__(Trash)
            trash.fds = []
            try:
                trash.__init__(files)
                if op == 'trash-put':
                    result = trash.put(path)
                elif op == 'trash-list':
                    result = {'entries': trash.list()}
                elif op == 'trash-restore':
                    result = trash.restore(request.get('id'), request.get('rename') is True)
                else:
                    result = trash.purge(request.get('id'))
                reply({'ok': True, 'result': {'success': True, **result}})
            except TrashError as error:
                reply({'ok': True, 'result': {'success': False, 'code': error.code}})
            except FileNotFoundError:
                reply({'ok': True, 'result': {'success': False, 'code': 'not_found'}})
            finally:
                trash.close()
        elif op == 'write':
            # Handshake permits streaming arbitrarily large uploads without buffering.
            # Validate and pin the target before accepting its bytes.
            fd = files.open(path, os.O_WRONLY | os.O_CREAT, 0o640)
            files.authorize()
            reply({'ok': True})
            replied = True
            os.ftruncate(fd, 0)
            while True:
                block = sys.stdin.buffer.read(262144)
                if not block:
                    break
                files.authorize()
                view = memoryview(block)
                while view:
                    view = view[os.write(fd, view):]
        elif op == 'upload':
            files.upload(path, request['target'])
            reply({'ok': True})
        elif op == 'upload-many':
            files.upload_directories(request.get('uploadBase'), request.get('directories', []))
            files.upload_many(request['uploads'])
            reply({'ok': True})
        elif op == 'mkdir':
            files.mkdir(path)
            reply({'ok': True})
        elif op == 'symlink':
            parent, name = files.parent(path)
            target = request['target']
            files.locate(os.path.join(os.path.dirname(path), target))
            files.authorize()
            os.symlink(target, name, dir_fd=parent)
            reply({'ok': True})
        elif op == 'remove':
            files.remove(path)
            reply({'ok': True})
        elif op == 'copy':
            files.copy(path, request['target'])
            reply({'ok': True})
        elif op == 'move':
            files.move(path, request['target'])
            reply({'ok': True})
        else:
            raise PermissionError('unknown operation')
    except (OSError, ValueError, TypeError, KeyError, zipfile.BadZipFile, RuntimeError):
        if not replied:
            reply({'ok': False})
        return 1
    finally:
        if files:
            files.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())


