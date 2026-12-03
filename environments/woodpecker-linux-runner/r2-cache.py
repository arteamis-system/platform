#!/usr/bin/env python3
"""Restore or replace a single R2 compiler-cache snapshot per build target."""
import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile
import time


MAX_ARCHIVE = 2 * 1024**3
MAX_EXTRACTED = 4 * 1024**3
ACCOUNT_ENDPOINT = r"https://[a-f0-9]{32}(?:\.(?:eu|fedramp))?\.r2\.cloudflarestorage\.com"


def r2_settings():
    endpoint = os.environ["R2_CACHE_ENDPOINT"].rstrip("/")
    if not re.fullmatch(ACCOUNT_ENDPOINT, endpoint):
        raise ValueError("Expected the Cloudflare R2 HTTPS API endpoint")
    env = os.environ.copy()
    for name in ("AWS_SESSION_TOKEN", "AWS_SECURITY_TOKEN", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(name, None)
    env.update(
        AWS_ACCESS_KEY_ID=os.environ["R2_CACHE_ACCESS_KEY_ID"],
        AWS_SECRET_ACCESS_KEY=os.environ["R2_CACHE_SECRET_ACCESS_KEY"],
        AWS_REQUEST_CHECKSUM_CALCULATION="when_required",
        AWS_RESPONSE_CHECKSUM_VALIDATION="when_required",
        AWS_PAGER="",
    )
    return ["aws", "--endpoint-url", endpoint, "--region", "auto",
            "--output", "json", "s3api"], env


def storage(settings, command, *options, allow_missing=False):
    cli, env = settings
    result = subprocess.run([*cli, command, *options], env=env, capture_output=True,
                            text=True, timeout=600, check=False)
    if result.returncode:
        if allow_missing and re.search(r"\((NoSuchKey|NotFound|404)\)", result.stderr):
            return None
        category = re.search(r"\(([A-Za-z0-9_]{1,40})\) when calling", result.stderr)
        suffix = f" ({category.group(1)})" if category else ""
        raise RuntimeError(f"R2 {command} failed with exit {result.returncode}{suffix}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def digest(file):
    checksum = hashlib.sha256()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024**2), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def safe_member(member):
    name = pathlib.PurePosixPath(member.name)
    if name.is_absolute() or ".." in name.parts or "\\" in member.name or ":" in member.name:
        raise ValueError("Unsafe path in compiler cache archive")
    if not (member.isdir() or member.isfile()):
        raise ValueError("Cache archives may contain only files and directories inside the snapshot")
    return member


def save(settings, bucket, key, cache, temporary):
    if not cache.is_dir():
        raise ValueError("Compiler cache directory does not exist")
    archive = temporary / "latest.tar.gz"
    with tarfile.open(archive, "w:gz", compresslevel=2) as stream:
        for item in sorted(cache.iterdir()):
            stream.add(item, arcname=item.name, filter=safe_member)
    if archive.stat().st_size > MAX_ARCHIVE:
        raise ValueError("Compiler cache archive exceeds 2 GiB")
    checksum = digest(archive)
    storage(settings, "put-object", "--bucket", bucket, "--key", key,
            "--body", str(archive), "--metadata", f"sha256={checksum},format=1")
    confirmed = storage(settings, "head-object", "--bucket", bucket, "--key", key)
    if confirmed["Metadata"].get("sha256") != checksum:
        raise ValueError("R2 no longer contains this snapshot checksum")
    print(f"Replaced {key} ({archive.stat().st_size} bytes, SHA-256 {checksum})")


def restore(settings, bucket, key, cache, temporary):
    if cache.exists() and (not cache.is_dir() or any(cache.iterdir())):
        raise ValueError("Restore into an empty cache directory on the runner")
    archive = temporary / "latest.tar.gz"
    for attempt in range(2):
        head = storage(settings, "head-object", "--bucket", bucket, "--key", key, allow_missing=True)
        if head is None:
            print(f"Cache cold on R2: {key}")
            return
        if head["ContentLength"] > MAX_ARCHIVE:
            raise ValueError("R2 cache archive exceeds 2 GiB")
        try:
            result = storage(settings, "get-object", "--bucket", bucket, "--key", key,
                             "--if-match", head["ETag"], str(archive))
        except (RuntimeError, subprocess.TimeoutExpired) as error:
            if attempt:
                raise
            # A new snapshot may have replaced the object after the HEAD request.
            archive.unlink(missing_ok=True)
            reason = str(error) if isinstance(error, RuntimeError) else "request timeout"
            print(f"Retrying R2 restore for {key} after {reason}", flush=True)
            time.sleep(2)
        else:
            break
    if result["Metadata"].get("format") != "1" or digest(archive) != result["Metadata"].get("sha256"):
        raise ValueError("R2 cache checksum or format does not match")
    destination = temporary / "snapshot"
    destination.mkdir()
    with tarfile.open(archive, "r:gz") as stream:
        members = stream.getmembers()
        if sum(member.size for member in members) > MAX_EXTRACTED:
            raise ValueError("Extracted cache exceeds 4 GiB")
        for member in members:
            safe_member(member)
        stream.extractall(destination, members=members)
    destination.replace(cache)
    print(f"Restored {key} ({archive.stat().st_size} bytes)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["save", "restore"])
    parser.add_argument("target", help="Build target such as macos-arm64 or windows-x64")
    parser.add_argument("cache", type=pathlib.Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", args.target):
        parser.error("Use a lowercase build target without slashes")
    cache = args.cache.absolute()
    bucket = os.environ["R2_CACHE_BUCKET"]
    key = f"cache/{args.target}/latest.tar.gz"
    with tempfile.TemporaryDirectory(prefix=".r2-cache-", dir=cache.parent) as directory:
        operation = save if args.action == "save" else restore
        operation(r2_settings(), bucket, key, cache, pathlib.Path(directory))


if __name__ == "__main__":
    main()
