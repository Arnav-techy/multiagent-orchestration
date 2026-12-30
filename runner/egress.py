"""Egress policy and `.orchignore` enforcement for runner-driven executions."""

from __future__ import annotations

from fnmatch import fnmatch
import os
from pathlib import Path
from typing import Iterable, Sequence

from orchestrator.init_repo import DEFAULT_ORCHIGNORE
from orchestrator.schema import EgressPolicy, SchemaError


ENGINE_VENDOR: dict[str, str] = {
    "claude": "anthropic",
    "codex": "openai",
    "antigravity": "google",
    "local": "local",
}

_SKIP_SCAN_DIRS = frozenset({".git", "node_modules", ".venv", "venv"})
_HOME_SECRET_RELS = (".ssh", ".aws", ".gnupg", ".netrc", ".config/gcloud")
_C_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": ord("\\"),
    '"': ord('"'),
}


def _parse_patterns(text: str, *, skip_negations: bool = False) -> list[str]:
    patterns: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if skip_negations and line.startswith("!"):
            continue
        patterns.append(line)
    return patterns


def load_orchignore(repo_root: Path) -> list[str]:
    """Load default secret patterns merged with `<repo>/.orchignore` (negations ignored)."""
    patterns = _parse_patterns(DEFAULT_ORCHIGNORE)
    ignore_path = repo_root / ".orchignore"
    if ignore_path.is_file():
        for pat in _parse_patterns(ignore_path.read_text(encoding="utf-8"), skip_negations=True):
            if pat not in patterns:
                patterns.append(pat)
    return patterns


def secret_read_paths(repo_root: Path) -> tuple[str, ...]:
    """Return absolute paths of repo secret files plus sensitive home paths to deny-read."""
    root = repo_root.resolve()
    patterns = load_orchignore(root)
    repo_hits: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dir_p = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SKIP_SCAN_DIRS and not (dir_p / d / "pyvenv.cfg").is_file()
        )
        for fname in sorted(filenames):
            full = dir_p / fname
            rel = full.relative_to(root).as_posix()
            if is_path_ignored(rel, patterns):
                repo_hits.append(str(full))

    home = Path.home()
    home_hits = [str((home / rel).resolve()) for rel in _HOME_SECRET_RELS]
    return tuple(dict.fromkeys([*repo_hits, *home_hits]))


def _parse_c_quoted(s: str, start: int = 0) -> tuple[str, int] | None:
    """Parse a git C-quoted path starting at `s[start] == '"'`. Returns `(path, next_idx)` or None."""
    if start >= len(s) or s[start] != '"':
        return None
    out = bytearray()
    i = start + 1
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == '"':
            return out.decode("utf-8", errors="replace"), i + 1
        if ch == "\\":
            if i + 1 >= n:
                return None
            nxt = s[i + 1]
            if nxt in _C_ESCAPES:
                out.append(_C_ESCAPES[nxt])
                i += 2
            elif i + 3 < n and all(c in "01234567" for c in s[i + 1 : i + 4]):
                val = int(s[i + 1 : i + 4], 8)
                if val > 255:
                    return None
                out.append(val)
                i += 4
            else:
                return None
        else:
            out.extend(ch.encode("utf-8"))
            i += 1
    return None


def _parse_diff_git_header(line: str) -> list[str] | None:
    """Parse old and new paths from a `diff --git` header line. Returns None if unparseable."""
    rest = line.rstrip("\r\n")
    if not rest.startswith("diff --git "):
        return None
    rest = rest[len("diff --git ") :]
    if not rest:
        return None

    def _finish_second(tail: str, first_raw: str) -> list[str] | None:
        tail = tail.lstrip(" ")
        if not tail:
            return None
        if tail.startswith('"'):
            parsed = _parse_c_quoted(tail, 0)
            if parsed is None or parsed[1] != len(tail):
                return None
            second_raw = parsed[0]
        else:
            second_raw = tail
        if not (first_raw.startswith("a/") and second_raw.startswith("b/")):
            return None
        return [first_raw[2:], second_raw[2:]]

    if rest.startswith('"'):
        parsed = _parse_c_quoted(rest, 0)
        if parsed is None:
            return None
        first_raw, idx = parsed
        if idx >= len(rest) or rest[idx] != " ":
            return None
        return _finish_second(rest[idx + 1 :], first_raw)

    if ' "' in rest:
        q_idx = rest.find(' "')
        res = _finish_second(rest[q_idx + 1 :], rest[:q_idx])
        if res is not None:
            return res

    if not rest.startswith("a/"):
        return None
    if (len(rest) - 1) % 2 == 0:
        half = (len(rest) - 1) // 2
        if rest[half] == " " and rest[half + 1 :].startswith("b/") and rest[2:half] == rest[half + 3 :]:
            return [rest[2:half], rest[half + 3 :]]

    sep = " b/"
    idx = rest.find(sep)
    if idx == -1 or rest.find(sep, idx + 1) != -1:
        return None
    return [rest[2:idx], rest[idx + 3 :]]


def _parse_single_path(raw: str, *, strip_ab: bool = False, allow_timestamp: bool = False) -> str | None:
    """Parse a single git diff header path (possibly C-quoted). Returns None if unparseable."""
    text = raw.rstrip("\r\n")
    if not text:
        return None
    if text.startswith('"'):
        parsed = _parse_c_quoted(text, 0)
        if parsed is None:
            return None
        path, idx = parsed
        tail = text[idx:]
        if tail and not (allow_timestamp and tail.startswith("\t")):
            return None
    else:
        path = text.split("\t", 1)[0] if allow_timestamp else text
        if not path:
            return None
    if strip_ab:
        if path == "/dev/null":
            return "/dev/null"
        if path.startswith(("a/", "b/")):
            path = path[2:]
    return path


def is_path_ignored(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if `rel_path` matches any `.orchignore` pattern."""
    norm = rel_path.removeprefix("./")
    parts = Path(norm).parts
    basename = Path(norm).name
    for pat in patterns:
        raw_pat = pat.removeprefix("./").removesuffix("/**").strip("/")
        is_recursive = raw_pat.startswith("**/")
        clean_pat = raw_pat.removeprefix("**/")
        if fnmatch(norm, clean_pat) or fnmatch(basename, clean_pat):
            return True
        if is_recursive and any(
            fnmatch("/".join(parts[i:]), clean_pat) or fnmatch("/".join(parts[i:]), clean_pat + "/*")
            for i in range(len(parts))
        ):
            return True
        # A pattern naming a directory blocks everything below it, at any depth.
        if norm.startswith(clean_pat + "/") or any(fnmatch(part, clean_pat) for part in parts[:-1]):
            return True
    return False


def filter_paths(rel_paths: Iterable[str], patterns: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split `rel_paths` into `(allowed, blocked)` based on `.orchignore` patterns."""
    allowed: list[str] = []
    blocked: list[str] = []
    for p in rel_paths:
        if is_path_ignored(p, patterns):
            blocked.append(p)
        else:
            allowed.append(p)
    return allowed, blocked


def filter_unified_diff(diff_text: str, patterns: Sequence[str]) -> tuple[str, list[str]]:
    """Strip file diff sections matching `.orchignore` before runner egress."""
    if not diff_text or not patterns:
        return diff_text, []

    kept_chunks: list[str] = []
    blocked_files: list[str] = []
    current_lines: list[str] = []
    current_paths: list[str] = []
    unparseable = False
    in_header = True

    def _add_path(path: str | None) -> None:
        nonlocal unparseable
        if path is None:
            unparseable = True
        elif path != "/dev/null" and path not in current_paths:
            current_paths.append(path)

    def _flush() -> None:
        if not current_lines:
            return
        if unparseable:
            if "<unparseable>" not in blocked_files:
                blocked_files.append("<unparseable>")
            return
        matched = [p for p in current_paths if is_path_ignored(p, patterns)]
        if matched:
            for p in matched:
                if p not in blocked_files:
                    blocked_files.append(p)
        else:
            kept_chunks.extend(current_lines)

    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git ") or line.rstrip("\r\n") == "diff --git":
            _flush()
            current_lines = [line]
            current_paths = []
            unparseable = False
            in_header = True
            parsed = _parse_diff_git_header(line)
            if parsed is None:
                unparseable = True
            else:
                for p in parsed:
                    _add_path(p)
            continue
        current_lines.append(line)
        if not in_header:
            continue
        if line.startswith("@@ "):
            in_header = False
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            prefix_len = line.index(" ", line.index(" ") + 1) + 1
            _add_path(_parse_single_path(line[prefix_len:]))
        elif line.startswith(("--- ", "+++ ")):
            _add_path(_parse_single_path(line[4:], strip_ab=True, allow_timestamp=True))
    _flush()

    return "".join(kept_chunks), blocked_files


def enforce_egress_policy(policy: EgressPolicy, engines: Sequence[str]) -> list[str]:
    """Validate that runner seats comply with `policy`. Returns sorted distinct vendors.

    Note: binds runner-driven calls only; interactive IDE/CLI sessions outside the
    runner are not covered.
    """
    vendors = sorted({ENGINE_VENDOR.get(eng, eng) for eng in engines})
    if policy == EgressPolicy.LOCAL_ONLY:
        remote = [v for v in vendors if v != "local"]
        if remote:
            raise SchemaError(
                f"Egress policy 'local_only' forbids remote vendor(s): {remote}"
            )
    elif policy == EgressPolicy.SINGLE_VENDOR:
        if len(vendors) > 1:
            raise SchemaError(
                f"Egress policy 'single_vendor' forbids multi-vendor seats: {vendors}"
            )
    return vendors
