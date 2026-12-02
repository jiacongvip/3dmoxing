#!/usr/bin/env python3
"""Static demo server with an asynchronous Blender generation endpoint."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import HTTPHandler, HTTPSHandler, Request, build_opener, urlopen


ROOT = Path(__file__).resolve().parent
MODEL_PATH = ROOT / "assets" / "custom-garment.glb"
BLENDER_SCRIPT = ROOT / "blender_apply_pattern.py"


def blender_python() -> Path:
    env = os.environ.get("CUSTOMDIY_BLENDER_PYTHON", "").strip()
    if env:
        return Path(env)
    venv_python = ROOT / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return venv_python
    return Path(sys.executable)


BPY_PYTHON = blender_python()
OUTPUT_ROOT = ROOT / "output" / "jobs"
CACHE_ROOT = ROOT / "output" / "cache"
RESULT_CACHE_ROOT = ROOT / "output" / "cache" / "results"
IMAGE_CACHE_ROOT = ROOT / "output" / "cache" / "images"
LITE_MODEL_FILENAME = "model-lite-v4-rawtex.glb"
LITE_MIN_RAW_BYTES = 4 * 1024 * 1024
LITE_MAX_TEXTURE_SIZE = int(os.environ.get("CUSTOMDIY_LITE_MAX_TEXTURE", "0"))
JOB_TTL_SECONDS = int(os.environ.get("CUSTOMDIY_JOB_TTL_SECONDS", str(24 * 3600)))
IMAGE_CACHE_TTL_SECONDS = int(os.environ.get("CUSTOMDIY_IMAGE_CACHE_TTL_SECONDS", str(7 * 24 * 3600)))
TASK_TTL_SECONDS = 2 * 3600
MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_MODEL_BYTES = 80 * 1024 * 1024
MAX_REQUEST_BYTES = MAX_IMAGE_BYTES * 6
DEFAULT_GARMENT_COLOR = "#234c43"
FIT_ALGO_VERSION = "2026-12-02-pants-hem1"
INTERNAL_TOKEN = os.environ.get("CUSTOMDIY_BLENDER_TOKEN", "").strip()
BIND_HOST = os.environ.get("CUSTOMDIY_BLENDER_HOST", "0.0.0.0").strip() or "0.0.0.0"
BIND_PORT = int(os.environ.get("CUSTOMDIY_BLENDER_PORT", "8765"))
PLACEMENT_NAMES = {
    "front": "正面",
    "back": "背部",
    "left_sleeve": "左袖",
    "right_sleeve": "右袖",
    "pants": "下装",
    "pants_back": "下装背面",
}
TASKS: dict[str, dict] = {}
TASK_LOCK = threading.Lock()
BLENDER_LOCK = threading.Lock()
MODEL_LOCKS: dict[str, threading.Lock] = {}
MODEL_LOCKS_GUARD = threading.Lock()


def get_model_lock(digest: str) -> threading.Lock:
    with MODEL_LOCKS_GUARD:
        lock = MODEL_LOCKS.get(digest)
        if lock is None:
            lock = threading.Lock()
            MODEL_LOCKS[digest] = lock
        return lock


def atomic_write_bytes(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(target)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def task_update(task_id: str, **values) -> None:
    with TASK_LOCK:
        if task_id in TASKS:
            TASKS[task_id].update(values)


def bounded_number(value: object, minimum: float, maximum: float, label: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label}必须是有效数字") from error
    if not math.isfinite(number):
        raise ValueError(f"{label}必须是有效数字")
    return max(minimum, min(maximum, number))


def garment_color(value: object) -> str:
    color = DEFAULT_GARMENT_COLOR if value is None else str(value).strip()
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("服装颜色必须是六位十六进制颜色")
    return color.lower()


def is_valid_glb_bytes(data: bytes) -> bool:
    if len(data) < 20:
        return False
    magic, version, declared_len = struct.unpack_from("<4sII", data, 0)
    return magic == b"glTF" and version == 2 and declared_len == len(data)


def is_valid_glb_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        size = path.stat().st_size
        if size < 20:
            return False
        with path.open("rb") as handle:
            header = handle.read(12)
        if len(header) < 12:
            return False
        magic, version, declared_len = struct.unpack("<4sII", header)
        return magic == b"glTF" and version == 2 and declared_len == size
    except OSError:
        return False


def _resolve_host_ips(hostname: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(hostname, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    ips: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _build_ip_pinned_opener(target_host: str, pinned_ip: str):
    class _PinnedHTTP(HTTPConnection):
        def connect(self):
            if self.host == target_host:
                self.sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
                if self._tunnel_host:
                    self._tunnel()
                return
            super().connect()

    class _PinnedHTTPS(HTTPSConnection):
        def connect(self):
            if self.host == target_host:
                sock = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
                if self._tunnel_host:
                    self.sock = sock
                    self._tunnel()
                server_hostname = self._tunnel_host if self._tunnel_host else self.host
                self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)
                return
            super().connect()

    class _HTTPHandler(HTTPHandler):
        def http_open(self, req):
            return self.do_open(_PinnedHTTP, req)

    class _HTTPSHandler(HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_PinnedHTTPS, req, context=self._context)

    return build_opener(_HTTPHandler(), _HTTPSHandler())


def download_bytes(url: str, max_bytes: int, label: str, *, expect_glb: bool = False) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{label}地址不合法")

    hostname = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    candidate_ips = _resolve_host_ips(hostname, port) if expect_glb and hostname else []

    buf = bytearray()
    expected_len: int | None = None
    last_error: Exception | None = None
    max_attempts = max(4, min(6, len(candidate_ips) + 2))
    chunk_size = 256 * 1024
    req_timeout = 15 if expect_glb else 30

    for attempt in range(max_attempts):
        headers = {
            "User-Agent": "Mozilla/5.0 (compatible; customdiy-3d/1.0)",
            "Connection": "keep-alive",
        }
        resuming = bool(buf) and expected_len is not None and len(buf) < expected_len
        if resuming:
            headers["Range"] = f"bytes={len(buf)}-"
        request = Request(url, headers=headers)
        pinned_ip = candidate_ips[attempt % len(candidate_ips)] if candidate_ips else ""
        open_fn = _build_ip_pinned_opener(hostname, pinned_ip).open if pinned_ip else urlopen

        attempt_started = time.monotonic()
        attempt_bytes = 0
        stalled = False

        try:
            with open_fn(request, timeout=req_timeout) as response:
                status = getattr(response, "status", 200)
                if resuming:
                    content_range = str(response.headers.get("Content-Range") or "")
                    if status == 206 and content_range.startswith(f"bytes {len(buf)}-"):
                        if "/" in content_range:
                            total_str = content_range.rsplit("/", 1)[-1].strip()
                            if total_str.isdigit():
                                total_len = int(total_str)
                                if total_len > max_bytes:
                                    raise ValueError(f"{label}超过大小限制")
                                expected_len = total_len
                    elif status == 200:
                        buf.clear()
                        resuming = False
                    else:
                        buf.clear()
                        expected_len = None
                        continue

                if not resuming:
                    cl_header = response.headers.get("Content-Length")
                    if cl_header and str(cl_header).strip().isdigit():
                        cl_value = int(str(cl_header).strip())
                        if cl_value > max_bytes:
                            raise ValueError(f"{label}超过大小限制")
                        expected_len = cl_value

                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    attempt_bytes += len(chunk)
                    if len(buf) > max_bytes:
                        raise ValueError(f"{label}超过大小限制")
                    if expect_glb and len(buf) >= 12 and expected_len is None:
                        magic, version, declared_len = struct.unpack_from("<4sII", buf, 0)
                        if magic == b"glTF" and version == 2 and declared_len >= 20:
                            if declared_len > max_bytes:
                                raise ValueError(f"{label}超过大小限制")
                            expected_len = declared_len
                    # 若当前 CDN 节点明显限速/卡顿，且还有其它 IP 未试过，提前切节点并断点续传
                    if (
                        expect_glb
                        and len(candidate_ips) > 1
                        and attempt + 1 < len(candidate_ips)
                        and expected_len is not None
                        and len(buf) < expected_len
                    ):
                        elapsed = time.monotonic() - attempt_started
                        if elapsed >= 4.0 and (attempt_bytes / elapsed) < 512 * 1024:
                            print(
                                f"[download] slow node {pinned_ip} ({attempt_bytes / elapsed / 1024:.0f}KB/s, {len(buf)}/{expected_len}B), failing over",
                                flush=True,
                            )
                            stalled = True
                            break
        except ValueError:
            raise
        except HTTPError as error:
            last_error = error
            if error.code == 416:
                buf.clear()
                expected_len = None
            elif 400 <= error.code < 500 and error.code not in {408, 429}:
                raise ValueError(f"{label}下载失败 (HTTP {error.code})") from error
            print(
                f"[download] HTTP {error.code} attempt {attempt + 1}/{max_attempts} ip={pinned_ip or 'dns'} ({url[:96]}): {error}",
                flush=True,
            )
            if attempt + 1 < max_attempts:
                time.sleep(0.3 * (attempt + 1))
            continue
        except (URLError, HTTPException, TimeoutError, OSError) as error:
            last_error = error
            print(
                f"[download] error attempt {attempt + 1}/{max_attempts} ip={pinned_ip or 'dns'} ({len(buf)}/{expected_len or '?'}B, {url[:96]}): {error}",
                flush=True,
            )
            if attempt + 1 < max_attempts:
                time.sleep(0.3 * (attempt + 1))
            continue

        if stalled:
            continue

        if expected_len is not None and len(buf) < expected_len:
            print(
                f"[download] truncated attempt {attempt + 1}/{max_attempts} ip={pinned_ip or 'dns'}: {len(buf)}/{expected_len}B ({url[:96]}), resuming",
                flush=True,
            )
            if attempt + 1 < max_attempts:
                time.sleep(0.2)
            continue

        if expected_len is not None and len(buf) != expected_len:
            print(
                f"[download] size mismatch attempt {attempt + 1}/{max_attempts}: {len(buf)}!={expected_len}B ({url[:96]}), retrying",
                flush=True,
            )
            buf.clear()
            expected_len = None
            if attempt + 1 < max_attempts:
                time.sleep(0.2)
            continue

        data = bytes(buf)
        if not data:
            last_error = ValueError(f"{label}为空")
            if attempt + 1 < max_attempts:
                time.sleep(0.2)
            continue

        if expect_glb and not is_valid_glb_bytes(data):
            print(
                f"[download] invalid GLB attempt {attempt + 1}/{max_attempts}: len={len(data)} head={data[:12]!r} ({url[:96]})",
                flush=True,
            )
            buf.clear()
            expected_len = None
            last_error = ValueError(f"{label}不是有效的 GLB 文件或文件已损坏")
            if attempt + 1 < max_attempts:
                time.sleep(0.3)
            continue

        return data

    if isinstance(last_error, ValueError):
        raise last_error
    if expected_len is not None and len(buf) != expected_len:
        raise ValueError(f"{label}下载不完整({len(buf)}/{expected_len})")
    raise ValueError(f"{label}下载失败") from last_error


def blender_command(args: list[str]) -> list[str]:
    command = [str(BPY_PYTHON), *args]
    # bpy 作为 Python 模块可以完全无头运行，默认不套 xvfb-run。
    # 只有显式设置 CUSTOMDIY_USE_XVFB=1 且没有 DISPLAY 时才包一层（需要镜像里有 xauth）。
    if os.environ.get("DISPLAY") or os.environ.get("CUSTOMDIY_USE_XVFB", "").strip() != "1":
        return command
    xvfb = shutil.which("xvfb-run")
    if xvfb:
        return [xvfb, "-a", "-s", "-screen 0 1024x768x24", *command]
    return command


def cached_model_path(url: str) -> Path:
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    folder = CACHE_ROOT / digest
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "model.glb"
    if is_valid_glb_file(target):
        return target
    lock = get_model_lock(digest)
    with lock:
        if is_valid_glb_file(target):
            return target
        if target.exists():
            print(f"[cache] discarding corrupted raw model ({digest[:12]}, {target.stat().st_size}B)", flush=True)
            try:
                target.unlink()
            except OSError:
                pass
        atomic_write_bytes(target, download_bytes(url, MAX_MODEL_BYTES, "底模", expect_glb=True))
    return target


def cached_lite_model_path(url: str) -> tuple[Path, str]:
    """返回轻量压缩版白胚（按通道贴图缩放 + Draco）；若原模型已足够小或压缩失败则回退原文件。"""
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    raw_path = cached_model_path(url)
    raw_size = raw_path.stat().st_size
    if raw_size <= LITE_MIN_RAW_BYTES:
        return raw_path, f"/output/cache/{digest}/model.glb"

    lite_path = raw_path.parent / LITE_MODEL_FILENAME
    if is_valid_glb_file(lite_path):
        return lite_path, f"/output/cache/{digest}/{LITE_MODEL_FILENAME}"

    lock = get_model_lock(digest)
    with lock:
        if is_valid_glb_file(lite_path):
            return lite_path, f"/output/cache/{digest}/{LITE_MODEL_FILENAME}"
        tmp_path = raw_path.parent / f".{LITE_MODEL_FILENAME}.{uuid.uuid4().hex}.tmp.glb"
        try:
            with BLENDER_LOCK:
                command = blender_command(
                    [
                        str(BLENDER_SCRIPT),
                        "--input",
                        str(raw_path),
                        "--output",
                        str(tmp_path),
                        "--optimize-base",
                        "--max-texture-size",
                        str(LITE_MAX_TEXTURE_SIZE),
                    ]
                )
                result = subprocess.run(
                    command,
                    cwd=ROOT,
                    capture_output=True,
                    text=True,
                    timeout=180,
                    check=False,
                )
            if result.returncode == 0 and is_valid_glb_file(tmp_path):
                lite_size = tmp_path.stat().st_size
                if 64 < lite_size < raw_size:
                    tmp_path.replace(lite_path)
                    print(
                        f"[lite-base] {digest[:12]} {raw_size / 1048576:.2f}MB -> {lite_size / 1048576:.2f}MB",
                        flush=True,
                    )
                    return lite_path, f"/output/cache/{digest}/{LITE_MODEL_FILENAME}"
            else:
                detail = (result.stderr or result.stdout or "")[-400:].strip()
                print(f"[lite-base] optimize failed ({digest[:12]}): {detail}", flush=True)
        except Exception as error:  # noqa: BLE001
            print(f"[lite-base] optimize error ({digest[:12]}): {error}", flush=True)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
    return raw_path, f"/output/cache/{digest}/model.glb"


def result_cache_key(
    base_model_url: str,
    color: str,
    patterns: list[dict],
    fit_garment: bool = False,
    decals_only: bool = False,
) -> str:
    """Only URL-based inputs are cacheable; base64 uploads always regenerate."""
    if not base_model_url:
        return ""
    normalized = []
    for item in patterns:
        image_url = str(item.get("image_url") or "").strip()
        if not image_url:
            return ""
        normalized.append(
            {
                "placement": str(item.get("placement") or ""),
                "image_url": image_url,
                "base_image_url": str(item.get("base_image_url") or "").strip(),
                "overlay_image_url": str(item.get("overlay_image_url") or "").strip(),
                "mask_image_url": str(item.get("mask_image_url") or "").strip(),
                "materials_only": int(item.get("materials_only") or 0),
                "frame": str(item.get("frame") or "").strip(),
                "scale": round(float(item.get("scale", 1.0) or 1.0), 3),
                "position_x": item.get("position_x"),
                "position_y": item.get("position_y"),
            }
        )
    normalized.sort(key=lambda entry: entry["placement"])
    payload = json.dumps(
        {
            "model": base_model_url,
            "color": color,
            "patterns": normalized,
            "fit": bool(fit_garment),
            "decals_only": bool(decals_only),
            "algo": FIT_ALGO_VERSION,
            "v": 12,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cached_result_path(cache_key: str, *, decals_only: bool = False) -> Path | None:
    if not cache_key:
        return None
    filename = "decals.glb" if decals_only else "model.glb"
    target = RESULT_CACHE_ROOT / cache_key / filename
    if is_valid_glb_file(target):
        return target
    return None


def store_result_cache(cache_key: str, output_path: Path, *, decals_only: bool = False) -> Path | None:
    if not cache_key or not output_path.is_file():
        return None
    filename = "decals.glb" if decals_only else "model.glb"
    folder = RESULT_CACHE_ROOT / cache_key
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / filename
    tmp = folder / f".{filename}.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copyfile(output_path, tmp)
        tmp.replace(target)
        return target
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def cached_image_bytes(url: str, max_bytes: int, label: str) -> tuple[bytes, str]:
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        suffix = ".png"
    if suffix == ".jpeg":
        suffix = ".jpg"
    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
    cached = IMAGE_CACHE_ROOT / f"{digest}{suffix}"
    if cached.is_file() and cached.stat().st_size > 16:
        try:
            os.utime(cached, None)
        except OSError:
            pass
        return cached.read_bytes(), suffix
    raw_image = download_bytes(url, max_bytes, label)
    try:
        atomic_write_bytes(cached, raw_image)
    except OSError:
        pass
    return raw_image, suffix


def decode_pattern_image(pattern_payload: dict) -> tuple[bytes, str]:
    image_url = str(pattern_payload.get("image_url") or "").strip()
    if image_url:
        return cached_image_bytes(image_url, MAX_IMAGE_BYTES, "图案")
    image_data = pattern_payload.get("image_data", "")
    match = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,(.+)", str(image_data), re.DOTALL)
    if not match:
        raise ValueError("仅支持 PNG、JPG、WebP 图案或图片链接")
    raw_image = base64.b64decode(match.group(2), validate=True)
    if not raw_image or len(raw_image) > MAX_IMAGE_BYTES:
        raise ValueError("单张图案不能超过 12MB")
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[match.group(1)]
    return raw_image, extension


def optional_pattern_image(url: object) -> tuple[bytes, str] | None:
    image_url = str(url or "").strip()
    if not image_url:
        return None
    # 只有域名根、没有路径的地址不是图片，直接忽略
    if str(urlparse(image_url).path or "").strip("/") == "":
        return None
    try:
        raw_image, suffix = cached_image_bytes(image_url, MAX_IMAGE_BYTES, "参考图")
    except ValueError:
        return None
    # 校验真实图片文件头，网页/JSON 一律丢掉，不让 Blender 读到坏文件
    if not (
        raw_image.startswith(b"\x89PNG\r\n\x1a\n")
        or raw_image.startswith(b"\xff\xd8\xff")
        or (raw_image[:4] == b"RIFF" and raw_image[8:12] == b"WEBP")
    ):
        return None
    return raw_image, suffix


def resolve_input_model(payload: dict) -> tuple[Path, str]:
    url = str(payload.get("base_model_url") or payload.get("model_url") or "").strip()
    if url:
        return cached_lite_model_path(url)
    if MODEL_PATH.is_file():
        return MODEL_PATH, "/assets/custom-garment.glb"
    raise ValueError("缺少白胚 GLB")


def decode_one_pattern(pattern_payload: dict) -> dict:
    placement = pattern_payload.get("placement")
    if placement not in PLACEMENT_NAMES:
        raise ValueError("图案位置必须是唯一的正面、背部、左袖、右袖、下装或下装背面")
    scale = bounded_number(pattern_payload.get("scale", 1.0), 0.55, 1.8, "图案大小")
    default_position_x = 0.4 if placement == "front" else 0.0
    default_position_y = 0.2 if placement == "front" else (0.15 if placement == "back" else 0.0)
    raw_position_x = pattern_payload.get("position_x")
    raw_position_y = pattern_payload.get("position_y")
    position_x = bounded_number(
        default_position_x if raw_position_x is None else raw_position_x,
        -1.0,
        1.0,
        "左右位置",
    )
    position_y = bounded_number(
        default_position_y if raw_position_y is None else raw_position_y,
        -1.0,
        1.0,
        "上下位置",
    )
    raw_image, extension = decode_pattern_image(pattern_payload)
    base_image = optional_pattern_image(pattern_payload.get("base_image_url"))
    overlay_image = optional_pattern_image(pattern_payload.get("overlay_image_url"))
    mask_image = optional_pattern_image(pattern_payload.get("mask_image_url"))
    return {
        "placement": placement,
        "raw_image": raw_image,
        "extension": extension,
        "scale": scale,
        "position_x": position_x,
        "position_y": position_y,
        "base_image": base_image,
        "overlay_image": overlay_image,
        "mask_image": mask_image,
        "materials_only": int(pattern_payload.get("materials_only") or 0),
        "frame": str(pattern_payload.get("frame") or "").strip(),
    }


def generate_model(
    task_id: str,
    patterns: list[dict],
    color: str,
    output_path: Path,
    input_path: Path,
    cache_key: str = "",
    fit_garment: bool = False,
    decals_only: bool = False,
    base_model_public_url: str = "",
) -> None:
    started = time.monotonic()
    try:
        task_update(task_id, status="processing", progress=12, message="等待 Blender 处理")
        with BLENDER_LOCK:
            placement_names = "、".join(PLACEMENT_NAMES[item["placement"]] for item in patterns)
            task_update(task_id, progress=32, message=f"正在投射{placement_names}图案")
            command = blender_command(
                [
                    str(BLENDER_SCRIPT),
                    "--input",
                    str(input_path),
                    "--output",
                    str(output_path),
                    "--garment-color",
                    color,
                ]
            )
            if input_path.resolve() != MODEL_PATH.resolve():
                # 客户上传的白胚不走演示扫描件专用修复，省内存也更快
                command.append("--skip-scan-cleanup")
            if fit_garment:
                command.append("--fit-garment")
            if decals_only:
                command.append("--decals-only")
            else:
                command.append("--draco")
            for item in patterns:
                command.extend(
                    [
                        "--pattern",
                        str(item["path"]),
                        "--placement",
                        item["placement"],
                        "--scale",
                        str(item["scale"]),
                        "--position-x",
                        str(item["position_x"]),
                        "--position-y",
                        str(item["position_y"]),
                        "--pattern-base",
                        str(item.get("base_path") or ""),
                        "--pattern-overlay",
                        str(item.get("overlay_path") or ""),
                        "--pattern-mask",
                        str(item.get("mask_path") or ""),
                        "--pattern-materials-only",
                        "1" if item.get("materials_only") else "0",
                        "--pattern-frame",
                        str(item.get("frame") or ""),
                    ]
                )
            result = subprocess.run(
                command,
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=360,
                check=False,
            )
            try:
                (output_path.parent / "blender.log").write_text(
                    (result.stdout or "") + "\n" + (result.stderr or ""),
                    encoding="utf-8",
                    errors="replace",
                )
            except OSError:
                pass

        if result.returncode != 0 or not output_path.is_file():
            detail = (result.stderr or result.stdout or "Blender generation failed")[-3000:]
            raise RuntimeError(detail.strip())

        filename = "decals.glb" if decals_only else "model.glb"
        public_url = f"/output/jobs/{task_id}/{filename}"
        try:
            stored = store_result_cache(cache_key, output_path, decals_only=decals_only)
            if stored is not None:
                public_url = f"/output/cache/results/{cache_key}/{filename}"
        except OSError:
            pass
        elapsed = round(time.monotonic() - started, 2)
        update_payload = {
            "status": "completed",
            "progress": 100,
            "message": "3D 贴图已生成" if decals_only else "定制 GLB 已生成",
            "model_url": public_url,
            "decals_only": bool(decals_only),
            "elapsed": elapsed,
            "placements": [item["placement"] for item in patterns],
            "finished_at": time.time(),
        }
        if decals_only:
            update_payload["decals_url"] = public_url
        if base_model_public_url:
            update_payload["base_model_url"] = base_model_public_url
        task_update(task_id, **update_payload)
    except Exception as error:  # noqa: BLE001 - task boundary
        task_update(
            task_id,
            status="failed",
            progress=100,
            message="生成失败",
            error=str(error),
            finished_at=time.time(),
        )


def cleanup_old_artifacts() -> None:
    now = time.time()
    if OUTPUT_ROOT.is_dir():
        for entry in list(OUTPUT_ROOT.iterdir()):
            if not entry.is_dir():
                continue
            try:
                if now - entry.stat().st_mtime > JOB_TTL_SECONDS:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
    if IMAGE_CACHE_ROOT.is_dir():
        for entry in list(IMAGE_CACHE_ROOT.iterdir()):
            if not entry.is_file():
                continue
            try:
                if now - entry.stat().st_mtime > IMAGE_CACHE_TTL_SECONDS:
                    entry.unlink(missing_ok=True)
            except OSError:
                pass
    with TASK_LOCK:
        stale = [
            tid
            for tid, task in TASKS.items()
            if task.get("finished_at") and now - float(task["finished_at"]) > TASK_TTL_SECONDS
        ]
        for tid in stale:
            TASKS.pop(tid, None)


def cleanup_loop() -> None:
    while True:
        try:
            cleanup_old_artifacts()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3600)


class DemoHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    extensions_map = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".glb": "model/gltf-binary",
        ".gltf": "model/gltf+json",
        ".wasm": "application/wasm",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def end_headers(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/output/cache/") or path.startswith("/vendor/"):
            self.send_header("Cache-Control", "public, max-age=2592000, immutable")
            self.send_header("Access-Control-Allow-Origin", "*")
        elif path.startswith("/output/jobs/"):
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Access-Control-Allow-Origin", "*")
        super().end_headers()

    def send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Internal-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        super().end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib handler API
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Internal-Token")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        super().end_headers()

    def authorized(self) -> bool:
        if not INTERNAL_TOKEN:
            return True
        return self.headers.get("X-Internal-Token", "").strip() == INTERNAL_TOKEN

    def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
        path = urlparse(self.path).path
        if path == "/api/health":
            self.send_json(
                {
                    "code": 200,
                    "msg": "success",
                    "data": {
                        "generator_ready": BPY_PYTHON.is_file(),
                        "model_ready": MODEL_PATH.is_file(),
                        "decals_only_supported": True,
                    },
                }
            )
            return

        if path == "/api/model":
            # 重定向到 /output/cache/... 的轻量压缩白胚，交由 Nginx 直接静态托管 + immutable 缓存。
            query = parse_qs(urlparse(self.path).query)
            url = str((query.get("url") or [""])[0]).strip()
            want_raw = str((query.get("raw") or [""])[0]).strip() == "1"
            try:
                if want_raw:
                    raw_path = cached_model_path(url)
                    digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
                    public_url = f"/output/cache/{digest}/{raw_path.name}"
                else:
                    _model_path, public_url = cached_lite_model_path(url)
            except ValueError as error:
                self.send_json({"code": 400, "msg": str(error), "data": {}}, HTTPStatus.BAD_REQUEST)
                return
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", public_url)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", "0")
            super().end_headers()
            return

        match = re.fullmatch(r"/api/tasks/([a-f0-9]{32})", path)
        if match:
            if not self.authorized():
                self.send_json({"code": 401, "msg": "无权访问", "data": {}}, HTTPStatus.UNAUTHORIZED)
                return
            with TASK_LOCK:
                task = TASKS.get(match.group(1))
                payload = dict(task) if task else None
            if payload is None:
                self.send_json({"code": 404, "msg": "任务不存在", "data": {}}, HTTPStatus.NOT_FOUND)
                return
            self.send_json({"code": 200, "msg": "success", "data": payload})
            return

        super().do_GET()

    def do_POST(self) -> None:  # noqa: N802 - stdlib handler API
        if urlparse(self.path).path != "/api/generate":
            self.send_json({"code": 404, "msg": "接口不存在", "data": {}}, HTTPStatus.NOT_FOUND)
            return
        if not self.authorized():
            self.send_json({"code": 401, "msg": "无权访问", "data": {}}, HTTPStatus.UNAUTHORIZED)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > MAX_REQUEST_BYTES:
                raise ValueError("图案文件大小不正确")
            payload = json.loads(self.rfile.read(length))
            pattern_payloads = payload.get("patterns")
            color = garment_color(payload.get("color"))
            if not isinstance(pattern_payloads, list):
                pattern_payloads = [
                    {
                        "placement": payload.get("placement", "front"),
                        "image_data": payload.get("image_data", ""),
                        "image_url": payload.get("image_url", ""),
                        "scale": payload.get("scale", 1.0),
                        "position_x": payload.get("position_x"),
                        "position_y": payload.get("position_y"),
                    }
                ]
            if not 1 <= len(pattern_payloads) <= 6:
                raise ValueError("每次最多生成正面、背部、左右袖、下装和下装背面六个图案")

            seen_placements: set[str] = set()
            for item in pattern_payloads:
                placement = item.get("placement")
                if placement not in PLACEMENT_NAMES or placement in seen_placements:
                    raise ValueError("图案位置必须是唯一的正面、背部、左袖、右袖、下装或下装背面")
                seen_placements.add(placement)

            base_model_url = str(payload.get("base_model_url") or payload.get("model_url") or "").strip()
            # DIY 整片效果图模式：抠掉背景并把效果图轮廓对齐到衣身；默认的编辑器模式仍是"盖章"小 Logo。
            fit_garment = bool(payload.get("fit_garment"))
            # 预览模式只导出几百 KB 的贴片 GLB，由前端和已缓存的轻量白胚并行叠加，彻底避免重复导出大白胚。
            decals_only = bool(payload.get("decals_only")) and bool(base_model_url)
            cache_key = result_cache_key(base_model_url, color, pattern_payloads, fit_garment, decals_only)
            cached_result = cached_result_path(cache_key, decals_only=decals_only)
            if cached_result is not None:
                filename = "decals.glb" if decals_only else "model.glb"
                cached_url = f"/output/cache/results/{cache_key}/{filename}"
                task_id = uuid.uuid4().hex
                task_record = {
                    "task_id": task_id,
                    "status": "completed",
                    "progress": 100,
                    "message": "3D 贴图已生成（缓存）" if decals_only else "定制 GLB 已生成（缓存）",
                    "model_url": cached_url,
                    "decals_only": bool(decals_only),
                    "cached": True,
                    "placements": [str(item.get("placement") or "") for item in pattern_payloads],
                    "finished_at": time.time(),
                }
                if decals_only:
                    task_record["decals_url"] = cached_url
                with TASK_LOCK:
                    TASKS[task_id] = task_record
                self.send_json(
                    {
                        "code": 202,
                        "msg": "任务已创建",
                        "data": {
                            "task_id": task_id,
                            "cached": True,
                            "decals_only": bool(decals_only),
                            "model_url": cached_url,
                            "decals_url": cached_url if decals_only else "",
                        },
                    },
                    HTTPStatus.ACCEPTED,
                )
                return

            # 并发下载底模与所有图案/底图，充分利用本地缓存与带宽。
            with ThreadPoolExecutor(max_workers=min(6, len(pattern_payloads) + 1)) as pool:
                model_future = pool.submit(resolve_input_model, payload)
                pattern_futures = [pool.submit(decode_one_pattern, item) for item in pattern_payloads]
                input_path, base_model_public_url = model_future.result()
                decoded_patterns = [future.result() for future in pattern_futures]

            task_id = uuid.uuid4().hex
            task_dir = OUTPUT_ROOT / task_id
            task_dir.mkdir(parents=True, exist_ok=False)
            output_filename = "decals.glb" if decals_only else "model.glb"
            output_path = task_dir / output_filename
            patterns: list[dict] = []
            for item in decoded_patterns:
                placement = item["placement"]
                pattern_path = task_dir / f"pattern-{placement}{item['extension']}"
                pattern_path.write_bytes(item["raw_image"])
                extra_paths = {}
                for extra_name in ("base", "overlay", "mask"):
                    extra = item.get(f"{extra_name}_image")
                    extra_path = None
                    if extra:
                        extra_path = task_dir / f"pattern-{placement}-{extra_name}{extra[1]}"
                        extra_path.write_bytes(extra[0])
                    extra_paths[f"{extra_name}_path"] = extra_path
                patterns.append(
                    {
                        "placement": placement,
                        "path": pattern_path,
                        "scale": item["scale"],
                        "position_x": item["position_x"],
                        "position_y": item["position_y"],
                        **extra_paths,
                        "materials_only": item["materials_only"],
                        "frame": item["frame"],
                    }
                )

            with TASK_LOCK:
                TASKS[task_id] = {
                    "task_id": task_id,
                    "status": "pending",
                    "progress": 5,
                    "message": "任务已创建",
                    "decals_only": bool(decals_only),
                    "base_model_url": base_model_public_url,
                    "placements": [item["placement"] for item in patterns],
                }
            worker = threading.Thread(
                target=generate_model,
                args=(
                    task_id,
                    patterns,
                    color,
                    output_path,
                    input_path,
                    cache_key,
                    fit_garment,
                    decals_only,
                    base_model_public_url,
                ),
                daemon=True,
            )
            worker.start()
            self.send_json(
                {
                    "code": 202,
                    "msg": "任务已创建",
                    "data": {
                        "task_id": task_id,
                        "decals_only": bool(decals_only),
                        "base_model_url": base_model_public_url,
                    },
                },
                HTTPStatus.ACCEPTED,
            )
        except (ValueError, TypeError, KeyError, json.JSONDecodeError, binascii.Error) as error:
            self.send_json({"code": 400, "msg": str(error), "data": {}}, HTTPStatus.BAD_REQUEST)


def main() -> None:
    OUTPUT_ROOT.mkdir(parents=True, exist_ok=True)
    CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    RESULT_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    IMAGE_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=cleanup_loop, daemon=True).start()
    server = ThreadingHTTPServer((BIND_HOST, BIND_PORT), DemoHandler)
    print(f"Clothing Blender demo: http://{BIND_HOST}:{BIND_PORT}/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
