"""Operator-selected HTTPS video files. No browser, credentials or model tools.

This is an acquisition boundary, never part of the offline media worker.
The incoming name and URL are not used as filenames or persisted in receipts.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import http.client
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import ssl
import time
from urllib.parse import urlsplit

import studio_agent as bridge
from studio_agent import Refused
from studio_agent_preview import _local, _sha

LIMIT = 4 * 1024**3
RESERVE = 128 * 1024**2
TIME_LIMIT = 30 * 60
PAGE = "这是播放网页或跳转地址。请本人打开网页后按工作室指引交接，或改选已获授权的本机视频。"


def parse_url(url):
    if (not isinstance(url, str) or not url.isascii() or not url.isprintable()
            or len(url) > 4096 or any(c in url for c in (" ", "\\", "#"))):
        raise Refused("BAD_VIDEO_URL", "请用完整的 HTTPS 文件地址，中文和空格请使用网址编码。")
    try:
        u = urlsplit(url)
        host = u.hostname or ""
        if (u.scheme != "https" or u.netloc.lower() not in {host, host + ":443"}
                or "." not in host or len(host) > 253
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                       for part in host.split(".")) or re.fullmatch(r"[0-9.]+", host)):
            raise ValueError()
    except ValueError:
        raise Refused("BAD_VIDEO_URL", "只接受不含账号和口令的标准 HTTPS 文件地址。") from None
    suffix = Path(u.path).suffix.lower()
    if (suffix not in {".mp4", ".m4v", ".mov", ".mkv", ".webm"}
            or any(host == name or host.endswith("."+name)
                   for name in ("youtube.com", "youtu.be", "youtube-nocookie.com"))):
        raise Refused("BROWSER_HANDOFF_REQUIRED", PAGE)
    return host, u.path + ("?" + u.query if u.query else ""), suffix


def _addresses(host):
    records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    safe = []
    for family, kind, proto, _, address in records:
        ip = ipaddress.ip_address(address[0])
        if (family not in {socket.AF_INET, socket.AF_INET6} or not ip.is_global
                or ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
                or getattr(ip, "ipv4_mapped", None) or getattr(ip, "sixtofour", None)
                or getattr(ip, "teredo", None) or address[1] != 443):
            raise Refused("PUBLIC_ADDRESS_REQUIRED", "请选择公开文件服务提供的直链，本地素材请直接选择文件。")
        safe.append((family, kind, proto, address))
    if not safe:
        raise OSError("no public endpoint")
    return safe


@contextmanager
def _response(host, target):
    context = ssl.create_default_context()
    connection = http.client.HTTPSConnection(host, timeout=30, context=context)
    # Never let http.client reconnect by performing a second DNS lookup.
    connection.auto_open = False
    try:
        # Connect to a vetted address exactly once. TLS verifies the original
        # DNS name. Do not forward cookies, handles, auth or redirects.
        for family, kind, proto, address in _addresses(host)[:4]:
            with socket.socket(family, kind, proto) as raw:
                raw.settimeout(15)
                try:
                    raw.connect(address)
                except OSError:
                    continue
                connection.sock = context.wrap_socket(raw, server_hostname=host)
                break
        if connection.sock is None:
            raise OSError("connection unavailable")
        connection.request("GET", target, headers={"Accept-Encoding":"identity", "Connection":"close"})
        with connection.getresponse() as response:
            yield response
    finally:
        connection.close()


def _length(response):
    if 300 <= response.status < 400:
        raise Refused("BROWSER_HANDOFF_REQUIRED", PAGE)
    if response.status != 200:
        raise Refused("SOURCE_UNAVAILABLE", "文件不可直接读取。请检查有效期，或由本人另行获取原片。")
    mime = response.getheader("Content-Type", "").lower().split(";", 1)[0].strip()
    if not (re.fullmatch(r"video/[a-z0-9.+_-]+", mime) or mime == "application/octet-stream"):
        raise Refused("BROWSER_HANDOFF_REQUIRED", PAGE)
    size = response.getheader("Content-Length", "")
    if (not re.fullmatch(r"[1-9][0-9]{0,11}", size) or not 16 <= int(size) <= LIMIT
            or response.getheader("Content-Encoding", "identity").lower() != "identity"
            or response.getheader("Transfer-Encoding") is not None):
        raise Refused("SOURCE_SIZE_REQUIRED", "需要明确长度且不超过 4 GiB 的单个视频文件。较大文件请选择本机原片。")
    return int(size)


def _header(data, suffix):
    # Container screening only. Codec and stream checks belong in AppContainer.
    if suffix in (".webm", ".mkv"):
        return data.startswith(b"\x1aE\xdf\xa3")
    return data[4:8] == b"ftyp" and data[8:12] not in {b"M4A ", b"avif", b"heic"}


def _save(root, response, suffix, expected):
    length = _length(response)
    if shutil.disk_usage(root).free < length + RESERVE:
        raise Refused("DISK_SPACE", "工作目录空间不足，请保留至少文件大小加 128 MiB 再导入。")
    folder = root / "sources"
    bridge._directory(folder, create=True)
    _local(folder, directory=True)
    tmp = folder / (secrets.token_hex(16) + ".partial")
    end = time.monotonic() + TIME_LIMIT
    digest = hashlib.sha256()
    count = 0
    created = False
    try:
        with tmp.open("xb") as output:
            created = True
            prefix = bytearray()
            while count < length:
                if time.monotonic() > end:
                    raise TimeoutError()
                # One buffered read per deadline check. A slow continuous
                # stream must not keep read(n) busy trying to fill a MiB.
                chunk = response.read1(min(length-count, 1024*1024))
                if not chunk or count+len(chunk)>length:
                    raise Refused("SOURCE_TRUNCATED", "传输长度不符。没有将残缺数据加入素材。")
                if len(prefix) < 16:
                    prefix.extend(chunk[:16-len(prefix)])
                    if len(prefix) == 16 and not _header(bytes(prefix), suffix):
                        raise Refused("NOT_VIDEO_CONTAINER", "文件头与视频格式不符，已停止。")
                output.write(chunk)
                digest.update(chunk)
                count += len(chunk)
            if time.monotonic() > end:
                raise TimeoutError()
            output.flush()
            os.fsync(output.fileno())
        key = digest.hexdigest()
        if expected and expected != key:
            raise Refused("SOURCE_HASH_MISMATCH", "文件与提供的 SHA-256 不符，已停止。")
        path = folder / (key + suffix)
        reused = False
        try:
            if os.name == "nt":
                os.rename(tmp, path)  # Windows refuses an existing destination.
                created = False
            else:
                os.link(tmp, path)
                tmp.unlink()
                created = False
        except FileExistsError:
            reused = True
        if _sha(_local(path)) != key:
            raise Refused("SOURCE_CHANGED", "同名文件内容发生变化，已保留原文件。")
        return {"status":"LOCAL_SOURCE_READY", "sha256":key, "bytes":length,
                "file":path.relative_to(root).as_posix(), "reused":reused,
                "decoded":False, "human_approval":False, "final":False}
    finally:
        if created:
            tmp.unlink(missing_ok=True)


def acquire(workspace, request):
    if request.get("rights") is not True or request.get("download") is not True:
        raise Refused("CONSENT_REQUIRED", "请本人确认素材使用权和本次文件下载。")
    if request.keys() - {"action","url","rights","download","sha256"}:
        raise Refused("INVALID_ARGUMENTS", "请仅提供文件地址、授权确认和可选的 SHA-256。")
    host, target, suffix = parse_url(request.get("url"))
    expected = request.get("sha256")
    if expected is not None and (not isinstance(expected, str) or not re.fullmatch("[a-f0-9]{64}", expected)):
        raise Refused("BAD_SOURCE_HASH", "请核对 SHA-256 格式。")
    root = _local(bridge._workspace(workspace), directory=True)
    if (root / "sources").exists():
        _local(root / "sources", directory=True)
    try:
        with _response(host, target) as response:
            return _save(root, response, suffix, expected)
    except (OSError, http.client.HTTPException, ValueError):
        raise Refused("TRANSFER_FAILED", "直链传输未完成。请检查地址、网络、可写空间和文件权限，已有素材不变。") from None
