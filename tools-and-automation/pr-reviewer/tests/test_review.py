"""Tests for the PR reviewer. Standard library only.

Every rule has a dirty line it must catch and at least one safe look-alike it must not.
Fake credentials are built at runtime, so this file holds no real-looking secret.
Run: python3 -m unittest discover -s tools-and-automation/pr-reviewer/tests
"""
import glob
import importlib.util
import os
import random
import subprocess
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "scripts", "review.py")
EXAMPLES = os.path.join(HERE, "..", "examples")
spec = importlib.util.spec_from_file_location("review", SCRIPT)
review = importlib.util.module_from_spec(spec)
spec.loader.exec_module(review)

AWS = "AKIA" + "Q" * 16
GH = "ghp_" + "a" * 36
SLACK = "xoxb-" + "1" * 12
STRIPE = "sk_" + "live_" + "a" * 24
STRIPE_TEST = "sk_" + "test_" + "a" * 24
JWT = "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12
PRIV = "-----BEGIN " + "RSA PRIVATE KEY-----"
WF = ".github/workflows/x.yml"
SHA40 = "3d3c42e5aac5ba805825da76410c181273ba90b1"

# (rule, path, dirty line, safe look-alike or list of them)
CASES = [
    ("secret-aws-key", "a.py", f'KEY = "{AWS}"', 'KEY = os.environ["AWS_ACCESS_KEY_ID"]'),
    ("secret-private-key", "k.txt", PRIV, "-----BEGIN PUBLIC KEY-----"),
    ("secret-github-token", "a.py", f'T = "{GH}"', 'T = os.environ["GITHUB_TOKEN"]'),
    ("secret-slack-token", "a.py", f'S = "{SLACK}"', 'S = os.environ["SLACK_TOKEN"]'),
    ("secret-stripe-live", "a.py", f'K = "{STRIPE}"', f'K = "{STRIPE_TEST}"'),
    ("secret-jwt", "a.py", f'T = "{JWT}"', 'prefix = "eyJ"'),
    ("secret-password", "a.py", 'password = "Winter2026pass"',
     ['password = "<your-password>"', 'password = os.environ["DB_PASSWORD"]', 'PASSWORD_FIELD = "password"', 'if password == "x":']),
    ("secret-api-key", "config.json", '"api_key": "abcd1234efgh5678"', ['"api_key": "${API_KEY}"', 'api_key = os.environ["API_KEY"]']),
    ("secret-bearer", "a.py", 'headers = {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz123"}',
     'headers = {"Authorization": f"Bearer {token}"}'),
    ("secret-url-credentials", "a.py", 'URL = "https://admin:S3cretPass@db.example.com"',
     ['URL = "https://${USER}:${PASS}@db.example.com"', 'URL = "https://db.example.com"']),
    ("inject-eval", "a.py", "return eval(expr)", ["model.eval()", "ast.literal_eval(expr)"]),
    ("inject-shell", "a.py", 'os.system("rm -rf " + path)',
     ['subprocess.run(["rm", "-rf", path])', 'os.system("clear")', 'subprocess.run("make build", shell=True)']),
    ("inject-sql", "a.py", 'cur.execute("SELECT * FROM t WHERE id=" + uid)',
     ['cur.execute("SELECT * FROM t WHERE id=%s", (uid,))', "cur.execute(query, params)"]),
    ("inject-nosql-where", "a.js", 'db.users.find({"$where": "this.age > " + age})', 'db.users.find({"age": {"$gt": age}})'),
    ("inject-xss", "a.js", "el.innerHTML = name;", ['el.innerHTML = "<b>Saved</b>";', "el.textContent = name;"]),
    ("inject-unescaped-template", "t.html", "<p>{{ bio|safe }}</p>", "<p>{{ bio }}</p>"),
    ("inject-ssti", "a.py", "return render_template_string(body)",
     'return render_template_string("<p>{{ name }}</p>", name=name)'),
    ("deser-unsafe", "a.py", "obj = pickle.loads(blob)",
     ["obj = json.loads(blob)", "cfg = yaml.safe_load(f)", "cfg = yaml.load(f, Loader=yaml.SafeLoader)"]),
    ("inject-xxe", "a.py", "parser = etree.XMLParser(resolve_entities=True)",
     "parser = etree.XMLParser(resolve_entities=False, no_network=True)"),
    ("ssrf-user-url", "a.py", 'r = requests.get(request.args["url"], timeout=5)',
     ['r = requests.get(ALLOWED[request.args["name"]], timeout=5)', 'r = requests.get("https://api.example.com", timeout=5)']),
    ("ssrf-metadata-endpoint", "a.py", 'URL = "http://169.254.169.254/latest/meta-data/"', 'URL = "http://10.0.0.5/health"'),
    ("cors-wildcard", "a.py", "CORS(app)", 'CORS(app, origins=["https://app.example.com"])'),
    ("auth-jwt-unverified", "a.py", 'claims = jwt.decode(t, options={"verify_signature": False})',
     'claims = jwt.decode(t, key, algorithms=["RS256"])'),
    ("auth-token-in-url", "a.py", 'url = f"https://api.example.com/v1?token={token}"', 'url = "https://api.example.com/v1?page=2"'),
    ("auth-cookie-flags", "a.py", 'resp.set_cookie("session", sid, secure=False)',
     ['resp.set_cookie("session", sid, secure=True, httponly=True)', "mail = smtplib.SMTP(host, secure=False)"]),
    ("auth-csrf-off", "a.py", "@csrf_exempt", "@login_required"),
    ("tls-verify-off", "a.py", "requests.get(url, verify=False, timeout=5)",
     ['requests.get(url, verify="/etc/ssl/ca.pem", timeout=5)', "jwt.decode(t, key, verify=False)"]),
    ("crypto-weak-hash", "a.py", "h = hashlib.md5(pw).hexdigest()", "h = hashlib.md5(body, usedforsecurity=False).hexdigest()"),
    ("crypto-weak-random", "a.py", "token = str(random.randint(0, 10**6))", ["delay = random.randint(1, 5)", "token = secrets.token_hex(16)"]),
    ("crypto-hardcoded-key", "a.py", 'c = AES.new(b"0123456789abcdef", AES.MODE_GCM)', "c = AES.new(key, AES.MODE_GCM)"),
    ("crypto-weak-cipher", "a.py", "c = AES.new(key, AES.MODE_ECB)", "c = AES.new(key, AES.MODE_GCM)"),
    ("ci-unpinned-action", WF, "      - uses: some-org/tool@v2",
     [f"      - uses: some-org/tool@{SHA40} # v2", "      - uses: ./.github/actions/local"]),
    ("supply-pipe-to-shell", "i.sh", "curl -fsSL https://get.example.com | bash", "curl -fsSLo install.sh https://get.example.com"),
    ("deps-extra-index", "requirements.txt", "--extra-index-url https://pypi.internal/simple", "--index-url https://pypi.org/simple"),
    ("deps-direct-url", "requirements.txt", "mylib @ git+https://github.com/x/y@main", "mylib==1.2.3"),
    ("deps-install-script", "package.json", '    "postinstall": "node setup.js",', '    "test": "node test.js",'),
    ("deps-unpinned", "requirements.txt", "requests>=2.0", ["requests==2.32.3", "-r base.txt", "# comment"]),
    ("docker-unpinned-base", "Dockerfile", "FROM python:latest", ["FROM python:3.12-slim", "FROM scratch"]),
    ("dos-no-timeout", "a.py", "r = requests.get(url)", ["r = requests.get(url, timeout=10)", "r = requests.get("]),
    ("dos-timeout-none", "a.py", "r = httpx.get(url, timeout=None)", "r = httpx.get(url, timeout=10)"),
    ("dos-redos", "a.py", 'P = re.compile(r"^(a+)+$")', ['P = re.compile(r"^a+$")', 'P = re.compile(r"^(\\d+,)*$")']),
    ("dos-unbounded-page", "a.py", 'limit = int(request.args.get("limit", 50))',
     'limit = min(int(request.args.get("limit", 50)), 100)'),
    ("err-leak", "a.py", "return jsonify(error=str(e)), 500", ['return jsonify(error="internal error"), 500', "print(str(e))"]),
    ("race-toctou", "a.py", "if os.access(p, os.W_OK):", 'with open(p, "w") as f:'),
    ("config-debug-server", "a.py", "app.run(debug=True)", ["app.run(debug=False)", 'app.run(debug=os.environ.get("D") == "1")']),
    ("config-debug-setting", "settings.py", "DEBUG = True", 'DEBUG = env.bool("DEBUG", default=False)'),
    ("config-world-writable", "s.sh", "chmod 777 /data", "chmod 750 /data"),
    ("container-privileged", "docker-compose.yml", "    privileged: true", "    privileged: false"),
    ("container-escalation", "k8s.yaml", "        allowPrivilegeEscalation: true", "        allowPrivilegeEscalation: false"),
    ("cloud-public-write", "b.tf", '  acl = "public-read-write"', '  acl = "private"'),
    ("cloud-public-read", "b.tf", '  acl = "public-read"', '  acl = "private"'),
    ("cloud-unencrypted", "db.tf", "  storage_encrypted = false", "  storage_encrypted = true"),
    ("ci-script-injection", WF, '        run: echo "${{ github.event.pull_request.title }}"',
     ["          TITLE: ${{ github.event.pull_request.title }}", '        run: echo "$TITLE"']),
    ("ci-secret-in-script", WF, "        run: deploy --token ${{ secrets.DEPLOY_TOKEN }}", "          DEPLOY_TOKEN: ${{ secrets.DEPLOY_TOKEN }}"),
    ("ci-write-all", WF, "permissions: write-all", "permissions: read-all"),
    ("ci-privileged-trigger", WF, "  pull_request_target:", "  pull_request:"),
    ("ci-pr-head-checkout", WF, "          ref: ${{ github.event.pull_request.head.sha }}",
     "          ref: ${{ github.event.pull_request.base.sha }}"),
    ("privacy-screen-capture", "C.swift", "let image = try await SCScreenshotManager.captureImage(contentFilter: f, configuration: c)",
     ["let screenshotName = \"capture.png\"", "let streamCount = 3"]),
    ("privacy-clipboard-write", "S.swift", "pasteboard.setData(png, forType: .png)",
     ["let pasteboardTypes = [NSPasteboard.PasteboardType.png]", "pasteboard.clearContents()"]),
    ("privacy-clipboard-read", "S.swift", "let s = NSPasteboard.general.string(forType: .string)",
     ["UIPasteboard.general.string = code", "let clipboardHint = \"Copied\""]),
    ("privacy-blur-as-redaction", "E.swift", 'guard let filter = CIFilter(name: "CIPixellate") else { return nil }',
     ['let filter = CIFilter(name: "CIColorControls")', ".blur(radius: 8)"]),
    ("privacy-input-control", "S.swift", "event.post(tap: .cghidEventTap)",
     ["NotificationCenter.default.post(name: .changed, object: nil)", "let location = NSEvent.mouseLocation"]),
    ("privacy-sensor", "V.swift", "let session = AVCaptureSession()", ['let cameraLabel = "Camera"']),
    ("privacy-image-write", "S.swift", "guard let dest = CGImageDestinationCreateWithURL(url as CFURL, type, 1, nil) else { throw e }",
     ['let fileName = "capture.png"']),
    ("quality-todo", "a.py", "# TODO: later", "# Note: later"),
    ("quality-console-log", "a.js", "console.log(user);", "logger.info(user);"),
    ("quality-debugger", "a.js", "debugger;", "const debuggerEnabled = false;"),
    ("err-swallow", "a.py", "except: pass", ["except ValueError: pass", "except Exception as e: raise"]),
    ("log-sensitive", "a.py", 'logger.info(f"login {user} pw={password}")',
     ['logger.info("token refreshed")', 'logger.info("user %s", user_id)']),
]


def read(path):
    with open(path) as f:
        return f.read()


def rules_on(path, line, prev=""):
    return {f.rule for f in review.scan_line(path, 1, line, review.scopes_for(path), prev) if not f.suppressed}


def run_cli(*args):
    p = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True)
    return p.returncode, p.stdout


class RuleCases(unittest.TestCase):
    def test_every_rule_has_a_case(self):
        covered = {c[0] for c in CASES}
        missing = {r.id for r in review.RULES} - covered
        self.assertEqual(missing, set(), "every rule needs a dirty line and a safe look-alike")

    def test_dirty_lines_fire(self):
        for rid, path, dirty, _ in CASES:
            with self.subTest(rule=rid):
                self.assertIn(rid, rules_on(path, dirty))

    def test_safe_lookalikes_do_not_fire(self):
        for rid, path, _, safe in CASES:
            for line in safe if isinstance(safe, list) else [safe]:
                with self.subTest(rule=rid, line=line):
                    self.assertNotIn(rid, rules_on(path, line))

    def test_two_line_swallow(self):
        self.assertIn("err-swallow", rules_on("a.py", "    pass", prev="    except Exception:"))
        self.assertNotIn("err-swallow", rules_on("a.py", "    pass", prev="    except KeyError:"))
        self.assertIn("err-swallow", rules_on("a.js", "} catch (e) {}"))

    def test_rules_stay_in_scope(self):
        self.assertNotIn("inject-eval", rules_on("README.md", "return eval(expr)"))
        self.assertNotIn("ci-script-injection", rules_on("notes.yml", 'run: echo "${{ github.head_ref }}"'))
        self.assertIn("ci-script-injection", rules_on("./.github/workflows/x.yml", 'run: echo "${{ github.head_ref }}"'))
        self.assertNotIn("privacy-screen-capture", rules_on("README.md", "Uses SCScreenshotManager to capture."))

    def test_device_permissions_are_not_user_auth(self):
        self.assertFalse(review.is_auth_line("// Ribbon needs Screen Recording permission"))
        self.assertTrue(review.is_auth_line("def login(user):"))


class Behaviour(unittest.TestCase):
    def test_redacts_secret_values(self):
        findings, _, _, per = review.scan_diff(f"diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1,2 @@\n+K = \"{GH}\"\n+password = \"Winter2026pass\"\n")
        text, _ = review.render(findings, "x", True, per)
        self.assertNotIn(GH, text)
        self.assertNotIn("Winter2026pass", text)
        self.assertIn("[redacted]", text)

    def test_markdown_from_the_pr_cannot_break_out(self):
        findings, _, _, per = review.scan_diff("diff --git a/@team`x`.py b/@team`x`.py\n+++ b/@team`x`.py\n@@ -0,0 +1 @@\n+eval(x) # `@admin` \x1b[31m\n")
        text, _ = review.render(findings, "x", True, per)
        self.assertIn("`` @team`x`.py:1 ``", text)
        self.assertNotIn("\x1b", text)

    def test_suppression_needs_rule_and_reason(self):
        ok = 'password = "Winter2026pass"  # pr-review: allow secret-password because test fixture, never deployed'
        no_reason = 'password = "Winter2026pass"  # pr-review: allow secret-password'
        wrong_rule = 'password = "Winter2026pass"  # pr-review: allow inject-eval because this is not the right rule'
        self.assertNotIn("secret-password", rules_on("a.py", ok))
        self.assertIn("secret-password", rules_on("a.py", no_reason))
        self.assertIn("bad-suppression", rules_on("a.py", no_reason))
        self.assertIn("secret-password", rules_on("a.py", wrong_rule))

    def test_suppression_in_a_pr_never_approves(self):
        line = 'password = "Winter2026pass"  # pr-review: allow secret-password because test fixture, never deployed'
        findings, _, _, _ = review.scan_diff(f"diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+{line}\n")
        self.assertEqual(review.verdict(findings, diff_mode=True), "COMMENT")
        self.assertEqual(review.verdict(findings, diff_mode=False), "APPROVE")

    def test_pwn_request_is_critical(self):
        d = ("diff --git a/.github/workflows/w.yml b/.github/workflows/w.yml\n+++ b/.github/workflows/w.yml\n@@ -0,0 +1,3 @@\n"
             "+  pull_request_target:\n+        with:\n+          ref: ${{ github.event.pull_request.head.sha }}\n")
        findings, _, _, _ = review.scan_diff(d)
        self.assertIn("ci-pwn-request", {f.rule for f in findings if f.sev == "Critical"})

    def test_every_workflow_change_needs_a_human(self):
        d = "diff --git a/.github/workflows/w.yml b/.github/workflows/w.yml\n+++ b/.github/workflows/w.yml\n@@ -0,0 +1 @@\n+name: ok\n"
        findings, _, _, _ = review.scan_diff(d)
        self.assertEqual(review.verdict(findings, True), "REQUEST CHANGES")

    def test_too_large_fails_closed(self):
        old = review.MAX_DIFF_BYTES
        try:
            review.MAX_DIFF_BYTES = 100
            findings, _, _, _ = review.scan_diff("diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1 @@\n+" + "x" * 200 + "\n")
        finally:
            review.MAX_DIFF_BYTES = old
        self.assertEqual(review.verdict(findings, True), "REQUEST CHANGES")
        self.assertEqual({f.rule for f in findings}, {"review-too-large"})

    def test_no_newline_marker_keeps_line_numbers(self):
        d = "diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -1,1 +1,2 @@\n x = 1\n\\ No newline at end of file\n+eval(y)\n"
        findings, _, _, _ = review.scan_diff(d)
        self.assertEqual([f.line for f in findings if f.rule == "inject-eval"], [2])

    def test_same_input_same_output(self):
        d = read(os.path.join(EXAMPLES, "pr.diff"))
        a = review.render(*review.scan_diff(d)[:1], "x", True, review.scan_diff(d)[3])[0]
        findings, _, _, per = review.scan_diff(d)
        random.Random(7).shuffle(findings)
        b = review.render(findings, "x", True, per)[0]
        self.assertEqual(a, b)

    def test_output_is_capped(self):
        lines = "".join(f"+eval(x{i})\n" for i in range(500))
        findings, _, _, per = review.scan_diff(f"diff --git a/a.py b/a.py\n+++ b/a.py\n@@ -0,0 +1,500 @@\n{lines}")
        text, _ = review.render(findings, "x", True, per)
        self.assertLess(len(text), 60000)
        self.assertIn("and 460 more high findings", text)

    def test_no_em_dashes_in_output(self):
        d = read(os.path.join(EXAMPLES, "pr.diff"))
        findings, _, _, per = review.scan_diff(d)
        text, _ = review.render(findings, "x", True, per)
        self.assertNotIn(chr(0x2014), text)
        for r in review.RULES:
            self.assertNotIn(chr(0x2014), r.why + r.fix)


class OwnPatternsAreFast(unittest.TestCase):
    """The scanner reads attacker-controlled text, so its own regexes must not backtrack badly."""

    def test_adversarial_lines(self):
        n = review.MAX_LINE_SCAN
        nasty = ["a" * n, "(" * n, "{" * n, "a=" * (n // 2), '"' * n, " " * n, "(a+" * (n // 3),
                 "requests.get(" + "x" * n, 'password = "' + "a" * n, "${{" * (n // 3), "logger.info(" + "{a}" * (n // 3),
                 "eyJ" + "a" * n, "https://" + "a:" * (n // 2), "-" * n, "FROM " + "a" * n, "@" * n + ":" * n]
        scopes = {"any", "code", "workflow", "infra", "docker", "deps", "reqs", "template"}
        for s in nasty:
            start = time.perf_counter()
            review.scan_line("x.py", 1, s, scopes, prev=s)
            took = time.perf_counter() - start
            with self.subTest(sample=s[:20]):
                self.assertLess(took, 0.5, f"{took:.2f}s on {s[:20]!r}")


class Examples(unittest.TestCase):
    """Each examples/dimensions/*.diff starts with: # expect: VERDICT | exit N | rules: a,b"""

    def test_dimension_examples(self):
        files = sorted(glob.glob(os.path.join(EXAMPLES, "dimensions", "*.diff")))
        self.assertGreaterEqual(len(files), 25)
        for path in files:
            with self.subTest(example=os.path.basename(path)):
                head = read(path).splitlines()[0].strip()
                _, spec = head.split("expect:", 1)
                verdict, code, rules = [p.strip() for p in spec.split("|")]
                want_rules = {r for r in rules.replace("rules:", "").split(",") if r.strip()}
                want_rules = {r.strip() for r in want_rules}
                got_code, out = run_cli("--diff", path)
                findings, _, _, _ = review.scan_diff(read(path))
                self.assertIn(f"## Verdict: {verdict}", out)
                self.assertEqual(got_code, int(code.split()[1]))
                self.assertEqual({f.rule for f in findings if not f.suppressed}, want_rules)

    def test_original_examples(self):
        code, out = run_cli("--diff", os.path.join(EXAMPLES, "pr.diff"))
        self.assertEqual(code, 1)
        self.assertIn("2 critical, 4 high, 0 medium, 1 low", out)
        code, out = run_cli("--diff", os.path.join(EXAMPLES, "clean.diff"))
        self.assertEqual(code, 0)
        self.assertIn("## Verdict: APPROVE", out)


if __name__ == "__main__":
    unittest.main()
