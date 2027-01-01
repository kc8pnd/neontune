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
import re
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


# ── shipped defaults carry no private address (CLAUDE.md: no user-specific values) ─────────────

SHIPPED = ("compose.yaml", "cyberpunk.conf", "neon_core.py", "scanner.py", "neon_ui.html", "index.html",
           "admin_api.py", "fp_gate.py", "deezer_api.py", "jamendo_api.py", "essentia_api.py",
           "soulseek.py", "mailer.py", "ingest.py", "library.py", "README.md")
RFC1918 = re.compile(r"(?<![\d.])(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}(?![\d.])")
# The one known exception: /deemix-api/ proxies a separate stack (deemix-dl) that is not a service
# of this compose file, so there is no name to use. Pinned here so it cannot spread.
KNOWN = {("cyberpunk.conf", "proxy_pass http://172.16.16.246:6595/;")}


def compose_services():
    """{service: {"ports": [...], "expose": [...], "env_file": [...], "environment": text}} by a
    plain text walk of compose.yaml (no YAML library needed)."""
    out, svc, key = {}, None, None
    with open(os.path.join(ROOT, "compose.yaml"), encoding="utf-8") as f:
        for line in f:
            body = line.split("#", 1)[0].rstrip()          # no value in compose.yaml contains "#"
            if not body.strip():
                continue
            ind = len(body) - len(body.lstrip())
            m = re.match(r"^  ([A-Za-z0-9_-]+):$", body)
            if m:
                svc, key = m.group(1), None
                out[svc] = {"ports": [], "expose": [], "env_file": [], "environment": ""}
            elif svc and ind == 4:
                key = body.strip().rstrip(":").split(":")[0]
            elif svc and ind >= 6 and key in ("ports", "expose", "env_file"):
                out[svc][key].append(body.strip().lstrip("- ").strip('"'))
            elif svc and ind >= 6 and key == "environment":
                out[svc]["environment"] += body.strip() + "\n"
    return out


class TestNoPrivateAddresses(unittest.TestCase):
    def test_no_rfc1918_literal_in_shipped_files(self):
        hits = []
        for name in SHIPPED:
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                for n, line in enumerate(f, 1):
                    if RFC1918.search(line) and (name, line.strip()) not in KNOWN:
                        hits.append(f"{name}:{n}: {line.strip()}")
        self.assertEqual(hits, [], "private address in a shipped file (use a service name, or empty)")

    def test_pattern_is_not_vacuous(self):
        for bad in ("http://172.16.16.246:9092", "10.0.0.1", "192.168.1.5:80", "172.31.0.2"):
            self.assertRegex(bad, RFC1918)
        for ok in ("172.15.0.1", "172.32.0.1", "8.8.8.8", "1.10.0.0.1", "v10.2.3.4.5"):
            self.assertNotRegex(ok, RFC1918)

    def test_core_defaults_are_service_names(self):
        import neon_core  # noqa: E402  (FP_GATE_URL is computed at import)
        if "NEON_CORE_FP_GATE_URL" not in os.environ:
            self.assertEqual(neon_core.FP_GATE_URL, "http://neontune-fp-gate:9092")
        env = compose_services()["neon-core"]["environment"]
        self.assertIn("${NEON_CORE_ESSENTIA_URL:-http://neontune-essentia:9094}", env)
        self.assertIn("${NEON_CORE_FP_GATE_URL:-http://neontune-fp-gate:9092}", env)


class TestInternalPortsNotPublished(unittest.TestCase):
    INTERNAL = {"neontune-admin": "9099", "neontune-fp-gate": "9092", "neontune-jamendo": "9093",
                "neontune-essentia": "9094", "neontune-deezer": "9091"}

    def test_sidecars_expose_but_do_not_publish(self):
        svcs = compose_services()
        for name, port in self.INTERNAL.items():
            self.assertEqual(svcs[name]["ports"], [], name)
            self.assertEqual(svcs[name]["expose"], [port], name)
        # LAN clients (Subsonic apps, the TV) still reach these two directly
        self.assertEqual(svcs["neontune"]["ports"], ["8082:80"])
        self.assertEqual(svcs["neon-core"]["ports"], ["${NEON_CORE_PORT:-4533}:4533"])

    def test_essentia_gets_the_internal_token_file(self):
        svcs = compose_services()
        for name in ("neon-core", "neontune-fp-gate", "neontune-essentia"):
            self.assertEqual(svcs[name]["env_file"], ["./neon-core/internal.env"], name)
            self.assertNotIn("NEON_INTERNAL_TOKEN", svcs[name]["environment"], name)   # never inline

    def test_nginx_reaches_services_by_name_at_request_time(self):
        with open(os.path.join(ROOT, "cyberpunk.conf"), encoding="utf-8") as f:
            conf = f.read()
        blocks = dict(re.findall(r"location\s+(/[a-z-]+/)\s*\{(.*?)\n    \}", conf, re.S))
        want = {"/rest/": "neon-core:4533", "/neon-api/": "neon-core:4533", "/core/": "neon-core:4533",
                "/admin-api/": "neontune-admin:9099", "/fp-api/": "neontune-fp-gate:9092",
                "/jamendo-api/": "neontune-jamendo:9093", "/essentia-api/": "neontune-essentia:9094",
                "/deezer-api/": "neontune-deezer:9091"}
        for loc, upstream in want.items():
            b = blocks[loc]
            self.assertIn("resolver 127.0.0.11 valid=30s ipv6=off;", b, loc)
            var = re.search(r"set \$(\w+) " + re.escape(upstream) + ";", b)
            self.assertIsNotNone(var, loc)
            self.assertRegex(b, r"proxy_pass http://\$" + var.group(1) + ";", loc)
        self.assertIn("proxy_set_header X-Forwarded-Prefix /core;", blocks["/core/"])
        self.assertIn("rewrite ^/neon-api/(.*)$ /api/$1 break;", blocks["/neon-api/"])
        self.assertIn("limit_except GET { deny all; }", blocks["/essentia-api/"])
        self.assertNotIn("rewrite", blocks["/rest/"])       # /rest/... goes through unchanged


if __name__ == "__main__":
    unittest.main()
