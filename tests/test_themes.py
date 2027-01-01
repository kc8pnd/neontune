"""Colour-theme guard for the client (index.html): static checks, no browser.

The palette is a set of CSS custom properties; every component tint is written as
`rgba(var(--<name>-rgb), a)` so a theme only has to swap hex + triplet pairs. These tests
keep it that way:

  * every theme block defines exactly the palette set of the default block, and each
    `--x-rgb` triplet is the same colour as its `--x` hex;
  * no literal tint of the neon palette creeps back in (it would stay cyan in every theme);
  * the picker offers one button per theme, the pre-paint script reads the key the picker
    writes, and theme -> theme-color mapping agrees with the CSS `--bg`;
  * the build markers (sw.js VERSION, index.html NEONTUNE_BUILD) are equal.

    python3 -m unittest tests.test_themes -v        (from the repo root)
"""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
THEMES = ("neon", "amber", "synthwave", "matrix")
BUILD = "39"


def read(name):
    with open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


HTML = read("index.html")
CSS = re.sub(r"/\*.*?\*/", "", HTML[HTML.index("<style>") + 7:HTML.index("</style>")], flags=re.S)


def blocks():
    """[(selector, {var: value})] for every top-level rule that declares custom properties."""
    out = []
    for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", CSS):
        decls = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", body))
        if decls:
            out.append((" ".join(sel.split(";")[-1].split()), decls))
    return out


def theme_blocks():
    """theme name -> declarations of the rule whose selector names html[data-theme="name"]."""
    found = {}
    for sel, decls in blocks():
        for name in re.findall(r'html\[data-theme="([\w-]+)"\]', sel):
            assert name not in found, "theme %s defined twice" % name
            found[name] = decls
    return found


def hex_to_triplet(h):
    h = h.strip().lstrip("#")
    return ",".join(str(int(h[i:i + 2], 16)) for i in (0, 2, 4))


class ThemeVariables(unittest.TestCase):
    def test_exactly_the_four_themes(self):
        self.assertEqual(sorted(theme_blocks()), sorted(THEMES))

    def test_default_block_is_root(self):
        # Without a data-theme attribute (or with an unknown one) the page is neon.
        root_palette = [d for s, d in blocks() if s.split(",")[0].strip() == ":root" and "--primary" in d]
        self.assertEqual(len(root_palette), 1)
        self.assertEqual(root_palette[0], theme_blocks()["neon"])

    def test_every_theme_defines_the_same_variable_set(self):
        themes = theme_blocks()
        base = set(themes["neon"])
        self.assertTrue({"--primary", "--primary-rgb", "--bg", "--bg-rgb"} <= base)
        for name, decls in themes.items():
            self.assertEqual(set(decls), base, name)

    def test_each_triplet_matches_its_hex(self):
        for name, decls in theme_blocks().items():
            for var, value in decls.items():
                if var.endswith("-rgb"):
                    hexvar = var[:-4]
                    self.assertIn(hexvar, decls, (name, var))
                    self.assertEqual(value.replace(" ", ""), hex_to_triplet(decls[hexvar]),
                                     "%s: %s does not match %s" % (name, var, hexvar))

    def test_neon_palette_unchanged(self):
        neon = theme_blocks()["neon"]
        self.assertEqual(
            {k: neon[k] for k in ("--bg", "--bg2", "--primary", "--secondary", "--accent", "--text", "--text-dim")},
            {"--bg": "#0a0a1a", "--bg2": "#1a1a2e", "--primary": "#00f0ff", "--secondary": "#ff00aa",
             "--accent": "#ffaa00", "--text": "#c0c0c0", "--text-dim": "#6a6a8a"})

    def test_theme_vars_are_not_redeclared_elsewhere(self):
        # A palette var set in a second rule would shadow or fight the theme blocks.
        palette = set(theme_blocks()["neon"])
        for sel, decls in blocks():
            if "data-theme" in sel:
                continue
            self.assertFalse(palette & set(decls), "palette var redeclared in %r" % sel)


class NoLiteralTints(unittest.TestCase):
    def test_no_neon_palette_literal_left(self):
        for lit in ("rgba(0,240,255", "rgba(255,0,170", "rgba(255,170,0",
                    "rgba(160,200,220", "rgba(106,106,138", "rgba(10,10,26", "rgba(26,26,46"):
            self.assertEqual(HTML.replace(" ", "").count(lit), 0, lit)

    def test_no_palette_hex_outside_the_theme_blocks(self):
        # Outside the palette rules, a neon hex may only be a JS fallback for a var lookup.
        palette_hex = {v.lower() for v in theme_blocks()["neon"].values() if v.startswith("#")}
        css_rest = re.sub(r"[^{}]*data-theme[^{}]*\{[^{}]*\}", "", CSS)
        for h in palette_hex:
            self.assertNotIn(h, css_rest.lower(), h)
        script = HTML[HTML.index("</style>"):]
        for m in re.finditer(r"'(#[0-9a-fA-F]{6})'", script):
            line = script[script.rfind("\n", 0, m.start()):script.find("\n", m.end())]
            if m.group(1).lower() in palette_hex:
                self.assertRegex(line, r"(getPropertyValue|\bv\('--|NEONTUNE_THEMES)", line.strip())


class Picker(unittest.TestCase):
    def test_one_button_per_theme(self):
        row = re.search(r'<div[^>]*id="nav-theme"[^>]*>(.*?)</div>', HTML, re.S)
        self.assertIsNotNone(row)
        buttons = re.findall(r"<button\b[^>]*>", row.group(1))
        self.assertEqual(len(buttons), len(THEMES))
        self.assertEqual(sorted(re.search(r'data-theme="(\w+)"', b).group(1) for b in buttons), sorted(THEMES))
        for b in buttons:
            self.assertIn('type="button"', b)
            self.assertIn("aria-pressed=", b)
            self.assertRegex(b, r'aria-label="\w+ theme"')
            self.assertNotIn("style=", b)

    def test_swatches_take_their_fill_from_the_theme_css(self):
        for name in THEMES:
            self.assertIn('.theme-swatch[data-theme="%s"]' % name, CSS)

    def test_prepaint_script_reads_the_key_the_picker_writes(self):
        head = HTML[:HTML.index("</head>")]
        pre = re.search(r"<script>(.*?)</script>", head, re.S)
        self.assertIsNotNone(pre, "no inline script in <head>")
        self.assertLess(pre.start(), head.index("<style>"), "pre-paint script must precede the CSS")
        read_key = re.search(r"localStorage\.getItem\('([^']+)'\)", pre.group(1)).group(1)
        key = re.search(r"const THEME_KEY = '([^']+)'", HTML).group(1)
        self.assertEqual(read_key, key)
        self.assertEqual(key, "neontune.theme")
        self.assertIn("localStorage.setItem(THEME_KEY", HTML)
        self.assertIn("data-theme", pre.group(1))

    def test_theme_color_map_matches_css_bg(self):
        m = re.search(r"var NEONTUNE_THEMES = \{([^}]*)\}", HTML)
        mapping = dict(re.findall(r"(\w+):\s*'(#[0-9a-fA-F]{6})'", m.group(1)))
        themes = theme_blocks()
        self.assertEqual(sorted(mapping), sorted(THEMES))
        for name, bg in mapping.items():
            self.assertEqual(bg.lower(), themes[name]["--bg"].lower(), name)
        self.assertIn('<meta name="theme-color" content="%s">' % mapping["neon"], HTML)

    def test_theme_is_not_an_account_pref(self):
        self.assertNotRegex(HTML, r"prefs\.theme|prefs\[['\"]theme")


class BuildMarkers(unittest.TestCase):
    def test_markers_equal_and_bumped(self):
        sw = re.search(r"const VERSION = '(\d+)'", read("sw.js")).group(1)
        client = re.search(r"const NEONTUNE_BUILD = '(\d+)'", HTML).group(1)
        self.assertEqual(sw, client)
        self.assertGreaterEqual(int(client), int(BUILD))


if __name__ == "__main__":
    unittest.main()
