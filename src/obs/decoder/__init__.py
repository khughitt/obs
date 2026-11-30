"""Resolve and call the pinned harness-evidence protocol without interpreting native records."""
from dataclasses import dataclass
import errno
import functools
import importlib
import importlib.util
import io
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib

__all__ = ["index", "meters"]


class DecoderError(Exception):
    """The pinned decoder is unavailable or violated its wire contract."""


def _environment(env):
    # Registry lookup needs its configured home; Git hook redirects must never survive.
    result = {key: env[key] for key in ("PATH", "HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME") if key in env}
    result.update(GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    return result


def pinned_revision(checkout: Path) -> str:
    """Read the validated full revision that this checkout pins for execution."""
    try:
        pin = tomllib.loads((Path(checkout) / "harness-evidence.toml").read_text())
    except (OSError, ValueError) as error:
        raise DecoderError(f"Cannot read decoder pin; run just setup: {error}") from error
    commit = pin.get("commit")
    if not isinstance(commit, str) or re.fullmatch("[0-9a-f]{40}", commit) is None:
        raise DecoderError("Decoder pin must be a full commit; run just setup")
    return commit


def _cached(root, commit):
    package = root / "harness_evidence"
    if (package / "REVISION").read_text().strip() != commit or any(
            not (package / name).is_file() for name in ("__init__.py", "__main__.py", "capabilities.json")):
        raise DecoderError(f"Invalid decoder cache for {commit}; remove it and run just setup")
    return root


def resolve(env: dict, checkout: Path) -> Path:
    """Extract the pinned package from local Git objects; never fetch or use source files."""
    checkout = Path(checkout)
    return resolve_revision(env, checkout, pinned_revision(checkout))


def resolve_revision(env: dict, checkout: Path, revision: str) -> Path:
    """Resolve an explicit committed pilot package without changing the live reader pin."""
    checkout = Path(checkout)
    if not isinstance(revision, str) or re.fullmatch("[0-9a-f]{40}", revision) is None:
        raise DecoderError("Decoder revision must be a full lowercase commit SHA")
    commit = revision
    root = checkout / ".cache/harness-evidence" / commit
    try:
        if root.exists():
            return _cached(root, commit)
        process_env = _environment(env)
        repo = env.get("OBS_HQ_GIT")
        if not repo:
            listing = subprocess.run(["tasks", "projects", "--paths"], env=process_env,
                                     capture_output=True, text=True, check=True)
            rows = _json(listing.stdout).get("projects", [])
            repo = next((row["root"] for row in rows if row.get("prefix") == "hq"), None)
        if not repo:
            raise DecoderError(f"Decoder {commit} has no local hq repository; run just setup with OBS_HQ_GIT")
        archived = subprocess.run(["git", "-C", str(repo), "archive", commit, "tools/harness_evidence"],
                                  env=process_env, capture_output=True, check=True).stdout
        root.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=f".{commit}-", dir=root.parent) as temp:
            staging = Path(temp)
            with tarfile.open(fileobj=io.BytesIO(archived)) as archive:
                for member in archive:
                    parts = Path(member.name).parts
                    if parts[:2] != ("tools", "harness_evidence"):
                        if member.isdir() and parts == ("tools",):
                            continue
                        raise DecoderError(f"Invalid archive for decoder {commit}; run just setup")
                    if ".." in parts or not (member.isdir() or member.isfile()):
                        raise DecoderError(f"Unsafe archive for decoder {commit}; run just setup")
                    target = staging.joinpath(*parts[1:])
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with archive.extractfile(member) as source:
                            target.write_bytes(source.read())
            (staging / "harness_evidence/REVISION").write_text(commit + "\n")
            _cached(staging, commit)
            try:
                staging.rename(root)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
            return _cached(root, commit)
    except (OSError, subprocess.CalledProcessError, tarfile.TarError) as error:
        raise DecoderError(f"Decoder {commit} unavailable locally; run just setup with OBS_HQ_GIT: {error}") from error


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def _float(value):
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError("non-finite JSON number")
    return parsed


def _json(line):
    try:
        value = json.loads(line, object_pairs_hook=_pairs, parse_constant=_constant, parse_float=_float)
    except (ValueError, RecursionError) as error:
        raise DecoderError(f"Invalid decoder JSON: {error}") from error
    _require(isinstance(value, dict), "expected a JSON object")
    return value


def _require(condition, message):
    if not condition:
        raise DecoderError(f"Invalid decoder protocol: {message}")


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _meter_sample(value):
    _require(type(value.get("at_ms")) is int, "invalid meter timestamp")
    for key in ("balance", "weekly_used_percent"):
        _require(key in value, "missing meter value")
        number = value[key]
        _require(number is None or type(number) in (float, int)
                 and -sys.float_info.max <= number <= sys.float_info.max, "invalid meter value")
    return {key: value[key] for key in ("at_ms", "balance", "weekly_used_percent")}


def _version(root):
    try:
        version = _capabilities_artifact(root)["decoder_version"]
    except KeyError as error:
        raise DecoderError("Missing decoder capability version") from error
    _require(isinstance(version, str) and bool(version), "invalid decoder capability version")
    return version


def _envelope(value, commit, version):
    _require(value.get("schema") == "harness-evidence/1", "unknown schema")
    decoder = value.get("decoder")
    _require(isinstance(decoder, dict) and decoder.get("revision") == commit
             and decoder.get("version") == version,
             "decoder revision/version differs from pin")


def _state(value):
    _require(isinstance(value, dict) and set(value) == {"next_line", "next_offset", "digest"}, "invalid state")
    _require(_integer(value["next_line"], 1) and _integer(value["next_offset"])
             and isinstance(value["digest"], str) and re.fullmatch("[0-9a-f]{64}", value["digest"]),
             "invalid checkpoint")



def _strings(value):
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _nullable_string(value):
    return value is None or isinstance(value, str)


def _markers(values):
    _require(isinstance(values, list), "invalid origin markers")
    for marker in values:
        _require(isinstance(marker, dict) and {"name", "lead", "joined"} <= marker.keys()
                 and isinstance(marker["name"], str)
                 and all(marker[key] in (None, "start", "inside") for key in ("lead", "joined")),
                 "invalid origin marker")


def _record(value, text):
    # Validate normalized shapes/provenance only; native payloads remain opaque.
    strings = ("harness", "home", "store", "role", "role_basis", "rule")
    nullable = ("profile", "session", "at", "kind", "turn_id", "abort_reason")
    _require(value.get("type") == "record" and all(isinstance(value.get(k), str) for k in strings)
             and all(k in value and _nullable_string(value[k]) for k in nullable)
             and value["role_basis"] == value["rule"] and value.get("basis") in ("native", "convention", "heuristic")
             and _strings(value.get("flags")) and type(value.get("readable_text")) is bool,
             "invalid normalized record envelope/evidence")
    if text:
        _require("turn_end_message" in value, "missing turn end evidence")
    for key in ("turn_end_message", "agent", "origin_kind", "phase", "block_type", "original", "text", "raw"):
        if key in value:
            _require(_nullable_string(value[key]), f"invalid record {key}")
    required = {"assistant": ("stop_class", "answer_phase"), "tool_call": ("stop_class", "waits_for_user")}
    _require(all(key in value for key in required.get(value["role"], ())), "missing normalized role evidence")
    for key, options in (("stop_class", (None, "closing", "other")), ("answer_phase", (None, "final", "other"))):
        if key in value:
            _require(value[key] in options, f"invalid record {key}")
    if "waits_for_user" in value:
        _require(type(value["waits_for_user"]) is bool, "invalid user-wait evidence")
    copy = {"copy", "copy_basis", "copy_rule", "copy_scope"}
    if copy & value.keys():
        _require(copy <= value.keys() and isinstance(value["copy"], str)
                 and value["copy_basis"] in ("native", "convention", "heuristic")
                 and isinstance(value["copy_rule"], str) and _strings(value["copy_scope"]),
                 "invalid copy provenance")
    if "model" in value:
        model = value["model"]
        _require(isinstance(model, dict) and isinstance(model.get("value"), str)
                 and isinstance(model.get("basis"), str), "invalid model provenance")
    if "origin" in value:
        origin = value["origin"]
        _require(isinstance(origin, dict) and "native_kind" in origin
                 and _nullable_string(origin["native_kind"]) and _strings(origin.get("flags")), "invalid origin evidence")
        _markers(origin.get("markers"))
        tags = origin.get("unrecognized_tag")
        _require(isinstance(tags, dict) and all(type(tags.get(k)) is bool for k in ("lead", "joined")),
                 "invalid origin tag evidence")
    if "conflict" in value:
        _require(isinstance(value["conflict"], list), "invalid conflict evidence")
        for conflict in value["conflict"]:
            _require(isinstance(conflict, dict), "invalid conflict evidence")
            if set(conflict) == {"native_kind"}:
                _require(_nullable_string(conflict["native_kind"]), "invalid conflict native kind")
            else:
                _require(set(conflict) == {"markers"}, "invalid conflict evidence")
                _markers(conflict["markers"])


def _command(env, checkout):
    root = resolve(env, checkout)
    return root, [sys.executable, "-S", "-m", "harness_evidence"]


@dataclass(frozen=True)
class FileOutput:
    """Accepted objects keyed by wire key (including file/session), plus the terminal checkpoint.

    `Client.held` maps logical paths to these values. Callers may seed it with saved
    outputs. Transport fields are preserved; end framing lives in state/offset/status.
    """
    objects: dict[str, dict]
    state: dict
    offset: int
    status: str


class Client:
    """One persistent decoder process; completed files update held before another is read."""

    def __init__(self, env, checkout, *, harnesses):
        self.harnesses = harnesses
        self.root, self.command = _command(env, Path(checkout))
        self.commit = self.root.name
        self.version = _version(self.root)
        self.env = _environment(env)
        self.held: dict[str, FileOutput] = {}
        self.process = None
        self._stderr = None
        self._request = 0
        self._failed = False
        self._closed = False

    def __enter__(self):
        self._stderr = tempfile.TemporaryFile(mode="w+b")
        try:
            self.process = subprocess.Popen([*self.command, "decode"], cwd=self.root, env=self.env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=self._stderr)
        except OSError as error:
            self._stderr.close()
            raise DecoderError(f"Cannot start decoder {self.commit}: {error}") from error
        return self

    def __exit__(self, exc_type, exc, traceback):
        process = self.process
        self._closed = True
        try:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass  # A failed flush must not prevent reaping or mask the protocol fault.
            try:
                code = process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                if exc_type is None and not self._failed:
                    raise DecoderError("Decoder failed to exit after EOF")
            else:
                if code and exc_type is None and not self._failed:
                    raise DecoderError(f"Decoder exited {code}")
        finally:
            process.stdout.close()
            self._stderr.close()

    def _read(self, request):
        line = self.process.stdout.readline()
        if not line:
            code = self.process.poll()
            raise DecoderError(f"Decoder stream ended before terminal object (exit {code})")
        value = _json(line.decode("utf-8"))
        _envelope(value, self.commit, self.version)
        _require(type(value.get("request")) is int and value["request"] == request, "wrong request")
        return value

    def request(self, files, *, roots=None, context=(), cross_file=True, text=True, raw=False) -> dict[int, FileOutput]:
        """Request wire file entries; missing state is filled from held, without interpreting its digest."""
        if self.process is None or self._failed or self._closed:
            raise DecoderError("Decoder client is closed or failed")
        sources = []
        for file in files:
            source = dict(file)
            if "state" not in source and source["path"] in self.held:
                source["state"] = self.held[source["path"]].state
            sources.append(source)
        self._request += 1
        request = {"id": self._request, "files": sources, "roots": roots, "context": list(context),
                   "cross_file": cross_file, "text": text, "raw": raw}
        try:
            self.process.stdin.write((json.dumps(request, allow_nan=False) + "\n").encode("ascii"))
            self.process.stdin.flush()
            result = {}
            for index, source in enumerate(sources):
                result[index] = self._file(index, source, text)
            terminal = self._read(self._request)
            _require(terminal.get("object") == "request_end" and "file" not in terminal
                     and "key" not in terminal and type(terminal.get("files")) is int
                     and terminal["files"] == len(sources), "invalid request terminal")
            if self.process.poll() not in (None, 0):
                raise DecoderError(f"Decoder exited {self.process.returncode}")
            return result
        except (OSError, UnicodeError) as error:
            self._failed = True
            raise DecoderError(f"Decoder I/O failed: {error}") from error
        except DecoderError:
            self._failed = True
            raise

    def _file(self, index, source, text):
        start = None
        objects = {}
        while True:
            value = self._read(self._request)
            _require(type(value.get("file")) is int and value["file"] == index, "wrong file framing")
            kind, key = value.get("object"), value.get("key")
            _require(isinstance(key, str) and key not in objects, "missing or duplicate key")
            if start is None:
                _require(kind == "file_start" and key == "file" and value.get("path") == source["path"],
                         "invalid file start")
                _require({"harness", "harness_version", "place", "filename_identity"} <= value.keys()
                         and value.get("harness") in self.harnesses
                         and (value.get("harness_version") is None or isinstance(value["harness_version"], str))
                         and isinstance(value.get("place"), dict)
                         and (value.get("filename_identity") is None or isinstance(value["filename_identity"], dict)),
                         "invalid file metadata")
                _path_facts(value, value["harness"])
                replacement = value.get("replaces")
                _require(replacement == "all" or isinstance(replacement, dict)
                         and set(replacement) == {"from_line"} and _integer(replacement["from_line"], 1),
                         "invalid replacement")
                start = value
            elif kind == "file_end":
                _require(key == "end" and "session" in objects and _integer(value.get("count"))
                         and value["count"] == len(objects) - 1, "invalid file count/terminal")
                _state(value.get("state"))
                _require(_integer(value.get("offset")) and value["offset"] == value["state"]["next_offset"]
                         and value.get("status") in ("ok", "vanished", "unreadable", "unknown_format"),
                         "invalid file checkpoint/status")
                old = self.held.get(source["path"])
                replacement = start["replaces"]
                if replacement == "all":
                    merged = {}
                else:
                    _require(old is not None, "resume has no held output")
                    merged = {"file": start, **{k: v for k, v in old.objects.items()
                              if "line" in v and v["line"] < replacement["from_line"]}}
                merged.update(objects)
                output = FileOutput(merged, value["state"], value["offset"], value["status"])
                self.held[source["path"]] = output
                return output
            elif kind == "session":
                _require(key == "session" and isinstance(value.get("header"), dict)
                         and isinstance(value.get("links"), list) and all(isinstance(v, dict) for v in value["links"])
                         and isinstance(value.get("unresolved_forks"), list)
                         and all(isinstance(v, str) for v in value["unresolved_forks"]), "invalid session")
            else:
                _require(kind in ("record", "unparsed") and "session" not in objects, "unexpected file object")
                line = value.get("line")
                _require(_integer(line, 1) and _integer(value.get("offset")) and _integer(value.get("end"))
                         and value["end"] >= value["offset"], "invalid line position")
                replacement = start["replaces"]
                _require(replacement == "all" or line >= replacement["from_line"], "record before replacement boundary")
                expected = f"L{line}" + (f"#{value['block']}" if "block" in value else "")
                _require(key == expected and re.fullmatch(r"L[0-9]+(?:#[0-9]+)?", key)
                         and isinstance(value.get("ref"), str) and isinstance(value.get("sha256"), str)
                         and re.fullmatch("[0-9a-f]{64}", value["sha256"]), "invalid record identity")
                if kind == "unparsed":
                    _require(value.get("reason") in ("malformed", "truncated")
                             and type(value.get("provisional")) is bool, "invalid unparsed evidence")
                else:
                    _record(value, text)
            objects[key] = value


def _once(env, checkout, args, *, request=None):
    root, command = _command(env, Path(checkout))
    version = _version(root)
    options = {} if request is None else {"input": json.dumps(request, allow_nan=False) + "\n", "timeout": 30}
    try:
        process = subprocess.run([*command, *args], cwd=root, env=_environment(env),
                                 capture_output=True, text=True, encoding="utf-8", check=True, **options)
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise DecoderError(f"Decoder {root.name} {args[0]} failed: {error}") from error
    if request is not None:
        _require(process.stdout.endswith("\n"), "unterminated response")
    values = [_json(line) for line in process.stdout.splitlines()]
    for value in values:
        _envelope(value, root.name, version)
    return values


def capabilities(env, checkout) -> dict:
    """Return the pinned package's capability view."""
    values = _once(env, checkout, ["capabilities", "--json"])
    _require(len(values) == 1, "expected one capability view")
    return values[0]


def _filename_lookup(item, harness):
    _require(isinstance(item, dict) and "filename_lookup" in item, "missing filename lookup evidence")
    value = item["filename_lookup"]
    _require(harness != "claude-code" or value is not None, "missing Claude lookup evidence")
    if value is not None:
        _require(isinstance(value, dict) and set(value) == {"session_ids", "basis", "rule"}
                 and _strings(value["session_ids"]) and value["session_ids"] == sorted(set(value["session_ids"]))
                 and value["basis"] == "convention" and value["rule"] == {
                     "codex": "rollout_name_lookup", "claude-code": "claude_name_lookup"}.get(harness),
                 "invalid filename lookup evidence")


def _path_facts(item, harness):
    _require(isinstance(item, dict) and "path_facts" in item, "missing path facts")
    value = item["path_facts"]
    if harness != "claude-code":
        if harness in ("codex", "unknown"):
            _require(value is None, "unexpected path facts")
        else:
            _require(isinstance(value, dict) and {'basis', 'rule', 'ref'} <= value.keys()
                     and value['basis'] in ('native', 'convention', 'heuristic')
                     and all(isinstance(value[k], str) and value[k] for k in ('rule', 'ref'))
                     and _nullable_string(value.get('reason')), "invalid path facts")
        return
    fields = {"session", "agent", "parent", "subagent", "resume_group", "basis", "rule", "ref"}
    _require(isinstance(value, dict) and set(value) == fields
             and isinstance(value["session"], str) and type(value["subagent"]) is bool
             and all(_nullable_string(value[key]) for key in ("agent", "parent", "resume_group"))
             and value["basis"] == "convention" and value["rule"] == "claude_path_layout",
             "invalid path facts")
    place = item.get("place")
    _require(isinstance(place, dict) and place.get("harness") == harness
             and all(isinstance(place.get(key), str) for key in ("home", "store", "relpath")),
             "invalid path fact source")
    home = "file" if place["store"] == "explicit" else place["home"]
    _require(value["ref"] == f'{home}:{place["relpath"]}', "invalid path fact ref")
    _require((isinstance(value["parent"], str) and value["resume_group"] is None) if value["subagent"]
             else (value["parent"] is None and isinstance(value["resume_group"], str)),
             "invalid path fact layout")


def _side_inputs(item, declaration):
    value = item.get('side_inputs')
    declared = declaration.get('side_inputs', {})
    _require(value is None if not declared else isinstance(value, dict) and value.keys() == declared.keys()
             and all(isinstance(v, str) and re.fullmatch('[0-9a-f]{64}', v) for v in value.values()),
             'invalid side inputs')


def _copy(item):
    value = item.get('copy')
    _require(value is None or isinstance(value, dict) and set(value) == {'label', 'basis', 'full'}
             and isinstance(value['label'], str) and bool(value['label'])
             and value['basis'] in ('native', 'convention', 'heuristic')
             and _nullable_string(value['full']), 'invalid copy')


def discover(env, checkout, roots=None, home=None, *, harnesses, since_ms: int | None = None) -> list[dict]:
    """Return root/file objects after checking the discovery terminal and its counts."""
    args = ["discover"]
    if since_ms is not None:
        args.append(f"--since-ms={max(0, since_ms)}")
    if home is not None:
        args.extend(["--home", str(home)])
    for root in roots or ():
        args.extend(["--root", f"{root['harness']}={root['path']}"])
    values = _once(env, checkout, args)
    declarations = None
    _require(bool(values) and values[-1].get("object") == "discover_end", "missing discovery terminal")
    terminal = values.pop()
    _require(all(value.get("object") in ("root", "file") for value in values), "invalid discovery object")
    for kind, count in (("root", "roots"), ("file", "files")):
        _require(_integer(terminal.get(count)) and terminal[count] == sum(v["object"] == kind for v in values),
                 "invalid discovery count")
    for value in values:
        _require(value.get('harness') in harnesses, 'unsupported discovery harness')
        if value["object"] == "file":
            _filename_lookup(value, value.get("harness"))
            _path_facts(value, value.get("harness"))
            if value.get('side_inputs') is not None:
                if declarations is None:
                    declarations = _capability_harnesses(resolve(env, checkout))
                _side_inputs(value, declarations.get(value['harness'], {}))
            _copy(value)
        else:
            aliases = value.get("aliases", [])
            _require(isinstance(aliases, list), "invalid discovery aliases")
            for alias in aliases:
                _filename_lookup(alias, value.get("harness"))
                _path_facts(alias, value.get("harness"))
    return values


def header(env: dict, checkout: Path, files: list[dict], *, roots: list[dict], harnesses) -> list[dict]:
    """Check a header batch using declared roots from discover, retaining source failures."""
    _require(isinstance(roots, list) and bool(roots), "header needs declared discovery roots")
    for root in roots:
        _require(isinstance(root, dict) and all(isinstance(root.get(key), str) and root[key]
                 for key in ("harness", "path", "home")), "invalid declared header root")
    wire_roots = [{key: root[key] for key in ("harness", "path")} for root in roots]
    wire_files = [{key: value for key, value in source.items() if key != "harness"} for source in files]
    values = _once(env, checkout, ["header"], request={"id": 1, "files": wire_files, "roots": wire_roots})
    _require(len(values) == len(files) + 1, "incomplete header batch")
    terminal = values[-1]
    _require(set(terminal) == {"schema", "decoder", "request", "object", "files"}
             and terminal["object"] == "request_end" and type(terminal["request"]) is int
             and terminal["request"] == 1 and type(terminal["files"]) is int
             and terminal["files"] == len(files), "invalid header terminal")
    for number, (value, source) in enumerate(zip(values[:-1], files)):
        _require(set(value) == {"schema", "decoder", "request", "object", "file", "path", "harness",
                                "harness_version", "status", "header", "provenance", "error"}
                 and value["object"] == "header" and type(value["request"]) is int
                 and value["request"] == 1 and type(value["file"]) is int and value["file"] == number
                 and value["path"] == source["path"] and value["harness"] in harnesses
                 and value["harness"] in {root["harness"] for root in roots
                     if Path(source["path"]).is_relative_to(root["path"])}
                 and ("harness" not in source or value["harness"] == source["harness"])
                 and _nullable_string(value["harness_version"]), "invalid header source framing")
        fields = value["header"]
        expected = {"session", "cwd", "start_ms"}
        _require(isinstance(fields, dict) and (set(fields) == expected if value['harness'] == 'claude-code'
                                             else expected <= fields.keys())
                 and _nullable_string(fields["session"])
                 and (fields["start_ms"] is None or type(fields["start_ms"]) is int), "invalid header evidence")
        status, error = value["status"], value["error"]
        _require(status in ("ok", "vanished", "unreadable", "invalid_source")
                 and (error is None if status == "ok" else isinstance(error, dict)
                      and set(error) == {"type", "message"}
                      and all(isinstance(error[key], str) for key in error)), "invalid header status/error")
        proofs = value["provenance"]
        _require(isinstance(proofs, dict) and proofs.keys() <= fields.keys()
                 and all(key in proofs for key, field in fields.items() if field is not None),
                 "missing header provenance")
        path = Path(source["path"])
        containing = [root for root in roots if path.is_relative_to(Path(root["path"]))]
        if containing:
            depth = max(len(Path(root["path"]).parts) for root in containing)
            _require(any(root["harness"] == value["harness"] and len(Path(root["path"]).parts) == depth
                         for root in containing), "mismatched header root harness")
        references = set()
        for root in roots:
            store = Path(root["path"])
            if root["harness"] == value["harness"] and path.is_relative_to(store):
                references.add(f"{root['home']}:{path.relative_to(store.parent).as_posix()}")
        for proof in proofs.values():
            if isinstance(proof, dict) and 'line' not in proof:
                _require({'native_paths', 'basis', 'rule', 'revision', 'ref'} <= proof.keys()
                         and _strings(proof['native_paths'])
                         and proof['basis'] in ('native', 'convention', 'heuristic')
                         and isinstance(proof['rule'], str) and bool(proof['rule'])
                         and proof['revision'] == value['decoder']['revision']
                         and proof['ref'] in references and _nullable_string(proof.get('reason')),
                         'invalid side-input header provenance/source binding')
                continue
            _require(isinstance(proof, dict) and set(proof) == {
                "native_paths", "basis", "rule", "revision", "ref", "line", "offset", "sha256"}
                and _strings(proof["native_paths"]) and proof["basis"] in ("native", "convention", "heuristic")
                and isinstance(proof["rule"], str) and bool(proof["rule"])
                and proof["revision"] == value["decoder"]["revision"]
                and _integer(proof["line"], 1) and proof["line"] <= 50
                and _integer(proof["offset"]) and proof["offset"] < source["size"]
                and isinstance(proof["ref"], str) and proof["ref"] in {f"{ref}#L{proof['line']}" for ref in references}
                and isinstance(proof["sha256"], str) and re.fullmatch("[0-9a-f]{64}", proof["sha256"]),
                "invalid header provenance/source binding")
    return values[:-1]


def filename_claims(env: dict, checkout: Path, files: list[dict], *, roots: list[dict], harnesses) -> dict:
    """Batch filename conventions without reading records or enumerating a store.

    Each indexed row supplies its harness, even if its historical store vanished or
    an override no longer selects it. Such paths use a neutral parent root. Source
    errors do not erase filename claims; readiness observes the source independently.
    """
    claims = {}
    if not files:
        return claims
    with Client(env, checkout, harnesses=harnesses) as client:
        for harness in dict.fromkeys(file['harness'] for file in files):
            _require(harness in harnesses, 'invalid naming harness')
            selected = [file for file in files if file['harness'] == harness]
            declared = [{key: root[key] for key in ('harness', 'path')}
                        for root in roots if root['harness'] == harness]
            for file in selected:
                path = Path(file['path'])
                if not any(path.is_relative_to(root['path']) for root in declared):
                    declared.append({'harness': harness, 'path': str(path.parent)})
            sources = [{'path': file['path'], 'size': 0,
                        **({'read_path': file['read_path']} if file.get('read_path') else {})}
                       for file in selected]
            outputs = client.request(sources, roots=declared, cross_file=False, text=False)
            for number, file in enumerate(selected):
                output = outputs[number]
                metadata = output.objects['file']
                _require(metadata['harness'] == harness, 'filename claim harness mismatch')
                value = metadata['filename_identity']
                if value is not None:
                    _require(harness == 'codex' and isinstance(value, dict)
                             and set(value) == {'thread', 'segment', 'basis', 'index_thread'}
                             and isinstance(value['thread'], str)
                             and _nullable_string(value['segment'])
                             and _nullable_string(value['index_thread'])
                             and value['basis'] == 'convention', 'invalid filename identity')
                _require(output.offset == 0 and output.state['next_line'] == 1
                         and set(output.objects) == {'file', 'session'}, 'naming read transcript records')
                claims[file['path']] = value
    return claims


def _decoder_module(root: Path, submodule: str):
    root = Path(root)
    name = "_obs_decoder_" + root.name
    saved = {k: sys.modules[k] for k in list(sys.modules)
             if k == "harness_evidence" or k.startswith("harness_evidence.")}
    try:
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                name, root / "harness_evidence/__init__.py",
                submodule_search_locations=[str(root / "harness_evidence")])
            package = importlib.util.module_from_spec(spec)
            sys.modules[name] = package
            try:
                spec.loader.exec_module(package)
            except BaseException:
                sys.modules.pop(name, None)
                raise
        package = sys.modules[name]
        _require(Path(package.__file__).resolve()
                 == (root / "harness_evidence/__init__.py").resolve(),
                 "imported decoder is from a different resolved package")
        sys.modules["harness_evidence"] = package
        for k in list(sys.modules):
            if k.startswith(name + "."):
                sys.modules["harness_evidence" + k[len(name):]] = sys.modules[k]
        return importlib.import_module(name + "." + submodule)
    finally:
        for k in list(sys.modules):
            if k == "harness_evidence" or k.startswith("harness_evidence."):
                sys.modules.pop(k, None)
        sys.modules.update(saved)


@functools.lru_cache(maxsize=4)
def _capabilities_artifact(resolved: Path) -> dict:
    try:
        return _json((resolved / "harness_evidence/capabilities.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as error:
        raise DecoderError(f"Cannot read decoder capabilities for {resolved.name}: {error}") from error


def _capability_harnesses(resolved: Path) -> dict:
    artifact = _capabilities_artifact(resolved)
    _require(artifact.get("schema") == "harness-evidence/1", "unknown schema")
    _version(resolved)
    harnesses = artifact.get("harnesses")
    _require(isinstance(harnesses, dict), "invalid decoder capability harnesses")
    return harnesses


def discovery_defaults(env: dict, checkout: Path, *,
                       harnesses: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """Read the requested harnesses' ordered home-relative roots from the pin."""
    declarations = _capability_harnesses(resolve(env, checkout))
    defaults = {}
    for harness in harnesses:
        message = f"invalid declared roots for {harness}"
        try:
            paths = declarations[harness]["discovery"]["default_roots"]
        except (KeyError, TypeError) as error:
            raise DecoderError(f"Invalid decoder protocol: {message}") from error
        _require(isinstance(paths, list) and bool(paths) and all(
            isinstance(path, str) and path and "\0" not in path
            and not Path(path).is_absolute() and ".." not in Path(path).parts
            for path in paths), message)
        defaults[harness] = tuple(paths)
    return defaults


def logical_side_inputs(env: dict, checkout: Path, logical: Path, *, harness: str, root: Path) -> dict | None:
    """Resolve effective side-input fingerprints for `logical` under `root` via the pinned decoder."""
    try:
        resolved = resolve(env, checkout)
        disc = _decoder_module(resolved, "discover")
        adapters = _decoder_module(resolved, "index_adapters")
        place = disc.place_of(Path(logical), disc.roots(explicit=[(harness, Path(root))]))
        adapter = adapters.for_source(place, extract=True)
        value = adapter.side_inputs(adapter.path_facts(place))
    except DecoderError:
        raise
    except Exception as error:
        raise DecoderError(f"Cannot resolve logical side inputs for {logical}: {error}") from error
    if value is not None:
        declaration = _capabilities_artifact(resolved)["harnesses"].get(harness, {})
        _side_inputs({"side_inputs": value}, declaration)
    return value


def detect_explicit_format(root: Path, path: Path, size: int) -> str | None:
    """Detect the format of an explicit source file through the pinned decoder package."""
    try:
        lines = _decoder_module(root, "lines")
    except DecoderError:
        raise
    except Exception as error:
        raise DecoderError(f"Cannot detect explicit format for {path}: {error}") from error
    try:
        return lines.detect_format(Path(path), size)
    except (lines.UnknownFormat, OSError):
        return None
