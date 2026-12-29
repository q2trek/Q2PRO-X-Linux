#!/usr/bin/env python3
"""Проверка ссылок на ресурсы Linux-выпуска Q2PRO-X."""
import argparse
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from itertools import groupby
import json
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import struct
import sys


ROOT = Path(__file__).resolve().parents[1]
INTRO_HEADER = "src/client/sound/q2prox_startup_intro_manifest.h"
AVFX = "q2pro-x/visual_presets/"
AVFX_SURFACES = AVFX + "v_p_d_dsv_q1.cfg"
IMAGE_FORMATS = (".png", ".jpg", ".tga", ".pcx")
CINEMATIC_FORMATS = (".ogv", ".mkv", ".mp4", ".cin")
MAX_QPATH = 64
MAX_OSPATH = 256
CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
PAK_HEADER = struct.Struct("<4sII")
PAK_MEMBER = struct.Struct("<56sII")


def lower(path):
    return path.translate(CASE)


def fs_name(path):
    return posixpath.normpath("/" + path.replace("\\", "/")).lstrip("/")


@dataclass(frozen=True)
class Target:
    name: str
    source: str
    file: Path
    member: tuple[int, int] | None = None

    def read(self):
        if self.member is None:
            return self.file.read_bytes()
        offset, size = self.member
        with self.file.open("rb") as stream:
            stream.seek(offset)
            data = stream.read(size)
        if len(data) != size:
            raise ValueError(f"{self.source}: усечённый член PACK")
        return data


def pack_members(pack, *, intro=False):
    def invalid(what):
        return ValueError(f"{pack.source}: {what}")

    with pack.file.open("rb") as stream:
        header = stream.read(PAK_HEADER.size)
        if len(header) != PAK_HEADER.size:
            raise invalid("усечённый заголовок PACK")
        magic, offset, length = PAK_HEADER.unpack(header)
        size = os.fstat(stream.fileno()).st_size
        if (magic != b"PACK" or offset < PAK_HEADER.size or length % PAK_MEMBER.size
                or (not intro and (length == 0 or length // PAK_MEMBER.size > 1 << 20))
                or offset + length > size):
            raise invalid("неверный каталог PACK")
        stream.seek(offset)
        for _ in range(length // PAK_MEMBER.size):
            entry = stream.read(PAK_MEMBER.size)
            if len(entry) != PAK_MEMBER.size:
                raise invalid("усечённый каталог PACK")
            raw, start, count = PAK_MEMBER.unpack(entry)
            name = raw.split(b"\0", 1)[0].decode("utf-8", errors="surrogateescape")
            end = start + count
            if intro:
                spans_directory = start < offset + length and end > offset
                if (b"\0" not in raw or end > size or
                        (count and (start < PAK_HEADER.size or spans_directory))):
                    raise invalid(f"неверные границы или имя записи интро {name!r}")
            elif not fs_name(name) or end > size or start > 0x7fffffff or count > 0x7fffffff:
                raise invalid(f"неверные границы члена {name!r}")
            yield Target(name, f"{pack.source}!{name}", pack.file, (start, count))


def layer(targets):
    index = defaultdict(list)
    for target in targets:
        index[lower(fs_name(target.name))].append(target)
    for names in index.values():
        if len(names) > 1:
            raise ValueError("неоднозначный путь: " + ", ".join(t.source for t in names))
    return {name: targets[0] for name, targets in index.items()}


def pack_order(pack):
    name = lower(pack.name)
    numbered = re.match(r"pak(\d*)", name)
    return (0, int(numbered[1] or "0"), name) if numbered else (1, 0, name)


class ResourceIndex:
    def __init__(self, resources, stock, intro=None):
        loose = defaultdict(list)
        archives = defaultdict(list)
        for destination, path, source in resources:
            game, separator, name = destination.partition("/")
            if not separator or game == "licenses":
                continue
            target = Target(name, source, path)
            loose[game].append(target)
            if "/" not in name and lower(name).endswith(".pak"):
                archives[game].append(target)
        if stock:
            if any(lower(t.name) == "pak0.pak" for t in archives["baseq2"]):
                raise ValueError("две копии штатного baseq2/pak0.pak")
            archives["baseq2"].append(Target("pak0.pak", "stock:baseq2/pak0.pak", stock))
        self.games = {}
        for game, targets in loose.items():
            packs = sorted(archives[game], key=pack_order, reverse=True)
            self.games[game] = [layer(pack_members(pack)) for pack in packs] + [layer(targets)]
        self.intro_ref = intro
        self.intro_archive, self.intro_near = self.find(intro.operand, real_only=True) if intro else (None, None)
        self.intro = tuple(pack_members(self.intro_archive, intro=True)) if self.intro_archive else ()

    def search(self, game):
        if game != "baseq2":
            yield from self.games[game]
        yield from self.games["baseq2"]

    def find(self, path, game="baseq2", *, real_only=False):
        """Цель и ближайший несовпавший loose-путь по порядку FS."""
        path = fs_name(path)
        length = len(path.encode("utf-8", "surrogateescape"))
        if not 0 < length < MAX_OSPATH:
            return None, None
        folded = lower(path)
        near = None
        for entries in self.search(game):
            target = entries.get(folded)
            if not target:
                continue
            if target.member is not None:
                if not real_only and length < MAX_QPATH:
                    return target, near
            elif all(" " <= char <= "~" for char in path) and target.name in (path, folded):
                return target, near
            elif near is None:
                near = target
        return None, near

    def scripts(self, game):
        seen = set()
        for entries in self.search(game):
            for target in entries.values():
                name = fs_name(target.name)
                if target.source in seen or not lower(name).endswith((".menu2", ".cfg")):
                    continue
                selected, _ = self.find(name, game)
                if selected != target:
                    continue
                seen.add(target.source)
                # Stock PAK contains legacy developer configs with their own inputs.
                if target.source.startswith("stock:") and name != "default.cfg":
                    continue
                yield target


def resources_from_layout(repo, resources):
    layout = json.loads((repo / "tools/runtime_layout.json").read_text(encoding="utf-8"))
    seen = set()
    missing = []
    for row in layout["files"]:
        dest = row["dist"]
        if row["from"] != "repo" or lower(dest).endswith((".exe", ".dll")):
            continue
        for name in (dest, row["path"]):
            if not name or name != fs_name(name) or "\\" in name:
                raise ValueError(f"неверное имя раскладки {name!r}")
        if lower(dest) in seen:
            raise ValueError(f"неоднозначное назначение раскладки: {dest}")
        seen.add(lower(dest))
        original = repo / row["path"]
        actual = resources / dest if resources else original
        if not actual.is_file():
            missing.append(dest if resources else row["path"])
            continue
        if resources and original.is_file() and lower(dest).endswith((".cfg", ".menu2")):
            yield dest, original, row["path"]
        else:
            yield dest, actual, dest if resources else row["path"]
    if missing:
        detail = ", ".join(missing[:8])
        raise ValueError(f"отсутствуют обязательные файлы раскладки ({len(missing)}): {detail}")


@dataclass(frozen=True)
class Reference:
    source: str
    line: int
    operand: str
    consumer: str


@dataclass(frozen=True)
class Result:
    reference: Reference
    status: str
    detail: str
    target: str | None = None


def image_names(operand):
    rooted = operand.startswith(("/", "\\"))
    name = fs_name(operand if rooted else "pics/" + operand)
    stem, suffix = posixpath.splitext(name)
    if rooted and not suffix:
        return ()
    default_format = lower(suffix)
    formats = tuple(stem + ext for ext in IMAGE_FORMATS if ext != default_format)
    if default_format in IMAGE_FORMATS[:-1]:
        return (name, *formats)
    if default_format == ".pcx":
        return (*formats, name)
    return formats


def candidates(operand, consumer):
    if consumer == "изображение":
        return image_names(operand)
    if consumer in {"звук", "play"}:
        if operand.startswith("*"):
            return ()
        name = operand[1:] if operand.startswith("#") else "sound/" + operand
        if consumer == "play" and not PurePosixPath(fs_name(operand)).suffix:
            name += ".wav"
    elif consumer == "карта":
        part = operand.lstrip("!*").partition("$")[0]
        if not part:
            return ()
        extension = lower(PurePosixPath(part).suffix)
        if extension == ".cin":
            return tuple(fs_name("video/" + part[:-4] + ext) for ext in CINEMATIC_FORMATS)
        prefix = {".pcx": "pics", ".dm2": "demos"}.get(extension)
        name = f"{prefix}/{part}" if prefix else f"maps/{part}.bsp"
    else:
        name = operand
    name = fs_name(name)
    if consumer == "exec" and not lower(name).endswith(".cfg"):
        return (name, name + ".cfg")
    return (name,)


def avfx_sidecar(index, family, preset, source, reference):
    line, mod, mapname, checksum, generation = reference
    if family == "q2sv":
        directory, extension = "surface_volumes/", ".q2sv"
        preset = lower(preset)
    else:
        directory, extension = "surface_drawing/preset/", ".q2draw"
    name = (f"q2pro-x/avfx/{directory}shipped/{preset}/{mod}/{mapname}/"
            f"{checksum:08x}-{generation}{extension}")
    target, near = index.find(name, real_only=True)
    if target:
        return None
    detail = f"{source}:{line}: {name!r}: FS_TYPE_REAL в baseq2 не находит файл"
    if near:
        detail += f", на диске {near.name!r}"
    return ("регистр" if near else "отказ", detail, near.source if near else None)


def avfx_directives(target, text):
    manifests = {}
    references = defaultdict(list)
    for number, line in enumerate(text.splitlines(), 1):
        if not line.startswith("// "):
            continue
        directive, space, payload = line[3:].partition(" ")
        if not space or directive not in {"q2sv", "q2dr", "q2sv-set", "q2dr-set"}:
            continue
        *fields, digest = payload.split() or [""]
        error = f"{target.source}:{number}: не удалось разобрать директиву {directive}"
        if not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ValueError(error)
        if directive.endswith("-set"):
            if len(fields) != 2 or fields[0] != "1" or not re.fullmatch(r"[0-9]{1,10}", fields[1]):
                raise ValueError(error)
            manifests[directive[:4]] = int(fields[1])
        else:
            if (len(fields) != 4 or not re.fullmatch(r"[0-9a-fA-F]{1,8}", fields[2])
                    or not re.fullmatch(r"[0-9]{1,10}", fields[3])):
                raise ValueError(error)
            mod, mapname, checksum, generation = fields
            if (not 0 < int(generation) <= 0xffffffff
                    or any(len(part.encode("utf-8")) > 31 or re.search(r"[/\\:]", part)
                           for part in (mod, mapname))):
                raise ValueError(error)
            references[directive].append((number, mod, mapname, int(checksum, 16), int(generation)))
    return manifests, references


def check_exec(index, ref, requested, selected, target):
    content = target.read()
    if b"\0" in content:
        return Result(ref, "отказ", "exec отвергает двоичный файл", target.source)
    if not lower(selected).startswith(AVFX):
        return None

    text = content.decode("utf-8", errors="replace")
    manifests, references = avfx_directives(target, text)
    hook = requested.startswith(AVFX) and requested == selected
    sample = lower(selected) == AVFX_SURFACES
    preset = PurePosixPath(selected).stem
    details = ["cfg=да"]
    missing = []
    lost_directives = False
    for family in ("q2sv", "q2dr"):
        sidecars = references.get(family, ())
        sample_reference = any((mod, mapname) == ("baseq2", "q2dm1") for _, mod, mapname, _, _ in sidecars)
        present = family in manifests and (not sample or (manifests[family] > 0 and sample_reference))
        delivered = hook and family in manifests and (not sample or sample_reference)
        lost_directives |= (present or sample) and not (hook and present)
        details.append(f"директивы {family}={'да' if delivered else 'нет'}")
        if sample or sidecars:
            available = bool(sidecars) and (not sample or sample_reference)
            for reference in sidecars:
                problem = avfx_sidecar(index, family, preset, target.source, reference)
                if problem:
                    available = False
                    missing.append(problem)
            details.append(f"файл {family}={'да' if available else 'нет'}")
    detail = ", ".join(details)
    if lost_directives:
        wrong_prefix = lower(requested).startswith(AVFX) and not requested.startswith(AVFX)
        status = "регистр" if wrong_prefix else "отказ"
    elif missing:
        status = "регистр" if any(item[0] == "регистр" for item in missing) else "отказ"
    else:
        status = None
    if status:
        if missing:
            detail += "; " + "; ".join(item[1] for item in missing)
        return Result(ref, status, f"частичное применение: {detail}",
                      next((item[2] for item in missing if item[2]), target.source))
    if sample or references:
        forgiven = requested != fs_name(target.name) or "\\" in ref.operand or "//" in ref.operand
        if forgiven:
            detail += f"; FS находит {target.name!r}"
        return Result(ref, "прощается" if forgiven else "точно", detail, target.source)
    return None


def resolve(index, game, ref):
    operand = ref.operand
    if ref.consumer == "карта" and "+" in operand:
        parts = [resolve(index, game, replace(ref, operand=part)) for part in operand.split("+")]
        outcomes = {part.status: part for part in reversed(parts)}
        outcome = next(outcomes[status] for status in ("отказ", "регистр", "внешний", "прощается", "точно")
                       if status in outcomes)
        detail = " → ".join(f"{part.reference.operand!r}: {part.detail}" for part in parts)
        target = outcome.target or next((part.target for part in parts if part.target), None)
        return Result(ref, outcome.status, detail, target)
    if ref.consumer == "weapon":
        return Result(ref, "внешний", "путь зависит от модели игрока")
    if ("$" in operand and (ref.consumer != "карта" or operand.startswith("$"))) or (
            ref.consumer in {"звук", "play"} and operand.startswith("*")):
        return Result(ref, "внешний", "динамическое имя")
    name = fs_name(operand)
    names = candidates(operand, ref.consumer)
    target = near = None
    selected = None
    limit = MAX_OSPATH if ref.consumer == "меню" else MAX_QPATH
    for path in names:
        if len(path.encode("utf-8")) >= limit:
            continue
        cinematic = ref.consumer == "карта" and path.startswith("video/")
        match, closest = index.find(path, game, real_only=cinematic)
        near = near or closest
        if match:
            target, selected = match, path
            break
    if target is None:
        if near:
            return Result(ref, "регистр", f"Linux не находит {name!r}; на диске {near.name!r}", near.source)
        for track in index.intro:
            if lower(fs_name(track.name)) == lower(name):
                return Result(ref, "отказ", "виден только загрузчику интро", track.source)
        if (ref.consumer == "карта" and ref.source == "stock:baseq2/pak0.pak!default.cfg"
                and name in {"idlog.cin", "*ntro.cin"}):
            return Result(ref, "внешний", "ролик из штатного конфига отсутствует в предъявленной раскладке")
        return Result(ref, "отказ", f"файл отсутствует ({', '.join(names) or name})")

    if ref.consumer == "exec":
        problem = check_exec(index, ref, name, selected, target)
        if problem:
            return problem
    wrong_case = fs_name(target.name) != selected
    if wrong_case or "\\" in operand or "//" in operand:
        reason = "PACK прощает регистр" if wrong_case and target.member is not None else "FS находит путь"
        return Result(ref, "прощается", f"{reason}: {selected!r} → {target.name!r}", target.source)
    return Result(ref, "точно", selected, target.source)


# shortcut: известные команды поставки, при новом потребителе добавить его синтаксис.
COMMENT = r'//[^\n]*|/\*[\s\S]*?\*/'
TOKEN = re.compile(r'\\\r?\n|"(?:\\[\\"\r\n]|[^"\r\n])*"|' + COMMENT + r'|[^\s;"]+|[;\n]')
WITH_VALUE = {
    "--status", "--status-ru", "--name-ru", "--altstatus", "--altstatus-ru",
    "--show-if", "--color", "--altname", "-s", "-R", "-N", "-S", "-T", "-V", "-C",
}
COLORS = {"black", "red", "green", "yellow", "blue", "cyan", "magenta", "white", "alt", "none"}
COMMANDS = {"exec": "exec", "play": "play", "map": "карта", "gamemap": "карта", "demomap": "карта"}


def tokens(text, first_line=1):
    line = logical_line = first_line
    for match in TOKEN.finditer(text):
        token = match[0]
        if token in ("\\\n", "\\\r\n"):
            line += 1
            continue
        comment = token.startswith(("//", "/*"))
        if token != "\n" and not comment:
            yield logical_line, line, token
        line += token.count("\n")
        if token == "\n" or (comment and "\n" in token):
            logical_line = line


def value(token):
    return token[1:-1] if token.startswith('"') and token.endswith('"') else token


def groups(parts, separator):
    group = []
    for part in parts:
        if part[1] == separator:
            if group:
                yield group
            group = []
        else:
            group.append(part)
    if group:
        yield group


def command_refs(parts):
    for group in groups(parts, ";"):
        if len(group) == 1 and group[0][1].startswith('"'):
            line, quoted = group[0]
            group = [(number, token) for _, number, token in tokens(value(quoted), line)]
            if any(token == ";" for _, token in group):
                yield from command_refs(group)
                continue
        if not group:
            continue
        (_, cmd), *args = group
        cmd = lower(value(cmd))
        consumer = COMMANDS.get(cmd)
        if consumer:
            for number, operand in args if consumer == "play" else args[:1]:
                if operand:
                    yield number, value(operand), consumer
        elif cmd in {"alias", "bind"} and len(args) > 1:
            yield from command_refs(args[1:])


def menu_refs(parts):
    (_, cmd), *args = parts
    cmd = value(cmd)
    if not args:
        return
    number, first = args[0]
    if cmd == "include":
        yield number, value(first), "меню"
    elif cmd == "weapon":
        yield number, value(first), "weapon"
    elif cmd in {"cursor", "banner", "plaque", "font", "background"}:
        for number, arg in args[:2 if cmd == "plaque" else 1]:
            operand = value(arg)
            if cmd == "background" and (operand in COLORS or re.fullmatch(r"0*[0-9]", operand)
                                        or re.fullmatch(r"#(?:[\da-fA-F]{3,4}|[\da-fA-F]{6}|[\da-fA-F]{8})", operand)):
                continue
            if operand:
                yield number, operand, "изображение"
    elif cmd in {"action", "bitmap", "bind"}:
        cursor = 0
        alt = None
        while cursor < len(args) and args[cursor][1].startswith("-"):
            option_line, option = args[cursor]
            cursor += 1
            if option == "--":
                break
            name, equals, argument = option.partition("=") if option.startswith("--") else (option, "", "")
            if name in WITH_VALUE:
                if not equals:
                    if cursor == len(args):
                        return
                    option_line, argument = args[cursor]
                    argument = value(argument)
                    cursor += 1
                if cmd == "bitmap" and name in {"--altname", "-N"}:
                    alt = option_line, argument
        if cmd == "bitmap" and cursor < len(args):
            number, operand = args[cursor]
            operand = value(operand)
            yield number, operand, "изображение"
            alt_line, altname = alt if alt else (number, operand + "_sel")
            if altname:
                yield alt_line, altname, "изображение"
        yield from command_refs(args[cursor + 1:])


def script_refs(target):
    menu = lower(target.name).endswith(".menu2")
    text = target.read().decode("utf-8", errors="replace")
    for _, line in groupby(tokens(text), key=lambda item: item[0]):
        parts = [(number, token) for _, number, token in line]
        for number, operand, consumer in (menu_refs(parts) if menu else command_refs(parts)):
            yield Reference(target.source, number, operand, consumer)


def source_matches(repo, source, pattern, *, text=None, description="проверяемого семейства"):
    if text is None:
        text = (repo / source).read_text(encoding="utf-8", errors="replace")
    matches = list(re.finditer(pattern, text, re.M))
    if not matches:
        raise ValueError(f"{source}: не найдены исходные данные {description}")
    return text, matches


def macro_definition(repo, source, name, *, text=None):
    pattern = rf"^[ \t]*#[ \t]*define[ \t]+{name}\b([^\n]*)"
    text, macros = source_matches(repo, source, pattern, text=text, description=f"для макроса {name}")
    macro = macros[-1]
    line = text.count("\n", 0, macro.start()) + 1
    if len(macros) != 1:
        raise ValueError(f"{source}:{line}: ожидается одно определение {name}")
    return line, macro[1].strip()


def path_literal(repo, source, name, *, text=None):
    line, definition = macro_definition(repo, source, name, text=text)
    path = re.fullmatch(r'"([^"\\]+)"', definition)
    if not path:
        raise ValueError(f"{source}:{line}: ожидается один строковый литерал для {name}")
    return line, path[1]


def weather_sound_pattern(repo):
    source = "src/client/sound/main.c"
    text = (repo / source).read_text(encoding="utf-8", errors="replace")
    literal = r'"(?:\\.|[^"\\\n])*"' + r"|'(?:\\.|[^'\\\n])*'"
    text = re.sub(literal + "|" + COMMENT,
                  lambda match: re.sub(r"[^\n]", " ", match[0]) if match[0].startswith("/") else match[0], text)
    function = re.search(r"^[ \t]*void\s+S_MenuWeatherLoop\s*\([^()]*\)\s*\{", text, re.M)
    if not function:
        raise ValueError(f"{source}:1: не найдена функция S_MenuWeatherLoop")
    calls = []
    depth = 1
    body_tokens = re.compile(literal + r"|[{}]|\bS_RegisterSound\s*(?=\()")
    for token in body_tokens.finditer(text, function.end()):
        if token[0] == "{":
            depth += 1
        elif token[0] == "}":
            depth -= 1
            if depth == 0:
                break
        elif token[0].startswith("S_RegisterSound"):
            calls.append(token.start())
    position = calls[-1] if calls else function.start()
    line = text.count("\n", 0, position) + 1
    pattern = re.compile(r'S_RegisterSound\s*\(\s*va\s*\(\s*"([^"\\\n]*)"\s*,\s*bed\s*\)\s*\)')
    call = pattern.match(text, position) if depth == 0 and len(calls) == 1 else None
    if not call or not re.fullmatch(r"[^%]*%s[^%]*", call[1]):
        raise ValueError(f"{source}:{line}: ожидается один вызов S_RegisterSound(va(..., bed)) с одним %s")
    return call[1]


def families(repo):
    _, directory = path_literal(repo, "inc/common/common.h", "COM_Q2PROX_DIR")
    menus = "src/client/ui/script.c"
    text = (repo / menus).read_text(encoding="utf-8", errors="replace")
    for macro in ("Q2PROX_MENU2_PATH", "Q2PROX_MENU2_MP_PATH"):
        line, path = macro_definition(repo, menus, macro, text=text)
        definition = re.fullmatch(r'COM_Q2PROX_DIR "/" (Q2PROX_MENU2(?:_MP)?_NAME)', path)
        if not definition:
            raise ValueError(f"{menus}:{line}: неизвестное выражение для {macro}: {path}")
        line, name = path_literal(repo, menus, definition[1], text=text)
        yield Reference(menus, line, f"{directory}/{name}", "меню")
    pattern = weather_sound_pattern(repo)
    scenes = "src/client/ui/menu_weather.c"
    text, (table,) = source_matches(repo, scenes, r'scenes\[SKY_COUNT\] = \{([\s\S]+?)^\};')
    body = table[1]
    elements = list(re.finditer(r"\}\s*(?:,|\Z)", body))
    bed_pattern = re.compile(r'\[\s*SKY_\w+\s*\]\s*=\s*\{\s*"[^"]*"\s*,\s*"([^"]*)"'
                             r'\s*(?:,\s*\d+\s*(?:,\s*\{\s*\d+(?:\s*,\s*\d+){2}\s*\}\s*)?)?\}\s*,?')
    start = 0
    for element in elements:
        entry = body[start:element.end()]
        line = text.count("\n", 0, table.start(1) + start + len(entry) - len(entry.lstrip())) + 1
        bed = bed_pattern.fullmatch(entry.strip())
        if not bed:
            raise ValueError(f"{scenes}:{line}: не удалось разобрать инициализатор bed: {entry.strip()!r}")
        if bed[1]:
            yield Reference(scenes, line, pattern.replace("%s", bed[1]), "звук")
        start = element.end()
    if not elements or body[start:].strip():
        tail = body[start:]
        line = text.count("\n", 0, table.start(1) + start + len(tail) - len(tail.lstrip())) + 1
        raise ValueError(f"{scenes}:{line}: не удалось разобрать остаток таблицы сцен")


def intro_reference(repo):
    line, path = path_literal(repo, INTRO_HEADER, "Q2PROX_STARTUP_INTRO_PAK_REL")
    return Reference(INTRO_HEADER, line, path, "загрузчик интро")


def intro_results(index):
    ref = index.intro_ref
    archive, near = index.intro_archive, index.intro_near
    if not archive:
        if near:
            yield Result(ref, "регистр", f"Linux не находит {ref.operand!r}; на диске {near.name!r}", near.source)
        else:
            yield Result(ref, "отказ", "архив интро отсутствует в реальном слое baseq2")
        return
    locales = set()
    for number, track in enumerate(index.intro, 1):
        track_ref = Reference(archive.source, number, track.name, "загрузчик интро")
        name = lower(track.name)
        if re.fullmatch(r"music/q2prox_intro/(ru|en)/[^/\\]+\.flac", name):
            if track.member[1] >= 4:
                locales.add(name.split("/")[2])
                yield Result(track_ref, "точно", "только вложенный PACK", track.source)
            else:
                yield Result(track_ref, "отказ", "дорожка короче четырёх байт", track.source)
        elif "\\" in name and re.fullmatch(r"music/q2prox_intro/(ru|en)/[^/]+\.flac", fs_name(name)):
            yield Result(track_ref, "отказ", "загрузчик интро отвергает обратную черту", track.source)
    if locales != {"ru", "en"}:
        yield Result(ref, "отказ", "нет доступных дорожек для обеих локализаций", archive.source)


def audit(repo, index, game):
    for target in index.scripts(game):
        for ref in script_refs(target):
            yield resolve(index, game, ref)
    for ref in families(repo):
        yield resolve(index, game, ref)
    yield from intro_results(index)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resources", type=Path, default=os.environ.get("Q2PROX_RESOURCES"))
    parser.add_argument("--report", type=Path, help="записать полный отчёт JSON")
    args = parser.parse_args()
    stock_path = os.environ.get("Q2PROX_STOCK_PAK0")
    try:
        if not stock_path:
            raise ValueError("нужен Q2PROX_STOCK_PAK0: штатные ресурсы не проверены")
        index = ResourceIndex(resources_from_layout(ROOT, args.resources), Path(stock_path), intro_reference(ROOT))
        results = list(audit(ROOT, index, "baseq2"))
        if args.report:
            args.report.write_text(json.dumps([asdict(r) for r in results], ensure_ascii=True,
                                              indent=2) + "\n", encoding="utf-8")
    except (OSError, ValueError, KeyError) as error:
        print(f"Входы: {error}", file=sys.stderr)
        return 2

    errors = [r for r in results if r.status in {"регистр", "отказ"}]
    for result in results:
        ref = result.reference
        if result.status not in {"регистр", "отказ"} and ref.consumer != "weapon":
            continue
        target = f" [{result.target}]" if result.target else ""
        print(f"{ref.source}:{ref.line}: {ref.operand!r} ({ref.consumer}): {result.detail}{target}")
    forgiven = sum(r.status == "прощается" for r in results)
    print(f"Ссылок: {len(results)}, отказов: {len(errors)}, прощаемых: {forgiven}. "
          f"Полный список: {args.report or '--report FILE'}.")
    return int(bool(errors))


if __name__ == "__main__":
    sys.exit(main())
