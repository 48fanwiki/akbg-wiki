import base64
import hashlib
import logging
import os
import re
import shutil
import subprocess

log = logging.getLogger("mkdocs.hooks.build_hooks")

_ASSET_HASHES = {}
_SEEN_INLINE_SCRIPTS = []
_TRUSTED_TEMPLATE_SCRIPTS = set()
_UNAUTHORIZED_SCRIPTS = []
_GISCUS_ENABLED = False

_SCRIPT_TAG_RE = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
_SCRIPT_SRC_RE = re.compile(r"""\bsrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_SCRIPT_TYPE_RE = re.compile(r"""\btype\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
_ALLOWED_LOCAL_SRC_RE = re.compile(
    r"^(?:\.\./)*/?(?:assets/javascripts/[^\"'\s<>]+|javascripts/custom\.js(?:\?v=[0-9a-f]+)?)$"
)
_SAFE_SCOPE_BASE_RE = re.compile(r"^(?:\.|/|\.\.(?:/\.\.)*)$")
_SCOPE_MARKER = 'new URL("/",location)'


def _file_hash(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()[:8]


def on_config(config):
    """Compute content hashes for custom CSS/JS to bust stale browser/CDN cache."""
    global _GISCUS_ENABLED
    docs_dir = config["docs_dir"]
    _ASSET_HASHES.clear()
    _SEEN_INLINE_SCRIPTS.clear()
    _TRUSTED_TEMPLATE_SCRIPTS.clear()
    _UNAUTHORIZED_SCRIPTS.clear()
    giscus_cfg = (config.get("extra") or {}).get("giscus") or {}
    _GISCUS_ENABLED = bool(giscus_cfg.get("enabled"))
    for rel in ("stylesheets/extra.css", "javascripts/custom.js"):
        full = os.path.join(docs_dir, *rel.split("/"))
        if os.path.isfile(full):
            _ASSET_HASHES[rel] = _file_hash(full)
    return config


def _inspect_html_scripts(html: str, label: str, record_trusted: bool = False):
    """Audit all <script> tags in built HTML to block unauthorized XSS scripts."""
    for attrs, body in _SCRIPT_TAG_RE.findall(html):
        type_m = _SCRIPT_TYPE_RE.search(attrs)
        script_type = (type_m.group(1) or type_m.group(2) or type_m.group(3)).strip().lower() if type_m else ""
        src_m = _SCRIPT_SRC_RE.search(attrs)
        if script_type == "application/json" and not src_m:
            continue
        if src_m:
            src = (src_m.group(1) or src_m.group(2) or src_m.group(3)).strip()
            allowed_giscus = _GISCUS_ENABLED and src == "https://giscus.app/client.js"
            if not (_ALLOWED_LOCAL_SRC_RE.match(src) or allowed_giscus) or body.strip():
                _UNAUTHORIZED_SCRIPTS.append((label, f"external/hybrid script src={src!r}"))
            continue
        _SEEN_INLINE_SCRIPTS.append((label, body))
        if record_trusted:
            _TRUSTED_TEMPLATE_SCRIPTS.add(body)


def _sha256_csp_hash(script_body: str) -> str:
    digest = hashlib.sha256(script_body.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def _validate_scripts_and_compute_csp_hashes():
    """Verify every built inline script matches the pure-theme 404.html oracle and return CSP hashes."""
    if _UNAUTHORIZED_SCRIPTS:
        preview = "; ".join(f"{lbl}: {desc}" for lbl, desc in _UNAUTHORIZED_SCRIPTS[:5])
        raise RuntimeError(f"Unauthorized <script> tag(s) detected in built output: {preview}")

    if not _TRUSTED_TEMPLATE_SCRIPTS:
        log.warning("Pure-theme 404.html template scripts not collected; keeping static CSP hashes.")
        return None

    exact_trusted = set(_TRUSTED_TEMPLATE_SCRIPTS)
    scope_prefix = None
    scope_suffix = None
    for body in _TRUSTED_TEMPLATE_SCRIPTS:
        if body.startswith("__md_scope=") and _SCOPE_MARKER in body:
            scope_prefix, scope_suffix = body.split(_SCOPE_MARKER, 1)
            break

    verified_bodies = set(exact_trusted)
    bad_inline = []
    for label, body in _SEEN_INLINE_SCRIPTS:
        if body in exact_trusted:
            continue
        if (
            scope_prefix is not None
            and body.startswith(scope_prefix + 'new URL("')
            and body.endswith('",location)' + scope_suffix)
        ):
            base_part = body[len(scope_prefix + 'new URL("') : -len('",location)' + scope_suffix)]
            if _SAFE_SCOPE_BASE_RE.match(base_part):
                verified_bodies.add(body)
                continue
        bad_inline.append((label, body[:100]))

    if bad_inline:
        preview = "; ".join(f"{lbl}: {snip!r}" for lbl, snip in bad_inline[:5])
        raise RuntimeError(f"Unauthorized inline <script> detected in built output: {preview}")

    return sorted(_sha256_csp_hash(b) for b in verified_bodies)


_PRESERVE_TAG_RE = re.compile(
    r"(<(?:pre|code|script|style|textarea)\b[^>]*>.*?</(?:pre|code|script|style|textarea)>)",
    re.S | re.I,
)
_HTML_COMMENT_RE = re.compile(r"<!--(?!\[if).*?-->", re.S)


def _minify_html_whitespace(html: str) -> str:
    """Safely collapse Jinja/MkDocs indentation whitespace without altering pre/code/script blocks."""
    parts = _PRESERVE_TAG_RE.split(html)
    for i in range(0, len(parts), 2):
        chunk = _HTML_COMMENT_RE.sub("", parts[i])
        chunk = re.sub(r">\s*\n\s*<", "><", chunk)
        chunk = re.sub(r"\n[ \t]+", "\n", chunk)
        chunk = re.sub(r"\n{2,}", "\n", chunk)
        parts[i] = chunk
    return "".join(parts)


def on_post_page(output, page, config):
    """Append ?v=<hash> to custom CSS/JS references and minify HTML indentation whitespace."""
    for rel, digest in _ASSET_HASHES.items():
        output = re.sub(
            rf'((?:href|src)="[^"]*{re.escape(rel)})(")',
            rf"\1?v={digest}\2",
            output,
        )
    output = _minify_html_whitespace(output)
    _inspect_html_scripts(output, page.file.src_path, record_trusted=False)
    return output


def on_post_template(output, template_name, config):
    """Record pure-theme 404.html inline scripts as trusted CSP oracle."""
    if template_name == "404.html":
        _inspect_html_scripts(output, template_name, record_trusted=True)
    return output


def _find_pagefind_cmd():
    """Locate pagefind executable or npx fallback."""
    pagefind_bin = shutil.which("pagefind")
    if pagefind_bin:
        return [pagefind_bin]

    npx_bin = shutil.which("npx")
    if npx_bin:
        return [npx_bin, "--yes", "pagefind"]

    return None


def _sync_csp_hashes(headers_text: str, csp_script_hashes):
    """Sync verified Material inline script SHA-256 hashes into Content-Security-Policy script-src."""
    if not csp_script_hashes:
        return headers_text
    hash_str = " ".join(csp_script_hashes)

    def _replace_script_src(match):
        prefix = match.group(1)
        directive_body = match.group(2)
        cleaned = re.sub(r"\s*'sha256-[A-Za-z0-9+/=]+'", "", directive_body).strip()
        return f"{prefix}{cleaned} {hash_str}"

    return re.sub(
        r"(Content-Security-Policy:[^\n]*?\bscript-src\s+)([^;\n]+)",
        _replace_script_src,
        headers_text,
        count=1,
    )


def _copy_cloudflare_files(site_dir: str, docs_dir: str, csp_script_hashes=None):
    """Copy Cloudflare Pages _redirects and _headers into site root if present."""
    project_root = os.path.dirname(os.path.abspath(docs_dir))
    cf_dir = os.path.join(project_root, "cloudflare")
    if not os.path.isdir(cf_dir):
        return

    for filename in ("_redirects", "_headers"):
        src = os.path.join(cf_dir, filename)
        if os.path.isfile(src):
            dst = os.path.join(site_dir, filename)
            if filename == "_headers" and csp_script_hashes:
                with open(src, "r", encoding="utf-8") as f:
                    content = f.read()
                synced = _sync_csp_hashes(content, csp_script_hashes)
                with open(dst, "w", encoding="utf-8", newline="\n") as f:
                    f.write(synced)
                log.info("Synced %d CSP script hashes and wrote %s", len(csp_script_hashes), dst)
            else:
                shutil.copy2(src, dst)
                log.info("Copied %s to %s", src, dst)


def on_post_build(config):
    """Verify scripts, sync CSP hashes, copy Cloudflare edge config, and build Pagefind index."""
    site_dir = config["site_dir"]
    docs_dir = config["docs_dir"]

    csp_script_hashes = _validate_scripts_and_compute_csp_hashes()
    _copy_cloudflare_files(site_dir, docs_dir, csp_script_hashes=csp_script_hashes)

    if os.environ.get("SKIP_PAGEFIND_HOOK") == "1":
        log.info("SKIP_PAGEFIND_HOOK=1 detected; skipping Pagefind step in hook.")
        return

    cmd_prefix = _find_pagefind_cmd()
    if not cmd_prefix:
        log.warning(
            "Neither 'pagefind' nor 'npx' was found in PATH. "
            "Skipping Pagefind search index generation."
        )
        return

    cmd = [
        *cmd_prefix,
        "--site",
        site_dir,
        "--output-subdir",
        "pagefind",
    ]
    log.info("Running Pagefind indexing: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if result.returncode != 0:
        log.error("Pagefind failed (exit %s):\n%s\n%s", result.returncode, result.stdout, result.stderr)
        raise RuntimeError(f"Pagefind indexing failed with exit code {result.returncode}")

    for line in result.stdout.splitlines():
        if line.strip():
            log.info("[pagefind] %s", line)
