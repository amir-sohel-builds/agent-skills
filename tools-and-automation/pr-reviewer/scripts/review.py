#!/usr/bin/env python3
"""PR Reviewer: a first-pass security review of a pull request diff or a set of files.

Modes:
  --diff FILE    Review a unified diff (added lines only).
  --files PATH   Review files or directories (all lines). Repeatable.
  --exclude PATH Skip a file or directory. Repeatable.
  --output FILE  Also write the review markdown to a file.

Exit 0: APPROVE or COMMENT. Exit 1: REQUEST CHANGES. Exit 2: bad input.

Design rules:
  - Python standard library only. No network, no model, no dependencies.
  - It reads text. It never executes, imports, or builds the code it reviews.
  - Same input, same output, every time. Findings are sorted.
  - Critical and High are for high-confidence, exploitable patterns only.
    Anything the bot cannot prove becomes a question for a human.
  - A clean review is not proof the code is safe.

Suppression: put this on the flagged line, naming the rule and a reason:
  pr-review: allow <rule-id> because <reason of at least ten characters>
Suppressed findings are still listed. A suppression added in the same PR
never earns APPROVE: the verdict is at least COMMENT so a human confirms it.
"""
import argparse
import os
import re
import sys
from collections import namedtuple

FOOTER = "Reviewed by PR Reviewer bot, created by Amir Sohel (TPM)"
DISCLAIMER = ("A clean review is not proof the code is safe. The bot matches fixed patterns "
              "in added lines. It cannot see data flow, runtime config, or intent. A human still approves.")

MAX_DIFF_BYTES = 5_000_000   # bigger diffs fail closed: a human reviews them
MAX_FILE_BYTES = 2_000_000   # files mode skips bigger files and says so
MAX_LINE_SCAN = 4000         # only the start of very long lines is scanned
MAX_SHOWN = 40               # findings shown per severity, to stay under the comment size limit
MAX_LINE_SHOWN = 160

SEVERITIES = ("Critical", "High", "Medium", "Low")
SEV_REASON = {
    "Critical": "a live credential or an exploitable pattern as written. Fix before merge.",
    "High": "a high-confidence pattern that is exploitable when its input is attacker controlled. Fix before merge.",
    "Medium": "risky, but the impact depends on context the bot cannot see. A human decides.",
    "Low": "hygiene. It does not block.",
}
STRIDE = {"S": "Spoofing", "T": "Tampering", "R": "Repudiation",
          "I": "Information disclosure", "D": "Denial of service", "E": "Elevation of privilege"}

CODE_EXTS = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".rb", ".go",
             ".java", ".kt", ".php", ".c", ".cpp", ".cs", ".rs", ".scala", ".swift", ".m", ".mm"}
KEY_EXTS = {".pem", ".key", ".p12", ".pfx", ".jks"}
DEP_FILES = {"package.json", "pipfile", "pyproject.toml", "setup.py", "setup.cfg", "go.mod",
             "gemfile", "pom.xml", "build.gradle", "build.gradle.kts", "cargo.toml", "composer.json"}
LOCK_FILES = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "pipfile.lock",
              "go.sum", "gemfile.lock", "cargo.lock", "composer.lock"}
SKIP_EXTS = {".pyc", ".zip", ".png", ".jpg", ".jpeg", ".gif", ".pdf", ".ico", ".woff", ".woff2", ".gz"}

# Rule fields:
#   id, sev, dim, stride, scopes: which files it applies to
#   pat: the pattern. guard: skip the line when it matches. need: the line must also match.
#   why, fix, cwe. secret: redact the match when the line is printed.
Rule = namedtuple("Rule", "id sev dim stride scopes pat guard need why fix cwe secret")


def R(rid, sev, dim, stride, scopes, pat, why, fix, cwe, guard=None, need=None, secret=False):
    return Rule(rid, sev, dim, stride, scopes, re.compile(pat), re.compile(guard) if guard else None,
                re.compile(need) if need else None, why, fix, cwe, secret)


Q = r"""["']"""
KV_LINE = r"""^\s*-?\s*[A-Za-z_][\w-]*\s*:\s*["']?\$\{\{[^}]*\}\}["']?\s*$"""
UNTRUSTED_CTX = (r"\$\{\{[^}]*(?:github\.head_ref|github\.event\.(?:pull_request\.(?:title|body|head\.ref|head\.label"
                 r"|head\.repo\.default_branch)|issue\.(?:title|body)|comment\.body|review\.body|review_comment\.body"
                 r"|discussion\.(?:title|body)|pages\b|commits\b|head_commit\.(?:message|author|committer)"
                 r"|workflow_run\.(?:head_branch|display_title|head_commit)))")

RULES = [
    # 1. Secrets and credentials
    R("secret-aws-key", "Critical", "Secrets", "I", ("any",), r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b",
      "An AWS access key in the repo can be used by anyone who reads it.", "Revoke and rotate the key, then load it from a secret store.", 798, secret=True),
    R("secret-private-key", "Critical", "Secrets", "I", ("any",), r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
      "A private key in the repo lets anyone impersonate its owner.", "Remove it, rotate the key pair, keep keys in a secret store.", 321, secret=True),
    R("secret-github-token", "Critical", "Secrets", "I", ("any",), r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})",
      "A GitHub token gives repo or org access to whoever holds it.", "Revoke it now and use the workflow token or a secret.", 798, secret=True),
    R("secret-slack-token", "Critical", "Secrets", "I", ("any",), r"\bxox[baprs]-[A-Za-z0-9-]{10,}",
      "A Slack token can read and post as the app or user.", "Revoke it and load it from a secret store.", 798, secret=True),
    R("secret-stripe-live", "Critical", "Secrets", "I", ("any",), r"\b[rs]k_live_[0-9A-Za-z]{20,}",
      "A live payment key can move money.", "Roll the key in the provider dashboard and load it from a secret store.", 798, secret=True),
    R("secret-jwt", "High", "Secrets", "S", ("any",), r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
      "A signed token in source can be replayed until it expires.", "Remove it. Generate test tokens at test time with a test key.", 798, secret=True),
    R("secret-password", "High", "Secrets", "I", ("any",),
      r"""(?i)\b\w{0,40}(?:password|passwd|pwd)\w{0,40}["']?\s*[:=]\s*["'](?P<val>[^"'\s]{4,})["']""",
      "A password in source is readable by everyone with repo access, forever, in git history.", "Load it from a secret store or the environment.", 798, secret=True),
    R("secret-api-key", "High", "Secrets", "I", ("any",),
      r"""(?i)\b\w{0,40}(?:api[_-]?key|secret[_-]?key|client[_-]?secret|access[_-]?token|auth[_-]?token)\w{0,40}["']?\s*[:=]\s*["'](?P<val>[^"'\s]{8,})["']""",
      "A key or token in source is readable by everyone with repo access.", "Load it from a secret store or the environment.", 798, secret=True),
    R("secret-bearer", "High", "Secrets", "I", ("any",), r"(?i)\bauthorization[\"']?\s*[:=]?\s*[\"']?bearer\s+(?P<val>[A-Za-z0-9._~+/-]{20,}=*)",
      "A bearer token in source works for anyone who copies it.", "Read the token from a secret at runtime.", 798, secret=True),
    R("secret-url-credentials", "High", "Secrets", "I", ("any",), r"\b[a-z][a-z0-9+.-]{1,15}://[^/\s:@\"'`]{1,64}:(?P<val>[^/\s:@\"'`]{3,128})@",
      "Credentials inside a URL leak through logs, proxies, and error messages.", "Pass credentials separately, from a secret store.", 522, secret=True),

    # 2. Injection
    R("inject-eval", "High", "Injection", "TE", ("code",), r"(?<![\w.$])(?:eval|exec)\s*\(|\bnew\s+Function\s*\(",
      "eval, exec, and new Function run any code they are given.", "Parse the data instead (json, ast.literal_eval) or use a lookup table.", 95),
    R("inject-shell", "High", "Injection", "TE", ("code",),
      r"\bos\.(?:system|popen)\s*\(|\bsubprocess\.\w+\([^)]{0,400}shell\s*=\s*True|\bchild_process\.exec(?:Sync)?\s*\(|\bexec(?:Sync)?\s*\(\s*`[^`]{0,400}\$\{",
      "A shell string built from input lets an attacker add their own commands.", "Pass a list of arguments with no shell, for example subprocess.run([\"ls\", path]).", 78,
      guard=r"""\b(?:os\.(?:system|popen)|subprocess\.\w+)\(\s*(["'])[^"'{}%+]*\1\s*[,)]"""),
    R("inject-sql", "Medium", "Injection", "TI", ("code",),
      r"""\.(?:execute|executemany|raw|query)\s*\(\s*(?:text\(\s*)?(?:f["']|["'][^"'\n]{0,400}["']\s*(?:\+|%|\.format\()|`[^`]{0,400}\$\{)""",
      "SQL built from strings is injectable if any part comes from a user.", "Use parameters: cur.execute(\"... WHERE id = %s\", (user_id,)).", 89),
    R("inject-nosql-where", "Medium", "Injection", "TI", ("code",), r"""["']\$where["']\s*:""",
      "$where runs JavaScript inside the database.", "Use normal query operators instead of $where.", 943),
    R("inject-xss", "Medium", "Injection", "TI", ("code",),
      r"""\.(?:innerHTML|outerHTML)\s*\+?=\s*(?!\s*["'][^"'`$]*["']\s*;?\s*$)|\bdangerouslySetInnerHTML\b|\bdocument\.write(?:ln)?\s*\(|\binsertAdjacentHTML\s*\(""",
      "HTML built from data can run an attacker's script in the user's browser.", "Set textContent, or sanitize with a vetted library before inserting HTML.", 79),
    R("inject-unescaped-template", "Medium", "Injection", "TI", ("code", "template"),
      r"\bmark_safe\s*\(|\bMarkup\s*\(|\|\s*safe\b|\bautoescape\s*=\s*False|\{\{\{|\bv-html\s*=",
      "Turning off escaping lets user data become live HTML.", "Keep autoescape on and only mark constant HTML as safe.", 79),
    R("inject-ssti", "Medium", "Injection", "TE", ("code",), r"""\brender_template_string\s*\(\s*(?!["'])|\bjinja2\.Template\s*\(\s*(?!["'])""",
      "Rendering a template string built from data can run code on the server.", "Render a fixed template file and pass data as variables.", 1336),
    R("deser-unsafe", "High", "Injection", "TE", ("code",),
      r"\b(?:c?[Pp]ickle|dill|marshal)\.(?:loads?|Unpickler)\s*\(|\byaml\.(?:load|load_all|unsafe_load)\s*\((?![^)]{0,200}\b(?:C?SafeLoader|BaseLoader)\b)|\bjsonpickle\.decode\s*\(|\bObjectInputStream\s*\(|\bunserialize\s*\(",
      "These loaders can run code hidden in the data.", "Use json, yaml.safe_load, or a schema-checked format for anything you did not create.", 502),
    R("inject-xxe", "High", "Injection", "I", ("code",), r"\bresolve_entities\s*=\s*True|\bno_network\s*=\s*False|\bload_dtd\s*=\s*True",
      "XML external entities can read local files or call internal hosts.", "Use defusedxml, or keep entity resolution and network access off.", 611),

    # 3. Access control and SSRF
    R("ssrf-user-url", "High", "Access control", "IE", ("code",),
      r"""\b(?:requests|httpx|aiohttp|axios|got|urllib\.request)\.(?:get|post|put|patch|delete|head|request|urlopen)\s*\(\s*(?:f["'][^"'{]{0,200}\{\s*)?(?:request\.(?:args|GET|POST|form|json|values|query_params)|req\.(?:query|body|params))|\bfetch\s*\(\s*req\.(?:query|body|params)""",
      "The server fetches a URL the caller chose. That reaches internal services and cloud metadata.", "Allow only known hosts, resolve and block private IP ranges, and turn off redirects.", 918),
    R("ssrf-metadata-endpoint", "Medium", "Access control", "IE", ("code", "infra"),
      r"169\.254\.169\.254|\bmetadata\.google\.internal\b|100\.100\.100\.200|fd00:ec2::254|169\.254\.170\.2",
      "Cloud metadata endpoints hand out instance credentials.", "Do not call metadata directly. Use the cloud SDK and require IMDSv2 or the equivalent.", 918),
    R("cors-wildcard", "Medium", "Access control", "I", ("code", "infra"),
      r"""(?i)access-control-allow-origin["']?\s*[:,=]\s*["']\*["']|\ballow_origins\s*=\s*\[\s*["']\*["']|\borigins?\s*[:=]\s*["']\*["']|\bCORS\(\s*app\s*\)|CORS_(?:ORIGIN_)?ALLOW_ALL(?:_ORIGINS)?\s*=\s*True""",
      "Any website can call this API from a user's browser.", "List the exact origins that may call it.", 942),

    # 4. Authentication and sessions
    R("auth-jwt-unverified", "High", "Authentication", "S", ("code",),
      r"""["']verify_signature["']\s*:\s*False|\bjwt\.decode\([^)]{0,200}\bverify\s*=\s*False|\balgorithms?["']?\s*[:=]\s*\[[^\]]{0,100}["'](?i:none)["']|\balgorithm["']?\s*[:=]\s*["'](?i:none)["']""",
      "Without signature checks anyone can write their own token and log in as anyone.", "Verify the signature and pin the allowed algorithms.", 347),
    R("auth-token-in-url", "Medium", "Authentication", "I", ("code",),
      r"""["'`][^"'`]{0,300}[?&](?:access_token|token|api_?key|apikey|password|passwd|secret|session_?id)=(?:\{|\$\{|%s|["'`]\s*\+)""",
      "Tokens in URLs end up in logs, browser history, and referrer headers.", "Send tokens in a header or the request body.", 598),
    R("auth-cookie-flags", "Medium", "Authentication", "S", ("code",),
      r"""\b(?:secure|httponly|httpOnly)\s*[:=]\s*(?:False|false)\b|SESSION_COOKIE_(?:SECURE|HTTPONLY)\s*=\s*False|CSRF_COOKIE_SECURE\s*=\s*False""",
      "Session cookies without Secure or HttpOnly can be stolen.", "Set Secure, HttpOnly, and SameSite on session cookies.", 614, need=r"(?i)cookie|session"),
    R("auth-csrf-off", "Medium", "Authentication", "S", ("code",), r"@csrf_exempt\b|\bWTF_CSRF_ENABLED\s*=\s*False",
      "Without CSRF protection another site can submit forms as the user.", "Keep CSRF on. Exempt only endpoints that use a non-cookie auth header.", 352),

    # 5. Cryptography and data protection
    R("tls-verify-off", "High", "Cryptography", "TI", ("code",),
      r"\bverify\s*=\s*False|\bssl\._create_unverified_context\b|\bCERT_NONE\b|\bcheck_hostname\s*=\s*False|\brejectUnauthorized\s*:\s*false|NODE_TLS_REJECT_UNAUTHORIZED\s*[=:]\s*[\"']?0|\bInsecureSkipVerify\s*:\s*true|\bcurl\b[^|\n]{0,200}\s(?:-k|--insecure)\b",
      "With TLS checks off, anyone on the network path can read and change the traffic.", "Keep verification on. For a private CA, pass its bundle file.", 295, guard=r"(?i)jwt|verify_signature"),
    R("crypto-weak-hash", "Medium", "Cryptography", "T", ("code",),
      r"""\bhashlib\.(?:md5|sha1)\s*\(|\bhashlib\.new\(\s*["'](?:md5|sha1)["']|\bcreateHash\(\s*["'](?:md5|sha1)["']|\bMessageDigest\.getInstance\(\s*"(?:MD5|SHA-?1)\"""",
      "MD5 and SHA1 are broken for security uses like signatures and passwords.", "Use SHA-256 or better. For passwords use bcrypt, scrypt, or argon2.", 328, guard=r"usedforsecurity\s*=\s*False"),
    R("crypto-weak-random", "Medium", "Cryptography", "S", ("code",),
      r"\brandom\.(?:random|randint|randrange|choice|choices|getrandbits|sample)\s*\(|\bMath\.random\s*\(",
      "This generator is predictable, so values made from it can be guessed.", "Use the secrets module (Python) or crypto.randomBytes / crypto.getRandomValues (JS).", 338,
      need=r"(?i)token|secret|passw|nonce|salt|\botp\b|api_?key|session|csrf|reset|invite|verif"),
    R("crypto-hardcoded-key", "High", "Cryptography", "I", ("code",),
      r"""\b(?:AES|DES|DES3|ARC4|Blowfish|ChaCha20)\.new\(\s*b?["']|\bFernet\(\s*b?["']|\bcreateCipheriv\(\s*["'][^"']{1,40}["']\s*,\s*["']""",
      "A key written in source protects nothing: everyone with the code has it.", "Load keys from a key management service or secret store.", 321),
    R("crypto-weak-cipher", "Medium", "Cryptography", "I", ("code",),
      r"""\bMODE_ECB\b|\bDES\.new\(|\bARC4\.new\(|\bcreateCipher\(|Cipher\.getInstance\(\s*"(?:DES|RC4|AES/ECB|AES)"\s*\)""",
      "ECB mode, DES, and RC4 leak patterns or are broken.", "Use AES-GCM or ChaCha20-Poly1305 from a vetted library.", 327),

    # 6. Dependencies and supply chain
    R("ci-unpinned-action", "High", "Supply chain", "TE", ("workflow",),
      r"""^\s*-?\s*uses:\s*["']?(?!\./|docker://)[\w.-]+/[\w./-]+@(?![0-9a-f]{40}\b)""",
      "A tag can be moved to malicious code. That has happened to popular actions.", "Pin to a full 40 character commit SHA with the version in a comment.", 829),
    R("supply-pipe-to-shell", "High", "Supply chain", "TE", ("code", "workflow", "docker"),
      r"\b(?:curl|wget)\b[^|\n]{0,300}\|\s*(?:sudo\s+)?(?:ba|z)?sh\b",
      "Piping a download into a shell runs whatever the server sends that day.", "Download, check a pinned checksum, then run.", 494),
    R("deps-extra-index", "Medium", "Supply chain", "T", ("deps", "code", "workflow", "docker"), r"--extra-index-url\b|\bextra-index-url\s*=",
      "An extra package index enables dependency confusion: a public package can shadow a private one.", "Use one index, or pin hashes with --require-hashes.", 427),
    R("deps-direct-url", "Medium", "Supply chain", "T", ("deps",), r"""git\+(?:https?|ssh)://|["']github:|https?://\S{1,300}\.(?:tar\.gz|tgz|zip|whl)\b""",
      "A dependency pulled from a URL or branch skips the registry and can change at any time.", "Depend on a released version, or pin the commit and hash.", 829),
    R("deps-install-script", "Medium", "Supply chain", "TE", ("deps",), r"""["'](?:pre|post)?install["']\s*:""",
      "Install scripts run on every machine that installs the package, including CI.", "Avoid install scripts. If one is needed, say why in the PR.", 506),
    R("deps-unpinned", "Low", "Supply chain", "T", ("reqs",),
      r"^\s*(?![#-])[A-Za-z0-9][A-Za-z0-9._-]{0,100}(?:\[[^\]]{0,100}\])?\s*(?:>=|>|~=|\*|;|$)",
      "An unpinned version installs whatever is newest, including a hijacked release.", "Pin exact versions, ideally with hashes.", 1357),
    R("docker-unpinned-base", "Low", "Supply chain", "T", ("docker",), r"^\s*FROM\s+(?!scratch\b)(?:--platform=\S+\s+)?[^\s@:]+(?::latest)?(?:\s|$)",
      "A floating base image changes under you.", "Pin a version tag, ideally a sha256 digest.", 1357),

    # 7. Resource exhaustion
    R("dos-no-timeout", "Medium", "Resource exhaustion", "D", ("code",),
      r"\brequests\.(?:get|post|put|patch|delete|head|options|request)\s*\(|\burlopen\s*\(",
      "A network call with no timeout can hang a worker forever. Enough of them take the service down.", "Pass timeout=, for example timeout=10.", 400,
      guard=r"\btimeout\s*="),
    R("dos-timeout-none", "Medium", "Resource exhaustion", "D", ("code",), r"\btimeout\s*=\s*None\b",
      "timeout=None waits forever.", "Set a finite timeout.", 400),
    R("dos-redos", "Medium", "Resource exhaustion", "D", ("code",), r"\([^()\n]{0,200}[+*]\)[+*{]",
      "A nested quantifier can take exponential time on a crafted string.", "Remove the nested repeat, bound the input length, or use a non-backtracking engine.", 1333,
      need=r"\bre\.\w+\(|RegExp\(|\.(?:match|test|replace|search|split)\(\s*/"),
    R("dos-unbounded-page", "Medium", "Resource exhaustion", "D", ("code",),
      r"\b(?:limit|page_size|per_page|size|count)\s*=\s*int\(\s*(?:request\.|req\.)",
      "The caller picks the page size, so one request can ask for every row.", "Clamp it: limit = min(int(...), 100).", 770, guard=r"\bmin\("),

    # 8. Errors, logging, observability
    R("err-leak", "Medium", "Errors and logging", "I", ("code",),
      r"\btraceback\.format_exc\(\)|\berr(?:or)?\.stack\b|\bstr\(\s*(?:e|exc|err|ex)\s*\)|\b(?:e|err)\.message\b",
      "Returning errors to the caller leaks internals that help an attacker.", "Log the detail on the server. Return a generic message with a request id.", 209,
      need=r"\b(?:return|jsonify|Response|HttpResponse|JsonResponse|abort)\b|res\.(?:send|json|status)"),

    # 9. Concurrency and correctness
    R("race-toctou", "Medium", "Concurrency", "T", ("code",), r"\bos\.access\s*\(|\btempfile\.mktemp\s*\(",
      "Check-then-use on files races: the file can change between the check and the use.", "Open the file and handle the error, or use tempfile.mkstemp / NamedTemporaryFile.", 367),

    # 10. Configuration, containers, cloud
    R("config-debug-server", "High", "Configuration", "E", ("code",), r"\.run\([^)]{0,200}\bdebug\s*=\s*True",
      "The debug server's console runs code for anyone who can reach it.", "Never ship debug=True. Read it from config and default to False.", 489),
    R("config-debug-setting", "Medium", "Configuration", "I", ("code",), r"^\s*DEBUG\s*=\s*True\b",
      "Debug mode shows stack traces and settings to users.", "Default to False and turn it on only in local config.", 489),
    R("config-world-writable", "Medium", "Configuration", "T", ("code", "infra", "docker"),
      r"\bchmod\s+(?:-R\s+)?(?:0?777|0?666|a\+w|o\+w)\b|\bchmod\([^,\n]{1,200},\s*0o?(?:777|666)\b",
      "World-writable files let any local user or process change them.", "Grant the least access that works, for example 640 or 750.", 732),
    R("container-privileged", "High", "Configuration", "E", ("infra", "docker", "code"), r"\bprivileged\s*:\s*true\b|--privileged\b",
      "A privileged container is root on the host.", "Drop privileged. Add only the specific capability you need.", 250),
    R("container-escalation", "Medium", "Configuration", "E", ("infra",),
      r"\ballowPrivilegeEscalation\s*:\s*true|\bhostNetwork\s*:\s*true|\bhostPID\s*:\s*true|\brunAsUser\s*:\s*0\b",
      "This weakens the wall between the container and the host.", "Run as non-root without host namespaces.", 250),
    R("cloud-public-write", "High", "Configuration", "TI", ("infra",), r"\bpublic-read-write\b",
      "Anyone on the internet can read and overwrite this storage.", "Make it private. Share through signed URLs.", 732),
    R("cloud-public-read", "Medium", "Configuration", "I", ("infra",), r"""\bacl\s*=\s*["']public-read["']|\bblock_public_(?:acls|policy)\s*=\s*false""",
      "Anyone on the internet can read this storage.", "Keep it private unless it only holds public assets. Say which in the PR.", 732),
    R("cloud-unencrypted", "Medium", "Configuration", "I", ("infra",), r"\b(?:storage_)?encrypted\s*=\s*false\b|\bencryption\s*=\s*false\b",
      "Data at rest is stored unencrypted.", "Turn on encryption at rest with a managed key.", 311),

    # 11. CI and workflow security
    R("ci-script-injection", "High", "CI and workflows", "TE", ("workflow",), UNTRUSTED_CTX,
      "Attacker-controlled text (titles, bodies, branch names) is pasted into a script and runs as code.", "Pass it through env: and read \"$VAR\" in the script.", 78, guard=KV_LINE),
    R("ci-secret-in-script", "High", "CI and workflows", "I", ("workflow",), r"\$\{\{\s*secrets\.\w+\s*\}\}",
      "A secret pasted into a script can leak in logs or to a changed command.", "Map it to env: and reference the variable.", 532, guard=KV_LINE),
    R("ci-write-all", "High", "CI and workflows", "E", ("workflow",), r"^\s*permissions\s*:\s*write-all\b",
      "The job token can change everything in the repo.", "Grant only the scopes the job needs.", 250),
    R("ci-privileged-trigger", "Medium", "CI and workflows", "E", ("workflow",),
      r"^\s*(?:pull_request_target|workflow_run)\s*:|^\s*on\s*:[^#\n]{0,200}\b(?:pull_request_target|workflow_run)\b|^\s*-\s*(?:pull_request_target|workflow_run)\s*$",
      "This trigger runs with the base repo's token and secrets while reacting to outside PRs.", "Never run PR code in it. Treat everything from the PR as data.", 829),
    R("ci-pr-head-checkout", "Medium", "CI and workflows", "TE", ("workflow",),
      r"\bref\s*:\s*\$\{\{\s*github\.event\.pull_request\.head\.(?:sha|ref)|refs/pull/|\bhead\.repo\.full_name\b|\bgh\s+pr\s+checkout\b|\ballow-unsafe-pr-checkout\s*:\s*true",
      "This checks out code from the PR. Fine in pull_request, dangerous in a privileged trigger.", "Only inspect PR code as data in privileged triggers. Never build or run it.", 829),

    # 12. Privacy. Logging of personal data is checked in code below. These rules cover apps that
    # run on the user's device and can see their screen, clipboard, input, camera, or location.
    R("privacy-screen-capture", "Medium", "Privacy and data", "I", ("code",),
      r"\bSCScreenshotManager\b|\bSCStream\b|\bSCShareableContent\b|\bCGWindowListCreateImage\b|\bCGDisplayCreateImage\b|\bdesktopCapturer\b|\bgetDisplayMedia\s*\(",
      "This captures the screen, which can show passwords, messages, and bank details from any app.",
      "Keep captures in memory until the user reviews them, leave your own windows out, and never send them off the device without asking.", 359),
    R("privacy-clipboard-write", "Medium", "Privacy and data", "I", ("code",),
      r"\b(?:NSPasteboard|UIPasteboard)\.general\.(?:setData|setString|writeObjects|declareTypes|setItems|addItems)\b|\bUIPasteboard\.general\.(?:string|image|items)\s*=(?!=)|\b[Pp]asteboard\.(?:setData|setString|writeObjects)\s*\(|\bnavigator\.clipboard\.write(?:Text)?\s*\(|\bclipboard\.write(?:Text|Image)?\s*\(|\bpbcopy\b",
      "Clipboard managers and other apps can read and keep anything put on the clipboard.",
      "Write to it only when the user asks, with an explicit Copy, and only what they need.", 200),
    R("privacy-clipboard-read", "Medium", "Privacy and data", "I", ("code",),
      r"\b(?:NSPasteboard|UIPasteboard)\.general\.(?:string|data|readObjects|pasteboardItems|items|image)\b(?!\s*=[^=])|\b[Pp]asteboard\.(?:string|data|readObjects)\s*\(|\bnavigator\.clipboard\.read(?:Text)?\s*\(|\bclipboard\.read(?:Text|Image)?\s*\(|\bpbpaste\b",
      "The clipboard often holds passwords and codes copied from other apps.",
      "Read it only when the user pastes, and never store or send what you read.", 200),
    R("privacy-blur-as-redaction", "Medium", "Privacy and data", "I", ("code",),
      r"\bCI(?:GaussianBlur|BoxBlur|DiscBlur|MotionBlur|Pixellate|HexagonalPixellate|Crystallize)\b|\bfilter\s*[:=]\s*[\"'`]blur\(",
      "Blur and pixelation can be reversed on text. If this hides sensitive content, it is not redaction.",
      "To redact, paint an opaque fill and flatten it into the exported image. Keep blur for looks only.", 212),
    R("privacy-input-control", "Medium", "Privacy and data", "TE", ("code",),
      r"\bCGEvent(?:Post|PostToPid|TapCreate)\b|\bCGEvent\.tapCreate\b|\.post\(\s*tap\s*:|\.postToPid\(|\bAXUIElement(?:PerformAction|SetAttributeValue)\b|\bAXIsProcessTrustedWithOptions\b|\bNSEvent\.addGlobalMonitorForEvents\b|\bIOHIDManager\w*\b|\b(?:robotjs|pyautogui|pynput)\b",
      "This types, clicks, scrolls, or watches input in other apps. With Accessibility or Input Monitoring it reaches everything the user can do.",
      "Ask for the permission only when the feature is used, act only on what the user picked, and stop when focus or the screen changes.", 284),
    R("privacy-sensor", "Medium", "Privacy and data", "I", ("code",),
      r"\bAVCaptureDevice\b|\bAVCaptureSession\b|\bAVAudioRecorder\b|\bCLLocationManager\b|\bgetUserMedia\s*\(|\bnavigator\.geolocation\b",
      "Camera, microphone, and location data are among the most personal data an app can read.",
      "Ask only when the feature is used, show when it is active, and keep the data on the device unless the user agrees.", 359),
    R("privacy-image-write", "Low", "Privacy and data", "I", ("code",),
      r"\bCGImageDestinationCreateWith(?:URL|Data)\b|\.pngData\(\)|\.jpegData\(|representation\(\s*using:\s*\.(?:png|jpeg)\b|\bUIImageWriteToSavedPhotosAlbum\b|\bPHAssetChangeRequest\b|\.to(?:PNG|JPEG)\(\)",
      "An image is encoded or written out. If it can hold screen or camera content, it can hold private data.",
      "Write it only after the user has reviewed it, through an explicit Save, and tell them where it went.", 359),

    # Quality
    R("quality-todo", "Low", "Quality", "", ("code",), r"\b(?:TODO|FIXME|HACK)\b",
      "A marker was left in the change.", "Do it now, or link a ticket with a date.", 0),
    R("quality-console-log", "Low", "Quality", "I", ("code",), r"\bconsole\.log\s*\(",
      "Debug output was left in.", "Remove it or use the app logger.", 0),
    R("quality-debugger", "Low", "Quality", "", ("code",), r"\bdebugger\s*;",
      "A debugger statement was left in.", "Remove it.", 0),
]
RULE_IDS = {r.id for r in RULES} | {
    "err-swallow", "log-sensitive", "secret-key-file", "secret-env-file", "ci-reviewer-changed",
    "ci-pwn-request", "deps-changed", "binary-file", "review-too-large", "file-too-large",
    "line-too-long", "bad-suppression"}

SPECIAL = {
    "err-swallow": ("Medium", "Errors and logging", "R", "A broad except that does nothing hides failures, so the code may fail open.",
                    "Catch the specific error, log it, and fail closed.", 390),
    "log-sensitive": ("Medium", "Privacy and data", "I", "A secret or personal data value is written to a log, where many people and systems can read it.",
                      "Log an id or a masked value instead.", 532),
    "secret-key-file": ("Critical", "Secrets", "I", "A private key file was added.", "Remove it and rotate the key.", 321),
    "secret-env-file": ("High", "Secrets", "I", "An environment file was committed. These usually hold real secrets.",
                        "Remove it, add it to .gitignore, commit a .env.example with fake values.", 538),
    "ci-reviewer-changed": ("High", "CI and workflows", "TE", "This changes CI or the review process itself, which runs with repo permissions.",
                            "A maintainer reviews it by hand, line by line.", 829),
    "ci-pwn-request": ("Critical", "CI and workflows", "TE", "A privileged trigger checks out PR code. A fork can run its code with the repo token and secrets.",
                       "Use pull_request for anything that builds or runs PR code.", 829),
    "deps-changed": ("Low", "Supply chain", "T", "A dependency manifest or lock file changed.", "Check each new package's name, publisher, and age.", 1357),
    "binary-file": ("Low", "Quality", "", "A binary file was added. The bot cannot read it.", "Review it by hand.", 0),
    "review-too-large": ("High", "Review process", "D", "The diff is too large to review automatically, so the bot fails closed.",
                         "Split the PR, or a maintainer reviews it by hand.", 400),
    "file-too-large": ("Low", "Review process", "", "The file was too large to scan.", "Review it by hand.", 0),
    "line-too-long": ("Low", "Review process", "", f"Only the first {MAX_LINE_SCAN} characters of this line were scanned.", "Review the rest by hand.", 0),
    "bad-suppression": ("Low", "Review process", "", "A suppression needs a rule id and a reason of at least ten characters.",
                        "Write: pr-review: allow <rule-id> because <reason>.", 0),
}

PLACEHOLDER = re.compile(r"""(?ix)^(?:\$\{[^}]*\}|\$\w+|\{\{[^}]*\}\}|<[^>]*>|%s|\{\w*\}|\*+|x+|\.+|
    changeme|change_me|example|examples?_?\w*|dummy|fake\w*|test(?:ing)?|redacted|placeholder|your\w*|none|null|
    password|passwd|pwd|secret|token|api_?key|xxx\w*|<redacted>|env|os\.environ\w*)$""")
SUPPRESS = re.compile(r"pr-review:\s*allow\s+([a-z0-9-]+)(?:\s+because\s+(\S.{9,}))?", re.I)
LOG_CALL = re.compile(r"\b(?:print|console\.(?:log|info|warn|error|debug)|log(?:ger|ging)?\.(?:debug|info|warning|warn|error|exception|critical))\s*\(")
SENSITIVE_NAME = re.compile(r"(?i)password|passwd|secret|api_?key|token|\bssn\b|social_security|card_?number|credit_?card|\bcvv\b|\bdob\b|date_of_birth|passport")
BROAD_EXCEPT = re.compile(r"^\s*except\s*(?:\(?\s*(?:Exception|BaseException)\s*\)?(?:\s+as\s+\w+)?)?\s*:\s*(?:pass|\.\.\.)?\s*(?:#.*)?$")
EMPTY_CATCH = re.compile(r"\bcatch\s*(?:\([^)]{0,80}\))?\s*\{\s*\}")
ROUTE = re.compile(r"""@\w+\.(?:route|get|post|put|patch|delete)\s*\(\s*["']([^"']{1,200})["']|\b(?:app|router)\.(?:get|post|put|patch|delete|all)\s*\(\s*["'`]([^"'`]{1,200})["'`]""")
MONEY = re.compile(r"\b(?:charge|refund|payout|transfer_funds|withdraw|capture_payment|debit|credit_account)\w*\s*\(")
HTTP_CALL = re.compile(r"\b(?:requests|httpx|axios|got|urllib\.request|aiohttp)\.\w+\s*\(|\bfetch\s*\(|\burlopen\s*\(")
HOST = re.compile(r"""https?://([A-Za-z0-9.-]{1,253})""")
AUTH_WORD = re.compile(r"(?i)\b(?:auth\w*|login(?:_required|\s*\()|logout|session(?:_?id|_?token|_?cookie)|(?:req|request)\.session|session\[|permission\w*|role\w*|acl|jwt|oauth\w*|is_admin|authorize\w*)\b")
# Device permissions (Screen Recording, Accessibility) are not user auth. Lines about them are not counted as auth.
OS_PERMISSION = re.compile(r"(?i)accessibility|screen ?(?:capture|recording)|\bAXIsProcess|CGPreflight|CGRequest|tccutil|privacy\s*&\s*security|input monitoring|\bTCC\b|UsageDescription|SMAppService|at login|login ?item|\bmacOS\b")
DEVICE_PRIVACY = {"privacy-screen-capture", "privacy-clipboard-write", "privacy-clipboard-read", "privacy-blur-as-redaction",
                  "privacy-input-control", "privacy-sensor", "privacy-image-write"}


def is_auth_line(line):
    return bool(AUTH_WORD.search(line)) and not OS_PERMISSION.search(line)
OPEN_CIDR = re.compile(r"0\.0\.0\.0/0|::/0")
DEP_KEYS = {"name", "version", "description", "scripts", "dependencies", "devdependencies", "peerdependencies",
            "optionaldependencies", "main", "license", "private", "type", "engines", "repository", "author",
            "keywords", "homepage", "bugs", "files", "bin", "module", "exports", "workspaces", "python", "project"}
DEP_NAME = re.compile(r"""^\s*["']?([A-Za-z@][\w@./-]{0,100})["']?\s*(?:[:=<>~!\[]|$)""")

Finding = namedtuple("Finding", "path line text sev rule name why fix cwe dim stride secret_span suppressed reason")


def norm(path):
    """Return the path with forward slashes and a leading slash, keeping dot folders like .github."""
    p = path.replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return "/" + p.lstrip("/")


def scopes_for(path):
    p = norm(path)
    base = os.path.basename(p).lower()
    ext = os.path.splitext(base)[1]
    s = {"any"}
    if ext in CODE_EXTS:
        s.add("code")
    if ext in (".yml", ".yaml") and ("/.github/workflows/" in p or base in ("action.yml", "action.yaml")):
        s.add("workflow")
    if ext in (".tf", ".hcl", ".yml", ".yaml", ".json") or base.startswith("dockerfile") or base.startswith("docker-compose"):
        s.add("infra")
    if base.startswith("dockerfile") or base.endswith(".dockerfile"):
        s.add("docker")
    if base in DEP_FILES or re.fullmatch(r"requirements[\w.-]*\.txt", base):
        s.add("deps")
    if re.fullmatch(r"requirements[\w.-]*\.txt", base):
        s.add("reqs")
    if ext in (".html", ".htm", ".jinja", ".jinja2", ".j2", ".hbs", ".vue"):
        s.add("template")
    return s


def make(path, line_no, text, rid, span=None, suppressed=False, reason=""):
    if rid in SPECIAL:
        sev, dim, stride, why, fix, cwe = SPECIAL[rid]
        name = rid
    else:
        r = next(r for r in RULES if r.id == rid)
        sev, dim, stride, why, fix, cwe, name = r.sev, r.dim, r.stride, r.why, r.fix, r.cwe, r.id
    return Finding(path, line_no, text, sev, rid, name, why, fix, cwe, dim, stride, span, suppressed, reason)


def suppression_for(line):
    m = SUPPRESS.search(line)
    if not m:
        return None, None
    return m.group(1).lower(), (m.group(2) or "").strip()


def log_sensitive(line):
    m = LOG_CALL.search(line)
    if not m:
        return False
    args = line[m.end():]
    for inner in re.findall(r"\{([^{}]{1,120})\}", args):
        if SENSITIVE_NAME.search(inner):
            return True
    for tok in re.findall(r"(?:^|[,+%(]\s*)([A-Za-z_][\w.\[\]'\"]{0,80})\s*(?=[,)]|$)", args):
        if not tok.startswith(("'", '"')) and SENSITIVE_NAME.search(tok):
            return True
    return False


def scan_line(path, line_no, line, scopes, prev=""):
    """Return findings for one line. Pure function of its inputs."""
    out = []
    long_line = len(line) > MAX_LINE_SCAN
    text = line[:MAX_LINE_SCAN]
    sup_rule, sup_reason = suppression_for(text)
    hits = []
    for r in RULES:
        if not scopes.intersection(r.scopes):
            continue
        m = r.pat.search(text)
        if not m:
            continue
        if r.guard and r.guard.search(text):
            continue
        if r.need and not r.need.search(text):
            continue
        if "val" in r.pat.groupindex and m.group("val") and PLACEHOLDER.match(m.group("val")):
            continue
        if r.id == "dos-no-timeout" and text[m.start():].count("(") > text[m.start():].count(")"):
            continue  # the call continues on the next line, where a timeout may be set
        hits.append((r.id, (m.span("val") if "val" in r.pat.groupindex else m.span()) if r.secret else None))
    if "code" in scopes:
        if BROAD_EXCEPT.match(text) and text.rstrip().endswith(("pass", "...")):
            hits.append(("err-swallow", None))
        elif text.strip() in ("pass", "...") and BROAD_EXCEPT.match(prev or "") and prev.rstrip().endswith(":"):
            hits.append(("err-swallow", None))
        elif EMPTY_CATCH.search(text):
            hits.append(("err-swallow", None))
        if log_sensitive(text):
            hits.append(("log-sensitive", None))
    for rid, span in hits:
        if sup_rule == rid and sup_reason:
            out.append(make(path, line_no, line, rid, span, True, sup_reason))
        else:
            out.append(make(path, line_no, line, rid, span))
    if sup_rule and (not sup_reason or sup_rule not in RULE_IDS):
        out.append(make(path, line_no, line, "bad-suppression"))
    if long_line:
        out.append(make(path, line_no, "", "line-too-long"))
    return out


def parse_diff(text):
    """Yield ("line", path, n, text) for added lines and ("binary", path) for binary files."""
    path = None
    new_no = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/.* b/(.*)$", line)
            path = m.group(1) if m else None
            continue
        if line.startswith("+++ "):
            p = line[4:].strip()
            if p.startswith("b/"):
                p = p[2:]
            path = None if p == "/dev/null" else p
            continue
        if line.startswith("--- ") or line.startswith("\\"):
            continue
        if line.startswith("@@ "):
            m = re.search(r"\+(\d+)", line)
            new_no = int(m.group(1)) if m else 0
            continue
        if line.startswith("Binary files "):
            if path:
                yield ("binary", path, 0, line)
            continue
        if path is None:
            continue
        if line.startswith("+"):
            yield ("line", path, new_no, line[1:])
            new_no += 1
        elif line.startswith("-"):
            continue
        else:
            new_no += 1


def file_level(path, lines_by_file):
    out = []
    p = norm(path)
    base = os.path.basename(p).lower()
    ext = os.path.splitext(base)[1]
    if ext in KEY_EXTS:
        out.append(make(path, 0, "", "secret-key-file"))
    if re.fullmatch(r"\.env(?:\.[\w-]+)?", base) and not re.search(r"\.(?:example|sample|template|dist)$", base):
        out.append(make(path, 0, "", "secret-env-file"))
    if any(s in p for s in ("/.github/workflows/", "/.github/scripts/", "/.github/actions/")):
        out.append(make(path, 0, "", "ci-reviewer-changed"))
    if base in DEP_FILES or base in LOCK_FILES or re.fullmatch(r"requirements[\w.-]*\.txt", base):
        out.append(make(path, 0, "", "deps-changed"))
    return out


def pwn_check(path, rules_hit):
    if "ci-privileged-trigger" in rules_hit and "ci-pr-head-checkout" in rules_hit:
        return [make(path, 0, "", "ci-pwn-request")]
    return []


def scan_diff(text):
    findings, added, files = [], 0, []
    if len(text.encode("utf-8", "replace")) > MAX_DIFF_BYTES:
        return [make("(whole diff)", 0, "", "review-too-large")], 0, 0, {}
    per_file = {}
    prev = {}
    for kind, path, n, line in parse_diff(text):
        if path not in per_file:
            per_file[path] = []
            files.append(path)
        if kind == "binary":
            findings.append(make(path, 0, line, "binary-file"))
            continue
        added += 1
        per_file[path].append((n, line))
        findings += scan_line(path, n, line, scopes_for(path), prev.get(path, ""))
        prev[path] = line
    for path in files:
        findings += file_level(path, per_file)
        findings += pwn_check(path, {f.rule for f in findings if f.path == path and not f.suppressed})
    return findings, added, len(files), per_file


def scan_files(paths, excludes):
    findings, checked = [], 0
    self_path = os.path.abspath(__file__)
    excludes = [os.path.normpath(e) for e in excludes]
    all_files = []
    for base in paths:
        if os.path.isfile(base):
            all_files.append(base)
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in (".git", "__pycache__", "node_modules"))
            for fn in sorted(filenames):
                all_files.append(os.path.join(dirpath, fn))
    for f in all_files:
        f = os.path.normpath(f)
        if any(f == e or f.startswith(e.rstrip("/") + "/") for e in excludes):
            continue
        if os.path.abspath(f) == self_path or os.path.splitext(f)[1].lower() in SKIP_EXTS:
            continue
        try:
            if os.path.getsize(f) > MAX_FILE_BYTES:
                findings.append(make(f, 0, "", "file-too-large"))
                continue
            with open(f, errors="replace") as fh:
                lines = fh.read().splitlines()
        except OSError:
            continue
        checked += 1
        scopes = scopes_for(f)
        prev = ""
        for i, line in enumerate(lines, 1):
            findings += scan_line(f, i, line, scopes, prev)
            prev = line
        if os.path.splitext(f)[1].lower() in KEY_EXTS:
            findings.append(make(f, 0, "", "secret-key-file"))
        findings += pwn_check(f, {x.rule for x in findings if x.path == f and not x.suppressed})
    return findings, checked


def verdict(findings, diff_mode):
    live = {f.sev for f in findings if not f.suppressed}
    if "Critical" in live or "High" in live:
        return "REQUEST CHANGES"
    if "Medium" in live or (diff_mode and any(f.suppressed and f.sev in ("Critical", "High", "Medium") for f in findings)):
        return "COMMENT"
    return "APPROVE"


def order(findings):
    rank = {s: i for i, s in enumerate(SEVERITIES)}
    return sorted(set(findings), key=lambda f: (rank[f.sev], f.path, f.line, f.rule))


def show(f):
    text = f.text
    if f.secret_span:
        a, b = f.secret_span
        text = text[:a] + text[a:a + 4] + "[redacted]" + text[b:]
    text = "".join(ch if ch.isprintable() else " " for ch in text.strip())
    if len(text) > MAX_LINE_SHOWN:
        text = text[:MAX_LINE_SHOWN] + " [cut]"
    return code_span(text)


def code_span(text):
    if not text:
        return ""
    fence = "``" if "`" in text else "`"
    return f"{fence} {text} {fence}" if fence == "``" else f"`{text}`"


def where(f):
    return code_span(f"{f.path}:{f.line}" if f.line else f.path)


def broader_picture(per_file, findings):
    areas = {}
    for path in per_file:
        s = scopes_for(path)
        low = path.lower()
        if "workflow" in s or "/.github/" in "/" + low:
            a = "CI and workflows"
        elif "deps" in s or os.path.basename(low) in LOCK_FILES:
            a = "Dependencies"
        elif "docker" in s or os.path.splitext(low)[1] in (".tf", ".hcl"):
            a = "Infrastructure and containers"
        elif re.search(r"(^|/)(tests?|spec|__tests__)/|_test\.|\.test\.|\.spec\.|test_", low):
            a = "Tests"
        elif "code" in s or "template" in s:
            a = "Application code"
        elif os.path.splitext(low)[1] in (".md", ".rst", ".txt"):
            a = "Docs"
        else:
            a = "Other files"
        areas[a] = areas.get(a, 0) + 1
    code_lines = [(p, n, l) for p, rows in per_file.items() if "code" in scopes_for(p) for n, l in rows]
    bounds = []
    if any(ROUTE.search(l) for _, _, l in code_lines):
        bounds.append("new HTTP endpoints (reachable from outside)")
    if any(HTTP_CALL.search(l) for _, _, l in code_lines):
        bounds.append("outbound network calls (data leaves the service)")
    if any(re.search(r"\.(?:execute|raw|query)\s*\(|\bSELECT\b|\bINSERT\b|\bUPDATE\b", l) for _, _, l in code_lines):
        bounds.append("database queries")
    if any(re.search(r"\bsubprocess\.|\bos\.system|child_process", l) for _, _, l in code_lines):
        bounds.append("shell or process execution")
    if any(is_auth_line(l) for _, _, l in code_lines):
        bounds.append("authentication, sessions, or permissions")
    if any(MONEY.search(l) for _, _, l in code_lines):
        bounds.append("money movement")
    if any(SENSITIVE_NAME.search(l) for _, _, l in code_lines):
        bounds.append("secrets or personal data fields")
    if any(f.rule in DEVICE_PRIVACY for f in findings if not f.suppressed):
        bounds.append("the user's screen, clipboard, input, camera, or location")
    if "CI and workflows" in areas:
        bounds.append("the CI pipeline, which holds the repo token")
    if "Dependencies" in areas:
        bounds.append("third-party packages")

    live = [f for f in findings if not f.suppressed]
    worst = []
    if any(f.dim == "Secrets" and f.sev in ("Critical", "High") for f in live):
        worst.append("A leaked credential works for anyone who reads this PR, even after the branch is deleted. Blast radius: whatever the credential can reach. Rotate it.")
    if "CI and workflows" in areas:
        worst.append("A CI change runs with the repo token on every future PR. Blast radius: the CI system and everything it can push or publish.")
    if "Dependencies" in areas:
        worst.append("A compromised package runs with the app's own privileges. Blast radius: every service and machine that installs it.")
    if "authentication, sessions, or permissions" in bounds:
        worst.append("A mistake in auth can let one user act as another. Blast radius: all users.")
    if "the user's screen, clipboard, input, camera, or location" in bounds:
        worst.append("Screen and clipboard data can hold anything the user had open, from any app. Blast radius: whatever was on screen or copied, plus control of other apps if input is posted.")
    if "new HTTP endpoints (reachable from outside)" in bounds:
        worst.append("A new endpoint can be called by anyone who reaches the service, as often as they like, unless it is protected and rate limited.")
    if not worst:
        worst.append("As far as the bot can see, the blast radius is limited to the changed module.")

    stride = {}
    for f in live:
        for ch in f.stride:
            stride[STRIDE[ch]] = stride.get(STRIDE[ch], 0) + 1
    fails = "At least one change swallows errors. Check that it fails closed and leaves no half-done work." \
        if any(f.rule == "err-swallow" for f in live) else "No swallowed errors in the added lines. The bot cannot see runtime failure paths."

    lines = ["## The broader picture\n"]
    lines.append("- **What changes:** " + (", ".join(f"{k} ({v})" for k, v in sorted(areas.items())) or "nothing readable") + ".")
    lines.append("- **Trust boundaries touched:** " + ("; ".join(bounds) if bounds else "none the bot can see") + ".")
    lines.append("- **Worst case:** " + " ".join(worst))
    lines.append("- **When it fails:** " + fails)
    lines.append("- **STRIDE:** " + (", ".join(f"{k} ({v})" for k, v in sorted(stride.items())) if stride else "no findings map to a threat") + ".")
    lines.append("")
    return lines


def questions(per_file, findings):
    qs = []
    routes, hosts, deps = [], set(), []
    money = auth = cidr = False
    for path, rows in sorted(per_file.items()):
        s = scopes_for(path)
        for n, line in rows:
            if "code" in s:
                m = ROUTE.search(line)
                if m:
                    routes.append(m.group(1) or m.group(2))
                if HTTP_CALL.search(line):
                    hosts.update(h.lower() for h in HOST.findall(line))
                money = money or bool(MONEY.search(line))
                auth = auth or is_auth_line(line)
            if "infra" in s and OPEN_CIDR.search(line):
                cidr = True
            if "deps" in s or os.path.basename(path).lower() in LOCK_FILES:
                m = DEP_NAME.match(line)
                if (m and "deps" in s and m.group(1).lower() not in DEP_KEYS
                        and not line.strip().startswith(("#", "-", "{", "}", "["))
                        and not line.rstrip().endswith(("{", "["))):
                    deps.append(m.group(1))
    for r in sorted(set(routes)):
        q = f"New endpoint {code_span(r)}: who may call it, and where are authentication, rate limiting, and payload size limits enforced on the server?"
        if re.search(r"<|\{|:\w", r):
            q += " It takes an id: show the server-side check that the caller owns that object."
        qs.append(q)
    if hosts:
        qs.append("Data leaves the service to " + ", ".join(code_span(h) for h in sorted(hosts)) + ". What data, and is sending it allowed?")
    if money:
        qs.append("This touches money movement. Is the operation idempotent, with an idempotency key, so a retry cannot apply it twice?")
    if auth:
        qs.append("Auth or permission logic changed. Which tests prove the deny path, and does it fail closed?")
    if cidr:
        qs.append("A rule opens to 0.0.0.0/0. Is it ingress or egress, and on which ports?")
    if deps:
        qs.append("Dependency lines changed: " + ", ".join(code_span(d) for d in sorted(set(deps))[:15]) + ". Check each name for typos, its publisher, and its age.")
    device = {f.rule for f in findings if not f.suppressed and f.rule in DEVICE_PRIVACY}
    if device:
        qs.append("This handles the user's screen, clipboard, input, camera, or location. What does the user see and approve "
                  "before anything is saved, copied, or sent? Is anything stored before they can review or redact it?")
    if "privacy-blur-as-redaction" in device:
        qs.append("Is the blur used to hide sensitive content? If so, is there a solid redaction that is flattened into the saved file?")
    if any(f.rule in ("ci-reviewer-changed", "ci-privileged-trigger") for f in findings):
        qs.append("This changes CI. Has a maintainer read every changed workflow line by hand?")
    if any(f.suppressed for f in findings):
        qs.append("This PR suppresses findings. A maintainer confirms each reason before merge.")
    if any(f.rule == "err-swallow" for f in findings if not f.suppressed):
        qs.append("Errors are swallowed. What does the user see, and what is logged or alerted, when this fails?")
    return qs


def render(findings, scope, diff_mode, per_file=None):
    findings = order(findings)
    live = [f for f in findings if not f.suppressed]
    sup = [f for f in findings if f.suppressed]
    counts = {s: sum(1 for f in live if f.sev == s) for s in SEVERITIES}
    v = verdict(findings, diff_mode)
    out = ["# PR Review\n", f"## Verdict: {v}\n"]
    out.append(f"{scope}. Found {len(live)} findings: {counts['Critical']} critical, {counts['High']} high, "
               f"{counts['Medium']} medium, {counts['Low']} low. Suppressed: {len(sup)}.\n")
    if diff_mode and per_file is not None:
        out += broader_picture(per_file, findings)
    top, seen = [], set()
    for f in live:
        if f.sev in ("Critical", "High", "Medium") and f.rule not in seen:
            seen.add(f.rule)
            top.append(f)
        if len(top) == 3:
            break
    if top:
        out.append("## Top risks\n")
        for i, f in enumerate(top, 1):
            out.append(f"{i}. {f.sev}, {where(f)}: {f.why}")
        out.append("")
    if not live:
        out.append("No findings in the added lines.\n" if diff_mode else "No findings.\n")
    for sev in SEVERITIES:
        group = [f for f in live if f.sev == sev]
        if not group:
            continue
        out.append(f"## {sev}\n")
        out.append(f"{sev} means {SEV_REASON[sev]}\n")
        for f in group[:MAX_SHOWN]:
            cwe = f" CWE-{f.cwe}." if f.cwe else ""
            out.append(f"- {where(f)} **{f.rule}** ({f.dim}). {f.why} Fix: {f.fix}{cwe}")
            if f.text.strip():
                out.append(f"  {show(f)}")
        if len(group) > MAX_SHOWN:
            out.append(f"- and {len(group) - MAX_SHOWN} more {sev.lower()} findings. Run the scanner locally for the full list.")
        out.append("")
    if sup:
        out.append("## Suppressed by an inline comment\n")
        out.append("A maintainer confirms each one. A suppression added in this PR keeps the verdict at COMMENT or above.\n")
        for f in sup[:MAX_SHOWN]:
            out.append(f"- {where(f)} **{f.rule}** ({f.sev}). Reason given: {code_span(f.reason[:120])}")
        out.append("")
    if diff_mode and per_file is not None:
        qs = questions(per_file, findings)
        if qs:
            out.append("## Questions for the author\n")
            out += [f"- {q}" for q in qs]
            out.append("")
    out.append("---\n")
    out.append(DISCLAIMER + "\n")
    out.append(FOOTER)
    out.append("")
    return "\n".join(out), v


def main():
    p = argparse.ArgumentParser(description="Review a PR diff or files for security and quality.")
    p.add_argument("--diff", default=None)
    p.add_argument("--files", nargs="*", default=[])
    p.add_argument("--exclude", action="append", default=[])
    p.add_argument("--output", default=None)
    args = p.parse_args()
    if args.diff:
        try:
            if os.path.getsize(args.diff) > MAX_DIFF_BYTES:
                findings, added, nfiles, per_file = [make("(whole diff)", 0, "", "review-too-large")], 0, 0, {}
            else:
                with open(args.diff, errors="replace") as f:
                    findings, added, nfiles, per_file = scan_diff(f.read())
        except OSError as e:
            print(f"Cannot read the diff: {e}", file=sys.stderr)
            sys.exit(2)
        text, v = render(findings, f"Checked {added} added lines across {nfiles} files", True, per_file)
    elif args.files:
        findings, checked = scan_files(args.files, args.exclude)
        text, v = render(findings, f"Checked {checked} files", False)
    else:
        p.error("give --diff or --files")
    if args.output:
        with open(args.output, "w") as f:
            f.write(text)
    print(text)
    sys.exit(1 if v == "REQUEST CHANGES" else 0)


if __name__ == "__main__":
    main()
