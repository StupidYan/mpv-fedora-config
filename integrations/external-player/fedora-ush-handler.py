#!/usr/bin/env python3
"""Fedora/Linux handler for External Player's ush:// URLs.

Payload format:
    ush://APP_NAME?base64(gzip(JSON array))

For compatibility with the upstream Windows userscript, a legacy shell-style
string is accepted as input, but it is parsed into argv without a shell.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

# Large UGC collections produce long M3U playlists: a 634-episode Bilibili
# collection encodes to a ~40 KiB ush:// URI after gzip+Base64. The desktop
# activation chain (Chromium -> portal -> execve argv) allows far more, so the
# caps are raised well past the old 32 KiB to cover ~2500-episode collections.
MAX_URI_LENGTH = 262_144
MAX_PAYLOAD_LENGTH = 524_288
MAX_ARGV_LENGTH = 256
MAX_LOG_SIZE = 1_048_576
PLAYLIST_PREFIX = "--ush-playlist="

# Bilibili collection playback must stay on the current episode when it ends:
# no jump to the next entry, no auto-play. mpv's playlist advance cannot be
# cancelled from an end-file hook (stop/quit/playlist-pos changes are all
# overridden by the core), so the next entry is allowed to load and is then
# rolled back to the episode that just ended, seeking to its last frame and
# pausing there. --no-resume-playback is set at launch so no stale watch-later
# position is ever applied.
EOF_STAY_SCRIPT = """local mp = require 'mp'
local pending = false
local last_pos = -1
local rollback_to = -1
mp.register_event("end-file", function(e)
    if e.reason == "eof" and rollback_to < 0 then
        last_pos = mp.get_property_number("playlist-pos", -1)
        pending = true
    end
end)
mp.register_event("file-loaded", function()
    local cur = mp.get_property_number("playlist-pos", -1)
    if pending then
        pending = false
        if last_pos >= 0 and cur ~= last_pos then
            rollback_to = last_pos
            mp.commandv("set", "playlist-pos", tostring(last_pos))
        end
    elseif rollback_to >= 0 and cur == rollback_to then
        rollback_to = -1
        local dur = mp.get_property_number("duration", 0)
        if dur and dur > 0 then
            mp.set_property("pause", "yes")
            mp.commandv("seek", tostring(math.max(dur - 0.1, 0)), "absolute")
        end
    end
end)
"""



class HandlerError(Exception):
    """An expected user-facing handler error."""


def config_path() -> Path:
    override = os.environ.get("MPV_USH_HANDLER_CONFIG")
    if override:
        return Path(override).expanduser()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")).expanduser()
    return config_home / "mpv" / "external-player-handler.json"


def load_apps() -> dict[str, str]:
    path = config_path()
    apps: dict[str, str] = {}

    if path.is_file():
        try:
            data: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HandlerError(f"Invalid handler configuration: {path}") from error

        entries = data.get("apps") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise HandlerError(f"Configuration must contain an 'apps' array: {path}")

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            executable = entry.get("path")
            if isinstance(name, str) and isinstance(executable, str):
                apps[name] = executable

    # A default is useful immediately after cloning the repository. Users can
    # add more entries, but a web page can never choose an arbitrary executable.
    if "MPV" not in apps:
        mpv = shutil.which("mpv") or "/usr/bin/mpv"
        apps["MPV"] = mpv
    return apps


def decode_payload(encoded: str) -> str:
    if len(encoded) > MAX_PAYLOAD_LENGTH:
        raise HandlerError("Encoded payload is too large")

    # urdecode() intentionally does not treat '+' as a space. Some desktop
    # launchers nevertheless convert Base64 '+' to a literal space. Accept that
    # damaged form only when replacing spaces back to '+' yields valid Base64.
    candidates = [encoded]
    repaired = encoded.replace(" ", "+")
    if repaired != encoded:
        candidates.append(repaired)

    last_error: Exception | None = None
    compressed: bytes | None = None
    for candidate in candidates:
        try:
            padded = candidate + ("=" * ((-len(candidate)) % 4))
            compressed = base64.b64decode(padded, validate=True)
            break
        except (ValueError, base64.binascii.Error) as error:
            last_error = error

    if compressed is None:
        raise HandlerError("Payload is not valid Base64") from last_error

    try:
        raw = gzip.decompress(compressed)
    except (OSError, EOFError) as error:
        raise HandlerError("Payload is not valid gzip data") from error

    if len(raw) > MAX_PAYLOAD_LENGTH:
        raise HandlerError("Decoded payload is too large")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise HandlerError("Decoded payload is not UTF-8") from error


def payload_to_argv(payload: str) -> list[str]:
    try:
        data: Any = json.loads(payload)
    except json.JSONDecodeError:
        # Compatibility with the upstream Windows userscript.
        try:
            argv = shlex.split(payload, posix=True)
        except ValueError as error:
            raise HandlerError("Legacy payload contains unbalanced quoting") from error
    else:
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise HandlerError("JSON payload must be an array of strings")
        argv = data

    if not argv or len(argv) > MAX_ARGV_LENGTH:
        raise HandlerError("Payload has an invalid argument count")
    if any("\x00" in item for item in argv):
        raise HandlerError("Payload contains a NUL character")
    return argv


def parse_ush_url(uri: str) -> tuple[str, list[str], str]:
    if len(uri) > MAX_URI_LENGTH:
        raise HandlerError("URI is too large")

    parsed = urlsplit(uri)
    if parsed.scheme.lower() != "ush" or not parsed.netloc or not parsed.query:
        raise HandlerError("URI must have the form ush://APP?PAYLOAD")

    app_name = unquote(parsed.netloc).strip()
    encoded_payload = unquote(parsed.query).strip()
    if not app_name or not encoded_payload:
        raise HandlerError("URI application name or payload is empty")

    payload = decode_payload(encoded_payload)
    payload_kind = "json" if payload.lstrip().startswith("[") else "legacy"
    return app_name, payload_to_argv(payload), payload_kind


def resolve_executable(app_name: str) -> Path:
    apps = load_apps()
    # xdg-open and some desktop portals normalize the URI host to lower case,
    # turning `ush://MPV?...` into `ush://mpv?...`. Match configured names
    # case-insensitively while still allowing only locally configured apps.
    requested_name = app_name.casefold()
    executable = None
    for configured_name, configured_path in apps.items():
        if configured_name.casefold() == requested_name:
            executable = configured_path
            break
    if not executable:
        supported = ", ".join(sorted(apps))
        raise HandlerError(f"Application is not configured: {app_name} (configured: {supported})")

    path = Path(executable).expanduser()
    if not path.is_absolute():
        raise HandlerError(f"Configured executable must be an absolute path: {path}")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise HandlerError(f"Configured executable is unavailable: {path}")
    return path


def notify_error(message: str) -> None:
    # Keep notification text generic: URLs, headers, cookies, and media titles
    # are intentionally never copied into desktop notifications.
    command = shutil.which("notify-send")
    if not command:
        return
    try:
        subprocess.run(
            [command, "--app-name=External Player Fedora", "External Player failed", message],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def handler_log_path() -> Path:
    state_home = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")).expanduser()
    return state_home / "mpv-fedora" / "external-handler.log"


def write_log(message: str) -> Path:
    path = handler_log_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.touch(mode=0o600, exist_ok=True)

    # Keep debug data bounded. Do not retain a compressed old copy because mpv
    # output can contain URLs, headers, cookies, or media titles.
    if path.stat().st_size > MAX_LOG_SIZE:
        path.unlink(missing_ok=True)
        path.touch(mode=0o600)

    timestamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
    with path.open("a", encoding="utf-8", newline="\n") as file:
        file.write(f"[{timestamp}] {message}\n")
    return path


def build_launch_environment() -> dict[str, str]:
    environment = os.environ.copy()
    runtime_dir = f"/run/user/{os.getuid()}"

    # Desktop activations normally inherit these values. Some browser and
    # portal combinations do not, so provide the standard user-session values.
    environment.setdefault("XDG_RUNTIME_DIR", runtime_dir)
    environment.setdefault("WAYLAND_DISPLAY", "wayland-0")
    environment.setdefault("DBUS_SESSION_BUS_ADDRESS", f"unix:path={runtime_dir}/bus")

    # The graphical session PATH does not include ~/.local/bin until the user
    # relogs in with an environment.d entry. yt-dlp commonly lives there, and
    # mpv exits immediately when it cannot resolve a page URL, so prepend the
    # directory defensively.
    local_bin = str(Path.home() / ".local" / "bin")
    if Path(local_bin).is_dir() and local_bin not in environment.get("PATH", "").split(":"):
        environment["PATH"] = f"{local_bin}:{environment.get('PATH', '')}"
    return environment


def extract_playlist_payload(argv: list[str]) -> tuple[str | None, list[str]]:
    """Split the userscript's --ush-playlist=<m3u text> argument from argv.

    The userscript sends an M3U playlist (with Chinese per-part titles from
    the page's own video data) inside one argv element so mpv can show a
    readable playlist. It is converted to a temporary file at launch time.
    """
    playlist_text: str | None = None
    rest: list[str] = []
    for arg in argv:
        if arg.startswith(PLAYLIST_PREFIX):
            playlist_text = arg[len(PLAYLIST_PREFIX):]
        else:
            rest.append(arg)
    if playlist_text is not None:
        if not playlist_text.lstrip().startswith("#EXTM3U"):
            raise HandlerError("Playlist payload must be M3U data")
        if len(playlist_text) > MAX_PAYLOAD_LENGTH:
            raise HandlerError("Playlist payload is too large")
        if "\x00" in playlist_text:
            raise HandlerError("Playlist payload contains a NUL character")
    return playlist_text, rest


def write_temp_script(name: str, script_text: str) -> Path:
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    script_dir = runtime_dir / "mpv-fedora"
    script_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = script_dir / f"{name}-{os.getpid()}.lua"
    path.write_text(script_text, encoding="utf-8")
    path.chmod(0o600)
    return path


def apply_initial_seek(start_value: str, ipc_path: str, timeout: float = 6.0) -> bool:
    """Seek the first played file to the web position via mpv's IPC socket.

    --start is a global option and would apply to every playlist entry, so a
    runtime seek on the first file is used instead. The seek is retried until
    mpv has loaded the file.
    """
    try:
        seconds = float(start_value)
    except ValueError:
        return False
    import socket as socket_mod
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(ipc_path):
            try:
                client = socket_mod.socket(socket_mod.AF_UNIX, socket_mod.SOCK_STREAM)
                client.settimeout(1.5)
                client.connect(ipc_path)
                try:
                    client.recv(65536)  # mpv sends a welcome event first
                except OSError:
                    pass
                client.sendall((json.dumps({"command": ["seek", seconds, "absolute"]}) + "\n").encode())
                reply = client.recv(65536).decode(errors="replace")
                client.close()
                for line in reply.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if item.get("error") == "success":
                        return True
            except OSError:
                pass
        time.sleep(0.3)
    return False


def write_playlist_file(playlist_text: str) -> Path:
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    playlist_dir = runtime_dir / "mpv-fedora"
    playlist_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = playlist_dir / f"playlist-{os.getpid()}.m3u"
    path.write_text(playlist_text, encoding="utf-8")
    path.chmod(0o600)
    return path


def main() -> int:
    if len(sys.argv) != 2:
        print("Usage: mpv-fedora-ush-handler 'ush://APP?PAYLOAD'", file=sys.stderr)
        return 2

    try:
        app_name, argv, payload_kind = parse_ush_url(sys.argv[1])
        executable = resolve_executable(app_name)

        if os.environ.get("MPV_USH_HANDLER_DRY_RUN") == "1":
            print(json.dumps({"app": app_name, "executable": str(executable), "argv": argv}, ensure_ascii=False, indent=2))
            return 0

        launch_argv = list(argv)
        if app_name.casefold() == "mpv" and not any(arg.startswith("--player-operation-mode=") for arg in launch_argv):
            launch_argv.insert(0, "--player-operation-mode=pseudo-gui")

        playlist_text, launch_argv = extract_playlist_payload(launch_argv)
        playlist_file: Path | None = None
        eof_script: Path | None = None
        if playlist_text is not None:
            playlist_file = write_playlist_file(playlist_text)
            launch_argv.insert(0, f"--playlist={playlist_file}")
            # Each entry must start at 0 (episode switches must not resume a
            # previous position) and the playlist must stop after the current
            # episode instead of auto-advancing.
            launch_argv.insert(0, "--no-resume-playback")
            eof_script = write_temp_script("eof-stay", EOF_STAY_SCRIPT)
            launch_argv.insert(0, f"--script={eof_script}")

        start_value: str | None = None
        for i, arg in enumerate(launch_argv):
            if arg.startswith("--start="):
                start_value = arg[len("--start="):]
                del launch_argv[i]
                break
        ipc_path: str | None = None
        if start_value:
            runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
            ipc_path = str(runtime_dir / "mpv-fedora" / f"start-seek-{os.getpid()}.sock")

        environment = build_launch_environment()
        log_path = write_log(
            f"launch app={app_name!r} executable={executable!s} "
            f"payload={payload_kind} args={len(argv)} "
            f"playlist_entries={playlist_text.count(chr(10)) // 2 if playlist_text else 0} "
            f"wayland={environment.get('WAYLAND_DISPLAY', '')!r} "
            f"runtime={environment.get('XDG_RUNTIME_DIR', '')!r}"
        )

        # Detach from the browser's activation process. mpv is launched directly
        # with an argv list; no shell is involved. Keep mpv output in a
        # user-private state file because silent launch failures are otherwise
        # invisible when the browser discards desktop activation output.
        if ipc_path is not None:
            launch_argv.insert(0, f"--input-ipc-server={ipc_path}")

        with log_path.open("a", encoding="utf-8", newline="\n") as output_log:
            timestamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
            print(f"[{timestamp}] mpv output begin", file=output_log, flush=True)
            process = subprocess.Popen(
                [str(executable), *launch_argv],
                cwd=Path.home(),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=output_log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )

        if start_value is not None and ipc_path is not None:
            seek_ok = apply_initial_seek(start_value, ipc_path)
            write_log(f"initial seek={start_value} ok={seek_ok}")

        # Most invalid URLs, refused headers, and display initialization errors
        # happen immediately. Wait briefly so quick failures are captured.
        time.sleep(2)
        return_code = process.poll()
        if playlist_file is not None:
            # mpv reads the playlist file once at startup; remove the temp copy.
            playlist_file.unlink(missing_ok=True)
        if ipc_path is not None:
            Path(ipc_path).unlink(missing_ok=True)
        if eof_script is not None:
            eof_script.unlink(missing_ok=True)
        if return_code is None:
            write_log(f"running pid={process.pid}")
        else:
            write_log(f"exited pid={process.pid} return_code={return_code}")
        return 0 if return_code is None or return_code == 0 else 1
    except HandlerError as error:
        print(f"External Player Fedora: {error}", file=sys.stderr)
        write_log(f"handler error: {error}")
        notify_error(str(error))
        return 1
    except OSError as error:
        # Do not include the OS error string if it can contain a path/URL.
        print("External Player Fedora: failed to launch the configured application", file=sys.stderr)
        write_log(f"launch exception: {error}")
        notify_error("Failed to launch the configured application")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
