from hashlib import sha256
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

from check_portable_resource_paths import (
    AVFX_SURFACES, Reference, ResourceIndex, Target, families, intro_reference, intro_results, resolve, script_refs,
)

INTRO = "q2pro-x/q2prox_startup_intro.pak"
VOLUMES = "q2pro-x/avfx/surface_volumes/shipped/v_p_d_dsv_q1/baseq2/q2dm1/04cfa792-1.q2sv"
DRAWING = "q2pro-x/avfx/surface_drawing/preset/shipped/v_p_d_dsv_q1/baseq2/q2dm1/04cfa792-1.q2draw"


def pack(path, entries):
    payload = bytearray(b"\0" * 12)
    directory = bytearray()
    for name, data in entries.items():
        directory.extend(struct.pack("<56sii", name.encode(), len(payload), len(data)))
        payload.extend(data)
    payload[:12] = struct.pack("<4sii", b"PACK", len(payload), len(directory))
    path.write_bytes(payload + directory)


class ResourceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = []
        self.add("baseq2/pics/LooseMenu.png")
        self.add("baseq2/pics/loose.png")
        self.add("baseq2/pics/override.png")
        self.add("testmod/pics/override.png")
        menu = (
            b'// cursor missing\n'
            b'/* include ignored.menu2\n   exec ignored.cfg */\n'
            b'echo "C escape \\" and \\n"\n'
            b'set info "\\name\\pics\\missing.png"\n'
            b'action --status "See exec escaped.cfg" "Fixture" "echo x; exec test.cfg"\n'
        )
        self.add("baseq2/menu.menu2", menu)
        archive = self.add("baseq2/pak8.pak")
        pack(archive, {"pics/stock.pcx": b"pic", "test.cfg": b"echo ready\n"})
        archive = self.add("baseq2/" + INTRO)
        pack(archive, {"music/q2prox_intro/en/demo.flac": b"fLaC",
                       "music/q2prox_intro/ru/demo.flac": b"fLaC"})
        digest = "d" * 64
        preset = "".join(f"// {family}-set 1 1 {digest}\n"
                         f"// {family} baseq2 q2dm1 04cfa792 1 {digest}\n"
                         for family in ("q2sv", "q2dr"))
        self.add("baseq2/" + AVFX_SURFACES, ("echo preset\n" + preset).encode())
        self.add("baseq2/" + VOLUMES)
        self.add("baseq2/" + DRAWING)

    def index(self):
        return ResourceIndex(self.rows, None, Reference("fixture/intro.h", 4, INTRO, "загрузчик интро"))

    def add(self, dest, content=b"img"):
        path = self.root / dest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        self.rows.append((dest, path, dest))
        return path

    def check_ref(self, line, expected, *, game="baseq2"):
        path = self.root / "baseq2/menu.menu2"
        path.write_text(line + "\n")
        target = Target("menu.menu2", "fixture/menu.menu2", path)
        ref, = script_refs(target)
        result = resolve(self.index(), game, ref)
        self.assertEqual(expected, result.status, result)
        self.assertEqual(("fixture/menu.menu2", 1), (ref.source, ref.line))
        return result

    def test_loose_and_pack(self):
        for line, status, detail in (
            ("cursor LooseMenu", "точно", "pics/LooseMenu.png"),
            ("cursor LOOSE", "прощается", "FS находит"),
            ("cursor looseMenu", "регистр", "Linux не находит"),
            (r"cursor /pics\loose.png", "прощается", "FS находит"),
            ("cursor Stock", "прощается", "PACK прощает регистр"),
            (r"cursor /pics\stock.pcx", "прощается", "stock.pcx"),
            ("cursor /pics/missing/stock.pcx", "отказ", "файл отсутствует"),
        ):
            with self.subTest(line=line):
                self.assertIn(detail, self.check_ref(line, status).detail)
        overridden = self.check_ref("cursor override", "точно", game="testmod")
        self.assertEqual("testmod/pics/override.png", overridden.target)

    def test_bitmap_explicit_altname(self):
        self.add("baseq2/pics/LooseMenu_sel.png")
        path = self.root / "baseq2/menu.menu2"
        target = Target("menu.menu2", "fixture/menu.menu2", path)
        for separator in ("=", " "):
            with self.subTest(separator=separator):
                path.write_text(f"bitmap --altname{separator}absent_for_review LooseMenu pushmenu main\n")
                primary, alternate = script_refs(target)
                self.assertEqual(("LooseMenu", "absent_for_review"), (primary.operand, alternate.operand))
                self.assertEqual(1, alternate.line)
                self.assertEqual("отказ", resolve(self.index(), "baseq2", alternate).status)

    def test_quoted_command_names(self):
        for filename, command in (("menu.menu2", '"banner" absent_for_review'),
                                  ("test.cfg", '"exec" absent_for_review')):
            with self.subTest(command=command):
                path = self.root / "baseq2" / filename
                path.write_text(f"// fixture\n{command}\n")
                refs = list(script_refs(Target(filename, filename, path)))
                self.assertEqual([(2, "absent_for_review")], [(ref.line, ref.operand) for ref in refs])
                self.assertEqual("отказ", resolve(self.index(), "baseq2", refs[0]).status)

    def test_exec_avfx(self):
        for operand, status, delivered in (
            (AVFX_SURFACES, "точно", "да"),
            (AVFX_SURFACES.replace("/", "\\"), "прощается", "да"),
            (AVFX_SURFACES.replace("/visual", "//visual"), "прощается", "да"),
            (AVFX_SURFACES[0].upper() + AVFX_SURFACES[1:], "регистр", "нет"),
            (AVFX_SURFACES.removesuffix(".cfg"), "отказ", "нет"),
        ):
            with self.subTest(operand=operand):
                result = self.check_ref(f'action "Fixture" exec {operand}', status)
                self.assertEqual(operand, result.reference.operand)
                self.assertIn("cfg=да", result.detail)
                for family in ("q2sv", "q2dr"):
                    self.assertIn(f"директивы {family}={delivered}", result.detail)
                    self.assertIn(f"файл {family}=да", result.detail)

    def test_avfx_sidecars(self):
        for path, family in ((VOLUMES, "q2sv"), (DRAWING, "q2dr")):
            with self.subTest(path=path):
                original = self.rows[:]
                self.rows = [row for row in original if row[0] != "baseq2/" + path]
                wrong = "baseq2/" + path.replace("surface_", "Surface_")
                self.add(wrong)
                result = self.check_ref(f'action "Fixture" exec {AVFX_SURFACES}', "регистр")
                self.assertEqual(wrong, result.target)
                self.assertIn(path, result.detail)
                self.assertIn(f"директивы {family}=да, файл {family}=нет", result.detail)
                self.rows = original

    def test_avfx_checks_each_sidecar_in_both_orders(self):
        preset = self.root / "baseq2" / AVFX_SURFACES
        original = preset.read_text().splitlines(keepends=True)
        for manifest_line, family, path in ((2, "q2sv", VOLUMES), (4, "q2dr", DRAWING)):
            existing = original[manifest_line]
            absent = existing.replace("04cfa792", "04cfa793")
            for missing_first in (True, False):
                with self.subTest(family=family, missing_first=missing_first):
                    lines = [absent, existing] if missing_first else [existing, absent]
                    digest = sha256("".join(lines).encode()).hexdigest()
                    preset.write_text("".join(original[:manifest_line - 1]
                                              + [f"// {family}-set 1 2 {digest}\n", *lines]
                                              + original[manifest_line + 1:]))
                    result = self.check_ref(f'action "Fixture" exec {AVFX_SURFACES}', "отказ")
                    line = manifest_line + (1 if missing_first else 2)
                    self.assertIn(f"baseq2/{AVFX_SURFACES}:{line}:", result.detail)
                    self.assertIn(path.replace("04cfa792", "04cfa793"), result.detail)

    def test_avfx_directives_with_field_whitespace(self):
        preset = self.root / "baseq2" / AVFX_SURFACES
        text = preset.read_text().replace("// q2sv baseq2", "// q2sv  baseq2")
        text = text.replace("// q2dr-set 1 1", "// q2dr-set 1\t1")
        preset.write_text(text)
        result = self.check_ref(f'action "Fixture" exec {AVFX_SURFACES}', "точно")
        self.assertIn("директивы q2sv=да, файл q2sv=да", result.detail)
        self.assertIn("директивы q2dr=да, файл q2dr=да", result.detail)
        preset.write_text(text.replace("// q2sv  baseq2", "// q2sv\tbaseq2"))
        result = self.check_ref(f'action "Fixture" exec {AVFX_SURFACES}', "отказ")
        self.assertIn("директивы q2sv=нет", result.detail)
        preset.write_text(text.replace("04cfa792 1", "04cfa792 UNKNOWN", 1))
        with self.assertRaisesRegex(ValueError, "v_p_d_dsv_q1.cfg:3:"):
            self.check_ref(f'action "Fixture" exec {AVFX_SURFACES}', "отказ")

    def test_scripts_and_intro(self):
        index = self.index()
        scripts = {target.name: target for target in index.scripts("baseq2")}
        nested, = script_refs(scripts["menu.menu2"])
        self.assertEqual(("test.cfg", 6), (nested.operand, nested.line))
        result = resolve(index, "baseq2", nested)
        self.assertEqual("baseq2/pak8.pak!test.cfg", result.target)
        tracks = list(intro_results(index))
        self.assertEqual(2, len(tracks))
        for result in tracks:
            self.assertEqual("точно", result.status)
            self.assertIsNone(index.find(result.reference.operand)[0])
        self.assertIsNone(index.find("pics/__q2prox_native_menu_font.png")[0])
        pack(self.root / "baseq2/pak8.pak", {"test.cfg": b"exec missing.cfg\n"})
        index = self.index()
        script = next(target for target in index.scripts("baseq2") if target.name == "test.cfg")
        ref, = script_refs(script)
        self.assertEqual(("baseq2/pak8.pak!test.cfg", 1, "missing.cfg"),
                         (ref.source, ref.line, ref.operand))
        self.assertEqual("отказ", resolve(index, "baseq2", ref).status)

    def test_intro_separator_and_corrupt_directory(self):
        filename = self.root / "baseq2" / INTRO
        pack(filename, {r"music\q2prox_intro/en/demo.flac": b"fLaC",
                        "music/q2prox_intro/ru/demo.flac": b"fLaC"})
        index = self.index()
        self.assertTrue(any("отвергает обратную черту" in r.detail for r in intro_results(index)))
        filename.write_bytes(struct.pack("<4sii", b"PACK", 4096, 64))
        with self.assertRaisesRegex(ValueError, "неверный каталог PACK"):
            self.index()

    def test_short_intro_track(self):
        pack(self.root / "baseq2" / INTRO, {"music/q2prox_intro/en/demo.flac": b"en",
                                           "music/q2prox_intro/ru/demo.flac": b"fLaC"})
        short, valid, pool = intro_results(self.index())
        self.assertEqual(("отказ", "music/q2prox_intro/en/demo.flac"), (short.status, short.reference.operand))
        self.assertIn("короче четырёх байт", short.detail)
        self.assertEqual("точно", valid.status)
        self.assertEqual("отказ", pool.status)

    def test_intro_entry_bounds(self):
        filename = self.root / "baseq2" / INTRO
        header = struct.pack("<4sII", b"PACK", 16, 64)
        for name, offset in ((b"x" * 56, 12), (b"music/q2prox_intro/en/demo.flac", 0),
                             (b"music/q2prox_intro/en/demo.flac", 14)):
            with self.subTest(name=name, offset=offset):
                filename.write_bytes(header + b"fLaC" + struct.pack("<56sII", name, offset, 4))
                with self.assertRaisesRegex(ValueError, "неверные границы или имя записи интро"):
                    self.index()

    def test_loose_intro_archive_case(self):
        correct_name = "baseq2/" + INTRO
        wrong_name = "baseq2/" + INTRO.upper()
        self.rows = [row for row in self.rows if row[0] != correct_name]
        self.add(wrong_name, (self.root / correct_name).read_bytes())
        result, = intro_results(self.index())
        self.assertEqual(("регистр", wrong_name), (result.status, result.target))

    def test_intro_archive_macro(self):
        header = self.root / "src/client/sound/q2prox_startup_intro_manifest.h"
        header.parent.mkdir(parents=True)
        header.write_text('\n#define Q2PROX_STARTUP_INTRO_PAK_REL "q2pro-x/absent.pak"\n')
        ref = intro_reference(self.root)
        result, = intro_results(ResourceIndex(self.rows, None, ref))
        self.assertEqual(("отказ", 2, "q2pro-x/absent.pak"), (result.status, ref.line, ref.operand))

    def test_intro_rejects_compound_macro(self):
        header = self.root / "src/client/sound/q2prox_startup_intro_manifest.h"
        header.parent.mkdir(parents=True)
        header.write_text(f'\n#define Q2PROX_STARTUP_INTRO_PAK_REL "{INTRO}" ".bak"\n')
        with self.assertRaisesRegex(ValueError, "q2prox_startup_intro_manifest.h:2:"):
            intro_reference(self.root)

    def test_long_loose_include(self):
        path = "menus/" + "a" * 60 + ".menu2"
        self.add("baseq2/" + path)
        self.assertEqual("baseq2/" + path, self.check_ref(f"include {path}", "точно").target)
        self.check_ref(f'action "Fixture" exec {path}', "отказ")

    def test_demo_and_weapon(self):
        archive = self.root / "baseq2/pak8.pak"
        pack(archive, {"video/logo.ogv": b"OGV", "demos/demo1.dm2": b"DM2"})
        self.check_ref('action "Play" demomap logo.cin', "отказ")
        self.add("baseq2/video/logo.mp4")
        result = self.check_ref('action "Play" demomap logo.cin', "точно")
        self.assertEqual("baseq2/video/logo.mp4", result.target)
        result = self.check_ref('action "Play" demomap demo1.dm2', "точно")
        self.assertEqual("baseq2/pak8.pak!demos/demo1.dm2", result.target)
        result = self.check_ref("weapon w_railgun.md2", "внешний")
        self.assertIn("зависит от модели", result.detail)

    def test_demomap_checks_next_target(self):
        pack(self.root / "baseq2/pak8.pak", {"demos/demo1.dm2": b"DM2"})
        self.add("baseq2/video/logo.mp4")
        result = self.check_ref('action "Play" demomap demo1.dm2+absent_for_review', "отказ")
        self.assertEqual("demo1.dm2+absent_for_review", result.reference.operand)
        self.assertIn("maps/absent_for_review.bsp", result.detail)
        self.add("baseq2/maps/base1.bsp")
        self.check_ref('action "Play" demomap logo.cin+base1', "точно")

    def test_cfg_continued_exec_keeps_physical_line(self):
        path = self.root / "baseq2/test.cfg"
        for newline in (b"\n", b"\r\n"):
            with self.subTest(newline=newline):
                path.write_bytes(b"exec " + b"\\" + newline + AVFX_SURFACES.encode() + newline
                                 + b"exec " + b"\\" + newline + b"missing.cfg" + newline)
                refs = list(script_refs(Target("test.cfg", "fixture/test.cfg", path)))
                self.assertEqual([(2, AVFX_SURFACES), (4, "missing.cfg")],
                                 [(ref.line, ref.operand) for ref in refs])
                index = self.index()
                self.assertEqual(["точно", "отказ"], [resolve(index, "baseq2", ref).status for ref in refs])
                path.write_bytes(b"exec file.cfg\\" + newline + b"exec another.cfg" + newline)
                refs = list(script_refs(Target("test.cfg", "fixture/test.cfg", path)))
                self.assertEqual([(1, "file.cfg\\"), (2, "another.cfg")],
                                 [(ref.line, ref.operand) for ref in refs])

    def add_family_sources(self):
        self.add("inc/common/common.h", b'#define COM_Q2PROX_DIR "q2pro-x"\n')
        self.add("src/client/ui/script.c",
                 b'#define Q2PROX_MENU2_NAME "full.menu2"\n'
                 b'#define Q2PROX_MENU2_MP_NAME "mp.menu2"\n'
                 b'#define Q2PROX_MENU2_PATH COM_Q2PROX_DIR "/" Q2PROX_MENU2_NAME\n'
                 b'#define Q2PROX_MENU2_MP_PATH COM_Q2PROX_DIR "/" Q2PROX_MENU2_MP_NAME\n')
        self.add("src/client/sound/main.c",
                 b'void S_MenuWeatherLoop(const char *bed, float gain)\n'
                 b'{\n    S_RegisterSound(va("q2prox/avfx/%s.wav", bed));\n}\n')
        return self.add("src/client/ui/menu_weather.c",
                        b'scenes[SKY_COUNT] = {\n'
                        b'    [ SKY_SNOW ] = { "snow", "absent_bed", 78 },\n'
                        b'    [SKY_RAIN] = {"rain", "rain_loop", 108, {255, 115, 52}},\n};\n')

    def test_weather_accounts_for_every_initializer(self):
        path = self.add_family_sources()
        weather = [ref for ref in families(self.root) if ref.consumer == "звук"]
        self.assertEqual([(2, "q2prox/avfx/absent_bed.wav"), (3, "q2prox/avfx/rain_loop.wav")],
                         [(ref.line, ref.operand) for ref in weather])
        self.assertEqual("отказ", resolve(self.index(), "baseq2", weather[0]).status)
        path.write_text(path.read_text().replace("[ SKY_SNOW ] = ", ""))
        with self.assertRaisesRegex(ValueError, "menu_weather.c:2:"):
            list(families(self.root))

    def test_weather_uses_live_call_in_weather_function(self):
        self.add_family_sources()
        path = self.root / "src/client/sound/main.c"
        path.write_text('void Other(void) { S_RegisterSound(va ( "outside/%s.wav", bed)); }\n'
                        'void S_MenuWeatherLoop(const char *bed, float gain) {\n'
                        '    /* S_RegisterSound(va("comment/%s.wav", bed)); */\n'
                        '    S_RegisterSound /* before args */ ( va( "absent/%s.wav" ,bed ) );\n'
                        '}\n')
        weather = [ref for ref in families(self.root) if ref.consumer == "звук"]
        self.assertEqual(["absent/absent_bed.wav", "absent/rain_loop.wav"],
                         [ref.operand for ref in weather])
        self.assertTrue(all(resolve(self.index(), "baseq2", ref).status == "отказ" for ref in weather))

    def test_weather_rejects_unsupported_template_at_call_line(self):
        self.add_family_sources()
        path = self.root / "src/client/sound/main.c"
        for template in ("%s_%s.wav", "%s_%d.wav", "%d.wav"):
            with self.subTest(template=template):
                path.write_text('void S_MenuWeatherLoop(const char *bed, float gain) {\n'
                                f'    S_RegisterSound(va("{template}", bed));\n'
                                '}\n')
                with self.assertRaisesRegex(ValueError, r"src/client/sound/main\.c:2:"):
                    list(families(self.root))

    def test_missing_path_macro_is_named(self):
        self.add_family_sources()
        path = self.root / "src/client/ui/script.c"
        path.write_text(path.read_text().replace('#define Q2PROX_MENU2_NAME "full.menu2"\n', ""))
        with self.assertRaisesRegex(ValueError, r"src/client/ui/script\.c:.*\bQ2PROX_MENU2_NAME\b"):
            list(families(self.root))

    def test_menu_path_macros_reject_compound_literals(self):
        self.add_family_sources()
        for source, line, macro in (("inc/common/common.h", 1, "COM_Q2PROX_DIR"),
                                    ("src/client/ui/script.c", 1, "Q2PROX_MENU2_NAME"),
                                    ("src/client/ui/script.c", 2, "Q2PROX_MENU2_MP_NAME")):
            with self.subTest(macro=macro):
                path = self.root / source
                original = path.read_text()
                lines = original.splitlines(keepends=True)
                lines[line - 1] = lines[line - 1].rstrip() + ' ".ru"\n'
                path.write_text("".join(lines))
                try:
                    with self.assertRaisesRegex(ValueError, f"{source}:{line}:.*{macro}"):
                        list(families(self.root))
                finally:
                    path.write_text(original)


if __name__ == "__main__":
    unittest.main()
