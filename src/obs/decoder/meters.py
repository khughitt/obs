"""Stream and validate per-file historical Codex meter samples."""
import json
import re
import subprocess

from obs.decoder import (DecoderError, _command, _envelope, _environment, _integer,
                         _json, _meter_sample, _require, _version)


def scan(env, checkout, files: list[dict], *, roots: list[dict]) -> list[dict]:
    root, command = _command(env, checkout)
    version = _version(root)
    request = {"id": 1, "extract": "meters", "files": files, "roots": roots}
    results = []
    try:
        with subprocess.Popen([*command, "decode"], cwd=root, env=_environment(env),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                proc.stdin.write((json.dumps(request, allow_nan=False) + "\n").encode("ascii"))
                proc.stdin.close()
                stream = _frames(proc.stdout, root.name, version)
                for number, source in enumerate(files):
                    result = _file(stream, number, source)
                    if result["status"] == "ok":
                        results.append(result)
                end = next(stream, {})
                _require(end.get("object") == "request_end" and "file" not in end and "key" not in end
                         and _integer(end.get("files")) and end["files"] == len(files)
                         and next(stream, None) is None, "invalid meters request terminal")
                if proc.wait():
                    raise DecoderError(f"Meter decoder exited {proc.returncode}")
            except BaseException:
                proc.kill()
                raise
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise DecoderError(f"Meter decoder failed: {error}") from error
    return results


def _frames(stdout, revision, version):
    for line in stdout:
        _require(line.endswith(b"\n"), "unterminated meters frame")
        value = _json(line.decode("utf-8"))
        _envelope(value, revision, version)
        _require(type(value.get("request")) is int and value["request"] == 1, "wrong meters request")
        yield value


def _file(stream, number, source):
    samples = []
    path = source["path"]
    previous_line, previous_offset = 0, -1
    started = False
    for frame in stream:
        _require(_integer(frame.get("file")) and frame["file"] == number and frame.get("harness") == "codex",
                 "wrong meters file")
        kind, key = frame.get("object"), frame.get("key")
        if not started:
            _require(kind == "file_start" and key == "file" and frame.get("path") == path, "wrong meters start")
            started = True
        elif kind == "file_end":
            status = frame.get("status")
            _require(key == "end" and status in ("ok", "vanished", "unreadable")
                     and _integer(frame.get("malformed_lines")) and _integer(frame.get("count"))
                     and frame["count"] == len(samples), "invalid meters file terminal")
            if status == "unreadable":
                raise DecoderError(f"Meter source unreadable: {path}")
            return {"path": path, "status": status, "samples": samples, "malformed_lines": frame["malformed_lines"]}
        else:
            _require(kind == "meter_reading" and _integer(frame.get("line"), previous_line + 1)
                     and _integer(frame.get("offset"), previous_offset + 1) and frame["offset"] < source["size"]
                     and key == f"M{frame['line']}" and isinstance(frame.get("ref"), str)
                     and frame["ref"].endswith(f"#L{frame['line']}") and isinstance(frame.get("sha256"), str)
                     and re.fullmatch("[0-9a-f]{64}", frame["sha256"]), "invalid meter reading")
            samples.append(_meter_sample(frame))
            previous_line, previous_offset = frame["line"], frame["offset"]
    raise DecoderError("Missing meters file terminal")
