"""Image completeness guard: every local module an image imports must be COPY'd into that image.

A Dockerfile COPY line is a hand-written whitelist. Forgetting a file there still builds, still
passes the unit tests (which run from the repo root, where every module exists), and only fails
at container start with ModuleNotFoundError. This test closes that gap statically: for each
Dockerfile in the repo root it parses the COPY'd files, walks the imports of every copied .py
(transitively), and fails if a module backed by `<name>.py` in the repo root was not copied.

Only names with a `<name>.py` in the repo root count, so stdlib and site-packages imports are
never flagged. Imports anywhere in the file are considered (including lazy imports inside
functions and try/except blocks): they raise at runtime just the same when the code path runs.

    python3 -m unittest tests.test_dockerfiles -v        (from the repo root)
"""
import ast
import glob
import json
import os
import shlex
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def dockerfiles():
    """`*.Dockerfile` in the repo root, plus a plain `Dockerfile` if present."""
    paths = sorted(glob.glob(os.path.join(ROOT, "*.Dockerfile")))
    plain = os.path.join(ROOT, "Dockerfile")
    if os.path.isfile(plain):
        paths.append(plain)
    return paths


def _instructions(text):
    """Yield (KEYWORD, args) per instruction, joining backslash continuations, dropping comments."""
    buf = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not buf and (not line or line.startswith("#")):
            continue
        if buf and line.startswith("#"):  # comment lines inside a continuation are ignored
            continue
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        buf += line
        parts = buf.split(None, 1)
        if parts:
            yield parts[0].upper(), parts[1] if len(parts) > 1 else ""
        buf = ""
    if buf.strip():
        parts = buf.split(None, 1)
        yield parts[0].upper(), parts[1] if len(parts) > 1 else ""


def copied_files(path):
    """Basenames of the build-context sources named in COPY/ADD instructions of a Dockerfile.

    Handles shell form and JSON (exec) form, skips `--flag` options, and skips `COPY --from=...`
    (those sources come from another stage or image, not the build context). The last argument
    is the destination and is not a source.
    """
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    names = set()
    for keyword, args in _instructions(text):
        if keyword not in ("COPY", "ADD"):
            continue
        args = args.strip()
        if args.startswith("["):
            tokens = json.loads(args)
        else:
            tokens = shlex.split(args)
        if any(t.startswith("--from") for t in tokens):
            continue
        tokens = [t for t in tokens if not t.startswith("--")]
        for src in tokens[:-1]:
            names.add(os.path.basename(src.rstrip("/")))
    return names


def imported_names(py_path):
    """Top-level module names referenced by `import x[.y]` and `from x[.y] import z` (absolute only)."""
    with open(py_path, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=py_path)
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def is_local_module(name):
    return os.path.isfile(os.path.join(ROOT, name + ".py"))


def missing_modules(dockerfile):
    """Sorted list of (module.py, imported_by.py) for local modules the image needs but lacks."""
    copied = copied_files(dockerfile)
    queue = sorted(f for f in copied if f.endswith(".py") and os.path.isfile(os.path.join(ROOT, f)))
    seen = set(queue)
    missing = {}
    while queue:
        current = queue.pop(0)
        for name in sorted(imported_names(os.path.join(ROOT, current))):
            if not is_local_module(name):
                continue
            mod = name + ".py"
            if mod not in copied:
                missing.setdefault(mod, current)
            # Recurse either way: a missing module's own local imports are needed too.
            if mod not in seen:
                seen.add(mod)
                queue.append(mod)
    return sorted(missing.items())


# ---------------------------------------------------------------------------
class TestDockerfileCopiesLocalImports(unittest.TestCase):
    def test_every_local_import_is_copied(self):
        problems = []
        for df in dockerfiles():
            for mod, by in missing_modules(df):
                problems.append(
                    "%s: %s is imported (by %s) but not in any COPY line"
                    % (os.path.basename(df), mod, by)
                )
        self.assertEqual(problems, [], "\n" + "\n".join(problems))

    def test_guard_is_not_vacuous(self):
        """The parser must actually see the neon-core image's sources, or the check above proves nothing."""
        names = [os.path.basename(p) for p in dockerfiles()]
        self.assertIn("neon_core.Dockerfile", names)
        copied = copied_files(os.path.join(ROOT, "neon_core.Dockerfile"))
        self.assertIn("neon_core.py", copied)
        self.assertIn("mailer", imported_names(os.path.join(ROOT, "neon_core.py")))
        self.assertTrue(is_local_module("mailer"))
        self.assertFalse(is_local_module("smtplib"))  # stdlib is never a local module


class TestParsers(unittest.TestCase):
    def test_copy_forms(self):
        import tempfile
        text = (
            "FROM x AS build\n"
            "# COPY ignored.py /app/\n"
            "COPY a.py \\\n"
            "     b.py /app/\n"
            "COPY --chown=1:1 sub/c.py /app/c.py\n"
            'COPY ["d.py", "/app/"]\n'
            "COPY --from=build /out/e.py /app/\n"
            "ADD f.py /app/\n"
        )
        with tempfile.NamedTemporaryFile("w", suffix=".Dockerfile", delete=False) as fh:
            fh.write(text)
        try:
            self.assertEqual(copied_files(fh.name), {"a.py", "b.py", "c.py", "d.py", "f.py"})
        finally:
            os.unlink(fh.name)


if __name__ == "__main__":
    unittest.main()
