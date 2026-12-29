#!/usr/bin/env python3
"""tool_list_core.py — the literal shapes of a tool version, and the check over a tree's config/tools.json.

The one implementation: ops `platform_ops/tools/tool_list.py` imports it, and ATT, Copilot and LTC
carry a byte copy at `scripts/tool_list_core.py` (ops_check.json `vendored`). Stdlib only and
python 3.9 safe, so a sibling's CI needs nothing beside it.

    python3 scripts/tool_list_core.py [--root DIR]      # exit 3 on a stray version or a dead entry
    python3 scripts/tool_list_core.py --get NAME        # the listed version, for a CI step or a script
    python3 scripts/tool_list_core.py --selftest

A listed version may be written only where the format demands it (FORMAT, an action sha, a `manual`
checksummed entry) or in a file the list names under `rendered`, with the reason. Anywhere else it is
a TYPED finding: read it with `--get`, or drop the number from the sentence (owner 2026-12-28).
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

LIST = "config/tools.json"
SUFFIXES = (".toml", ".yml", ".yaml", ".sh", ".json", ".cfg", ".py")
BARE_NAMES = (".python-version", "rust-toolchain")
HIDDEN_KEPT = (".github", ".githooks", ".claude")
SKIP_WALK = ("node_modules", "__pycache__", "worktrees", "target", "dist", "build", "backups", "venv")
SKIP_DIRS = ("tests", "docs", "archive", "evidence", "data", "_to_delete", "examples")
# Selftest fixtures of the toolchain family carry sample versions; the gate rows are live.
SELF = re.compile(r"(^|/)_?toolchain_(?!gates\.py$)[^/]*\.py$|_cases\.py$|\d{4}-\d{2}-\d{2}")

# What stands before a Rust version at each pin site; `rust-toolchain` (no suffix) holds the bare version.
RUST_PREFIX = (
    r"(?:rustup\s+(?:toolchain\s+install|default)\s+|--default-toolchain[ =]|\bcargo \+|"
    r"dtolnay/rust-toolchain@|\bRUST(?:UP)?_(?:VERSION|TOOLCHAIN)[=:]\s*[\"']?|\brust:|"
    r"^\s*(?:channel\s*=|toolchain:)\s*[\"']?|"
    r"^[^\n]*(?:cargo|rust|-rs)[^\n]*runner\.arch \}\}-)"  # an Actions cache key
)
V = r"(?P<v>\d+\.\d+\.\d+)"

# Sites whose spelling does not carry the tool's `name==X`; {V} is the version group.
EXTRA = {
    "uv": (
        r"^\s*required-version\s*=\s*\"=={V}\"",
        r"\"?--tool\"? uv --to {V}",
    ),
    "python": (r"\A{V}", r"uv python install {V}", r"--python {V}", r"^\s*python-version:\s*[\"']?{V}"),
    "rust": (rf"(?:{RUST_PREFIX}){{V}}",),
    "betterleaks": (r"^SCANNER_VERSION = \"{V}\"",),
    "actionlint": (r"actionlint-py=={V}",),
    "ripgrep": (r"^\s*ver={V}$",),
    "kubeconform": (r"^\s*ver=v{V}$",),
    "lychee": (r"\bver=lychee-v{V}",),
}
# Spellings read on comment lines too: each names the version in force, so it moves with the list.
PROSE = {
    "uv": (r"uv self update {V}",),
    "rust": (r"native-compiler pin \({V}",),
    "typos": (r"typos-cli {V}",),
    "rumdl": (
        r"\brumdl[ ]+{V}",
        r"\brumdl \(pinned {V}",
        r"\.rumdl\.toml\)\. Pinned {V}",
        r"markdown-lint pin {V}",
    ),
    "betterleaks": (r"betterleaks/releases/download/v{V}/",),
    "ripgrep": (r"ripgrep's own pinned release \({V}",),
    "lychee": (r"\blychee {V}",),
}
SETUP_UV = re.compile(
    r"astral-sh/setup-uv@[^\n]*\n(?:[ \t]+with:\n)?(?:[ \t]+(?!version:)[\w-]+:[^\n]*\n)*?"
    r"[ \t]+version:[ \t]*[\"']?" + V
)


# A run of whole-line comments, and the date that marks one of its lines as a record.
COMMENTS = re.compile(r"(?:^[ \t]*#[^\n]*(?:\n|\Z))+", re.MULTILINE)
DATED = re.compile(r"\b20\d\d-\d\d-\d\d\b")
# Files whose own format needs the literal; `render` writes it, nobody types it.
FORMAT = ("pyproject.toml", "uv.toml", "rust-toolchain.toml", "rust-toolchain", ".python-version")


class Stray(NamedTuple):
    """One literal that differs from the list."""

    path: str
    line: int
    tool: str
    found: str
    want: str


def _prose(name: str) -> list[re.Pattern[str]]:
    return [re.compile(p.replace("{V}", V), re.MULTILINE) for p in PROSE.get(name, ())]


def _patterns(name: str, entry: dict) -> list[re.Pattern[str]]:
    n, const = re.escape(name), re.escape(name.upper().replace("-", "_"))
    if entry.get("kind") == "action":
        return [re.compile(rf"uses:\s*{n}(?:/[\w-]+)?@(?P<sha>[0-9a-f]{{40}})\s*#\s*v{V}")]
    raw = [
        rf"(?<![\w-]){n}=={V}",
        rf"--tool {n} --to {V}",
        rf"^{const}_PIN = \"{V}\"",
        rf"\(\"{n}\", \"{V}\"\)",
        rf"\"?name\"?\s*[=:]\s*\"{n}\",\s*\"?(?:pin|version)\"?\s*[=:]\s*\"{V}\"",
        *(p.replace("{V}", V) for p in EXTRA.get(name, ())),
    ]
    out = [re.compile(p, re.MULTILINE) for p in raw] + _prose(name)
    return [*out, SETUP_UV] if name == "uv" else out


@functools.lru_cache(maxsize=2)
def _dense(text: str) -> str:
    """TEXT's version-bearing lines, each with the line above (a `name=` row over its `pin=`).

    A pattern absent here is absent in TEXT, at a fraction of the read.
    """
    return "\n".join(re.findall(r"^(?:.*\n)?.*\d+\.\d+\.\d+.*$", text, re.MULTILINE))


def hits(name: str, entry: dict, text: str) -> list[tuple[re.Pattern[str], re.Match[str]]]:
    """Every (pattern, match) that writes NAME's version in TEXT."""
    return [
        (pat, m)
        for pat in _patterns(name, entry)
        if (pat is SETUP_UV and "setup-uv@" in text) or (pat is not SETUP_UV and pat.search(_dense(text)))
        for m in pat.finditer(text)
    ]


def reads(name: str, text: str) -> bool:
    """Whether TEXT takes NAME's version from the list at run time."""
    call = rf"(?:--get|tool_list\.py get|listed_version\([\"'])[ ]*{re.escape(name)}(?![\w-])"
    return name in text and (f'_row("{name}")' in text or bool(re.search(call, text)))


def _comment(text: str, at: int) -> bool:
    start = text.rfind("\n", 0, at) + 1
    before = text[start:at]
    return before.lstrip().startswith("#")


def _edits(text: str, name: str, entry: dict) -> dict[tuple[int, int], tuple[str, str]]:
    """(start, end) -> (found, wanted) for every group of one tool that differs from its entry."""
    out, prose = {}, _prose(name)
    for pat in _patterns(name, entry):
        for m in pat.finditer(text):
            if pat not in prose and _comment(text, m.start("v")):
                continue
            for group, key in (("v", "version"), ("sha", "sha")):
                if group in pat.groupindex and m[group] != entry[key]:
                    out[m.span(group)] = (m[group], entry[key])
    return out


def scan_text(rel: str, text: str, listed: dict) -> tuple[list[Stray], str]:
    """(one file's stray literals, the text with every renderable one moved to the list's)."""
    sample = set(listed.get("samples", {}).get(rel, {}).get("versions", ()))
    strays: list[Stray] = []
    moves: dict[tuple[int, int], str] = {}
    for name, entry in listed["tools"].items():
        for (a, b), (found, want) in _edits(text, name, entry).items():
            if found in sample:
                continue
            strays.append(Stray(rel, text.count("\n", 0, a) + 1, name, found, want))
            if not entry.get("manual"):
                moves[(a, b)] = want
    for (a, b), want in sorted(moves.items(), reverse=True):
        text = text[:a] + want + text[b:]
    return strays, text


def typed(rel: str, text: str, listed: dict) -> list[Stray]:
    """Every listed version written in a file that could read it from the list."""
    if rel in listed.get("rendered", {}):
        return []
    found = commented(rel, text, listed)
    if Path(rel).name in FORMAT:
        return sorted(found)
    sample = set(listed.get("samples", {}).get(rel, {}).get("versions", ()))
    for name, entry in listed["tools"].items():
        if entry.get("kind") == "action" or entry.get("manual"):
            continue
        prose = _prose(name)
        for pat, m in hits(name, entry, text):
            if m["v"] in sample or (pat not in prose and _comment(text, m.start("v"))):
                continue
            line = text.count("\n", 0, m.start("v")) + 1
            found.add(Stray(rel, line, name, m["v"], entry["version"]))
    return sorted(found)


def _named(rel: str, listed: dict) -> dict[str, tuple[str, re.Pattern, re.Pattern]]:
    """{tool: (version, name as a word, version as a word)} for each version a comment may not state."""
    sample = set(listed.get("samples", {}).get(rel, {}).get("versions", ()))
    want = {}
    for name, entry in listed["tools"].items():
        if entry.get("kind") != "action" and not entry.get("manual") and entry["version"] not in sample:
            word = re.compile(rf"(?<![\w-]){re.escape(name)}(?![\w-])", re.IGNORECASE)
            stated = re.compile(rf"(?<![\d.]){re.escape(entry['version'])}(?!\.?\d)")
            want[name] = (entry["version"], word, stated)
    return want


def commented(rel: str, text: str, listed: dict) -> set[Stray]:
    """Every listed version in force that a comment block states beside its tool's name, however worded.

    PROSE knows set spellings only, so "lychee ... stays at 1.2.3" passed until a bump left it behind
    (2026-12-28). A line carrying a date is a record of that day and keeps its number.
    """
    want = _named(rel, listed)
    found = set()
    for block in COMMENTS.finditer(text):
        first = text.count("\n", 0, block.start()) + 1
        lines = [(i, ln) for i, ln in enumerate(block[0].splitlines(), first) if not DATED.search(ln)]
        for name, (version, word, stated) in want.items():
            if version in block[0] and word.search(block[0]):
                found |= {Stray(rel, i, name, version, version) for i, ln in lines if stated.search(ln)}
    return found


def typed_line(s: Stray) -> str:
    """The one line a TYPED finding prints, remedy included."""
    fix = f"read it from {LIST} (--get {s.tool}) or drop the number"
    return f"{s.path}:{s.line}  TYPED {s.tool} {s.found}: {fix}"


def _tree() -> Path:
    """The tree this copy sits in: ops keeps it two folders deep, a sibling one."""
    here = Path(__file__).resolve()
    return next((p for p in here.parents if (p / LIST).is_file()), here.parents[1])


def listed_version(name: str, root: Path | None = None) -> str:
    """NAME's version in ROOT's list (default: the tree this file sits in)."""
    base = root or _tree()
    return json.loads((base / LIST).read_text(encoding="utf-8"))["tools"][name]["version"]


def _live(rel: str) -> bool:
    path = Path(rel)
    if rel == LIST or SELF.search(rel) or set(path.parts[:-1]) & set(SKIP_DIRS):
        return False
    hook = not path.suffix and {"hooks", ".githooks"} & set(path.parts[:-1])
    return rel.endswith(SUFFIXES) or path.name in BARE_NAMES or bool(hook)


def _paths(root: Path) -> list[str]:
    """Every file under ROOT, hidden and scratch folders left out; a walk, so no sibling needs a git call."""
    found: list[str] = []
    for here, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_WALK and (not d.startswith(".") or d in HIDDEN_KEPT)]
        found += [(Path(here) / n).relative_to(root).as_posix() for n in names]
    return sorted(found)


def live_texts(root: Path) -> list[tuple[str, str]]:
    """(rel, text) of every file a literal can sit in; tests and dated records left out."""
    out = []
    for rel in _paths(root):
        if _live(rel) and (root / rel).is_file():
            try:
                out.append((rel, (root / rel).read_text(encoding="utf-8")))
            except UnicodeDecodeError:
                continue
    return out


def check(root: Path) -> list[str]:
    """Every stray or typed literal, then every listed tool that no live file names (a list that rotted)."""
    listed = json.loads((root / LIST).read_text(encoding="utf-8"))
    out: list[str] = []
    unseen = dict(listed["tools"])
    for rel, text in live_texts(root):
        strays, _ = scan_text(rel, text, listed)
        out += [f"{s.path}:{s.line}  {s.tool} {s.found}, list says {s.want}" for s in strays]
        out += [typed_line(s) for s in typed(rel, text, listed)]
        for name, entry in list(unseen.items()):
            if reads(name, text) or hits(name, entry, text):
                del unseen[name]
    return out + [f"{LIST}: {name} is listed and no live file names it" for name in unseen]


def selftest() -> int:
    """A stale row, a dead entry and a typed current version are named; a reader and a rendered pin pass."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "config").mkdir()
        (root / "scripts").mkdir()
        tools = {"zizmor": {"version": "2.2.2"}, "ruff": {"version": "3.3.3"}}
        (root / LIST).write_text(json.dumps({"tools": tools}), encoding="utf-8")
        row = root / "scripts" / "toolchain_gates.py"
        old = "1.31." + "1"  # spelled apart, so this file is no pin site
        row.write_text(f'R = ("zizmor", "{old}")\n', encoding="utf-8")
        stale = check(root)
        new = [tools["zizmor"]["version"], tools["ruff"]["version"]]
        row.write_text(f'R = ("zizmor", "{new[0]}")\n', encoding="utf-8")
        (root / "pyproject.toml").write_text(f'dev = ["ruff=={new[1]}"]\n', encoding="utf-8")
        hand = check(root)
        reader = 'R = ("zizmor", _row("zizmor"))\n'
        row.write_text(f"# zizmor stays\n# at {new[0]} for now\n{reader}", encoding="utf-8")
        note = check(root)
        row.write_text(f'T = Tool(\n    name="zizmor",\n    pin="{new[0]}",\n)\n{reader}', encoding="utf-8")
        call = check(root)
        row.write_text(f"# 2026-01-02: zizmor went to {new[0]}\n{reader}", encoding="utf-8")
        ok = len(stale) == 3 and f"zizmor {old}" in stale[0] and not check(root)
        ok = ok and len(hand) == 1 and "TYPED zizmor" in hand[0] and listed_version("ruff", root) == new[1]
        ok = ok and len(call) == 1 and ":3  TYPED zizmor" in call[0]
        ok = ok and len(note) == 1 and ":2  TYPED zizmor" in note[0]
    print(f"SELFTEST {'PASS' if ok else 'FAIL'}: tool_list_core")
    return 0 if ok else 1


def main(argv: list[str]) -> int:
    """Check one tree; exit 0 clean, 2 usage, 3 findings."""
    ap = argparse.ArgumentParser(description="Check a tree against its config/tools.json.")
    ap.add_argument("--root", type=Path, default=_tree())
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--get", metavar="NAME", help="print one listed version")
    args = ap.parse_args(argv)
    if args.get:
        try:
            print(listed_version(args.get, args.root))
        except KeyError:
            print(f"tool_list_core: no entry for {args.get!r}", file=sys.stderr)
            return 1
        return 0
    if args.selftest:
        return selftest()
    found = check(args.root)
    print(f"tool_list_core: {len(found)} finding(s)")
    for line in found:
        print(f"  {line}")
    return 3 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
