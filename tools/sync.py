#!/usr/bin/env python3
"""Paste the safety block from tools/safety.py into every script that carries it.

python3 tools/sync.py          update every script that has the two marker lines
python3 tools/sync.py --check  change nothing; exit 1 when a script differs
Put the two marker lines into a new script once; sync fills in the rest.
"""
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
START = "# --- nobluff safety: same in every script, edit tools/safety.py ---\n"
END = "# --- end nobluff safety ---\n"


def cut(text, name):
    """(before, block, after), or None when the text has no block."""
    if START not in text and END not in text:
        return None
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        sys.exit(f"{name}: needs each marker line once, in order")
    a, b = text.index(START), text.index(END) + len(END)
    return text[:a], text[a:b], text[b:]


def scripts():
    return sorted((TOOLS.parent / "skills").glob("*/scripts/*.py"))


def differing():
    """Scripts whose block is not the one in tools/safety.py."""
    block = cut((TOOLS / "safety.py").read_text(encoding="utf-8"), "tools/safety.py")[1]
    out = []
    for s in scripts():
        parts = cut(s.read_text(encoding="utf-8"), s)
        if parts and parts[1] != block:
            out.append((s, parts[0] + block + parts[2]))
    return out


def main():
    if sys.argv[1:] not in ([], ["--check"]):
        print(__doc__)
        sys.exit(2)
    found = differing()
    for s, text in found:
        if not sys.argv[1:]:
            s.write_text(text, encoding="utf-8")
        print(("differs: " if sys.argv[1:] else "updated: ") + str(s.relative_to(TOOLS.parent)))
    print(f"{len(found)} script(s) " + ("differ; run python3 tools/sync.py" if sys.argv[1:] else "updated") if found else "all the same")
    sys.exit(1 if found and sys.argv[1:] else 0)


if __name__ == "__main__":
    main()
