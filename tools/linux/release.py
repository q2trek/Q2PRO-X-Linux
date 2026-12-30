#!/usr/bin/env python3
"""Подготовить переносимый выпуск Q2PRO-X для Linux."""
# magick 'src/windows/res/q2pro.ico[2]' PNG32:tools/linux/q2pro-x.png

import argparse
from collections.abc import Mapping
from configparser import ConfigParser
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
from types import MappingProxyType


AUTHOR_BASE = "6a092cfa23564ec7fe992f41552bf107c73f1940"
RESOURCE_TAG = "resources-1.6-hf11"
RESOURCE_BASE = "9d1bc7bf3bac7a060aa449e52cba7ab67da90fa8"
RESOURCE_IDS = ("runtime-resources", "hf9-runtime")
FFMPEG = "ffmpeg-8.1.1"
LIVEKIT = "lk-sdk-linux"
FFMPEG_SOURCE = FFMPEG + ".tar.xz"
MEDIA_MANIFEST = "tools/linux/media-inputs.json"
FFMPEG_LINK_NAMES = {
    "libavcodec.so": "libavcodec.so.62",
    "libavformat.so": "libavformat.so.62",
    "libavutil.so": "libavutil.so.60",
    "libswresample.so": "libswresample.so.6",
    "libswscale.so": "libswscale.so.9",
}
FFMPEG_VERSIONS = {
    "libavcodec": ("62.28.101", "Lavc"), "libavformat": ("62.12.101", "Lavf"),
    "libavutil": ("60.26.101", "Lavu"), "libswresample": ("6.3.101", "SwR"),
    "libswscale": ("9.5.101", "SwS"),
}
FFMPEG_CONFIGURE = ("--prefix=/work/build-ffmpeg --enable-shared --disable-static --disable-programs "
                    "--disable-doc --disable-autodetect --disable-avdevice --disable-avfilter")
LIVEKIT_LIBRARIES = ("liblivekit.so", "liblivekit_ffi.so")
MEDIA_LIBRARIES = (*FFMPEG_LINK_NAMES.values(), *LIVEKIT_LIBRARIES)
LIVEKIT_MOUNT = "/src/deps/lk-sdk-linux"
MESON_FFMPEG = b"Message: online music: using portable FFmpeg root /ffmpeg (libavcodec major 62)"
PALETTE_CONSUMER = "tools/q2prox_particle_family_catalog.py"
BASE_IMAGE = "docker.io/library/debian:12"
BUILD_DIR = "build-portable"
BINARIES = ("Q2PRO-X", "q2proded", "gamex86_64.so")
MESON_OPTIONS = (
    "-Dbuildtype=release", "-Dmapgen=false", "-Dsystem-wide=false",
    "-Dx11=disabled", "-Dwayland=disabled", "-Davcodec=enabled", "-Dffmpeg-root=/ffmpeg",
    "-Dotx-local=disabled", "--force-fallback-for=libjpeg", "-Dlibjpeg=enabled",
)
VOICE_OPTIONS = (
    "-Dvoicechat=enabled", f"-Dcpp_link_args=['-Wl,-rpath-link,{LIVEKIT_MOUNT}/lib']",
)
GIT_CONFIG_OVERRIDES = {
    "core.attributesFile": "/dev/null",
    "core.autocrlf": "false",
    "core.bigFileThreshold": "512m",
    "core.eol": "native",
    "diff.orderFile": "/dev/null",
    "diff.renameLimit": "1000",
    "diff.renames": "true",
    "i18n.logOutputEncoding": "UTF-8",
    "log.follow": "false",
    "log.showSignature": "false",
    "tar.umask": "0022",
}
GIT_ISOLATION = {
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_COUNT": str(len(GIT_CONFIG_OVERRIDES)),
}
for index, (key, value) in enumerate(GIT_CONFIG_OVERRIDES.items()):
    GIT_ISOLATION[f"GIT_CONFIG_KEY_{index}"] = key
    GIT_ISOLATION[f"GIT_CONFIG_VALUE_{index}"] = value


class ReleaseError(Exception):
    pass


def options(argv=None):
    def revision_number(raw):
        number = int(raw)
        if number < 1:
            raise argparse.ArgumentTypeError("номер повторного выпуска должен быть положительным")
        return number

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pak0", type=Path, required=True, metavar="PATH",
                        help="pak0.pak из своей копии Quake II")
    parser.add_argument("--revision", type=revision_number, metavar="N",
                        help="номер повторного выпуска (N ≥ 1)")
    parser.add_argument("--checks-only", action="store_true",
                        help="собрать и выполнить проверки проекта без публикации")
    parser.add_argument("--ffmpeg-root", type=Path, required=True, metavar="PATH",
                        help=f"каталог установки FFmpeg 8.1.1, рядом нужен {FFMPEG_SOURCE}")
    voice = parser.add_mutually_exclusive_group(required=True)
    voice.add_argument("--livekit-sdk", type=Path, metavar="PATH", help="готовый Linux SDK LiveKit")
    voice.add_argument("--without-voice", action="store_true", help="собрать без голосового чата и SDK LiveKit")
    return parser.parse_args(argv)


@contextmanager
def release_lock(work_root):
    work_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(work_root / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReleaseError("Другой процесс уже выполняет выпуск") from None
        yield fd
    finally:
        os.close(fd)


def read_pak_entries(pak, size):
    header = pak.read(12)
    if len(header) != 12:
        raise ReleaseError("неполный заголовок PACK")
    magic, directory, directory_length = struct.unpack("<4sii", header)
    if magic != b"PACK":
        raise ReleaseError("неверная сигнатура PACK")
    if (min(directory, directory_length) < 0 or directory + directory_length > size
            or directory_length % 64):
        raise ReleaseError("неверные границы или длина каталога PAK")

    pak.seek(directory)
    entries = {}
    for _ in range(directory_length // 64):
        record = pak.read(64)
        if len(record) != 64:
            raise ReleaseError("неполная запись каталога PAK")
        name, position, length = struct.unpack("<56sii", record)
        name = name.split(b"\0", 1)[0].decode("latin-1").replace("\\", "/").lower()
        if name == "pics/colormap.pcx":
            entries.setdefault(name, (position, length))
        elif name == "maps/base1.bsp":
            # pack_calc_hashes inserts new entries at the head of the lookup chain.
            entries[name] = (position, length)
    return entries


def pak_entry(entries, name, size, minimum):
    if name not in entries:
        raise ReleaseError(f"нет {name}")
    position, length = entries[name]
    if min(position, length) < 0 or position + length > size:
        raise ReleaseError(f"{name}: запись за границами PAK")
    if length < minimum:
        raise ReleaseError(f"{name}: запись слишком короткая")
    return position + length


def validate_pak(path, palette_prefix, checks_only):
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_file():
            raise ReleaseError("нужен обычный файл")
        with resolved.open("rb") as pak:
            size = os.fstat(pak.fileno()).st_size
            entries = read_pak_entries(pak, size)
            end = pak_entry(entries, "pics/colormap.pcx", size, 769)
            pak.seek(end - 769)
            tail = pak.read(769)
            if len(tail) != 769 or tail[0] != 0x0C:
                raise ReleaseError("pics/colormap.pcx: неверный маркер палитры")
            if not hashlib.sha256(tail[1:]).hexdigest().startswith(palette_prefix):
                raise ReleaseError("pics/colormap.pcx: неверный SHA-256 палитры")
            if not checks_only:
                pak_entry(entries, "maps/base1.bsp", size, 1)
    except (OSError, RuntimeError, ReleaseError) as error:
        raise ReleaseError(f"--pak0 {path}: {error}") from None
    return resolved


@dataclass(frozen=True)
class Git:
    env: Mapping[str, str]

    def run(self, repo, *args, check=True, stdout=subprocess.PIPE, identity=None):
        command = ["git", "-C", repo]
        for key, value in GIT_CONFIG_OVERRIDES.items():
            command.extend(("-c", f"{key}={value}"))
        command.extend(args)
        return subprocess.run(command, env={**self.env, **(identity or {})},
                              stdout=stdout, stderr=subprocess.PIPE, check=check)

    def text(self, repo, *args):
        return os.fsdecode(self.run(repo, *args).stdout).rstrip("\n")


def git_context(repo):
    try:
        login = pwd.getpwuid(os.getuid()).pw_name
    except KeyError:
        raise ReleaseError("Неизвестный UID пользователя выпуска") from None
    home = Path.home().resolve()
    names = subprocess.check_output(["git", "rev-parse", "--local-env-vars"],
                                    cwd=repo, text=True).splitlines()
    env = {key: value for key, value in os.environ.items()
           if key not in names and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
    email = subprocess.run(["git", "-C", repo, "config", "--get", "user.email"],
                           env=env, capture_output=True)
    if email.returncode not in (0, 1):
        raise ReleaseError("Не удалось прочитать Git user.email")
    private = (os.fsencode(home), os.fsencode(login), email.stdout.rstrip(b"\n"))
    env.update(GIT_ISOLATION, GH_HOST="github.com")
    return Git(MappingProxyType(env)), tuple(filter(None, private))


def require_clean_repo(git, repo):
    for name in ("info/attributes", "info/grafts"):
        path = repo / git.text(repo, "rev-parse", "--git-path", name)
        if path.exists() and path.stat().st_size:
            raise ReleaseError(f"Git {name} непуст")
    if git.text(repo, "rev-parse", "--is-shallow-repository") != "false":
        raise ReleaseError("Нужен полный клон Git (обнаружен shallow)")
    if git.text(repo, "--no-optional-locks", "status", "--porcelain", "--untracked-files=no"):
        raise ReleaseError("В Git есть незакоммиченные изменения отслеживаемых файлов")


def checked_base(git, repo, sha, author_base):
    tag = f"refs/tags/{RESOURCE_TAG}^{{commit}}"
    resolved = git.run(repo, "rev-parse", "--verify", tag, check=False)
    if resolved.returncode:
        raise ReleaseError(f"Нужен Git-тег {tag}")
    if resolved.stdout.strip() != RESOURCE_BASE.encode():
        raise ReleaseError(f"RESOURCE_BASE не совпадает с коммитом {tag}")
    if git.run(repo, "merge-base", "--is-ancestor", RESOURCE_BASE, author_base, check=False).returncode:
        raise ReleaseError("RESOURCE_BASE не является предком AUTHOR_BASE")
    if git.run(repo, "merge-base", "--is-ancestor", author_base, sha, check=False).returncode:
        raise ReleaseError(f"AUTHOR_BASE не является предком {sha}")

    def brand(commit):
        meson = git.text(repo, "show", f"{commit}:meson.build")
        match = re.search(r"^config\.set_quoted\('BRAND_VERSION',\s*'([^']+)'",
                          meson, re.MULTILINE)
        if not match:
            raise ReleaseError(f"{commit}: BRAND_VERSION отсутствует в meson.build")
        return match[1]

    current = brand(sha)
    if brand(author_base) != current:
        raise ReleaseError("BRAND_VERSION выпуска отличается от базы автора")
    return current.rstrip(", ")


def require_archive_add_file(git, repo, sha, work):
    with tempfile.TemporaryDirectory(dir=work) as probe_dir:
        probe = Path(probe_dir) / "probe"
        probe.write_bytes(b"q2prox")
        result = git.run(repo, "archive", "--format=tar", "--prefix=probe/",
                         f"--add-file={probe}", sha, "meson.build", check=False)
    if result.returncode == 0:
        try:
            with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
                member = archive.extractfile("probe/probe")
                if member is not None and member.read() == b"q2prox":
                    return
        except (KeyError, tarfile.TarError):
            pass
    raise ReleaseError("Git archive --add-file: проба не дала ожидаемый член probe/probe")


def require_resource_access(manifest, env):
    release = manifest["release"]
    repo = release["repository"]
    for item in manifest["items"]:
        if item["id"] not in RESOURCE_IDS:
            continue
        tag = item.get("tag", release["tag"])
        result = subprocess.run(
            ["gh", "api", f"repos/{repo}/releases/tags/{tag}", "--jq", ".assets[].name"],
            capture_output=True, text=True, timeout=60, env=env,
        )
        if result.returncode:
            raise ReleaseError(f"gh: нужен доступ на чтение к {repo} (релиз {tag})")
        if item["asset"] not in result.stdout.splitlines():
            raise ReleaseError(f"{repo}, релиз {tag}: нет ресурса {item['asset']}")


@dataclass(frozen=True)
class MediaInputs:
    root: Path
    hashes: dict

    @property
    def voice(self):
        return LIVEKIT in self.hashes

    def files(self):
        for sdk in (FFMPEG, LIVEKIT):
            for name, digest in self.hashes.get(sdk, {}).items():
                yield f"{sdk}/{name}", digest


def copy_checked(root, name, target, digest, *, hint=""):
    require_relative_name(name)
    try:
        root = root.resolve()
        source = (root / name).resolve()
        if not source.is_relative_to(root):
            raise ReleaseError(f"{name}: ссылка выходит за пределы корня")
        if not source.is_file():
            raise ReleaseError(f"{name}: отсутствует{hint}")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if file_hash(target) != digest:
            raise ReleaseError(f"{name}: неверный SHA-256")
    except OSError as error:
        raise ReleaseError(f"{name}: {error.strerror or type(error).__name__}") from None


def prepare_media(repo, work, git, sha, args):
    hashes = json.loads(git.text(repo, "show", f"{sha}:{MEDIA_MANIFEST}"))
    prepared = work / "media"
    roots = {FFMPEG: args.ffmpeg_root}
    if args.without_voice:
        hashes.pop(LIVEKIT, None)
    else:
        roots[LIVEKIT] = args.livekit_sdk
    for sdk, root in roots.items():
        for name, digest in hashes[sdk].items():
            copy_checked(root, name, prepared / sdk / name, digest)
    copy_checked(args.ffmpeg_root.absolute().parent, FFMPEG_SOURCE, prepared / FFMPEG_SOURCE,
                 hashes[FFMPEG_SOURCE], hint=" (подготовка архива описана в docs/porting/LINUX.md §3)")
    return MediaInputs(prepared, hashes)


@dataclass(frozen=True)
class Attempt:
    repo: Path
    work: Path
    git: Git
    sha: str
    pak0: Path
    private: tuple[bytes, ...]
    brand: str
    revision: int | None
    checks_only: bool
    media: MediaInputs | None = None

    @property
    def src(self):
        return self.work / "src"


def pin_release(repo, work, args):
    for tool in ("git", "podman", "gh"):
        if shutil.which(tool) is None:
            raise ReleaseError(f"Не найден инструмент {tool}")
    git, private = git_context(repo)
    require_clean_repo(git, repo)
    sha = git.text(repo, "rev-parse", "--verify", "HEAD^{commit}")
    brand = checked_base(git, repo, sha, AUTHOR_BASE)
    require_archive_add_file(git, repo, sha, work)

    consumer = git.text(repo, "show", f"{sha}:{PALETTE_CONSUMER}")
    prefix = re.search(r'^PALETTE_SHA256_PREFIX\s*=\s*"([0-9a-f]{1,64})"\s*$',
                       consumer, re.MULTILINE)
    if not prefix:
        raise ReleaseError(f"{PALETTE_CONSUMER}: нет PALETTE_SHA256_PREFIX")
    pak0 = validate_pak(args.pak0, prefix[1], args.checks_only)
    manifest = json.loads(git.text(repo, "show", f"{sha}:DEPENDENCIES.json"))
    media = prepare_media(repo, work, git, sha, args)
    resources = [row for row in manifest["items"] if row["id"] in RESOURCE_IDS]
    cached = [(repo / ".deps-cache" / row["asset"], row["sha256"]) for row in resources]
    for path, digest in cached:
        if path.exists() and file_hash(path) != digest:
            raise ReleaseError(f"{path.name}: неверный SHA-256 файла из кэша")
    if not all(path.is_file() for path, _ in cached):
        require_resource_access(manifest, git.env)
    return Attempt(repo, work, git, sha, pak0, private, brand, args.revision, args.checks_only, media)


def version_from_commit(git, repo, sha):
    if git.text(repo, "ls-tree", "--name-only", sha, "--", "VERSION") == "VERSION":
        return git.run(repo, "show", f"{sha}:VERSION").stdout
    count = git.text(repo, "rev-list", "--count", sha)
    return f"r{count}~{sha[:7]}\n".encode()


def unpack_source(archive, destination):
    for member in archive:
        relative = Path(member.name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ReleaseError(f"Недопустимый путь в Git-экспорте: {member.name}")
        target = destination / relative
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
        elif member.isreg():
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(member.mode & 0o777)
            os.utime(target, (member.mtime, member.mtime))
        else:
            raise ReleaseError(f"Неподдерживаемый тип члена Git-экспорта: {member.name}")


def export_source(attempt):
    git, repo, sha = attempt.git, attempt.repo, attempt.sha
    attempt.src.mkdir()
    with tempfile.TemporaryFile(dir=attempt.work) as export:
        git.run(repo, "archive", "--format=tar", sha, stdout=export)
        export.seek(0)
        with tarfile.open(fileobj=export, mode="r:") as archive:
            unpack_source(archive, attempt.src)
    version = version_from_commit(git, repo, sha)
    (attempt.src / "VERSION").write_bytes(version)
    return version


def note(log, message):
    print(message, flush=True)
    print(message, file=log, flush=True)


def run_logged(log, command, *, cwd, capture=False, **kwargs):
    timeout = kwargs.pop("timeout", None)

    def run(stdout, stderr):
        with subprocess.Popen(command, cwd=cwd, stdout=stdout, stderr=stderr, **kwargs) as process:
            try:
                return process.wait(timeout=timeout)
            except KeyboardInterrupt:
                process.terminate()
                try:
                    process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise

    print(f"$ {Path(command[0]).name} {command[1]}", file=log, flush=True)
    output = diagnostics = None
    if capture:
        with (tempfile.TemporaryFile(dir=cwd) as stdout,
              tempfile.TemporaryFile(dir=cwd) as stderr):
            try:
                code = run(stdout, stderr)
            finally:
                stdout.seek(0)
                stderr.seek(0)
                output, diagnostics = stdout.read(), stderr.read()
                log.flush()
                log.buffer.write(output)
                log.buffer.write(diagnostics)
                log.buffer.flush()
    else:
        code = run(log, subprocess.STDOUT)
    print(f"Код: {code}", file=log, flush=True)
    return subprocess.CompletedProcess(command, code, output, diagnostics)


def require_resources(result, manifest):
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    for resource in RESOURCE_IDS:
        if f"ok {resource}" not in lines:
            raise ReleaseError(f"Загрузчик не подтвердил ресурс {resource}")
    if result.returncode == 0 and "MODIFIED OR MISSING:" not in lines:
        if re.fullmatch(r"OK: [0-9]+ unpacked dependency files match their pinned hashes", lines[-1]):
            return
        raise ReleaseError("Загрузчик завершился с кодом 0 без итоговой сверки хешей")
    if result.returncode != 1 or lines.count("MODIFIED OR MISSING:") != 1:
        raise ReleaseError(f"Неожиданный итог загрузчика ресурсов (код {result.returncode})")
    allowed = {path for item in manifest["items"] if item["id"] not in RESOURCE_IDS
               for path in item.get("verify", {})}
    missing = lines[lines.index("MODIFIED OR MISSING:") + 1:]
    if not missing:
        raise ReleaseError("Загрузчик не перечислил отсутствующие ресурсы")
    for line in missing:
        if not line.startswith("  ") or line[2:] not in allowed:
            raise ReleaseError(f"Изменён или отсутствует ресурс: {line.strip()}")


def fetch_resources(attempt, fd, log):
    command = [sys.executable, "-B", "tools/fetch_dependencies.py",
               "--only", *RESOURCE_IDS, "--cache", attempt.repo / ".deps-cache"]
    result = run_logged(log, command, cwd=attempt.src, env=attempt.git.env,
                        capture=True, pass_fds=(fd,))
    manifest = json.loads((attempt.src / "DEPENDENCIES.json").read_text(encoding="utf-8"))
    require_resources(result, manifest)


def init_check_repo(git, src):
    git.run(src, "init", "--template=")
    top = Path(git.text(src, "rev-parse", "--show-toplevel"))
    directory = Path(git.text(src, "rev-parse", "--absolute-git-dir"))
    if top != src or directory != src / ".git":
        raise ReleaseError("Git не подтвердил изоляцию экспорта, индекс не изменён")
    git.run(src, "add", "-A")
    git.run(src, "commit", "--no-gpg-sign", "-m", "Q2PRO-X Linux release export", identity={
        "GIT_AUTHOR_NAME": "q2prox-release", "GIT_COMMITTER_NAME": "q2prox-release",
        "GIT_AUTHOR_EMAIL": "release@invalid", "GIT_COMMITTER_EMAIL": "release@invalid",
    })


@dataclass(frozen=True)
class Image:
    id: str
    base_digest: str


def build_image(attempt, log):
    def podman(*args, capture=False):
        result = run_logged(log, ["podman", *args], cwd=attempt.src, capture=capture)
        if result.returncode:
            raise ReleaseError(f"podman {args[0]} завершился с кодом {result.returncode}")
        return result.stdout

    podman("pull", "--policy=missing", BASE_IMAGE)
    base_id, digest = podman("image", "inspect", "--format", "{{.Id}} {{.Digest}}",
                              BASE_IMAGE, capture=True).decode().split()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ReleaseError(f"Нет digest базового образа {BASE_IMAGE}")
    iidfile = attempt.work / "image.id"
    podman("build", "--network=host", "--pull=never", "--from", base_id,
           "--iidfile", iidfile, "-f", "tools/linux/Containerfile", "tools/linux")
    image_id = iidfile.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ReleaseError("Podman не записал ID собранного образа")
    note(log, f"База {BASE_IMAGE}: {digest}; образ сборки: {image_id}")
    return Image(image_id, digest)


def bind(source, target, mode):
    source = str(source)
    if "\r" in source or "\n" in source:
        raise ReleaseError(f"Источник монтирования содержит CR или LF: {source!r}")
    source = source.replace('"', '""')
    return f'type=bind,"src={source}",target={target},{mode}'


def media_mounts(media):
    mounts = ("--mount", bind(media.root / FFMPEG, "/ffmpeg", "ro"))
    if media.voice:
        mounts += ("--mount", bind(media.root / LIVEKIT, LIVEKIT_MOUNT, "ro"))
    return mounts


def build_container(src, image, network, *args, read_only=False, run_options=()):
    mode = "ro" if read_only else "rw"
    return ["podman", "run", "--rm", "--init", f"--network={network}",
            *run_options, "--mount", bind(src, "/src", mode), "-w", "/src", image.id, *args]


def require_build_config(config, version_bytes, *, voice=True):
    version = version_bytes.decode().partition("\n")[0].strip()
    lines = config.splitlines()
    for macro, flag in (("USE_JPG", 1), ("USE_AVCODEC", 1), ("USE_VOICECHAT", int(voice)), ("USE_OTX_LOCAL", 0)):
        if f"#define {macro} {flag}" not in lines:
            raise ReleaseError(f"config.h: нет {macro} {flag}")
    if version == "r666~unknown" or f'#define VERSION "{version}"' not in lines:
        raise ReleaseError("config.h: VERSION не совпадает с версией закреплённого коммита")


def compile_tree(src, image, version, brand, log, media, *, offline=False):
    wrap_options = ("--wrap-mode=nodownload",) if offline else ()
    git_env = [f"{key}={value}" for key, value in GIT_ISOLATION.items()]
    network = "none" if offline else "host"
    for link, name in FFMPEG_LINK_NAMES.items():
        (media.root / FFMPEG / "lib" / link).symlink_to(name)
    mounts = media_mounts(media)
    voice_options = VOICE_OPTIONS if media.voice else ("-Dvoicechat=disabled",)
    command = build_container(src, image, network, "env", *git_env, "meson", "setup", BUILD_DIR,
                              *MESON_OPTIONS, *voice_options, *wrap_options, run_options=mounts)
    setup = run_logged(log, command, cwd=src, capture=True)
    if setup.returncode or MESON_FFMPEG not in setup.stdout.splitlines():
        raise ReleaseError("Meson: требуется FFmpeg из /ffmpeg с libavcodec major 62")
    command = build_container(src, image, "none", "env", *git_env,
                              "ninja", "-j6", "-C", BUILD_DIR, run_options=mounts)
    if run_logged(log, command, cwd=src).returncode:
        raise ReleaseError("Не удалось собрать переносимые бинарники")
    build = src / BUILD_DIR
    for name in BINARIES:
        if not (build / name).is_file():
            raise ReleaseError(f"Сборка не создала {name}")
    require_build_config((build / "config.h").read_text(encoding="utf-8"), version, voice=media.voice)
    for path, digest in media.files():
        name = path.split("/", 1)[1]
        if name.startswith("lib/"):
            copy_checked(media.root, path, build / name, digest)
    command = build_container(src, image, "none", "env", "-u", "DISPLAY", "-u",
                              "WAYLAND_DISPLAY", "-u", "WAYLAND_SOCKET",
                              "SDL_AUDIODRIVER=dummy", "ALSOFT_DRIVERS=null",
                              f"{BUILD_DIR}/Q2PRO-X", "--version", "+set", "s_enable", "0", read_only=True)
    result = run_logged(log, command, cwd=src, capture=True)
    if result.returncode or brand.encode() not in result.stderr:
        raise ReleaseError("Q2PRO-X --version: в stderr нет ожидаемого бренда или код ненулевой")
    return build


def require_ffmpeg_probe(result):
    if result.returncode:
        raise ReleaseError(f"Проба FFmpeg: код {result.returncode}")
    lines = result.stdout.decode("utf-8").splitlines()
    for name, (version, ident) in FFMPEG_VERSIONS.items():
        library = FFMPEG_LINK_NAMES[f"{name}.so"]
        rows = [line for line in lines if re.match(rf"^{name} \d", line)]
        if len(rows) != 1 or not rows[0].startswith(f"{name} {version} ({ident}{version}, "):
            raise ReleaseError(f"{name}: проба FFmpeg не подтвердила версию {version}")
        if not rows[0].endswith(", LGPL version 2.1 or later)"):
            raise ReleaseError(f"{name}: проба FFmpeg не подтвердила лицензию LGPL version 2.1 or later")
        for field, value, label in (
            ("path", f"/src/{BUILD_DIR}/lib/{library}", "путь"),
            ("configuration", FFMPEG_CONFIGURE, "configure"),
        ):
            prefix = f"{name} {field}: "
            if [line for line in lines if line.startswith(prefix)] != [prefix + value]:
                raise ReleaseError(f"{name}: проба FFmpeg не подтвердила {label}")


def verify_ffmpeg(src, image, media, log):
    path = f"{BUILD_DIR}/ffmpeg-probe"
    command = build_container(
        src, image, "none", "cc", "tools/linux/ffmpeg/probe.c", "-o", path, "-I/ffmpeg/include",
        "-L/ffmpeg/lib", "-Wl,-rpath,$ORIGIN/lib",
        *(f"-l{name.removeprefix('lib').removesuffix('.so')}" for name in FFMPEG_LINK_NAMES),
        "-ldl", run_options=("--mount", bind(media.root / FFMPEG, "/ffmpeg", "ro")),
    )
    if run_logged(log, command, cwd=src).returncode:
        raise ReleaseError("Не удалось собрать пробу FFmpeg")
    command = build_container(src, image, "none", f"./{path}", read_only=True)
    require_ffmpeg_probe(run_logged(log, command, cwd=src, capture=True))


def glibc_version(name, returncode, output):
    if returncode:
        raise ReleaseError(f"{name}: readelf -VW завершился с кодом {returncode}")
    versions = []
    for section in re.split(rb"(?=^Version )", output, flags=re.MULTILINE):
        if not section.startswith(b"Version needs section "):
            continue
        for requirement in re.findall(rb"\bName: (GLIBC_\S+)", section):
            label = os.fsdecode(requirement)
            if label == "GLIBC_ABI_DT_RELR":
                version = (2, 36)
            elif re.fullmatch(r"GLIBC_[0-9]+(?:\.[0-9]+)+", label):
                version = tuple(map(int, label.removeprefix("GLIBC_").split(".")))
            else:
                raise ReleaseError(f"{name}: неизвестное требование {label}")
            versions.append((version, label))
    if not versions:
        raise ReleaseError(f"{name}: readelf -VW не нашёл требований GLIBC")
    maximum, label = max(versions)
    if maximum > (2, 35):
        if label == "GLIBC_ABI_DT_RELR":
            label += " (glibc 2.36)"
        raise ReleaseError(f"{name}: требуется {label}, предел GLIBC_2.35")
    return label.removeprefix("GLIBC_")


def require_dynamic_elf(name, result, *, voice=True):
    if result.returncode:
        raise ReleaseError(f"{name}: readelf -dW завершился с кодом {result.returncode}")
    tags = {}
    for kind, value in re.findall(rb"\((NEEDED|SONAME|RPATH|RUNPATH)\)[^\n]*\[([^\]]+)\]", result.stdout):
        tags.setdefault(kind.decode(), []).append(os.fsdecode(value))
    for kind in ("NEEDED", "RPATH", "RUNPATH"):
        for value in tags.get(kind, ()):
            if any(path.startswith("/") for path in value.split(":")):
                raise ReleaseError(f"{name}: абсолютный путь в {kind}: {value}")
    needed = set(tags.get("NEEDED", ()))
    if not needed:
        raise ReleaseError(f"{name}: readelf не подтвердил DT_NEEDED")
    if not voice and (unexpected := needed.intersection(LIVEKIT_LIBRARIES)):
        raise ReleaseError(f"{name}: неожиданный DT_NEEDED {', '.join(sorted(unexpected))}")
    library = Path(name).name
    expected_runpath = []
    if name == "Q2PRO-X":
        expected_runpath = ["$ORIGIN/lib"]
        required = set(FFMPEG_LINK_NAMES.values())
        if voice:
            required.add("liblivekit.so")
        missing = required - needed
        if missing:
            raise ReleaseError(f"{name}: нет DT_NEEDED {', '.join(sorted(missing))}")
    elif library in MEDIA_LIBRARIES:
        if library != "liblivekit_ffi.so":
            expected_runpath = ["$ORIGIN"]
        soname = tags.get("SONAME")
        if soname and (library == "liblivekit_ffi.so" or soname != [library]):
            raise ReleaseError(f"{name}: неожиданный SONAME {soname}")
        if library == "liblivekit.so" and "liblivekit_ffi.so" not in needed:
            raise ReleaseError(f"{name}: нет DT_NEEDED liblivekit_ffi.so")
    elif unexpected := needed.intersection(MEDIA_LIBRARIES):
        raise ReleaseError(f"{name}: неожиданный DT_NEEDED {', '.join(sorted(unexpected))}")
    if tags.get("RPATH") or tags.get("RUNPATH", []) != expected_runpath:
        raise ReleaseError(f"{name}: неожиданный DT_RPATH или DT_RUNPATH")


def check_glibc(game, image, log, *, voice=True):
    for name in game_elfs(voice):
        command = build_container(game, image, "none", "env", "LC_ALL=C", "readelf",
                                  "-VW", name, read_only=True)
        result = run_logged(log, command, cwd=game, capture=True)
        version = glibc_version(name, result.returncode, result.stdout)
        note(log, f"{name}: максимум GLIBC_{version}")
        command[command.index("-VW")] = "-dW"
        require_dynamic_elf(name, run_logged(log, command, cwd=game, capture=True), voice=voice)


# --- шаг 7: раскладка ---

@dataclass(frozen=True)
class TarEntry:
    mode: int
    digest: str | None  # None для каталога


@dataclass(frozen=True)
class Game:
    root: str
    mtime: int
    entries: dict[str, TarEntry]


GAME_BINARIES = (*BINARIES[:2], f"baseq2/q2pro-x/{BINARIES[2]}")
GAME_EXECUTABLES = (*GAME_BINARIES, "install-shortcut.sh")
IJG_NOTICE = b"This software is based in part on the work of the Independent JPEG Group."
WRAP_CACHE = Path("subprojects/packagecache")
SIMD_NOTICE_SOURCE = "licenses/hdr-codecs/libjpeg-turbo/simd/jsimdext.inc"
MEDIA_NOTICES = (
    "ffmpeg/BUILD.txt", "ffmpeg/COPYING.LGPLv2.1", "ffmpeg/COPYING.LGPLv3",
    "ffmpeg/CREDITS", "ffmpeg/LICENSE.md", "livekit/COMPONENTS.tsv",
    "livekit/LICENSES.txt", "livekit/NOTICE", "livekit/WEBRTC-LICENSE.md",
)


def game_elfs(voice):
    yield from GAME_BINARIES
    for name in MEDIA_LIBRARIES if voice else FFMPEG_LINK_NAMES.values():
        yield f"lib/{name}"


def file_hash(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def require_relative_name(name):
    if any(part in ("", ".", "..") for part in name.split("/")) or "\\" in name:
        raise ReleaseError(f"{name!r}: недопустимый путь")


def forbidden_game_path(name):
    basename = name.rsplit("/", 1)[-1].lower()
    return (basename.endswith((".exe", ".dll", ".patch", ".diff", ".h", ".hpp", ".c", ".cpp", ".inc"))
            or basename in ("pak0.pak", "pak1.pak", "pak2.pak"))


def checked_wrap(attempt):
    wrap = "subprojects/libjpeg-turbo.wrap"
    config = ConfigParser(interpolation=None)
    config.read_string(attempt.git.text(attempt.repo, "show", f"{attempt.sha}:{wrap}"), source=wrap)
    section = config["wrap-file"]
    directory = section["directory"]
    files = []
    for kind in ("source", "patch"):
        name = section[f"{kind}_filename"]
        require_relative_name(name)
        if "/" in name:
            raise ReleaseError(f"{name}: нужно имя файла wrap без каталога")
        path = attempt.src / WRAP_CACHE / name
        expected = section[f"{kind}_hash"]
        if file_hash(path) != expected:
            raise ReleaseError(f"{path}: неверный SHA-256 файла wrap")
        files.append(path)
    return directory, files


def jpeg_notices(attempt):
    directory, files = checked_wrap(attempt)
    with tarfile.open(files[0], "r:*") as archive:
        for name in ("LICENSE.md", "README.ijg"):
            member = f"{directory}/{name}"
            try:
                info = archive.getmember(member)
                if info.type in (tarfile.REGTYPE, tarfile.AREGTYPE):
                    yield f"licenses/libjpeg-turbo/{name}", archive.extractfile(info).read()
                    continue
            except KeyError:
                pass
            raise ReleaseError(f"{member}: нет файла лицензии в wrap")


def jsmn_notice(attempt):
    source = "inc/common/jsmn.h"
    data = (attempt.src / source).read_bytes()
    pinned = attempt.git.run(attempt.repo, "show", f"{attempt.sha}:{source}").stdout
    if data != pinned:
        raise ReleaseError(f"{source}: байты отличаются от закреплённого коммита")
    header = data.partition(b" */")[0].splitlines()
    if header[:2] != [b"/*", b" * MIT License"]:
        raise ReleaseError(f"{source}: нет шапки лицензии MIT")
    return b"\n".join(line.removeprefix(b" *").removeprefix(b" ") for line in header[1:]) + b"\n"


def media_game_files(attempt, build):
    media = attempt.media
    for path, digest in media.files():
        name = path.split("/", 1)[1]
        if name.startswith("lib/"):
            yield name, build / name, digest
    yield f"third-party-sources/{FFMPEG_SOURCE}", media.root / FFMPEG_SOURCE, media.hashes[FFMPEG_SOURCE]
    for name in MEDIA_NOTICES:
        if not media.voice and name.startswith("livekit/"):
            continue
        path = f"tools/linux/licenses/{name}"
        pinned = attempt.git.run(attempt.repo, "show", f"{attempt.sha}:{path}", check=False)
        if pinned.returncode:
            raise ReleaseError(f"{path}: отсутствует в закреплённом коммите")
        source = attempt.src / path
        if name == "livekit/COMPONENTS.tsv" and source.is_file():
            def components(data):
                return {line.partition(b"\t")[0] for line in data.splitlines()[1:]}

            missing = components(pinned.stdout) - components(source.read_bytes())
            if missing:
                raise ReleaseError(f"{name}: отсутствует {os.fsdecode(min(missing))}")
        yield f"licenses/{name}", source, hashlib.sha256(pinned.stdout).hexdigest()


def stage_game(attempt, build, image):
    git, repo, sha = attempt.git, attempt.repo, attempt.sha
    layout = json.loads(git.text(repo, "show", f"{sha}:tools/runtime_layout.json"))
    product = layout["product"]
    version = re.fullmatch(r"Q2PRO-X ([0-9]+(?:\.[0-9]+)+(?: HF[0-9]+)?) by .+", product)
    if not version:
        raise ReleaseError("tools/runtime_layout.json: неизвестный формат product")
    root = f"q2prox-{version[1].lower().replace(' ', '-')}-linux-x86_64"
    mtime = int(git.text(repo, "show", "-s", "--format=%ct", sha))
    date = git.text(repo, "show", "-s", "--format=%cI", sha)
    game = attempt.work / "game"
    game.mkdir()
    entries = {root: TarEntry(0o755, None)}

    def place(name, source, row=None, *, digest=None):
        require_relative_name(name)
        member = f"{root}/{name}"
        if member in entries or forbidden_game_path(name):
            raise ReleaseError(f"{name}: повторный или запрещённый путь в раскладке")
        mode = 0o755 if name in GAME_EXECUTABLES else 0o644
        target = game / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(source, Path):
            if not source.is_file():
                raise ReleaseError(f"{name}: отсутствует")
            shutil.copyfile(source, target)
        else:
            target.write_bytes(source)
        target.chmod(mode)
        raw_hash = file_hash(target)
        if digest is not None and raw_hash != digest:
            raise ReleaseError(f"{name}: неверный SHA-256")
        if row:
            actual = raw_hash
            if row.get("text"):
                actual = hashlib.sha256(target.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
            key = "sha256_lf" if row.get("text") else "sha256"
            if actual != row.get(key):
                raise ReleaseError(f"{row['path']} ({name}): не совпадает {key} из раскладки")
        entries[member] = TarEntry(mode, raw_hash)
        for parent in target.relative_to(game).parents:
            if parent != Path("."):
                entries.setdefault(f"{root}/{parent}", TarEntry(0o755, None))

    src = attempt.src
    for row in layout["files"]:
        if row["from"] == "repo" and not row["dist"].lower().endswith((".exe", ".dll")):
            require_relative_name(row["path"])
            source = src / row["path"]
            if row["dist"] == SIMD_NOTICE_SOURCE:
                if not source.is_file() or file_hash(source) != row["sha256"]:
                    raise ReleaseError(f"{SIMD_NOTICE_SOURCE}: неверный SHA-256 или отсутствует")
                lines = source.read_bytes().splitlines()[3:28]
                contents = b"\n".join(line.removeprefix(b";").removeprefix(b" ") for line in lines) + b"\n"
                place(SIMD_NOTICE_SOURCE.removesuffix(".inc") + "-NOTICE.txt", contents)
            else:
                place(row["dist"], source, row)
    for name, binary in zip(GAME_BINARIES, BINARIES):
        place(name, build / binary)
    place("LICENSE", src / "LICENSE", digest=hashlib.sha256(
        git.run(repo, "show", f"{sha}:LICENSE").stdout).hexdigest())
    for name, contents in jpeg_notices(attempt):
        place(name, contents)
    place("licenses/jsmn/LICENSE", jsmn_notice(attempt))
    if attempt.media:
        for name, source, digest in media_game_files(attempt, build):
            place(name, source, digest=digest)
    for name in ("README.md", "README_RU.md", "install-shortcut.sh", "Q2PRO-X.desktop", "q2pro-x.png"):
        place(name, src / "tools/linux" / name)
        if name.startswith("README") and IJG_NOTICE not in (game / name).read_bytes():
            raise ReleaseError(f"{name}: отсутствует уведомление IJG")
    place("BUILD_INFO.txt", (f"Commit: {sha}\nVersion: {product}\nCommit date: {date}\n"
                             f"Base image: {BASE_IMAGE}@{image.base_digest}\n").encode())
    return Game(root, mtime, entries)


# --- шаг 9: архивы ---

@contextmanager
def release_gzip(path):
    with path.open("xb") as output:
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, mtime=0, compresslevel=9) as stream:
            yield stream


def write_game_archive(game_dir, game, path):
    def metadata(info):
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        info.mtime = game.mtime
        relative = info.name.removeprefix(f"{game.root}/")
        info.mode = 0o755 if info.isdir() or relative in GAME_EXECUTABLES else 0o644
        return info

    with release_gzip(path) as output, tarfile.open(fileobj=output, mode="w|") as archive:
        archive.add(game_dir, arcname=game.root, recursive=False, filter=metadata)
        for member in sorted(game_dir.rglob("*"), key=lambda item: item.as_posix()):
            archive.add(member, arcname=f"{game.root}/{member.relative_to(game_dir)}",
                        recursive=False, filter=metadata)


def port_changes(attempt):
    git, repo, sha = attempt.git, attempt.repo, attempt.sha
    diff = iter(git.run(repo, "diff", "--name-status", "-z", AUTHOR_BASE, sha, "--").stdout.split(b"\0"))
    changes = []
    for status in diff:
        if not status:
            break
        paths = [next(diff)]
        if status.startswith((b"R", b"C")):
            paths.append(next(diff))
        changes.append(b"\t".join((status, *paths)))
        for path in paths:
            dates = git.run(repo, "--literal-pathspecs", "log", "--format=%cs",
                            f"{AUTHOR_BASE}..{sha}", "--", path).stdout.splitlines()
            changes.append(b"\t" + path + b": " + b", ".join(dates))
    return b"\n".join(changes) + b"\n"


def source_additions(attempt, version):
    _, wrap = checked_wrap(attempt)
    additions = {f"{WRAP_CACHE}/{path.name}": path for path in wrap}
    additions["CHANGES-linux-port.txt"] = port_changes(attempt)
    if not attempt.git.text(attempt.repo, "ls-tree", "--name-only", attempt.sha, "--", "VERSION"):
        additions["VERSION"] = version
    if attempt.media:
        additions.update((f"deps/{name}", attempt.media.root / name)
                         for name, _ in attempt.media.files())
    return additions


def write_source_archive(attempt, root, additions, path):
    with tempfile.TemporaryDirectory(dir=attempt.work) as directory, tempfile.TemporaryFile(dir=attempt.work) as raw:
        args = ["archive", "--format=tar"]
        for name, source in additions.items():
            relative = Path(name)
            member_prefix = f"{root}/" if relative.parent == Path(".") else f"{root}/{relative.parent}/"
            staged = Path(directory) / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(source, Path):
                shutil.copyfile(source, staged)
            else:
                staged.write_bytes(source)
            staged.chmod(0o644)
            args.extend((f"--prefix={member_prefix}", f"--add-file={staged}"))
        attempt.git.run(attempt.repo, *args, f"--prefix={root}/", attempt.sha, stdout=raw)
        raw.seek(0)
        with release_gzip(path) as output:
            shutil.copyfileobj(raw, output)


def pack_archives(attempt, game, version):
    out = attempt.work / "out"
    out.mkdir()
    candidate, private = out / "candidate", out / "private"
    candidate.mkdir()
    private.mkdir(mode=0o700)
    private.chmod(0o700)
    name = game.root if attempt.revision is None else f"{game.root}-{attempt.revision}"
    game_tar, source_tar = candidate / f"{name}.tar.gz", private / f"{name}-src.tar.gz"
    write_game_archive(attempt.work / "game", game, game_tar)
    write_source_archive(attempt, game.root, source_additions(attempt, version), source_tar)
    for path in (game_tar, source_tar):
        path.with_name("SHA256SUMS").write_bytes(checksum_line(path))
    return game_tar, source_tar


def checksum_line(path):
    return f"{file_hash(path)}  {path.name}\n".encode("ascii")


# --- шаг 10: приёмка архивов ---

SCAN_BLOCK = 128 * 1024
PRIVATE_KINDS = ("домашний каталог", "логин ОС", "e-mail Git")


def check_private(data, private, label):
    for kind, needle in zip(PRIVATE_KINDS, private):
        if needle and needle in data:
            raise ReleaseError(f"{label}: обнаружен {kind}")


def scan_bytes(stream, size, private, label):
    if size < 0:
        raise ReleaseError(f"{label}: неверный размер")
    digest = hashlib.sha256()
    overlap = max(map(len, private), default=1) - 1
    previous = b""
    while size:
        block = stream.read(min(size, SCAN_BLOCK))
        if not block:
            raise ReleaseError(f"{label}: неожиданный конец tar")
        size -= len(block)
        digest.update(block)
        window = previous + block
        check_private(window, private, label)
        previous = window[-overlap:] if overlap > 0 else b""
    return digest.hexdigest()


def archive_entries(raw, private=(), game=None):
    seen = set()
    header_start = 0
    with tarfile.open(fileobj=raw, mode="r:") as archive:
        for member in archive:
            name = member.name
            require_relative_name(name)
            if name in seen:
                raise ReleaseError(f"{name}: повтор имени члена tar")
            seen.add(name)
            # Между предыдущими данными и offset_data лежат также сырые заголовки PAX.
            raw.seek(header_start)
            scan_bytes(raw, member.offset_data - header_start, private, f"{name}, заголовок tar")
            header_start = archive.offset
            if game:
                if forbidden_game_path(name):
                    raise ReleaseError(f"{name}: запрещённый член архива игры")
                if (member.uid, member.gid, member.uname, member.gname) != (0, 0, "", ""):
                    raise ReleaseError(f"{name}: неверный владелец архива игры")
                if member.mtime != game.mtime:
                    raise ReleaseError(f"{name}: mtime отличается от времени коммита")
            if member.isdir() and member.size == 0:
                digest = None
            elif member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None:
                with archive.extractfile(member) as content:
                    digest = scan_bytes(content, member.size, private, f"{name}, содержимое")
            else:
                raise ReleaseError(f"{name}: недопустимый тип члена tar")
            data_end = member.offset_data + member.size
            padding_size = header_start - data_end
            raw.seek(data_end)
            padding = raw.read(padding_size)
            label = f"{name}, выравнивание tar"
            check_private(padding, private, label)
            if padding != bytes(padding_size):
                raise ReleaseError(f"{label}: ожидались нулевые байты")
            yield name, TarEntry(member.mode, digest)
    raw.seek(header_start)
    end = raw.read(SCAN_BLOCK)
    if len(end) < 2 * tarfile.BLOCKSIZE or any(end) or any(
        block.strip(b"\0") for block in iter(lambda: raw.read(SCAN_BLOCK), b"")
    ):
        raise ReleaseError("После последнего члена tar нет корректного конца архива")


def verify_tar(raw, expected, private, game=None):
    remaining = set(expected)
    for name, entry in archive_entries(raw, private, game):
        if name not in expected:
            raise ReleaseError(f"{name}: лишний член tar")
        wanted = expected[name]
        if (entry.digest is None) != (wanted.digest is None):
            raise ReleaseError(f"{name}: неверный тип члена tar")
        if entry.mode != wanted.mode:
            raise ReleaseError(f"{name}: режим {entry.mode:04o}, ожидался {wanted.mode:04o}")
        if entry.digest != wanted.digest:
            raise ReleaseError(f"{name}: не совпадает SHA-256")
        remaining.remove(name)
    if remaining:
        raise ReleaseError(f"{min(remaining)}: отсутствует в tar")


@contextmanager
def decompressed_tar(path):
    with path.open("rb") as source, tempfile.TemporaryFile(dir=path.parent) as raw:
        header = source.read(10)
        if len(header) != 10 or header[:8] != b"\x1f\x8b\x08" + bytes(5):
            raise ReleaseError(f"{path.name}: неверный заголовок gzip")
        source.seek(0)
        with gzip.GzipFile(fileobj=source) as compressed:
            shutil.copyfileobj(compressed, raw)
        raw.seek(0)
        yield raw


def expected_source(attempt, root, version):
    with tempfile.TemporaryFile(dir=attempt.work) as raw:
        attempt.git.run(attempt.repo, "archive", "--format=tar", f"--prefix={root}/",
                        attempt.sha, stdout=raw)
        raw.seek(0)
        entries = dict(archive_entries(raw))
    for name, contents in source_additions(attempt, version).items():
        member = f"{root}/{name}"
        if member in entries:
            raise ReleaseError(f"{member}: дополнение повторяет член git archive")
        digest = file_hash(contents) if isinstance(contents, Path) else hashlib.sha256(contents).hexdigest()
        entries[member] = TarEntry(0o644, digest)
    if attempt.media:
        for name, digest in attempt.media.files():
            entries[f"{root}/deps/{name}"] = TarEntry(0o644, digest)
    return entries


def check_porting_docs(attempt):
    result = attempt.git.run(attempt.repo, "grep", "-nE", "~/(Games|Projects)|/home/",
                             attempt.sha, "--", "docs/porting", check=False)
    if result.returncode == 0:
        path = os.fsdecode(result.stdout.splitlines()[0]).split(":", 3)[1]
        raise ReleaseError(f"{path}: личные пути в документах порта")
    if result.returncode != 1:
        raise ReleaseError(f"git grep -- docs/porting: код {result.returncode}")


def verify_archives(attempt, archives, game, version):
    check_porting_docs(attempt)
    game_tar, source_tar = archives
    with decompressed_tar(game_tar) as raw:
        verify_tar(raw, game.entries, attempt.private, game)
        raw.seek(0)
        with tarfile.open(fileobj=raw, mode="r:") as archive:
            lines = archive.extractfile(f"{game.root}/BUILD_INFO.txt").read().splitlines()
    with decompressed_tar(source_tar) as raw:
        verify_tar(raw, expected_source(attempt, game.root, version), attempt.private)
        raw.seek(0)
        result = subprocess.run(["git", "-C", attempt.repo, "get-tar-commit-id"],
                                env=attempt.git.env, stdin=raw, capture_output=True)
        sha = result.stdout.strip()
        if result.returncode or sha != attempt.sha.encode() or b"Commit: " + sha not in lines:
            raise ReleaseError(f"{source_tar.name}: SHA в git archive и BUILD_INFO.txt должен совпадать с {attempt.sha}")


def bare_source_tree(attempt, source_tar, root):
    destination = Path(tempfile.mkdtemp(prefix="rebuild-", dir=attempt.work))
    with tarfile.open(source_tar, "r:gz") as archive:
        unpack_source(archive, destination)
    return destination / root


def rebuild_source(attempt, source_tar, root, image, first_build, version, log):
    require_build_config((first_build / "config.h").read_text(encoding="utf-8"), version, voice=attempt.media.voice)
    shutil.rmtree(first_build)
    src = bare_source_tree(attempt, source_tar, root)
    media = MediaInputs(src.parent / "media", attempt.media.hashes)
    for name, digest in media.files():
        copy_checked(src / "deps", name, media.root / name, digest)
    build = compile_tree(src, image, version, attempt.brand, log, media, offline=True)
    command = build_container(build, image, "none", "env", "LC_ALL=C", "readelf", "-dW",
                              "Q2PRO-X", read_only=True)
    result = run_logged(log, command, cwd=build, capture=True)
    if result.returncode or not re.search(rb"\(NEEDED\)", result.stdout):
        raise ReleaseError("Q2PRO-X: readelf -dW не подтвердил список DT_NEEDED")
    if re.search(rb"\(NEEDED\).*\[libjpeg(?:[.-]|\])", result.stdout):
        raise ReleaseError("Q2PRO-X: найден DT_NEEDED на libjpeg")
    require_dynamic_elf("Q2PRO-X", result, voice=media.voice)
    note(log, "Офлайн-пересборка: VERSION совпадает, USE_JPG 1, libjpeg вшита")


# --- шаг 11: проверка на дистрибутивах ---

DISTRO_PACKAGES = {
    "apt": "sudo apt-get install -y --no-install-recommends libcurl4 libpng16-16 libsdl2-2.0-0 libopenal1",
    "dnf": "sudo dnf install -y --setopt=install_weak_deps=False libpng sdl2-compat openal-soft",
    "pacman": "sudo pacman -Syu --needed libpng sdl2-compat openal",
}
# openh264 comes from a Cisco server that may refuse downloads; Fedora has its own stub.
DISTRO_GRAPHICS = {
    "apt": "apt-get update && apt-get install -y --no-install-recommends libgl1-mesa-dri libegl1 libegl-mesa0 libglx-mesa0 xvfb",
    "dnf": "dnf install -y --disablerepo=fedora-cisco-openh264 --setopt=install_weak_deps=False mesa-dri-drivers mesa-libEGL mesa-libGL xorg-x11-server-Xvfb",
    "pacman": "pacman -Syu --noconfirm --needed mesa libglvnd xorg-server-xvfb",
}
DISTROS = (
    ("ubuntu:22.04", "apt"),
    ("ubuntu:24.04", "apt"),
    ("debian:12", "apt"),
    ("debian:13", "apt"),
    ("fedora:latest", "dnf"),
    ("archlinux:latest", "pacman"),
)
DISTRO_GAME_DIR = "/Игры/Q2PRO X"
DISTRO_PAK_CHECK = r"""
pak=$1
mount_path=$2
shift 2
uid=$(id -u)
test "$uid" -ne 0
printf 'UID: %s\n' "$uid"
ro_mount() {
    while read -r mount_id parent device root mount options rest; do
        if [ "$mount" = "$mount_path" ]; then
            case ",$options," in
                *,ro,*) printf 'PAK mount: %s %s (код 0)\n' "$mount" "$options"; return 0 ;;
            esac
        fi
    done < /proc/self/mountinfo
    return 1
}
ro_mount || { echo "PAK mount: нет точки ro для $pak" >&2; exit 1; }
test "$(head -c 4 "$pak")" = PACK || { echo "PAK read: не удалось прочитать PACK" >&2; exit 1; }
printf 'PAK read: PACK, UID %s (код 0)\n' "$uid"
printf 'cwd: %s\n' "$(pwd)"
exec "$@"
"""


def require_distro_readmes(game):
    manager = r"(?:apt(?:-get)?|dnf|yum|zypper|pacman)"
    code_call = re.compile(rf"(?<![\w.-]){manager}(?![\w.-])"
                           r"""(?=[ \t]+\S|[ \t]*[&;|`"'#<>]|[ \t]*$)""")
    prose_call = re.compile(rf"(?<![\w.-])sudo[ \t]+{manager}(?![\w.-])|^{manager}[ \t]+\S")
    inline = re.compile(r"(?<!`)(`+)(?!`)(.*?)\1(?!`)")
    for name in ("README.md", "README_RU.md"):
        text = (game / name).read_text(encoding="utf-8")
        if "<!--" in text:
            raise ReleaseError(f"{name}: комментарии <!-- запрещены")
        seen = set()
        family, level, fence = None, 0, ""
        for line in text.splitlines():
            marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
            if marker and not fence:
                fence = marker[1]
                continue
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
                continue
            heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$", line)
            if heading and not fence:
                label = re.search(r"\((apt|dnf|pacman)\)$", heading[2])
                depth = len(heading[1])
                if label or depth <= level:
                    family, level = label[1] if label else None, depth
                line = heading[2][:label.start()] if label else heading[2]
            if fence or line.startswith(("    ", "\t")):
                parts = [(line, code_call)]
            else:
                parts = [(inline.sub(" ", line), prose_call)]
                parts.extend((match[2], code_call) for match in inline.finditer(line))
            for part, call in parts:
                command = part.strip()
                if family and family not in seen and command == DISTRO_PACKAGES[family]:
                    seen.add(family)
                elif family == "apt" and command == "sudo apt-get update":
                    continue
                elif call.search(command):
                    raise ReleaseError(f"{name}: лишняя команда пакетов: {command}")
        if missing := DISTRO_PACKAGES.keys() - seen:
            raise ReleaseError(f"{name}: нет команд пакетов для {', '.join(sorted(missing))}")


def distro_image_command(context, log, *args):
    transient = re.compile(rb"timed? out|too slow|temporary failure|could not resolve|connection reset|"
                           rb"connection refused|failed to fetch|(?:status(?: code)?|http error)[ :]+(?:429|50[234])",
                           re.IGNORECASE)
    for attempt in range(3):
        result = run_logged(log, ["podman", *args], cwd=context, capture=True)
        if not result.returncode:
            return result.stdout
        if attempt == 2 or not transient.search(result.stdout + result.stderr):
            raise ReleaseError(f"podman {args[0]}: код {result.returncode}, попыток {attempt + 1}")
        note(log, f"podman {args[0]}: повтор после сетевой ошибки ({attempt + 1}/2)")


def build_distro_image(context, tag, family, log):
    repository, _, version = f"docker.io/library/{tag}".rpartition(":")
    rolling = version == "latest"
    policy = "always" if rolling else "missing"
    base_id = distro_image_command(context, log, "pull", "--quiet", f"--policy={policy}",
                                   f"{repository}:{version}").decode().strip()
    digest = distro_image_command(context, log, "image", "inspect", "--format", "{{.Digest}}",
                                  base_id).decode().strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ReleaseError(f"{tag}: нет digest базового образа")

    install = DISTRO_PACKAGES[family].removeprefix("sudo ")
    if family == "apt":
        install = "apt-get update && " + install
    elif family == "pacman":
        install = r"printf 'y\n' | " + install
    (context / "Containerfile").write_text(f"FROM {repository}@{digest}\nRUN {install}\n", encoding="ascii")
    iidfile = context / "image.id"
    build_policy = "always" if rolling else "never"
    note(log, f"{tag}: digest базы {digest}, podman build --network=host --pull={build_policy}")
    distro_image_command(context, log, "build", "--network=host", f"--pull={build_policy}", "--no-cache",
                         "--iidfile", iidfile, ".")
    image_id = iidfile.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ReleaseError(f"{tag}: Podman не записал ID проверочного образа")
    return Image(image_id, digest)


def require_distro_ldd(name, result, *, voice=True):
    if result.returncode:
        raise ReleaseError(f"ldd -r {name}: код {result.returncode}")
    for diagnostic in (b"not found", b"undefined symbol", b"No such file"):
        if diagnostic in result.stdout or diagnostic in result.stderr:
            raise ReleaseError(f"ldd -r {name}: {diagnostic.decode('ascii')}")
    expected = MEDIA_LIBRARIES if voice else FFMPEG_LINK_NAMES.values()
    resolved = set()
    for line in (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace").splitlines():
        match = re.fullmatch(r"\s*(\S+)\s+=>\s+(.+) \(0x[0-9a-fA-F]+\)\s*", line)
        if match and match[1] in MEDIA_LIBRARIES:
            library, path = match.groups()
            if library not in expected or name in GAME_BINARIES[1:] or path != f"{DISTRO_GAME_DIR}/lib/{library}":
                raise ReleaseError(f"ldd -r {name}: {library} загружена из {path}")
            resolved.add(library)
    if name == "Q2PRO-X" and (missing := set(expected) - resolved):
        raise ReleaseError(f"ldd -r {name}: {', '.join(sorted(missing))} отсутствует в дереве клиента")


def require_distro_server(result):
    if result.returncode:
        raise ReleaseError(f"q2proded: код {result.returncode}")
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    if b"No server running." in lines:
        raise ReleaseError("q2proded: No server running.")
    for required in (b"Loaded game library from ./baseq2/q2pro-x/gamex86_64.so",
                     b"Current map: base1"):
        if required not in lines:
            raise ReleaseError(f"q2proded: нет строки {required.decode('ascii')}")


def distro_container(game, pak0):
    pak = f"{DISTRO_GAME_DIR}/baseq2/pak0.pak"
    return ["podman", "run", "--rm", "--init", "--pull=never", "--network=none", "--timeout=60",
            "--userns=keep-id", "--user", f"{os.getuid()}:{os.getgid()}",
            "--mount", bind(game, DISTRO_GAME_DIR, "rw"), "--mount", bind(pak0, pak, "ro"),
            "-e", "LC_ALL=C", "-e", "SDL_AUDIODRIVER=dummy", "-e", "ALSOFT_DRIVERS=null",
            "-e", "HOME=/tmp", "--unsetenv=WAYLAND_DISPLAY", "--unsetenv=WAYLAND_SOCKET",
            "--unsetenv=LD_LIBRARY_PATH"]


def run_distro_checks(game, image, pak0, brand, log, *, voice=True):
    pak = f"{DISTRO_GAME_DIR}/baseq2/pak0.pak"
    command = [*distro_container(game, pak0), "--unsetenv=DISPLAY", "--unsetenv=XAUTHORITY"]

    def run(label, *args, cwd=DISTRO_GAME_DIR):
        print(f"Проверка: {label}", file=log, flush=True)
        return run_logged(log, [*command, "-w", cwd, image.id, *args], cwd=game, capture=True)

    for name in game_elfs(voice):
        result = run(f"ldd -r {name}", "ldd", "-r", f"{DISTRO_GAME_DIR}/{name}")
        require_distro_ldd(name, result, voice=voice)

    result = run("Q2PRO-X --version", "./Q2PRO-X", "--version", "+set", "s_enable", "0")
    banner = rb"Q2PRO-X " + re.escape(brand.encode()) + rb", \d{4}-\d{2}-\d{2} Linux x86_64"
    if result.returncode or not any(re.fullmatch(banner, line) for line in result.stderr.splitlines()):
        raise ReleaseError("Q2PRO-X --version: код ненулевой или в stderr нет полного баннера")

    result = run("ldconfig -p", "/sbin/ldconfig", "-p")
    if result.returncode or not re.search(rb"(?m)^[ \t]*libopenal\.so\.1[ \t]+\(", result.stdout):
        raise ReleaseError("ldconfig -p: код ненулевой или libopenal.so.1 не найдена")

    result = run("PAK и q2proded +map base1 +status +quit",
                 "sh", "-ec", DISTRO_PAK_CHECK, "--", pak, pak.replace(" ", r"\040"),
                 f"{DISTRO_GAME_DIR}/q2proded", "+set", "s_enable", "0",
                 "+set", "deathmatch", "1", "+map", "base1", "+status", "+quit", cwd="/")
    require_distro_server(result)


def build_distro_graphics(context, family, image, log):
    (context / "Containerfile").write_text(f"FROM scratch\nRUN {DISTRO_GRAPHICS[family]}\n", encoding="ascii")
    iidfile = context / "graphics.id"
    distro_image_command(context, log, "build", "--network=host", "--pull=never",
                         "--from", image.id, "--iidfile", iidfile, ".")
    image_id = iidfile.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ReleaseError("Podman не записал ID графического образа")
    return Image(image_id, image.base_digest)


def require_distro_features(driver, result, *, voice=True):
    if result.returncode:
        raise ReleaseError(f"q2prox_feature_info ({driver}): код {result.returncode}")
    lines = result.stdout.splitlines() + result.stderr.splitlines()
    if f"Using SDL video driver: {driver}".encode() not in lines:
        raise ReleaseError(f"q2prox_feature_info: SDL не подтвердил драйвер {driver}")
    renderers = [line.partition(b":")[2].strip() for line in lines if line.startswith(b"GL_RENDERER: ")]
    if not any(renderer not in (b"", b"(null)") for renderer in renderers):
        raise ReleaseError("q2prox_feature_info: нет GL_RENDERER")
    if driver == "x11" and not any(b"llvmpipe" in renderer.lower() for renderer in renderers):
        raise ReleaseError("q2prox_feature_info: Xvfb не подтвердил llvmpipe")
    voice_status = b"available" if voice else b"unavailable"
    for feature, status in ((b"voice", voice_status), (b"music_playback", b"available"),
                            (b"otx_local", b"unavailable")):
        expected = feature + b": " + status
        if [line for line in lines if line.startswith(feature + b":")] != [expected]:
            raise ReleaseError(f"q2prox_feature_info: требуется {expected.decode()}")


DISTRO_PROFILE = """
umask 077
mkdir -p "$HOME" "$XDG_RUNTIME_DIR" "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME"
"""
DISTRO_XVFB = """
display_file="$XDG_RUNTIME_DIR/xvfb-display"
Xvfb -displayfd 3 -screen 0 1280x960x24 -nolisten tcp 3>"$display_file" &
xvfb=$!
trap 'kill "$xvfb" 2>/dev/null || :; wait "$xvfb" 2>/dev/null || :' EXIT
while [ ! -s "$display_file" ]; do
    kill -0 "$xvfb" 2>/dev/null || { echo "Xvfb exited before reporting its display" >&2; exit 1; }
    sleep 0.05
done
read -r display < "$display_file"
export DISPLAY=":$display"
printf 'Xvfb DISPLAY=%s\n' "$DISPLAY"
"$@"
"""


def distro_feature_command(game, image, pak0, driver):
    profile_env = {"HOME": "home", "XDG_RUNTIME_DIR": "runtime", "XDG_CONFIG_HOME": "config",
                   "XDG_DATA_HOME": "data", "XDG_CACHE_HOME": "cache", "XDG_STATE_HOME": "state"}
    command = distro_container(game, pak0)
    command.extend(("--unsetenv=DISPLAY", "--unsetenv=XAUTHORITY"))
    for key, path in profile_env.items():
        command.extend(("-e", f"{key}=/tmp/q2prox-profile/{path}"))
    script = DISTRO_PROFILE + (DISTRO_XVFB if driver == "x11" else 'exec "$@"\n')
    return [*command, "-e", "LIBGL_ALWAYS_SOFTWARE=1", "-e", f"SDL_VIDEODRIVER={driver}",
            "-w", DISTRO_GAME_DIR, image.id, "sh", "-ec", script, "--", "./Q2PRO-X",
            "+set", "homedir", "/tmp/q2prox-profile/home", "+set", "sys_console", "1",
            "+set", "s_enable", "0", "+set", "sys_exitonerror", "1",
            "+strings", "+q2prox_feature_info", "+quit"]


def run_distro_features(game, image, pak0, tag, log, *, voice=True):
    def run(driver):
        command = distro_feature_command(game, image, pak0, driver)
        return run_logged(log, command, cwd=game, capture=True, timeout=70)

    driver = "x11" if tag == "ubuntu:22.04" else "offscreen"
    result = run(driver)
    if driver == "offscreen" and result.returncode == 1:  # Sys_Error exits with EXIT_FAILURE.
        diagnostic = (result.stdout + result.stderr).lower()
        unsupported = (b"offscreen not available", b"could not initialize egl", b"egl_not_initialized")
        if any(marker in diagnostic for marker in unsupported):
            driver = "x11"
            result = run(driver)
    require_distro_features(driver, result, voice=voice)
    note(log, f"{tag}: SDL {driver}, три строки q2prox_feature_info подтверждены")


def verify_distros(attempt, game_tar, root, build_image, log):
    if os.getuid() == 0:
        raise ReleaseError("Шаг 11 требует запуска от обычного пользователя")
    pak0 = attempt.pak0.resolve(strict=True)
    archive_hash = file_hash(game_tar)
    for index, (tag, family) in enumerate(DISTROS):
        with tempfile.TemporaryDirectory(prefix="distro-", dir=attempt.work) as path:
            directory = Path(path)
            game = directory / DISTRO_GAME_DIR.removeprefix("/")
            with tarfile.open(game_tar, "r:gz") as archive:
                unpack_source(archive, directory)
            game.parent.mkdir()
            (directory / root).rename(game)
            require_distro_readmes(game)
            (game / "baseq2/pak0.pak").touch(exist_ok=False)
            if index == 0:
                check_glibc(game, build_image, log, voice=attempt.media.voice)

            note(log, f"{tag}: README.md и README_RU.md совпадают со словарём")
            context = directory / "image"
            context.mkdir()
            image = build_distro_image(context, tag, family, log)
            graphics = None
            try:
                note(log, f"{tag}: база {image.base_digest}, образ проверки {image.id}, "
                          f"SHA-256 архива {archive_hash}")
                run_distro_checks(game, image, pak0, attempt.brand, log, voice=attempt.media.voice)
                graphics = build_distro_graphics(context, family, image, log)
                note(log, f"{tag}: графический образ {graphics.id}, SHA-256 архива {archive_hash}")
                run_distro_features(game, graphics, pak0, tag, log, voice=attempt.media.voice)
            except ReleaseError as error:
                raise ReleaseError(f"{tag}: {error}") from error
            finally:
                try:
                    images = [graphics.id, image.id] if graphics else [image.id]
                    result = run_logged(log, ["podman", "rmi", "--no-prune", *images], cwd=context)
                    if result.returncode:
                        raise ReleaseError(f"podman rmi: код {result.returncode}")
                except (OSError, ReleaseError) as error:
                    print(f"Предупреждение: {tag}: не удалён образ {image.id}: {error}",
                          file=log, flush=True)
            note(log, f"{tag}: проверки пройдены")


# --- после шага 11: публикация ---

def recover_previous(public, work_root):
    if os.path.lexists(public):
        return
    candidates = []
    for attempt in work_root.glob("*"):
        if attempt.is_symlink() or not attempt.is_dir():
            continue
        old = attempt / "old"
        if not old.is_symlink() and old.is_dir():
            candidates.append(old)
    if len(candidates) > 1:
        names = "\n".join(str(path) for path in sorted(candidates))
        raise ReleaseError(f"Найдено несколько комплектов для восстановления:\n{names}")
    if candidates:
        os.rename(candidates[0], public)
        print(f"Восстановлен прежний выпуск из {candidates[0]}", flush=True)


def publish(out, public, old):
    replacing = os.path.lexists(public)
    signals = {signal.SIGINT, signal.SIGTERM}
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
    try:
        if replacing:
            os.rename(public, old)
        try:
            os.rename(out, public)
        except OSError as error:
            if replacing:
                try:
                    os.rename(old, public)
                except OSError as rollback:
                    raise ReleaseError(f"{public}: {error}; откат не удался: {rollback}. "
                                       f"Прежний комплект в {old}") from rollback
            raise
        if signal.sigpending() & signals:
            os.rename(public, out)
            if replacing:
                os.rename(old, public)
            raise KeyboardInterrupt
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def require_directory_entries(directory, expected):
    if directory.is_symlink() or not directory.is_dir():
        raise ReleaseError(f"{directory.name}: ожидался обычный каталог")
    actual = {path.name for path in directory.iterdir()}
    if different := sorted(actual ^ expected):
        raise ReleaseError(f"{directory.name}/{' '.join(different)}: неверный состав комплекта")


def finish_release(work, public, archives, *, private):
    out = work / "out"
    require_directory_entries(out, {"candidate", "private"})
    private_dir = out / "private"
    if private_dir.is_symlink() or not private_dir.is_dir() or private_dir.stat().st_mode & 0o7777 != 0o700:
        raise ReleaseError("private: требуется обычный каталог с режимом 0700")
    log_path = private_dir / "release.log"
    with (work / "release.log").open("rb") as source, log_path.open("xb") as target:
        shutil.copyfileobj(source, target)
    log_path.chmod(0o600)
    with log_path.open("rb") as log:
        scan_bytes(log, os.fstat(log.fileno()).st_size, private, log_path.name)
    game, source = archives
    for directory, path, extras in ((out / "candidate", game, set()),
                                    (private_dir, source, {"release.log"})):
        names = {path.name, "SHA256SUMS"}
        if path.parent != directory or len(names) != 2:
            raise ReleaseError(f"{directory.name}/{path.name}: неверный путь архива")
        require_directory_entries(directory, names | extras)
        sums = directory / "SHA256SUMS"
        for item in (path, sums):
            if item.is_symlink() or not item.is_file():
                raise ReleaseError(f"{directory.name}/{item.name}: ожидался обычный файл")
        if sums.read_bytes() != checksum_line(path):
            raise ReleaseError(f"{directory.name}/SHA256SUMS: контрольная сумма не совпадает")
    try:
        publish(out, public, work / "old")
        shutil.rmtree(work)
    except KeyboardInterrupt:
        # A signal delivered just after the pending check may arrive on unmask.
        if not out.exists():
            message = f"Выпуск опубликован в {public}; уборка прервана: {work}"
        elif os.path.lexists(public):
            message = "Публикация прервана, прежний комплект сохранён"
        else:
            message = "Публикация прервана"
        raise KeyboardInterrupt(message) from None
    except OSError as error:
        if out.exists():
            raise
        raise ReleaseError(f"Выпуск опубликован в {public}; не удалось удалить {work}: {error}") from error


def require_summary(code, stdout, stderr, count):
    if code:
        raise ReleaseError(f"run_checks.py: шаг 8 завершился с кодом {code}")
    pattern = rb"^[0-9]+ passed, [0-9]+ failed, [0-9]+ skipped$"
    summaries = re.findall(pattern, stdout, re.MULTILINE) + re.findall(pattern, stderr, re.MULTILINE)
    expected = f"{count} passed, 0 failed, 0 skipped"
    last = next((line for line in reversed(stdout.splitlines()) if line.strip()), b"")
    if summaries != [expected.encode()] or last != expected.encode():
        raise ReleaseError(f"run_checks.py: нужна единственная сводка «{expected}» в конце stdout")


def run_project_checks(attempt, image, log):
    note(log, "Шаг 8. Проверки проекта")
    registry = json.loads((attempt.src / "tools/checks.json").read_text(encoding="utf-8"))
    pak = "/pak/pak0.pak"
    git_env = [f"{key}={value}" for key, value in GIT_ISOLATION.items()]
    script = r'''
root=$(git -C /src rev-parse --show-toplevel)
if [ "$root" != /src ]; then
    echo "Git: ожидался корень /src, получен $root" >&2
    exit 1
fi
git -C /src status --short
printf 'Git: корень %s, status успешен\n' "$root"
if ! awk '$5 == ENVIRON["Q2PROX_STOCK_PAK0"] && $6 ~ /(^|,)ro(,|$)/ {
    print $5, $6
    found = 1
} END { exit !found }' /proc/self/mountinfo; then
    echo "PAK: нет монтирования ro в $Q2PROX_STOCK_PAK0" >&2
    exit 1
fi
head -c 1 "$Q2PROX_STOCK_PAK0" >/dev/null
printf 'PAK: файл читается от UID %s\n' "$(id -u)"
exec python3 tools/run_checks.py --build "$1" --jobs 1
'''
    command = build_container(
        attempt.src, image, "none", "env", *git_env, f"Q2PROX_STOCK_PAK0={pak}",
        "SDL_AUDIODRIVER=dummy", "ALSOFT_DRIVERS=null", "sh", "-ec", script, "checks", BUILD_DIR,
        run_options=("--userns=keep-id", "--mount", bind(attempt.pak0, pak, "ro"),
                     *media_mounts(attempt.media)),
    )
    result = run_logged(log, command, cwd=attempt.src, capture=True)
    require_summary(result.returncode, result.stdout, result.stderr, len(registry["checks"]))


def run_attempt(repo, work, args, fd, log):
    note(log, "Шаг 1. Предусловия")
    attempt = pin_release(repo, work, args)
    note(log, f"Закреплён коммит {attempt.sha}")

    note(log, "Шаг 2. Экспорт Git")
    version = export_source(attempt)
    note(log, "Шаг 3. Ресурсы и служебный Git-коммит")
    fetch_resources(attempt, fd, log)
    init_check_repo(attempt.git, attempt.src)

    note(log, "Шаг 4. Образ сборки")
    image = build_image(attempt, log)
    note(log, "Шаг 5. Переносимая сборка")
    build = compile_tree(attempt.src, image, version, attempt.brand, log, attempt.media)
    if attempt.checks_only:
        run_project_checks(attempt, image, log)
        return

    note(log, "Шаг 7. Раскладка игры")
    verify_ffmpeg(attempt.src, image, attempt.media, log)
    game = stage_game(attempt, build, image)
    run_project_checks(attempt, image, log)
    note(log, "Шаг 9. Упаковка игры и исходников")
    archives = pack_archives(attempt, game, version)
    note(log, "Шаг 10. Приёмка архивов и офлайн-пересборка")
    verify_archives(attempt, archives, game, version)
    rebuild_source(attempt, archives[1], game.root, image, build, version, log)
    note(log, "Шаг 11. Проверка архива на дистрибутивах")
    verify_distros(attempt, archives[0], game.root, image, log)
    return archives, attempt.private


def stop_attempt(_signum, _frame):
    raise KeyboardInterrupt


def main():
    args = options()
    repo = Path(__file__).resolve().parents[2]
    signal.signal(signal.SIGTERM, stop_attempt)
    try:
        work_root = (repo / "dist/linux-release-work").resolve()
        public = repo / "dist/linux-release"
        with release_lock(work_root) as fd:
            if not args.checks_only:
                recover_previous(public, work_root)
            work = Path(tempfile.mkdtemp(dir=work_root))
            with (work / "release.log").open("w", encoding="utf-8") as log:
                try:
                    publication = run_attempt(repo, work, args, fd, log)
                    if args.checks_only:
                        shutil.rmtree(work / "src")
                        if (work / "media").is_dir():
                            shutil.rmtree(work / "media")
                        (work / "image.id").unlink()
                        print(f"Журнал проверок: {work / 'release.log'}")
                        return 0
                except (KeyboardInterrupt, ReleaseError, OSError, EOFError, tarfile.TarError,
                        subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
                    if isinstance(error, KeyboardInterrupt):
                        message = "Выпуск прерван"
                    elif isinstance(error, subprocess.CalledProcessError):
                        message = os.fsdecode(error.stderr or b"").strip() or str(error)
                    else:
                        message = str(error)
                    note(log, message)
                    print(f"Рабочий каталог сохранён: {work}", file=sys.stderr)
                    return 1
            archives, private = publication
            try:
                finish_release(work, public, archives, private=private)
            except KeyboardInterrupt as error:
                print(str(error) or "Публикация прервана", file=sys.stderr)
            except (ReleaseError, OSError) as error:
                print(f"Не удалось опубликовать выпуск: {error}", file=sys.stderr)
            else:
                print(f"Выпуск опубликован в {public.relative_to(repo)}/")
                for name in (*(f"{path.parent.name}/{path.name}" for path in archives),
                             "candidate/SHA256SUMS", "private/SHA256SUMS", "private/release.log"):
                    print(name)
                return 0
            if work.exists():
                print(f"Рабочий каталог сохранён: {work}", file=sys.stderr)
    except (ReleaseError, OSError) as error:
        print(error, file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
