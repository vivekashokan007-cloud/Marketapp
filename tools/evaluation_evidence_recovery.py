"""Local operator custody recovery. Requires a private copy of the no-backup
directory, or a debuggable device with the app stopped and run-as access.
Never uploads, assigns account ownership, or deletes a valid pending checkpoint.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import zipfile

QUEUE = 'evaluation_evidence_pending_v1'
QUARANTINE = QUEUE + '_quarantine_v1'
MAX_FILES = 8192
MAX_BYTES = 512 * 1024 * 1024


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(doc):
    return json.dumps(doc, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode()


def safe_parts(name):
    p = PurePosixPath(name)
    if (p.is_absolute() or '..' in p.parts or not p.parts or
            p.parts[0] not in (QUEUE, QUARANTINE) or str(p) != name):
        raise ValueError('UNSAFE_PATH')
    return p.parts


def read_regular(root, name):
    parts = safe_parts(name)
    path = root
    for part in parts:
        path = path / part
        if path.is_symlink():
            raise ValueError('SYMLINK_REFUSED')
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError('NONREGULAR_OR_HARDLINK_REFUSED')
        if before.st_size > MAX_BYTES:
            raise ValueError('BYTE_LIMIT')
        data = stream.read(MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns) or len(data) != before.st_size:
            raise ValueError('FILE_CHANGED')
        return data


def inventory(root):
    rows = []
    total = 0
    for folder in (QUEUE, QUARANTINE):
        base = root / folder
        if not base.exists() and not base.is_symlink():
            continue
        if base.is_symlink() or not base.is_dir():
            raise ValueError('UNSAFE_DIRECTORY')
        for parent, directories, files in os.walk(base, followlinks=False):
            if any((Path(parent) / n).is_symlink() for n in directories):
                raise ValueError('SYMLINK_REFUSED')
            for name in sorted(files):
                path = (Path(parent) / name).relative_to(root).as_posix()
                data = read_regular(root, path)
                total += len(data)
                if len(rows) >= MAX_FILES or total > MAX_BYTES:
                    raise ValueError('ARCHIVE_LIMIT')
                rows.append(dict(path=path, size=len(data), sha256=sha(data)))
    return sorted(rows, key=lambda r: r['path'])


def snapshot(root, archive):
    root = root.resolve(strict=True)
    if archive.resolve().is_relative_to(root):
        raise ValueError('ARCHIVE_MUST_BE_OUTSIDE_SOURCE')
    rows = inventory(root)
    manifest = dict(schema='mr.evaluation_evidence.local_recovery.v1', files=rows,
                    authority='LOCAL_FORENSIC_CUSTODY_ONLY_NO_OWNER_INFERENCE')
    try:
        fd = os.open(archive, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as raw, zipfile.ZipFile(raw, 'w', zipfile.ZIP_DEFLATED) as z:
            z.writestr('manifest.json', canonical(manifest))
            for row in rows:
                data = read_regular(root, row['path'])
                if sha(data) != row['sha256']:
                    raise ValueError('FILE_CHANGED')
                z.writestr(row['path'], data)
        # Do not accept a snapshot if the inventory changed while writing.
        if inventory(root) != rows:
            raise ValueError('SOURCE_CHANGED_RETRY_WITH_WRITERS_STOPPED')
        return verify(archive)
    except Exception:
        # Failed archive is left for operator inspection, never used for cleanup.
        raise


def verify(archive):
    with zipfile.ZipFile(archive) as z:
        if len(z.infolist()) > MAX_FILES + 1 or sum(i.file_size for i in z.infolist()) > MAX_BYTES + 2*1024*1024:
            raise ValueError('ARCHIVE_LIMIT')
        names = z.namelist()
        if len(set(names)) != len(names):
            raise ValueError('DUPLICATE_MEMBER')
        if z.getinfo('manifest.json').file_size > 2*1024*1024:
            raise ValueError('MANIFEST_LIMIT')
        text = z.read('manifest.json')
        doc = json.loads(text)
        if doc.get('schema') != 'mr.evaluation_evidence.local_recovery.v1':
            raise ValueError('MANIFEST_SCHEMA')
        rows = doc['files']
        expected = {r['path'] for r in rows}
        if len(expected) != len(rows) or set(names) != expected | {'manifest.json'}:
            raise ValueError('MANIFEST_MISMATCH')
        for row in rows:
            safe_parts(row['path'])
            data = z.read(row['path'])
            if len(data) != row['size'] or sha(data) != row['sha256']:
                raise ValueError('ARCHIVE_HASH_MISMATCH')
        return dict(manifest_sha256=sha(text), files=len(rows), bytes=sum(r['size'] for r in rows))


def clear_quarantine(root, archive, confirmation):
    """Explicit operator action after external archive verification. Pending,
    including foreign-owner checkpoints, is never deleted by this tool.
    App and all writers must be stopped throughout export and cleanup.
    """
    receipt = verify(archive)
    if confirmation != 'CLEAR_QUARANTINE:' + receipt['manifest_sha256']:
        raise ValueError('EXPLICIT_CONFIRMATION_REQUIRED')
    root = root.resolve(strict=True)
    with zipfile.ZipFile(archive) as z:
        rows = json.loads(z.read('manifest.json'))['files']
    selected = [r for r in rows if PurePosixPath(r['path']).parts[0] == QUARANTINE]
    # Validate all originals before deleting any. A partial failure remains
    # recoverable from the verified external archive and append-only audit log.
    for row in selected:
        if sha(read_regular(root, row['path'])) != row['sha256']:
            raise ValueError('ORIGINAL_CHANGED')
    log = root / 'evaluation_recovery_cleanup.jsonl'
    fd = os.open(log, os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'ab') as stream:
        for row in selected:
            if sha(read_regular(root, row['path'])) != row['sha256']:
                raise ValueError('ORIGINAL_CHANGED')
            stream.write(canonical(dict(action='OWNER_CONFIRMED_ARCHIVED_QUARANTINE_REMOVAL',
                                        manifest_sha256=receipt['manifest_sha256'], **row)) + b'\n')
            stream.flush()
            os.fsync(stream.fileno())
            (root / row['path']).unlink()
    # Only empty directories; never recursively delete unarchived entries.
    base = root / QUARANTINE
    if base.is_dir():
        for parent, directories, _ in os.walk(base, topdown=False, followlinks=False):
            for name in directories:
                try:
                    (Path(parent)/name).rmdir()
                except OSError:
                    pass
    return dict(removed=len(selected), pending_deleted=0, **receipt)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=('snapshot', 'verify', 'clear-quarantine'))
    p.add_argument('archive', type=Path)
    p.add_argument('--root', type=Path)
    p.add_argument('--confirm')
    a = p.parse_args()
    if a.action == 'verify':
        result = verify(a.archive)
    elif a.root is None:
        p.error('--root is required')
    elif a.action == 'snapshot':
        result = snapshot(a.root, a.archive)
    else:
        result = clear_quarantine(a.root, a.archive, a.confirm)
    print(json.dumps(result, sort_keys=True))


if __name__ == '__main__':
    main()
