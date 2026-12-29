"""List source operations that require classifying file roots or long widths."""

import argparse
from bisect import bisect_right
from collections import Counter
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / "tools/data/portability_operations.tsv"
TRIVIA = re.compile(r'''/\*.*?\*/|//[^\n]*|"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*' ''',
                    re.S | re.X)
FUNCTION = re.compile(
    r"(?m)^(?:[\w*]+[ \t]+)+(?:[*]+[ \t]*)?(\w+)[ \t]*\([^;{}]*?\)"
    r"[ \t]*(?:\n(?:#[ \t]*endif[^\n]*\n)?\{[ \t]*|\{)"
)
LONG = re.compile(r"\b(?:(?:unsigned|signed)\s+)?(?:long(?:[ \t]+long)?|uLongf?)\b")
DECLARATOR = re.compile(r"\s*(?:(?:int|const|volatile)\b\s*|\*\s*)*(\w+)")
LONG_FORMAT = re.compile(r"%(?!%)[#0 +'\-]*(?:\d+|\*)?(?:\.(?:\d+|\*))?l[diouxX]")
OPEN = re.compile(
    r"\b(fopen(?:64|_s)?|_wfopen|Q_fopen|open(?:at)?(?:64)?|_w?open|os_open|"
    r"_?w?creat(?:64)?|_?fdopen|gz(?:d?open)(?:64)?|_?mk(?:os)?temp|tmpfile(?:_s)?|"
    r"_w?fsopen|CreateFile[AW]?|freopen(?:_s)?|SDL_RWFromFile|avio_open2?|"
    r"posix_spawn_file_actions_addopen|otx_open_excl_|OpenExclusiveIPList)\s*\("
)
CONVERT = re.compile(r"\b(strtol|strtoul)\s*\(")
BINARY_ARGS = {
    "FS_Write": (0, 1), "FS_WriteFile": (1, 2), "FS_EasyWriteFile": (6, 7),
    "->WriteFile": (0, 1),
    "fwrite": (0, 1, 2), "gzwrite": (1, 2), "write": (1, 2), "_write": (1, 2),
    "otx_write_": (1, 2), "OTX_WriteAtomic": (1, 2), "write_data": (0, 1),
    "MSG_WriteData": (0, 1), "SZ_Write": (1, 2),
}
BINARY = re.compile(
    r"(->\s*WriteFile|(?<!\w)(?:"
    + "|".join(re.escape(name) for name in BINARY_ARGS if not name.startswith("->"))
    + r"))\s*\("
)


def paths():
    for folder in ("src", "inc"):
        for path in sorted((ROOT / folder).rglob("*")):
            relative = path.relative_to(ROOT)
            if (path.suffix in {".c", ".h", ".cpp", ".hpp", ".inc"} and
                    relative.parts[1] not in {"windows", "mapgen", "mapgen_worker"}):
                yield path, relative


def lines(source):
    return "\n".join(" " * len(line) for line in source.split("\n"))


def arguments(source, code, start):
    args = []
    depth = 0
    for i in range(start, len(code)):
        token = code[i]
        if not depth and token in ",)":
            args.append(source[start:i].strip())
            if token == ")":
                return args
            start = i + 1
        elif token in "([{":
            depth += 1
        elif token in ")]}":
            depth -= 1
    return []


def open_operands(name, args):
    if name.startswith("CreateFile"):
        return ", ".join(args[:2] + args[4:6])
    if name == "posix_spawn_file_actions_addopen":
        return ", ".join(args[2:4])
    if name.startswith("openat"):
        return ", ".join(args[:3])
    return ", ".join(args[:2])


def inventory(kind):
    # shortcut: track known C/C++ spellings, extend the patterns when a new API enters the port.
    result = {}
    for path, relative in paths():
        source = path.read_text(encoding="utf-8", errors="surrogateescape")
        trivia = list(TRIVIA.finditer(source))
        code = TRIVIA.sub(lambda match: lines(match[0]), source)
        functions = list(FUNCTION.finditer(code))
        starts = [match.end() for match in functions]
        newlines = [-1] + [match.start() for match in re.finditer("\n", source)]
        if kind == "write":
            operations = [
                (match.start(), match[1], open_operands(match[1], arguments(source, code, match.end())))
                for match in OPEN.finditer(code)
            ]
        else:
            operations = []
            for match in LONG.finditer(code):
                name = DECLARATOR.match(code, match.end())
                operations.append((match.start(), " ".join(match[0].split()), name[1] if name else "-"))
            for match in CONVERT.finditer(code):
                args = arguments(source, code, match.end())
                operations.append((match.start(), match[1], ", ".join(args[::2])))
            for match in BINARY.finditer(code):
                args = arguments(source, code, match.end())
                operation = "".join(match[1].split())
                indexes = BINARY_ARGS[operation]
                if len(args) > max(indexes):
                    operations.append((match.start(), operation, ", ".join(args[i] for i in indexes)))
            operations += [
                (match.start(), "format", specifier[0])
                for match in trivia if match[0].startswith('"')
                for specifier in LONG_FORMAT.finditer(match[0])
            ]
        for offset, operation, detail in sorted(operations):
            index = bisect_right(starts, offset) - 1
            owner = "<file>"
            if index >= 0:
                end = code.rfind("\n}", starts[index], offset)
                if end < starts[index]:
                    owner = functions[index][1]
            row = (str(relative), owner, operation, " ".join(detail.split()) or "-")
            result.setdefault(row, []).append(bisect_right(newlines, offset - 1))
    return result


def check(kind):
    actual = inventory(kind)
    reviewed = Counter()
    for line in LEDGER.read_text().splitlines():
        if line.startswith(kind + "\t"):
            _, *row, count = line.split("\t")
            reviewed[tuple(row)] = int(count)
    if not reviewed:
        raise SystemExit(f"missing reviewed {kind} operations")
    failures = 0
    for row, locations in sorted(actual.items()):
        for line in locations[reviewed[row]:]:
            print(f"{row[0]}:{line}: {row[1]}: classify new {row[2]} operation ({row[3]})")
            failures += 1
    for row, count in sorted(reviewed.items()):
        missing = count - len(actual.get(row, ()))
        if missing > 0:
            print(f"{row[0]}: {row[1]}: remove {missing} stale {row[2]} entries ({row[3]})")
            failures += missing
    if failures:
        raise SystemExit(1)
    print(f"PASS {sum(reviewed.values())} reviewed {kind} operations")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("long", "write"))
    args = parser.parse_args()
    for row, locations in sorted(inventory(args.kind).items()):
        print("\t".join((args.kind, *row, str(len(locations)))))
