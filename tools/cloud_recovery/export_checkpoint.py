#!/usr/bin/env python3
"""Read a confirmed Market Radar checkpoint into a verified, private recovery tar."""

import argparse
from contextlib import closing
import gzip
import getpass
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import tarfile
import tempfile
import time
import shutil
import errno
import warnings
from urllib.parse import urlsplit


OBJECT_LIMIT = 8 * 1024 * 1024
CHUNK = 1024 * 1024
MAX_SHARDS = 4096
SHARD_ROWS = 512
SHA = re.compile(r"[0-9a-f]{64}\Z")
ARCHIVE_PREFIX = "files/cloud_history_outbox_v1/"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def valid_hash(value):
    return isinstance(value, str) and SHA.fullmatch(value) is not None


def parsed(data):
    def unique(pairs):
        out = {}
        for key, value in pairs:
            require(key not in out, "Duplicate JSON key in checkpoint")
            out[key] = value
        return out

    return json.loads(data, object_pairs_hook=unique)


def read_object(get, object_hash, limit=OBJECT_LIMIT):
    require(valid_hash(object_hash), "Invalid content address")
    data = get(object_hash, limit)
    require(len(data) <= limit and digest(data) == object_hash, "Checkpoint object is corrupt")
    return data


def safe_path(path):
    return (path.startswith(("files/", "prefs/")) and len(path.encode("utf-16-le")) <= 2048
            and "\x00" not in path and "\\" not in path
            and all(part not in ("", ".", "..") for part in path.split("/")))


def archive_bucket(path):
    first = path[len(ARCHIVE_PREFIX):len(ARCHIVE_PREFIX) + 1].lower()
    return int(first, 16) if path.startswith(ARCHIVE_PREFIX) and first and first in "0123456789abcdef" else -1


def add_bytes(tar, name, data):
    item = tarfile.TarInfo(name)
    item.mode = 0o600
    item.size = len(data)
    tar.addfile(item, io.BytesIO(data))
    tar.members.clear()


def load_index(get, head, index, tar):
    root_bytes = read_object(get, head["manifest_sha256"])
    root = parsed(root_bytes)
    require(type(root.get("version_code")) is int and root["version_code"] > 0, "Invalid checkpoint version")
    add_bytes(tar, "checkpoint/root.json", root_bytes)

    def insert(entries, route=None):
        require(isinstance(entries, dict), "Invalid checkpoint entries")
        if route is not None:
            require(len(entries) == route[1], "Checkpoint shard count mismatch")
        for path, entry in entries.items():
            require(safe_path(path), "Unsafe checkpoint path")
            require(route is None or archive_bucket(path) == route[0], "Checkpoint archive route mismatch")
            index.execute("INSERT INTO entries VALUES (?,?)", (path, json.dumps(entry, separators=(",", ":"))))

    require(type(root.get("format")) is int, "Unsupported checkpoint format")
    if root["format"] == 1:
        insert(root["entries"])
    elif root.get("format") == 2:
        refs = root["shards"]
        routes = root.get("archive_buckets")
        require(isinstance(refs, list) and len(refs) <= MAX_SHARDS and all(valid_hash(h) for h in refs)
                and len(set(refs)) == len(refs), "Invalid checkpoint shard list")
        require("archive_buckets" not in root or isinstance(routes, list) and len(routes) == len(refs),
                "Invalid checkpoint routes")
        count = 0
        for index_in_root, sha in enumerate(refs):
            route = routes[index_in_root] if routes is not None else None
            if routes is not None:
                require(isinstance(route, list) and len(route) == 2 and type(route[0]) is int
                        and -1 <= route[0] <= 15 and type(route[1]) is int and 1 <= route[1] <= SHARD_ROWS,
                        "Invalid checkpoint route")
            shard = read_object(get, sha)
            entries = parsed(shard)["entries"]
            require(isinstance(entries, dict) and 1 <= len(entries) <= SHARD_ROWS, "Invalid checkpoint shard")
            insert(entries, route)
            count += len(entries)
            add_bytes(tar, "checkpoint/shards/" + sha, shard)
        require(type(root.get("entry_count")) is int and count == root["entry_count"], "Checkpoint entry count mismatch")
    else:
        raise ValueError("Unsupported checkpoint format")


def add_verified_file(get, tar, path, entry, work):
    require(isinstance(entry, dict) and type(entry.get("size")) is int and entry["size"] >= 0
            and valid_hash(entry.get("sha256")) and isinstance(entry.get("chunks"), list), "Invalid file entry")
    sha = hashlib.sha256()
    total = 0
    with tempfile.TemporaryFile(dir=work) as file:
        for part in entry["chunks"]:
            length = part["size"]
            require(type(length) is int and 1 <= length <= CHUNK, "Invalid checkpoint chunk size")
            require(length <= entry["size"] - total, "Checkpoint chunk exceeds file size")
            packed = read_object(get, part["hash"], CHUNK + 4096)
            with gzip.GzipFile(fileobj=io.BytesIO(packed)) as stream:
                raw = stream.read(length + 1)
            require(len(raw) == length, "Checkpoint chunk length mismatch")
            sha.update(raw)
            file.write(raw)
            total += length
        require(total == entry["size"] and sha.hexdigest() == entry["sha256"], "Checkpoint file verification failed")
        item = tarfile.TarInfo(path)
        item.mode = 0o600
        item.size = total
        file.seek(0)
        tar.addfile(item, file)
        tar.members.clear()
    return total


def export(destination, head, get, check_head):
    destination = Path(destination)
    require(not destination.exists(), "Choose a new destination")
    with tempfile.TemporaryDirectory(prefix=".market-radar-recovery-", dir=destination.parent) as work:
        temp = Path(work) / "checkpoint.tar"
        # TemporaryDirectory and the exclusively created tar are both private.
        with closing(sqlite3.connect(Path(work) / "index.db")) as index:
            index.execute("CREATE TABLE entries (path TEXT PRIMARY KEY, entry TEXT NOT NULL) WITHOUT ROWID")
            with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as target:
                with tarfile.open(fileobj=target, mode="w|") as tar:
                    load_index(get, head, index, tar)
                    files = total = 0
                    for path, entry in index.execute("SELECT path,entry FROM entries ORDER BY path"):
                        total += add_verified_file(get, tar, path, parsed(entry), work)
                        files += 1
                    try:
                        latest_head = check_head()
                    except (OSError, http.client.HTTPException):
                        latest_head = None
                        warnings.warn("The cloud head could not be rechecked. Export preserves the verified starting revision.")
                    proof = {
                        "revision": head["revision"], "manifest_sha256": head["manifest_sha256"],
                        "files": files, "bytes": total, "pinned_revision_verified": True,
                        "head_rechecked": latest_head is not None,
                        "head_advanced_during_export": latest_head != head if latest_head is not None else None,
                        "latest_observed_revision": latest_head["revision"] if latest_head is not None else None,
                    }
                    add_bytes(tar, "checkpoint/verified.json", json.dumps(proof).encode("utf-8"))
                target.flush()
                os.fsync(target.fileno())
        # Publish the finished file without replacing any existing export.
        try:
            os.link(temp, destination)
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.EACCES, errno.EINVAL, errno.ENOSYS):
                raise
            # Exclusive creation preserves an existing file even on filesystems without hard links.
            fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb") as output, temp.open("rb") as source:
                    shutil.copyfileobj(source, output)
                    output.flush()
                    os.fsync(output.fileno())
            except BaseException:
                destination.unlink()
                raise
        if hasattr(os, "O_DIRECTORY"):
            try:
                fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError as error:
                if error.errno not in (errno.EINVAL, errno.ENOTSUP):
                    raise
    return files, total


def valid_owner(value):
    return isinstance(value, str) and re.fullmatch(
        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value
    ) is not None


class OwnerStorage:
    """Owner-scoped reads with optional authentication renewal. Never writes checkpoint data."""

    def __init__(self, url, api_key, token):
        parsed_url = urlsplit(url)
        require(parsed_url.scheme == "https" and parsed_url.hostname and not parsed_url.username
                and not parsed_url.password and parsed_url.path in ("", "/") and not parsed_url.query
                and not parsed_url.fragment, "Enter the HTTPS Supabase project origin")
        require(all(value and re.fullmatch(r"[!-~]+", value) for value in (api_key, token)),
                "Set the API key and the authenticated owner's access token")
        self.connection = http.client.HTTPSConnection(parsed_url.hostname, parsed_url.port, timeout=60)
        self.headers = {"apikey": api_key, "Authorization": "Bearer " + token}
        self.owner = None

    def login(self):
        email = input("Recovery account email: ").strip()
        password = getpass.getpass("Recovery account password: ")
        payload = json.dumps({"email": email, "password": password})
        self.connection.request("POST", "/auth/v1/token?grant_type=password", body=payload,
                                headers={"apikey": self.headers["apikey"], "Content-Type": "application/json"})
        response = self.connection.getresponse()
        with response:
            require(response.status == 200, "Recovery sign-in failed")
            data = response.read(64 * 1024 + 1)
            require(len(data) <= 64 * 1024, "Authorization response exceeds expected size")
        session = parsed(data)
        require(valid_owner(session["user"]["id"]), "Invalid recovery owner")
        self.owner = session["user"]["id"]
        self.headers["Authorization"] = "Bearer " + session["access_token"]
        os.environ["MARKET_RADAR_RECOVERY_REFRESH_TOKEN"] = session["refresh_token"]

    def _exchange(self, method, path, limit, headers, body=None, allow_unauthorized=False):
        for attempt in range(5):
            try:
                self.connection.request(method, path, headers=headers, body=body)
                response = self.connection.getresponse()
                with response:
                    if response.status == 401 and allow_unauthorized:
                        self.connection.close()
                        return None
                    if response.status == 429 or 500 <= response.status <= 599:
                        raise OSError("Supabase temporarily unavailable")
                    require(response.status == 200, f"Supabase {method} returned HTTP {response.status}")
                    data = response.read(limit + 1)
                    require(len(data) <= limit, "Supabase response exceeds the expected size")
                    return data
            except (OSError, http.client.HTTPException):
                self.connection.close()
                if attempt == 4:
                    raise
                time.sleep(min(2 ** attempt, 8))

    def request(self, path, limit):
        can_refresh = bool(os.getenv("MARKET_RADAR_RECOVERY_REFRESH_TOKEN"))
        data = self._exchange("GET", path, limit, self.headers, allow_unauthorized=can_refresh)
        if data is not None:
            return data
        self.refresh()
        return self._exchange("GET", path, limit, self.headers)

    def refresh(self):
        payload = json.dumps({"refresh_token": os.environ["MARKET_RADAR_RECOVERY_REFRESH_TOKEN"]})
        data = self._exchange("POST", "/auth/v1/token?grant_type=refresh_token", 64 * 1024,
                              {"apikey": self.headers["apikey"], "Content-Type": "application/json"}, body=payload)
        session = parsed(data)
        owner = session["user"]["id"]
        require(valid_owner(owner), "Invalid recovery owner")
        require(self.owner is None or owner == self.owner, "Recovery account changed")
        token, refresh_token = session["access_token"], session["refresh_token"]
        require(all(isinstance(value, str) and re.fullmatch(r"[!-~]+", value)
                    for value in (token, refresh_token)), "Invalid recovery authorization")
        self.owner = owner
        self.headers["Authorization"] = "Bearer " + token
        # Rotation stays in this process and is never printed.
        os.environ["MARKET_RADAR_RECOVERY_REFRESH_TOKEN"] = refresh_token

    def head(self):
        owner = parsed(self.request("/auth/v1/user", 64 * 1024))["id"]
        require(valid_owner(owner), "Invalid recovery owner")
        require(self.owner is None or self.owner == owner, "Recovery account changed")
        self.owner = owner
        rows = parsed(self.request("/rest/v1/mr_cloud_heads?select=revision,manifest_sha256&owner_id=eq." + owner, 64 * 1024))
        require(isinstance(rows, list) and len(rows) == 1 and type(rows[0]["revision"]) is int
                and valid_hash(rows[0]["manifest_sha256"]), "Owner has no confirmed recovery checkpoint")
        return rows[0]

    def object(self, sha, limit):
        return self.request("/storage/v1/object/authenticated/mr-private-state/" + self.owner + "/" + sha, limit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--supabase", help="HTTPS project origin for the authenticated owner")
    source.add_argument("--objects", type=Path, help="Local directory of immutable objects named by SHA-256")
    parser.add_argument("--manifest", help="Root SHA-256 for a local object copy")
    parser.add_argument("--revision", type=int, help="Verified checkpoint revision for a local object copy")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--login", action="store_true", help="Prompt privately for the recovery account password")
    parser.add_argument("--object-cache", type=Path, help="Private verified object cache for resumable downloads")
    args = parser.parse_args()
    try:
        if args.supabase:
            client = OwnerStorage(args.supabase, os.getenv("MARKET_RADAR_RECOVERY_API_KEY"),
                                  "login" if args.login else os.getenv("MARKET_RADAR_RECOVERY_ACCESS_TOKEN"))
            try:
                if args.login:
                    client.login()
                head = client.head()

                def check_head():
                    latest = client.head()
                    if latest != head:
                        warnings.warn("The cloud head changed. Export preserves the pinned starting revision.")
                    return latest

                get = client.object
                if args.object_cache:
                    cache = args.object_cache / client.owner
                    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
                    def get(sha, limit):
                        path = cache / sha
                        if path.is_file():
                            with path.open("rb") as source:
                                data = source.read(limit + 1)
                            if len(data) <= limit and digest(data) == sha:
                                return data
                        data = client.object(sha, limit)
                        require(digest(data) == sha, "Checkpoint object is corrupt")
                        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as output:
                            temp_path = Path(output.name)
                            try:
                                output.write(data)
                                output.flush()
                                os.fsync(output.fileno())
                            except BaseException:
                                temp_path.unlink(missing_ok=True)
                                raise
                        os.replace(temp_path, path)
                        return data
                result = export(args.output, head, get, check_head)
            finally:
                client.connection.close()
        else:
            require(not args.login, "--login requires --supabase")
            require(valid_hash(args.manifest) and args.revision is not None and args.revision > 0,
                    "Specify the confirmed manifest hash and revision for a local object copy")

            def get(sha, limit):
                with (args.objects / sha).open("rb") as file:
                    return file.read(limit + 1)

            head = {"revision": args.revision, "manifest_sha256": args.manifest}
            result = export(args.output, head, get, lambda: None)
        print(f"Verified checkpoint revision {head['revision']}: {result[0]} files, {result[1]} bytes")
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, http.client.HTTPException) as error:
        parser.exit(1, f"Recovery export failed: {error}\n")


if __name__ == "__main__":
    main()
