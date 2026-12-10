#!/usr/bin/env python3
"""Cutover discovery engine, v0.1.

Reads an application (a GitHub repository or a local folder) and writes
structured findings plus a readable report. Every finding lists the files it
came from and says whether it was verified (found directly in a file) or
inferred (a heuristic that a reviewer should confirm).

Built-in safety rules:
- The source is read, never modified. Clones go to a temporary folder that is
  deleted afterwards.
- Tokens are passed to git as an HTTP header. They never appear in URLs,
  output files, or error messages.
- HL7 patient identifier values are never written to output. Only file paths
  and counts are recorded.
- Nothing is built, executed, or connected to. Analysis is static only.

Standard library only. Requires Python 3.9+ and git.

Usage:
  python3 engine/cutover_discover.py --repo owner/name [--ref main] --out reports
  python3 engine/cutover_discover.py --path ./some-app --out reports
  GITHUB_TOKEN=... python3 engine/cutover_discover.py --repo owner/private-repo
"""
from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from html.parser import HTMLParser
from pathlib import Path

import deeper_docs
import file_inventory
import age
import filetypes
import inventory
import languages
import legacy

SCHEMA_VERSION = "0.1"
MAX_FILE_BYTES = 2_000_000
EVIDENCE_LIMIT = 15
SKIP_DIRS = {
    ".git", "node_modules", "target", "build", "dist", ".gradle", "vendor",
    ".idea", "__pycache__", ".terraform",
}
TEXT_EXTS = (
    ".java", ".kt", ".kts", ".gradle", ".xml", ".properties", ".yml", ".yaml",
    ".json", ".sql", ".html", ".htm", ".jsp", ".xhtml", ".cshtml", ".py", ".js",
    ".ts", ".tsx", ".jsx", ".vue", ".cs", ".csproj", ".go", ".mod", ".tf",
    ".bicep", ".sh", ".md", ".txt", ".hl7", ".toml", ".cfg", ".ini", ".conf", ".env",
) + legacy.LEGACY_TEXT_EXTS + languages.ALL_EXTS
LIMITATIONS = [
    "Static analysis only. Nothing is built, run, or connected to.",
    "Database files are identified by their signature. Their contents are not opened. Tables and fields come only from metadata files written by the read-only script.",
    "Tier 3 languages are counted by file extension and not read.",
    "Route annotations are counted but not joined with class-level prefixes, so full URL paths are not rebuilt.",
    "Screens are counted from template and page files. Fragments and email templates are included in that count.",
    "Roles that exist only in an identity provider or a database are not visible.",
    "Live cloud infrastructure is not inventoried. Use the read-only cloud role or the inventory script for that.",
    "Runtime versions are reported but not checked against vendor end-of-support dates.",
    "Git dates are commit timestamps and can be wrong if history was rewritten or imported.",
]
DRIVER_HINTS = [
    ("mssql-jdbc", "SQL Server"),
    ("mysql-connector", "MySQL"),
    ("postgresql", "PostgreSQL"),
    ("ojdbc", "Oracle"),
    ("com.h2database", "H2"),
]
ENGINE_NAMES = {"sqlserver": "SQL Server", "mysql": "MySQL", "postgresql": "PostgreSQL", "oracle": "Oracle", "h2": "H2"}
SQL_DIALECT_HINTS = {"mysql": "MySQL", "postgres": "PostgreSQL", "h2": "H2", "mssql": "SQL Server", "sqlserver": "SQL Server", "oracle": "Oracle"}
MAPPING_RX = r"@(?:Get|Post|Put|Delete|Patch|Request)Mapping\b"
EPIC_SPECIFIC = r"interconnect-fhir-oauth|fhir\.epic\.com|/api/FHIR/R\d"
SMART_SIGNALS = r"client_assertion|backend-services|jwt-bearer|\bSMART\b|smart-on-fhir|launch_ehr"
FHIR_URL = r"https?://[^\s\"'<>]*/api/FHIR/[^\s\"'<>]*"
HL7_MSG = r"\b(ADT|ORU|ORM|SIU|MDM|DFT)\^([A-Z]\d{2})\b"
CI_RX = (r"(^|/)(\.github/workflows/[^/]+\.ya?ml|azure-pipelines\.ya?ml|Jenkinsfile"
         r"|\.gitlab-ci\.yml|bitbucket-pipelines\.yml|\.circleci/config\.yml)$")


# --------------------------------------------------------------------------
# Git access
# --------------------------------------------------------------------------

def _redact(text: str, token: str | None) -> str:
    return text.replace(token, "***") if token else text


def _run(cmd: list[str], token: str | None = None) -> str:
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if res.returncode != 0:
        raise RuntimeError(_redact((res.stderr or res.stdout).strip(), token))
    return res.stdout


def _auth_args(token: str | None) -> list[str]:
    if not token:
        return []
    raw = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", f"http.extraheader=Authorization: Basic {raw}"]


def git(root: Path, *args: str) -> str:
    return _run(["git", "-C", str(root), *args])


def is_repo_root(root: Path) -> bool:
    try:
        top = git(root, "rev-parse", "--show-toplevel").strip()
    except RuntimeError:
        return False
    return Path(top).resolve() == root.resolve()


def clone_repo(url: str, dest: Path, ref: str | None, token: str | None) -> None:
    try:
        _run(["git", *_auth_args(token), "clone", "--quiet", url, str(dest)], token)
    except RuntimeError as first_error:
        if not token:
            raise
        # A stale or invalid token can block even public repositories, so retry anonymously once.
        shutil.rmtree(dest, ignore_errors=True)
        try:
            _run(["git", "clone", "--quiet", url, str(dest)])
        except RuntimeError:
            raise RuntimeError(
                "Clone failed with GITHUB_TOKEN and without it. Check that the token is valid "
                f"and has access to the repository. Details: {first_error}"
            ) from None
    if ref:
        try:
            _run(["git", "-C", str(dest), "checkout", "--quiet", "--detach", ref], token)
        except RuntimeError:
            _run(["git", "-C", str(dest), "checkout", "--quiet", "--detach", f"origin/{ref}"], token)


def resolve_url(arg: str) -> str:
    if re.fullmatch(r"[\w.-]+/[\w.-]+", arg):
        return f"https://github.com/{arg}.git"
    if re.match(r"https://[^/]*@", arg):
        raise SystemExit("Do not put credentials in the URL. Set the GITHUB_TOKEN environment variable instead.")
    if arg.startswith(("https://", "git@")):
        return arg
    raise SystemExit("Use owner/name or an https clone URL.")


# --------------------------------------------------------------------------
# Repository reader
# --------------------------------------------------------------------------

def _is_text_name(name: str) -> bool:
    low = name.lower()
    return (low.endswith(TEXT_EXTS) or name == "Dockerfile" or name.startswith("Dockerfile.")
            or name in ("Jenkinsfile", "Makefile"))


class Repo:
    """All file paths, plus the text of readable text files."""

    def __init__(self, root: Path):
        self.root = root
        self.paths: list[str] = []
        self.files: dict[str, str] = {}
        self.too_large: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink():
                    continue
                rel = full.relative_to(root).as_posix()
                self.paths.append(rel)
                if not _is_text_name(name):
                    continue
                try:
                    if full.stat().st_size > MAX_FILE_BYTES:
                        self.too_large.append(rel)
                        continue
                    self.files[rel] = full.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
        self.paths.sort()


def hits(repo: Repo, pattern: str, flags: int = 0) -> set[str]:
    rx = re.compile(pattern, flags)
    return {p for p, t in repo.files.items() if rx.search(t)}


def F(fid, category, title, value, confidence, evidence=(), note=None, severity=None) -> dict:
    ev = sorted(set(evidence))
    item = {
        "id": fid, "category": category, "title": title, "value": value,
        "confidence": confidence, "evidence_count": len(ev), "evidence": ev[:EVIDENCE_LIMIT],
    }
    if note:
        item["note"] = note
    if severity:
        item["severity"] = severity
    return item


# A result that says nothing was found is still kept in the report, because later steps read it. It is not
# counted as a point. A finding with a severity (a flag, such as missing infrastructure as code) always counts.
EMPTY_TEXT = {"", "no", "none found", "not indicated"}


def is_empty(value) -> bool:
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return value.strip().lower() in EMPTY_TEXT
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, list):
        return all(is_empty(v) for v in value)
    if isinstance(value, dict):
        return all(is_empty(v) for v in value.values())
    return False


def is_point(item: dict) -> bool:
    return bool(item.get("severity")) or not is_empty(item.get("value"))


# --------------------------------------------------------------------------
# Git history
# --------------------------------------------------------------------------

def _day(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%d")


def history_with_origin(root: Path, now: dt.datetime, files: dict[str, str]) -> dict:
    """Git history, plus the estimate of when the application was first written from the code itself."""
    h = history(root, now)
    h["origin"] = age.origin_estimate(files, now.year, h)
    return h


def history(root: Path, now: dt.datetime) -> dict:
    if not is_repo_root(root):
        return {"available": False, "reason": "This folder is not the root of a git repository, so history is not read."}
    try:
        stamps = [int(s) for s in git(root, "log", "--format=%ct").split()]
    except RuntimeError:
        return {"available": False, "reason": "The repository has no readable commits."}
    if not stamps:
        return {"available": False, "reason": "The repository has no commits."}
    shallow = git(root, "rev-parse", "--is-shallow-repository").strip() == "true"
    tag_rows = [r.split() for r in git(root, "for-each-ref", "--format=%(refname:short) %(creatordate:unix)", "refs/tags").splitlines()]
    tags = [(r[0], int(r[1])) for r in tag_rows if len(r) == 2 and r[1].isdigit()]
    first, last = min(stamps), max(stamps)
    now_ts = now.timestamp()
    years: dict[int, int] = defaultdict(int)
    for _, ts in tags:
        years[dt.datetime.fromtimestamp(ts, dt.timezone.utc).year] += 1
    commit_years: dict[int, int] = defaultdict(int)
    for s in stamps:
        commit_years[dt.datetime.fromtimestamp(s, dt.timezone.utc).year] += 1
    latest = max(tags, key=lambda t: t[1])[0] if tags else None
    return {
        "available": True,
        "history_truncated": shallow,
        "head_commit": git(root, "rev-parse", "HEAD").strip(),
        "first_commit": _day(first),
        "last_commit": _day(last),
        "application_age_years": round((now_ts - first) / (365.25 * 86400), 1),
        "days_since_last_commit": int((now_ts - last) // 86400),
        "total_commits": len(stamps),
        "commits_last_12_months": sum(1 for s in stamps if s >= now_ts - 365 * 86400),
        "release_tag_count": len(tags),
        "latest_release_tag": latest,
        "release_tags_per_year": dict(sorted(years.items())),
        "commits_per_year": dict(sorted(commit_years.items())),
    }


# --------------------------------------------------------------------------
# Detectors. Each one adds findings to `out`, keyed by finding id.
# --------------------------------------------------------------------------

PURPOSE_SKIP_HEADINGS = {"installation", "install", "usage", "license", "licence", "contributing", "development",
                         "setup", "getting started", "testing", "tests", "deployment", "roadmap", "changelog",
                         "authors", "credits", "acknowledgements", "table of contents", "contents"}


def _first_paragraph(md: str) -> str:
    """The first plain paragraph of a README, skipping headings, badges, lists, tables and code."""
    md = re.sub(r"```.*?```", "", md, flags=re.S)
    md = re.sub(r"<[^>]+>", " ", md)
    for block in re.split(r"\n\s*\n", md):
        lines = [l.strip() for l in block.splitlines() if l.strip()]
        if not lines or any(l.startswith(("#", "!", "[", "|", "-", "*", ">", "=")) for l in lines):
            continue
        text = " ".join(lines)
        if len(text) >= 40:
            return text[:400]
    return ""


def detect_purpose(repo: Repo, out: dict) -> None:
    """What the project says it is, in its own words: name, description, README and home page. Nothing is written by Cutover."""
    name = ""
    summary = ""
    source = ""
    features: list[str] = []
    pkg = repo.files.get("package.json")
    if pkg:
        try:
            data = json.loads(pkg)
            name = str(data.get("name") or "")
            if data.get("description"):
                summary, source = str(data["description"]), "package.json"
        except ValueError:
            pass
    pyproject = repo.files.get("pyproject.toml")
    if pyproject:
        m = re.search(r'^name\s*=\s*"([^"]+)"', pyproject, re.M)
        if m and not name:
            name = m.group(1)
        d = re.search(r'^description\s*=\s*"([^"]+)"', pyproject, re.M)
        if d and not summary:
            summary, source = d.group(1), "pyproject.toml"
    readme = next((p for p in repo.paths if re.fullmatch(r"(?i)readme(\.md|\.rst|\.txt)?", p)), None)
    if readme:
        text = repo.files.get(readme, "")
        heading = re.search(r"^#\s+(.+)$", text, re.M)
        if heading and not name:
            name = heading.group(1).strip()[:120]
        para = _first_paragraph(text)
        if para and not summary:
            summary, source = para, readme
        features = [h.strip()[:60] for h in re.findall(r"^##\s+(.+)$", text, re.M)
                    if h.strip().lower() not in PURPOSE_SKIP_HEADINGS][:8]
    home = next((p for p in repo.paths if p.lower() in ("index.html", "public/index.html", "src/index.html")), None)
    if home:
        t = repo.files.get(home, "")
        meta = re.search(r"<meta\s+name=[\"']description[\"']\s+content=[\"']([^\"']+)", t, re.I)
        if meta and not summary:
            summary, source = " ".join(meta.group(1).split())[:400], home
        title = re.search(r"<title>(.*?)</title>", t, re.I | re.S)
        if title and not name:
            name = " ".join(title.group(1).split())[:120]
        h1 = re.search(r"<h1\b[^>]*>(.*?)</h1>", t, re.I | re.S)
        if h1 and not summary:
            headline = " ".join(re.sub(r"<[^>]+>", " ", h1.group(1)).split())[:200]
            if headline:
                summary, source = f"Home page headline: {headline}", home
    if not summary and not name:
        return
    out["app.purpose"] = F(
        "app.purpose", "ui_portal", "What the project says it is",
        {"name": name, "summary": summary, "source": source, "features": features},
        "verified", [source] if source else [],
        note="Taken from the project's own name, description, README or home page. Cutover does not write this text.",
    )


# Pack names that describe a language already named from a build file, so the list does not say it twice.
SAME_LANGUAGE = {
    "Java and Spring Boot": "Java/JVM", "JSP": "Java/JVM",
    "C# and ASP.NET": ".NET", "ASP.NET Razor and Web Forms": ".NET",
    "Classic ASP include": "Classic ASP",
}


def add_source_languages(records: list[dict], out: dict) -> None:
    """Adds the languages found in the source files. Build files alone miss code with no build file, such as
    classic ASP sites and plain JavaScript."""
    finding = out.get("stack.languages")
    if finding is None:
        return
    langs = list(finding["value"]) if finding["value"] != ["none found"] else []
    found = set()
    for r in records:
        if r.get("language"):
            found.add(SAME_LANGUAGE.get(r["language"], r["language"]))
        if r.get("kind") == "web" and r.get("format") in ("JavaScript", "TypeScript"):
            found.add("JavaScript/TypeScript")
    for name in sorted(found):
        if name not in langs:
            langs.append(name)
    finding["value"] = langs or ["none found"]


def detect_stack(repo: Repo, out: dict) -> None:
    poms = [p for p in repo.paths if p == "pom.xml" or p.endswith("/pom.xml")]
    gradles = [p for p in repo.paths if p.endswith(("build.gradle", "build.gradle.kts"))]

    langs = []
    if poms or gradles:
        langs.append("Java/JVM")
    if any(p.endswith(".kt") for p in repo.paths):
        langs.append("Kotlin")
    if any(p.endswith("package.json") for p in repo.paths):
        langs.append("JavaScript/TypeScript")
    if any(p.endswith(("requirements.txt", "pyproject.toml", "setup.py")) for p in repo.paths):
        langs.append("Python")
    if any(p.endswith("go.mod") for p in repo.paths):
        langs.append("Go")
    if any(p.endswith(".csproj") for p in repo.paths):
        langs.append(".NET")
    out["stack.languages"] = F("stack.languages", "stack", "Languages detected", langs or ["none found"], "verified", poms + gradles)

    for p in poms:
        t = repo.files.get(p, "")
        if "runtime.spring_boot" not in out:
            m = re.search(r"<artifactId>spring-boot-starter-parent</artifactId>\s*<version>([^<]+)</version>", t)
            if m:
                out["runtime.spring_boot"] = F("runtime.spring_boot", "stack", "Spring Boot version", m.group(1).strip(), "verified", [p])
        if "runtime.java" not in out:
            m = (re.search(r"<java\.version>\s*([^<\s]+)\s*</java\.version>", t)
                 or re.search(r"<maven\.compiler\.(?:release|source)>\s*([^<\s]+)", t))
            if m:
                out["runtime.java"] = F("runtime.java", "stack", "Java version", m.group(1), "verified", [p])

    for p in gradles:
        t = repo.files.get(p, "")
        if "runtime.spring_boot" not in out:
            m = re.search(r"org\.springframework\.boot['\"]\)?\s*version\s*['\"]([\d.]+)", t)
            if m:
                out["runtime.spring_boot"] = F("runtime.spring_boot", "stack", "Spring Boot version", m.group(1), "verified", [p])
        if "runtime.java" not in out:
            m = re.search(r"jvmToolchain\((\d+)\)|sourceCompatibility\s*=\s*['\"]?([\d.]+)|JavaVersion\.VERSION_(\d+)", t)
            if m:
                value = next(g for g in m.groups() if g)
                out["runtime.java"] = F("runtime.java", "stack", "Java version", value, "verified", [p])

    modules: set[str] = set()
    for p in poms + gradles:
        modules |= set(re.findall(r"(spring-boot-starter-[a-z0-9-]+)", repo.files.get(p, "")))
    modules.discard("spring-boot-starter-parent")
    if modules:
        out["stack.spring_modules"] = F("stack.spring_modules", "stack", "Spring Boot starters declared",
                                        sorted(modules), "verified", poms + gradles)

    engines: dict[str, set[str]] = defaultdict(set)
    for p, t in repo.files.items():
        for m in re.finditer(r"jdbc:(sqlserver|mysql|postgresql|oracle|h2):", t, re.I):
            engines[ENGINE_NAMES[m.group(1).lower()]].add(p)
    for p in poms + gradles:
        t = repo.files.get(p, "")
        for artifact, name in DRIVER_HINTS:
            if artifact in t:
                engines[name].add(p)
    ev = set().union(*engines.values()) if engines else set()
    out["data.database_engines"] = F("data.database_engines", "data", "Database engines",
                                     sorted(engines) or ["none found"], "verified", ev,
                                     note="From JDBC URLs and database driver dependencies.")

    frontend = set()
    for p in repo.paths:
        if p.endswith("package.json") and p in repo.files:
            try:
                data = json.loads(repo.files[p])
            except ValueError:
                continue
            deps = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
            if any(k in deps for k in ("react", "@angular/core", "vue", "next")):
                frontend.add(p)
    if frontend:
        out["stack.frontend"] = F("stack.frontend", "stack", "Frontend framework package",
                                  "yes", "verified", frontend)


def screen_structure(text: str) -> dict:
    """What one screen's markup contains. Only counts and heading text are kept; nothing is invented."""
    t = text or ""
    heads = []
    for h in re.findall(r"<h[1-3]\b[^>]*>(.*?)</h[1-3]>", t, re.I | re.S):
        label = " ".join(re.sub(r"<[^>]+>|\{[^}]*\}", " ", h).split())
        if label:
            heads.append(label[:60])
    submits = len(re.findall(r"<input\b[^>]*type=[\"']submit[\"']", t, re.I))
    sections = []
    for m in re.finditer(r"<section\b[^>]*>(.*?)</section>", t, re.I | re.S):
        body = m.group(1)
        h = re.search(r"<h[1-3]\b[^>]*>(.*?)</h[1-3]>", body, re.I | re.S)
        sections.append({
            "title": " ".join(re.sub(r"<[^>]+>", " ", h.group(1)).split())[:60] if h else "",
            "inputs": min(len(re.findall(r"<(?:input|select|textarea)\b", body, re.I)), 20),
            "buttons": min(len(re.findall(r"<button\b", body, re.I)), 20),
            "images": min(len(re.findall(r"<(?:img|video)\b", body, re.I)), 20),
        })
    table = re.search(r"<table\b.*?</table>", t, re.I | re.S)
    return {
        "sections": sections[:8],
        "section_count": min(len(sections), 50),
        "headings": heads[:3],
        "forms": min(len(re.findall(r"<form\b", t, re.I)), 50),
        "inputs": min(max(len(re.findall(r"<(?:input|select|textarea)\b", t, re.I)) - submits, 0), 50),
        "buttons": min(len(re.findall(r"<button\b", t, re.I)) + submits, 50),
        "tables": min(len(re.findall(r"<table\b", t, re.I)), 50),
        "table_columns": min(len(re.findall(r"<th\b", table.group(0), re.I)) if table else 0, 12),
        "lists": min(len(re.findall(r"<(?:ul|ol)\b", t, re.I)), 50),
        "images": min(len(re.findall(r"<img\b", t, re.I)), 50),
    }


CLIENT_FILE_HINT = re.compile(r"portal|patient|client|customer|member|self.?service", re.I)


# ---- Page previews: a simple element tree per static HTML page, with sample values for dynamic ones.
PREVIEW_TAGS = {
    "h1", "h2", "h3", "h4", "p", "a", "button", "label", "nav", "header", "footer", "main", "section",
    "form", "ul", "ol", "li", "table", "thead", "tbody", "tr", "th", "td", "img", "input", "select",
    "textarea", "div", "span", "strong", "em", "small", "figure", "figcaption", "video", "article", "aside",
}
PREVIEW_SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "object", "head", "title"}
PREVIEW_IGNORE = {"html", "body", "meta", "link", "base"}
PREVIEW_VOID = {"img", "input", "br", "hr", "source", "meta", "link", "base"}
PREVIEW_TEXT_MAX = 140
PREVIEW_MAX_NODES = 250
PREVIEW_SAMPLE = "Sample value"
TEMPLATE_RX = re.compile(r"\$\{[^}]*\}|\{\{.*?\}\}|<%.*?%>|\{%.*?%\}|th:[\w:-]+=\"[^\"]*\"", re.S)
LOOP_RX = re.compile(r"th:each|\{%\s*for\s|\.map\(|v-for=|ng-repeat=|\*ngFor", re.I)
FETCH_RX = re.compile(r"\bfetch\(|\baxios\.|\bXMLHttpRequest\b|\buseEffect\(|\bgetServerSideProps\b|\.from\(['\"]", re.I)


def clean_preview_text(s: str) -> str:
    """Visible text only. Template expressions become sample values."""
    s = TEMPLATE_RX.sub(PREVIEW_SAMPLE, s or "")
    return " ".join(s.split())[:PREVIEW_TEXT_MAX]


class _PreviewParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: dict = {"tag": "div", "children": []}
        self.stack = [self.root]
        self.skip = 0
        self.nodes = 0
        self.truncated = False

    def handle_starttag(self, tag, attrs):
        if tag in PREVIEW_SKIP:
            self.skip += 1
            return
        if self.skip or tag in PREVIEW_IGNORE:
            return
        if self.nodes >= PREVIEW_MAX_NODES:
            self.truncated = True
            return
        self.nodes += 1
        a = {k: (v or "") for k, v in attrs}
        node: dict = {"tag": tag if tag in PREVIEW_TAGS else "div", "children": []}
        if node["tag"] == "input":
            node["type"] = (re.sub(r"[^a-z]", "", a.get("type", "text").lower())[:20]) or "text"
        if a.get("placeholder"):
            node["placeholder"] = clean_preview_text(a["placeholder"])
        if tag == "img":
            node["alt"] = clean_preview_text(a.get("alt", ""))
        if LOOP_RX.search(" ".join(f"{k}={v}" for k, v in attrs)):
            node["loop"] = True
        if any(k.startswith("th:text") or k.startswith("th:utext") for k in a):
            node["children"].append(PREVIEW_SAMPLE)
            node["replaced"] = True
        self.stack[-1]["children"].append(node)
        if tag not in PREVIEW_VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag in PREVIEW_SKIP:
            self.skip = max(0, self.skip - 1)
            return
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                node = self.stack[i]
                del self.stack[i:]
                if node.get("loop"):
                    # A repeated block: show three sample rows or items.
                    parent = self.stack[-1]
                    idx = parent["children"].index(node)
                    copies = []
                    for _ in range(3):
                        c = copy.deepcopy(node)
                        c.pop("loop", None)
                        copies.append(c)
                    parent["children"][idx:idx + 1] = copies
                return

    def handle_data(self, data):
        if self.skip or self.nodes >= PREVIEW_MAX_NODES:
            return
        if self.stack[-1].get("replaced"):
            return
        text = clean_preview_text(data)
        if text:
            self.stack[-1]["children"].append(text)


def page_preview(text: str):
    """What a static or dynamic HTML page shows, as text and layout. None if the file has no markup."""
    if not text or not re.search(r"<[a-zA-Z]", text):
        return None
    reasons = []
    if TEMPLATE_RX.search(text):
        reasons.append("Values come from template expressions")
    if LOOP_RX.search(text):
        reasons.append("Lists are built from data in a loop")
    if FETCH_RX.search(text):
        reasons.append("Data is loaded by the page script")
    parser = _PreviewParser()
    parser.feed(text)
    parser.close()
    # A page with no text in its markup (an app shell, which a script fills in) has nothing to draw. It is marked
    # as scripted, so the card says why it is empty rather than showing a blank frame.
    if not _has_text(parser.root["children"]):
        kind = "scripted"
        reasons = ["The markup holds no text. A script in the browser draws the page, so only its shell is known"]
    else:
        kind = "dynamic" if reasons else "static"
    return {
        "kind": kind,
        "reasons": reasons,
        "tree": parser.root["children"],
        "truncated": parser.truncated,
    }


COMPONENT_EXT_RX = re.compile(r"\.(jsx|tsx|vue|svelte)$", re.I)
COMPONENT_TEXT_RX = re.compile(r">\s*([^<>{}\n]{2,%d})\s*<" % PREVIEW_TEXT_MAX)
COMPONENT_ATTR_RX = re.compile(r"\b(placeholder|aria-label|alt|title)=\"([^\"{}]{2,%d})\"" % PREVIEW_TEXT_MAX)
COMPONENT_CODE_RX = re.compile(r"[;=]|=>|\\|\$\{|//")
PREVIEW_COMPONENT_MAX = 40


def component_text(repo: Repo):
    """Visible text written into a script-drawn page's components: the text between tags and the labels on
    inputs and images. Only the words are kept, never the code around them. Returns (nodes, truncated)."""
    nodes: list = []
    truncated = False
    for p in sorted(repo.files):
        if not COMPONENT_EXT_RX.search(p) or not _in_source(p) or re.search(r"(test|spec|stories)", p, re.I):
            continue
        text = repo.files[p]
        found = [clean_preview_text(m.group(1)) for m in COMPONENT_TEXT_RX.finditer(text)]
        found += [clean_preview_text(m.group(2)) for m in COMPONENT_ATTR_RX.finditer(text)]
        for t in found:
            if not t or not re.search(r"[A-Za-z]", t) or COMPONENT_CODE_RX.search(t):
                continue
            if len(nodes) >= PREVIEW_COMPONENT_MAX:
                return nodes, True
            nodes.append({"tag": "p", "children": [t]})
    return nodes, truncated


def _has_text(nodes) -> bool:
    """True when the tree has any visible text anywhere in it."""
    for n in nodes:
        if isinstance(n, str) and n.strip():
            return True
        if isinstance(n, dict) and _has_text(n.get("children", [])):
            return True
    return False


def detect_ui(repo: Repo, out: dict) -> None:
    code = {p: t for p, t in repo.files.items() if p.endswith((".java", ".kt"))}
    controllers = [p for p, t in code.items() if re.search(r"@(?:Rest)?Controller\b", t)]
    endpoints = sum(len(re.findall(MAPPING_RX, code[p])) for p in controllers)
    # Each controller's class name is the service's name. Names only; no code is copied.
    service_names = sorted({m.group(1) for p in controllers for m in [re.search(r"\bclass\s+(\w+)", code[p])] if m}, key=str.lower)
    out["ui.endpoints"] = F(
        "ui.endpoints", "ui_portal", "Endpoints declared in controllers",
        {"controllers": len(controllers), "endpoint_annotations": endpoints, "names": service_names[:200]},
        "verified", controllers,
        note="Counts mapping annotations. Class-level prefixes are not joined, so this is not a list of full URLs.",
    )

    screens = [
        p for p in repo.paths
        if re.search(r"(^|/)templates/.*\.(html?|jsp|xhtml|cshtml)$", p, re.I)
        or re.search(r"(^|/)static/.*\.html?$", p, re.I)
        or re.search(r"(^|/)(src/)?(app|pages|views|screens)/.*\.(tsx|jsx|vue)$", p)
        or re.search(r"(^|/)(src/)?(pages|routes)/.*\.(astro|svelte)$", p)
        or re.search(r"^[^/]+\.html?$", p, re.I)
    ]
    out["ui.screens"] = F(
        "ui.screens", "ui_portal", "Screens (templates and page components)", len(screens),
        "inferred", screens,
        note="Each template or page component counts as one screen. Fragments and email templates are included, so confirm the count with the team.",
    )

    # Screen names come from the file names, so the client can draw a preview. Roles are listed only
    # where the code names them in a security annotation; nothing is guessed.
    names = {}
    for p in screens:
        base = re.sub(r"\.[A-Za-z]+$", "", p.rsplit("/", 1)[-1])
        label = " ".join(w.capitalize() for w in re.split(r"[-_.\s]+", base) if w)
        title = re.search(r"<title>(.*?)</title>", repo.files.get(p, ""), re.I | re.S)
        if title and " ".join(title.group(1).split()):
            label = " ".join(title.group(1).split())[:90]
        if label:
            names.setdefault(label, p)
    if names:
        out["ui.screen_names"] = F(
            "ui.screen_names", "ui_portal", "Screen names from file names",
            {"count": len(names), "screens": [{"name": n, "path": names[n], **screen_structure(repo.files.get(names[n], ""))} for n in sorted(names)][:60]},
            "inferred", [names[n] for n in sorted(names)][:EVIDENCE_LIMIT],
            note="Each name is taken from a template or page file name, so it shows what the screen is called in the code.",
        )

    label_for = {path: label for label, path in names.items()}
    previews = []
    for p in sorted(screens):
        if not re.search(r"\.html?$", p, re.I):
            continue
        pv = page_preview(repo.files.get(p, ""))
        if pv is None:
            continue
        if pv["kind"] == "scripted":
            # The shell has no text, so the words the page's components contain stand in for it.
            nodes, cut = component_text(repo)
            if nodes:
                pv["tree"], pv["truncated"] = nodes, cut
                pv["reasons"] = ["A script draws this page. The text is taken from the page's components in the code, so the layout is a guess"]
            else:
                pv["tree"] = []  # only the empty shell boxes, which would draw a blank frame
        previews.append({"name": label_for.get(p, p.rsplit("/", 1)[-1]), "path": p, **pv})
        if len(previews) == 4:
            break
    if previews:
        out["ui.page_preview"] = F(
            "ui.page_preview", "ui_portal", "Pages drawn from the code",
            {"count": len(previews), "pages": previews},
            "inferred", [x["path"] for x in previews],
            note="Each page is drawn from its markup. Source code is not stored: only visible text, layout and sample values are kept.",
        )

    roles: dict[str, int] = defaultdict(int)
    role_files: set[str] = set()
    for p, t in repo.files.items():
        if not p.endswith((".java", ".kt", ".html", ".tsx", ".jsx", ".vue", ".cs")):
            continue
        # Only client-facing code counts toward the portal. Staff-only roles are left out.
        if not CLIENT_FILE_HINT.search(p.rsplit("/", 1)[-1]):
            continue
        for m in re.finditer(r"hasRole\(\s*['\"](\w+)['\"]\s*\)|hasAuthority\(\s*['\"](\w+)['\"]\s*\)|@RolesAllowed\(\s*\{?\s*['\"](\w+)['\"]", t):
            role = next(g for g in m.groups() if g)
            roles[role] += 1
            role_files.add(p)
    if roles:
        out["ui.roles"] = F(
            "ui.roles", "ui_portal", "Roles named in access rules",
            {"count": len(roles), "roles": dict(sorted(roles.items()))},
            "verified", sorted(role_files)[:EVIDENCE_LIMIT],
            note="Only roles written into access rules in client-facing code are listed. Staff-only roles are left out.",
        )

    portal_terms = {
        p for p, t in repo.files.items()
        if p.endswith((".java", ".kt", ".html", ".tsx", ".jsx", ".vue", ".cs"))
        and re.search(r"\b(patient|portal|appointment|guardian|proxy)\b", t, re.I)
    }
    likely_client = bool(screens) and bool(portal_terms)
    out["ui.client_facing"] = F(
        "ui.client_facing", "ui_portal", "Client-facing portal likely", "yes" if likely_client else "not indicated",
        "inferred", portal_terms if likely_client else [],
        note="Inferred from UI files plus patient or portal vocabulary. Confirm with the application owner.",
    )

    roles: dict[str, set[str]] = defaultdict(set)

    def add(name: str, path: str) -> None:
        roles[re.sub(r"^ROLE_", "", name).upper()].add(path)

    for p, t in repo.files.items():
        if p.lower().endswith((".asp", ".inc", ".asa")):
            # Classic ASP keeps its roles in session values and login rows. The values are taken as written in the code.
            # A comparison with a literal value (not an assignment from a recordset) is a check.
            for m in re.finditer(r"session\(\s*[\"']AdminFlag[\"']\s*\)\s*=\s*(?:[\"'](\w+)[\"']|(\d+))", t, re.I):
                roles[f"AdminFlag = {m.group(1) or m.group(2)} (session)"].add(p)
            for m in re.finditer(r"Adminflag\)?\s*(=|<>)\s*(\d+)", t, re.I):
                roles[f"AdminFlag {m.group(1)} {m.group(2)} (login table)"].add(p)
            for m in re.finditer(r"LoginID[\"')]*\s*=\s*[\"']superuser[\"']", t, re.I):
                roles["superuser (login ID)"].add(p)
        if not p.endswith((".java", ".kt", ".xml", ".yml", ".yaml", ".properties", ".ts", ".tsx", ".js", ".jsx", ".py", ".cs")):
            continue
        for m in re.finditer(r"hasRole\(\s*['\"]([A-Za-z0-9_]+)['\"]", t):
            add(m.group(1), p)
        for m in re.finditer(r"hasAuthority\(\s*['\"]([^'\"]+)['\"]", t):
            add(m.group(1), p)
        for m in re.finditer(r"hasAnyRole\(([^)]*)\)|@(?:RolesAllowed|Secured)\(([^)]*)\)", t):
            for q in re.findall(r"['\"]([A-Za-z0-9_]+)['\"]", m.group(1) or m.group(2) or ""):
                add(q, p)
        # Spring and .NET role names (ROLE_ADMIN) are server-side. In front-end code the same prefix is a constant
        # such as ROLE_INFO or ROLE_RANK, so it is not a role there.
        if p.endswith((".java", ".kt", ".xml", ".yml", ".yaml", ".properties", ".cs")):
            for m in re.finditer(r"\bROLE_[A-Z][A-Z0-9_]*\b", t):
                add(m.group(0), p)
    ev = set().union(*roles.values()) if roles else set()
    out["security.roles"] = F(
        "security.roles", "security", "Roles found in code", sorted(roles), "verified", ev,
        note="Taken from authorization annotations, role constants and classic ASP session and login checks. Role names stored in a database table are not visible unless the structure file holds their values.",
    )


def detect_data(repo: Repo, out: dict) -> None:
    sql = [p for p in repo.paths if p.lower().endswith(".sql") and p in repo.files]
    tables: dict[str, set[str]] = defaultdict(set)
    for p in sql:
        # An optional schema before the name (public.visits, [dbo].[orders]) is skipped, so the table is named, not its schema.
        for m in re.finditer(r'create\s+table\s+(?:if\s+not\s+exists\s+)?(?:[`"\[]?[A-Za-z_][\w$]*[`"\]]?\s*\.\s*)?[`"\[]?([A-Za-z_][\w$]*)', repo.files[p], re.I):
            tables[m.group(1).lower()].add(p)
    ev = set().union(*tables.values()) if tables else set()
    out["data.tables"] = F(
        "data.tables", "data", "Tables in SQL scripts", {"count": len(tables), "names": sorted(tables)},
        "verified", ev,
        note="Read from CREATE TABLE statements. Names are merged across database engines and deduplicated.",
    )

    flyway = [p for p in repo.paths if re.search(r"(^|/)V\d+[^/]*__[^/]*\.sql$", p)]
    liquibase = [p for p, t in repo.files.items() if "databaseChangeLog" in t]
    tool = "Flyway" if flyway else "Liquibase" if liquibase else "none found"
    out["data.migrations"] = F("data.migrations", "data", "Schema migration tool",
                               {"tool": tool, "scripts": len(flyway)}, "verified", flyway or liquibase)

    entities = sorted(p for p, t in repo.files.items() if re.search(r"^\s*@Entity\b", t, re.M))
    mapped = sorted({n for p in entities for n in re.findall(r'@Table\(\s*name\s*=\s*"([^"]+)"', repo.files[p])})
    out["data.entities"] = F("data.entities", "data", "JPA entities",
                             {"count": len(entities), "table_names": mapped}, "verified", entities)

    dialects = sorted({SQL_DIALECT_HINTS[k] for p in sql for k in SQL_DIALECT_HINTS if k in p.lower()})
    if dialects:
        out["data.sql_dialects"] = F("data.sql_dialects", "data", "Database-specific SQL scripts",
                                     dialects, "verified", sql)


# ---- External links and domains --------------------------------------------------------------
# Web addresses and domain names written in the code: where the application calls out to. Only the scheme,
# host, port and path are kept. Query strings and fragments are dropped, since they can carry tokens.
URL_RX = re.compile(r"https?://(?:[^\s/@\"'<>()]{1,200}@)?[A-Za-z0-9._~%\-]+(?::\d{1,5})?(?:/[^\s\"'<>()\[\]{}`\\,;]*)?", re.IGNORECASE)
QUOTED_HOST_RX = re.compile(r"[\"']((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:com|net|org|io|gov|edu|health|us|co|uk|eu|ca|app|dev|cloud|info))[\"']", re.IGNORECASE)
NOISE_HOSTS = {"localhost", "example.com", "example.org", "example.net", "w3.org", "www.w3.org", "purl.org",
               "xmlns.com", "schemas.microsoft.com", "schemas.xmlsoap.org", "json-schema.org", "tools.ietf.org"}
NOISE_SUFFIXES = (".example.com", ".example.org", ".example.net", ".local", ".test", ".invalid", ".localhost", ".w3.org")
REVERSE_DNS_FIRST = {"com", "org", "net", "io", "edu", "gov"}
LINKS_LIMIT = 60


def _public_host(host: str) -> bool:
    """A host worth listing: a public name with a dot, not a placeholder, a local address or a schema namespace."""
    if not host or "." not in host or host in NOISE_HOSTS or host.endswith(NOISE_SUFFIXES):
        return False
    if re.fullmatch(r"[\d.]+", host):
        return False  # bare IP addresses are often internal, so they are not listed
    return True


def detect_links(repo: Repo, out: dict) -> None:
    from urllib.parse import urlsplit
    hosts: dict[str, set[str]] = defaultdict(set)
    urls: dict[str, set[str]] = defaultdict(set)
    insecure: set[str] = set()
    with_credentials: set[str] = set()
    for p, t in repo.files.items():
        for raw in URL_RX.findall(t):
            raw = raw.rstrip(".,;:")
            try:
                u = urlsplit(raw)
                host = (u.hostname or "").lower()
                port = u.port
            except ValueError:
                continue
            if u.username or u.password:
                with_credentials.add(p)  # an address with a password or token in it: reported, never listed
                continue
            if not _public_host(host):
                continue
            hosts[host].add(p)
            scheme = u.scheme.lower()
            display = f"{scheme}://{host}" + (f":{port}" if port else "") + (u.path or "")[:120]
            urls[display].add(p)
            if scheme == "http":
                insecure.add(p)
        for m in QUOTED_HOST_RX.finditer(t):
            host = m.group(1).lower()
            if host.split(".")[0] in REVERSE_DNS_FIRST:
                continue  # com.acme.app and similar are package names, not hosts
            if _public_host(host):
                hosts[host].add(p)

    def plural(n: int, word: str) -> str:
        return f"{n} {word}" + ("" if n == 1 else "s")

    if hosts:
        out["links.domains"] = F("links.domains", "links", "Domains the code calls",
                                 [f"{h} ({plural(len(fs), 'file')})" for h, fs in sorted(hosts.items())[:LINKS_LIMIT]],
                                 "verified", set().union(*hosts.values()),
                                 note="Host names only. Query strings are dropped. Check each one: these are the outside systems the application depends on.")
    if urls:
        out["links.urls"] = F("links.urls", "links", "Web addresses the code uses",
                              [f"{u} ({plural(len(fs), 'file')})" for u, fs in sorted(urls.items())[:LINKS_LIMIT]],
                              "verified", set().union(*urls.values()),
                              note="Scheme, host and path only. Query strings and fragments are not kept.")
    if insecure:
        out["links.insecure"] = F("links.insecure", "links", "Plain HTTP addresses to outside hosts",
                                  len(insecure), "verified", insecure, severity="medium",
                                  note="Traffic over plain HTTP can be read or changed on the way. Move these to HTTPS, or confirm the host is internal.")
    if with_credentials:
        out["links.credentials"] = F("links.credentials", "links", "Addresses with a password or token in them",
                                     len(with_credentials), "verified", with_credentials, severity="high",
                                     note="A password or token written into an address. Remove it and rotate the secret. The address itself is not listed.")


def detect_epic(repo: Repo, out: dict) -> None:
    fhir_versions: dict[str, set[str]] = defaultdict(set)
    url_files: dict[str, set[str]] = defaultdict(set)
    for p, t in repo.files.items():
        for m in re.finditer(r"/api/FHIR/(R\d)\b", t):
            fhir_versions[m.group(1)].add(p)
        for u in re.findall(FHIR_URL, t):
            url_files[u].add(p)

    if fhir_versions:
        out["epic.fhir_versions"] = F("epic.fhir_versions", "epic", "FHIR API versions referenced",
                                      sorted(fhir_versions), "verified", set().union(*fhir_versions.values()),
                                      note="FHIR is a standard. Confirm the vendor is Epic using the Epic-specific signals below.")
    if url_files:
        out["epic.fhir_endpoints"] = F("epic.fhir_endpoints", "epic", "Distinct FHIR endpoint URLs",
                                       len(url_files), "verified", set().union(*url_files.values()),
                                       note="URL hosts are counted but not written to output.")

    specific = hits(repo, EPIC_SPECIFIC)
    out["epic.epic_specific"] = F("epic.epic_specific", "epic", "Epic-specific endpoints or hosts",
                                  "yes" if specific else "no", "verified", specific)

    smart = hits(repo, SMART_SIGNALS)
    out["epic.smart_auth_signals"] = F("epic.smart_auth_signals", "epic", "SMART or OAuth backend-auth signals",
                                       "yes" if smart else "no", "verified", smart)

    bridges = hits(repo, r"\bBridges\b")
    if bridges:
        out["epic.bridges_references"] = F("epic.bridges_references", "epic", "References to Bridges configuration",
                                           len(bridges), "inferred", bridges,
                                           note="The word Bridges can be unrelated. Confirm against an Epic export.")

    msg_types: dict[str, set[str]] = defaultdict(set)
    for p, t in repo.files.items():
        for m in re.finditer(HL7_MSG, t):
            msg_types[f"{m.group(1)}^{m.group(2)}"].add(p)
    msh = hits(repo, r"^MSH\|", re.M)
    if msh or msg_types:
        out["epic.hl7_message_types"] = F(
            "epic.hl7_message_types", "epic", "HL7 v2 message types in files",
            sorted(msg_types) or ["none found"], "verified",
            set().union(*msg_types.values()) if msg_types else msh,
        )

    pid = hits(repo, r"^PID\|", re.M)
    if pid:
        out["privacy.hl7_patient_segments"] = F(
            "privacy.hl7_patient_segments", "privacy", "Files with HL7 patient identifier (PID) segments",
            len(pid), "verified", pid, severity="high",
            note="Identifier values are not recorded. Redact these files before they are stored or sent to any model.",
        )


def _image(path: str, ref: str, source: str) -> dict:
    base = ref.split("@")[0]
    last = base.rsplit("/", 1)[-1]
    tag = last.split(":", 1)[1] if ":" in last else None
    return {
        "file": path, "source": source, "image": ref, "tag": tag or "none",
        "pinned_by_digest": "@sha256:" in ref,
        "uses_latest_or_no_tag": tag in (None, "latest"),
    }


def detect_containers(repo: Repo, out: dict) -> None:
    images: list[dict] = []
    for p in repo.paths:
        if p not in repo.files:
            continue
        name = p.rsplit("/", 1)[-1]
        t = repo.files[p]
        if name == "Dockerfile" or name.startswith("Dockerfile."):
            aliases = {a.lower() for a in re.findall(r"\bAS\s+(\S+)", t, re.I)}
            for m in re.finditer(r"^\s*FROM\s+(?:--\S+\s+)*([^\s$][^\s]*)", t, re.M | re.I):
                ref = m.group(1)
                if ref.lower() in aliases or ref.lower() == "scratch":
                    continue
                images.append(_image(p, ref, "Dockerfile"))
        elif re.search(r"(^|[-_])compose[^/]*\.ya?ml$", name, re.I):
            for m in re.finditer(r"^\s*image:\s*['\"]?([^\s'\"#]+)", t, re.M):
                images.append(_image(p, m.group(1), "compose"))

    severity = None
    if any(i["uses_latest_or_no_tag"] for i in images):
        severity = "high"
    elif any(not i["pinned_by_digest"] for i in images):
        severity = "medium"
    out["containers.images"] = F(
        "containers.images", "containers", "Container base and service images", images,
        "verified", [i["file"] for i in images],
        note="A tag can change after you test it. Pin by digest before migrating.",
        severity=severity,
    )


def detect_delivery(repo: Repo, out: dict) -> None:
    ci = [p for p in repo.paths if re.search(CI_RX, p)]

    def name(p: str) -> str:
        if ".github/workflows/" in p:
            return "GitHub Actions"
        if "azure-pipelines" in p:
            return "Azure Pipelines"
        if p.endswith("Jenkinsfile"):
            return "Jenkins"
        if "gitlab-ci" in p:
            return "GitLab CI"
        if "bitbucket-pipelines" in p:
            return "Bitbucket Pipelines"
        return "CircleCI"

    systems = sorted({name(p) for p in ci})
    out["delivery.ci"] = F("delivery.ci", "delivery", "CI/CD pipelines", systems or ["none found"], "verified", ci)


def detect_infrastructure(repo: Repo, out: dict) -> None:
    tf = [p for p in repo.paths if p.endswith(".tf")]
    providers = sorted({m for p in tf for m in re.findall(r'provider\s+"(\w+)"', repo.files.get(p, ""))})
    bicep = [p for p in repo.paths if p.endswith(".bicep")]
    helm = [p for p in repo.paths if p.endswith("Chart.yaml")]
    cfn = sorted(hits(repo, r"AWSTemplateFormatVersion"))
    k8s = sorted(p for p, t in repo.files.items()
                 if p.endswith((".yml", ".yaml")) and re.search(r"^apiVersion:", t, re.M) and re.search(r"^kind:", t, re.M))
    kube_kinds = sorted({k for p in k8s for k in re.findall(r"^kind:\s*(\w+)", repo.files[p], re.M)})
    compose = [p for p in repo.paths if re.search(r"(^|[-_/])compose[^/]*\.ya?ml$", p, re.I)]

    summary = {
        "terraform_files": len(tf), "terraform_providers": providers,
        "bicep_files": len(bicep), "helm_charts": len(helm),
        "cloudformation_templates": len(cfn), "kubernetes_manifests": len(k8s),
        "kubernetes_kinds": kube_kinds, "compose_files": len(compose),
    }
    has_iac = bool(tf or bicep or helm or cfn or k8s)
    out["infrastructure.as_code"] = F(
        "infrastructure.as_code", "infrastructure",
        "Infrastructure defined as code" if has_iac else "No infrastructure as code found", summary, "verified",
        tf + bicep + helm + cfn + k8s + compose,
        note=None if has_iac else "No infrastructure-as-code found. The live environment must be inventoried through read-only cloud access or the inventory script.",
        severity=None if has_iac else "medium",
    )


def detect_legacy(repo: Repo, root: Path, out: dict, metadata: list[dict]) -> None:
    """Legacy languages, screens in classic ASP, tables used in legacy SQL, database files, and the metadata
    from the read-only script. Tier 3 files are counted, not read."""
    langs: dict[str, dict] = {}
    lang_files: dict[str, set[str]] = defaultdict(set)
    pack_screens: set[str] = set()
    pack_tables: dict[str, set[str]] = defaultdict(set)
    depends: dict[str, set[str]] = defaultdict(set)
    for p in repo.paths:
        text = repo.files.get(p)
        lang = inventory.language_for(p, text)
        if not lang:
            continue
        row = langs.setdefault(lang["name"], {"tier": lang["tier"], "files": 0, "status": lang["status"]})
        row["files"] += 1
        lang_files[lang["name"]].add(p)
        pack = lang["pack"]
        if pack is None or text is None or pack.name in ("Classic ASP", "Classic ASP include"):
            continue  # classic ASP is read by the ASP functions below
        result = languages.extract(pack, p, text)
        pack_screens |= {f"{name} ({p})" for name in result.screens}
        for t in result.tables:
            pack_tables[t].add(p)
        for d in result.depends:
            depends[d].add(p)
    if langs:
        rows = [f"{name} (tier {v['tier']}): {v['files']} files, {v['status']}"
                for name, v in sorted(langs.items(), key=lambda kv: (kv[1]["tier"], kv[0]))]
        out["legacy.languages"] = F("legacy.languages", "stack", "Legacy languages detected", rows, "verified",
                                    set().union(*lang_files.values()),
                                    note="Tier 1 and 2 are read as source. Tier 3 is counted by file extension only.")
    if depends:
        out["legacy.dependencies"] = F("legacy.dependencies", "stack", "Programs and modules the legacy code calls or uses",
                                       {"count": len(depends), "names": sorted(depends, key=str.lower)[:200]}, "inferred",
                                       set().union(*depends.values()),
                                       note="Names as the code writes them, taken from calls, uses and includes. Not checked against the systems they name.")

    views = legacy.asp_views(repo.files)
    pages = legacy.asp_pages(repo.paths)
    pages_without_views = [p for p in pages if p in repo.files and not legacy.views_in(repo.files[p])]
    if pack_screens and not (views or pages):
        prior = out.get("ui.screens", {}).get("value") or 0
        out["ui.screens"] = F("ui.screens", "ui_portal", "Screens (templates, page components and legacy forms)",
                              (prior if isinstance(prior, int) else 0) + len(pack_screens), "inferred", set(),
                              note="Each template, page component, form, map or window counts as one screen. Confirm the count with the team.")
    if views or pages:
        out["legacy.views"] = F("legacy.views", "ui_portal", "Screens switched in classic ASP code",
                                {"count": len(views), "names": sorted(views, key=str.lower)[:200]}, "verified",
                                set(views.values()),
                                note="Each distinct ControlName value is one screen. Names come from the code and are capped at 200.")
        # Screens: each view, plus each page that does not switch views. Pages that switch views are not counted twice.
        prior = out.get("ui.screens", {}).get("value") or 0
        if not isinstance(prior, int):
            prior = 0
        total = prior + len(views) + len(pages_without_views) + len(pack_screens)
        out["ui.screens"] = F("ui.screens", "ui_portal", "Screens (templates, page components, ASP views and legacy forms)", total,
                              "inferred", set(views.values()) | set(pages_without_views),
                              note="Each template or page component counts as one screen, and each classic ASP view counts as one. Fragments and email templates are included, so confirm the count with the team.")

    code_tables: dict[str, set[str]] = defaultdict(set)
    spelled: dict[str, Counter] = defaultdict(Counter)
    for key, files_using in legacy.sql_tables(repo.files).items():
        spelled[key.lower()][key] += 1
        code_tables[key.lower()] |= set(files_using)
    for key, files_using in pack_tables.items():
        spelled[key.lower()][key] += 1
        code_tables[key.lower()] |= files_using
    if code_tables:
        shown = {k: spelled[k].most_common(1)[0][0] for k in code_tables}
        names = [shown[k] for k in sorted(code_tables)]
        out["data.tables_in_code"] = F("data.tables_in_code", "data", "Tables used in SQL in legacy code",
                                       {"count": len(names), "names": names}, "inferred",
                                       set().union(*code_tables.values()),
                                       note="Read from SQL in legacy code, in string literals and in statements. The database itself is not opened, so these are the names the code uses, not a schema.")

    routine_names = legacy.routines(repo.files)
    out["data.routines_in_code"] = F("data.routines_in_code", "data", "Views, stored procedures and functions in code",
                                     {"views": len(routine_names["views"]), "procedures": len(routine_names["procedures"]),
                                      "functions": len(routine_names["functions"]),
                                      "names": {k: sorted(v.values(), key=str.lower)[:200] for k, v in routine_names.items()}},
                                     "verified", set(),
                                     note="Read from CREATE statements in the code. Objects that exist only inside a database, such as Access saved queries, appear once a structure file lists them.")

    dbs = legacy.database_files(root, repo.paths)
    if dbs:
        out["legacy.databases"] = F("legacy.databases", "data", "Database files found",
                                    [f"{d['engine']} (tier {d['tier']}): {d['path']} ({d['identified']})" for d in dbs],
                                    "verified", [d["path"] for d in dbs],
                                    note="Identified from the first bytes of each file where possible. The contents are not opened here.")
        engines = sorted({d["engine"] for d in dbs if d["tier"] < 3})
        current = out.get("data.database_engines")
        if current is not None and engines:
            names = [v for v in (current.get("value") or []) if v != "none found"]
            ev = set(current.get("evidence") or []) | {d["path"] for d in dbs}
            out["data.database_engines"] = F("data.database_engines", "data", "Database engines",
                                             sorted(set(names) | set(engines)), "verified", ev,
                                             note="From JDBC URLs, driver dependencies and database file signatures.")

    if metadata:
        tables = [t for doc in metadata for t in doc["tables"]]
        detail = [{"name": t["name"], "row_count": t.get("row_count"),
                   "fields": [{"name": c["name"], "type": c["type"], "nullable": c["nullable"]} for c in t["columns"]]}
                  for t in sorted(tables, key=lambda t: t["name"].lower())][:300]
        out["data.database_metadata"] = F(
            "data.database_metadata", "data", "Tables and fields from metadata files",
            {"databases": len(metadata), "tables": len(tables), "fields": sum(len(t["columns"]) for t in tables),
             "table_names": sorted({t["name"] for t in tables}, key=str.lower)[:300], "detail": detail},
            "verified", [doc["database"] for doc in metadata],
            note="From the read-only metadata script: names, types, nullability and row counts. No row values are included.")

    skipped = [{"path": r["path"], "reason": r["reason"]} for r in legacy.not_read_yet(repo.files, repo.paths, 0)]
    skipped += [{"path": p, "reason": "Over the 2 MB limit, so not read."} for p in repo.too_large]
    if skipped:
        out["legacy.not_read"] = F("legacy.not_read", "stack", "Files listed but not read",
                                   {"count": len(skipped), "files": [r["path"] for r in skipped][:100]},
                                   "verified", [r["path"] for r in skipped],
                                   note="Each file is listed with the reason it was not read. Confirm these by hand.")


def git_dates_for(root: Path) -> dict:
    """First and last commit date per path. Empty when the folder is not a git repository, and when the history is
    shallow: a shallow clone holds only the newest commits, so every file would look new."""
    if not is_repo_root(root):
        return {}
    try:
        if git(root, "rev-parse", "--is-shallow-repository").strip() == "true":
            return {}
    except RuntimeError:
        return {}
    try:
        return age.git_dates(git(root, "log", "--name-only", "--format=%ad", "--date=short", "-n", "20000"))
    except RuntimeError:
        return {}


# ---- How it is built, what it does, and where it is hosted ----------------------------------------
# The size of the source, the capabilities the project describes, the dashboards it draws, the services the code
# calls, and (only when turned on) the registrar of the application's domain. The rules are generic, so they
# apply to every application that is reviewed.
SIZE_SKIP_SEGMENTS = {"node_modules", "vendor", "dist", "build", "target", "bin", "obj", "__pycache__", ".venv", "venv",
                      ".git", "packages", ".wrangler", "wrangler-out"}
MINIFIED_RX = re.compile(r"\.min\.(js|css)$")
PROSE_EXT = (".md", ".txt", ".rst", ".adoc")
UI_EXT = (".html", ".htm", ".tsx", ".jsx", ".vue", ".svelte", ".razor", ".cshtml", ".jsp", ".aspx", ".py", ".js", ".ts")
DASHBOARD_RX = re.compile(r"dashboard|analytics|metrics|kpi|scorecard|overview|insights", re.I)
CHART_RX = re.compile(r"chart\.js|new Chart\(|recharts|highcharts|apexcharts|echarts|plotly|google\.visualization|chartjs")
SERVICE_LIMIT = 60

# (group, name, path pattern or None, text pattern or None). Text is matched in code and config, never in prose files.
SERVICES = [
    ("Hosting", "Cloudflare", r"(^|/)wrangler\.(toml|jsonc?)$", r"workers\.dev|pages\.dev|api\.cloudflare\.com|wrangler"),
    ("Hosting", "GitHub (source code and Actions)", r"^\.github/", None),
    ("Hosting", "Netlify", r"(^|/)netlify\.toml$", r"netlify\.app"),
    ("Hosting", "Vercel", r"(^|/)vercel\.json$", r"vercel\.app"),
    ("Hosting", "Heroku", r"(^|/)Procfile$", r"herokuapp\.com"),
    ("Hosting", "Microsoft Azure", None, r"azurewebsites\.net|blob\.core\.windows\.net|@azure/|Microsoft\.Azure"),
    ("Hosting", "Amazon Web Services", None, r"amazonaws\.com|@aws-sdk/|import boto3"),
    ("Hosting", "Google Cloud", None, r"\.run\.app|cloud\.google\.com|@google-cloud/"),
    ("Database", "Supabase", r"^supabase/", r"supabase\.co\b|@supabase/|supabase-js|SUPABASE_URL"),
    ("Database", "Firebase", None, r"firebaseio\.com|@firebase/|firebase/firestore"),
    ("Email", "Resend", None, r"api\.resend\.com|from ['\"]resend['\"]|require\(['\"]resend['\"]\)|\bresend==|['\"]resend['\"]\s*:"),
    ("Email", "SendGrid", None, r"api\.sendgrid\.com|@sendgrid/"),
    ("Email", "Mailgun", None, r"api\.mailgun\.net"),
    ("Authentication", "Auth0", None, r"[Aa]uth0"),
    ("Authentication", "Clerk", None, r"@clerk/"),
    ("Authentication", "Microsoft Entra ID (Azure AD)", None, r"login\.microsoftonline\.com|@azure/msal|\bmsal\b|AddMicrosoftIdentityWebApp|Microsoft\.Identity"),
    ("Authentication", "Okta", None, r"\bOkta\b|\bokta\b"),
    ("Authentication", "Amazon Cognito", None, r"[Cc]ognito"),
    ("Authentication", "Keycloak", None, r"[Kk]eycloak"),
    ("Authentication", "Google sign-in", None, r"accounts\.google\.com|google-auth"),
    ("Authentication", "Passport.js", None, r"require\(['\"]passport|from ['\"]passport"),
    ("Authentication", "SAML single sign-on", None, r"\bSAML\b|saml2"),
    ("Authentication", "OpenID Connect or OAuth 2.0", None, r"openid-client|OpenIdConnect|oauth2"),
    ("AI", "OpenAI", None, r"api\.openai\.com|from ['\"]openai['\"]|import openai|OpenAI\("),
    ("AI", "Anthropic (Claude)", None, r"api\.anthropic\.com|@anthropic-ai/sdk|import anthropic|Anthropic\("),
    ("AI", "Google Gemini", None, r"generativelanguage\.googleapis\.com|@google/genai|google\.generativeai|vertexai"),
    ("AI", "Azure OpenAI", None, r"openai\.azure\.com"),
    ("AI", "Amazon Bedrock", None, r"bedrock-runtime|BedrockRuntime"),
    ("AI", "Groq", None, r"api\.groq\.com"),
    ("AI", "Mistral AI", None, r"api\.mistral\.ai"),
    ("AI", "Hugging Face", None, r"api-inference\.huggingface\.co|huggingface_hub|@huggingface/"),
]
REGISTRAR_BY_NAME_SERVER = [
    ("domaincontrol.com", "GoDaddy"), ("cloudflare.com", "Cloudflare"), ("registrar-servers.com", "Namecheap"),
    ("awsdns", "Amazon Route 53"), ("googledomains.com", "Google Domains (now Squarespace)"),
    ("azure-dns", "Microsoft Azure DNS"), ("name.com", "Name.com"), ("dnsimple.com", "DNSimple"),
]
APP_DOMAIN_RX = re.compile(r"(?:APP_ORIGIN|APP_URL|APP_BASE_URL|BASE_URL|PUBLIC_URL|SITE_URL|homepage)\s*[:=]\s*[\"']?https?://([A-Za-z0-9.-]+)")


def _in_source(path: str) -> bool:
    """A file that is the project's own code or config, not a dependency, a build output or a minified bundle."""
    return not any(seg in SIZE_SKIP_SEGMENTS for seg in path.split("/")[:-1]) and not MINIFIED_RX.search(path)


def detect_size(repo: Repo, out: dict) -> None:
    """Every text file in the project, counted as files and as lines. Dependencies, build output and minified files are left out."""
    files = lines = 0
    for p, t in repo.files.items():
        if not isinstance(t, str) or not _in_source(p):
            continue
        files += 1
        lines += t.count("\n") + (1 if t and not t.endswith("\n") else 0)
    out["build.size"] = F("build.size", "stack", "Source files and lines of code", {"files": files, "lines": lines}, "verified", [],
                          note="Counts every text file in the project, except dependency folders, build output and minified files. Binary files are not counted, and lines are counted as written in the files.")


def detect_capabilities(out: dict) -> None:
    """The capabilities the project describes, taken from the section headings of its own README."""
    purpose = out.get("app.purpose") or {}
    value = purpose.get("value") if isinstance(purpose.get("value"), dict) else {}
    names = [str(f).strip() for f in (value.get("features") or []) if str(f).strip()]
    seen, unique = set(), []
    for n in names:
        if n.lower() not in seen:
            seen.add(n.lower())
            unique.append(n)
    out["build.capabilities"] = F("build.capabilities", "stack", "Capabilities the project describes",
                                  {"count": len(unique), "names": unique[:200]}, "inferred", purpose.get("evidence") or [],
                                  note="Taken from the section headings in the project's own README, so the names are the ones the project uses. Confirm the list with the team."
                                  if unique else "The README has no section list, so no capabilities could be named.")


def _screen_name(path: str) -> str:
    base = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if base.lower() == "index" and "/" in path:
        base = path.split("/")[-2]
    base = re.sub(r"[-_]+", " ", base).strip()
    return base[:1].upper() + base[1:]


def detect_dashboards(repo: Repo, out: dict) -> None:
    """Pages that look like dashboards: their name or path says so, or they draw charts."""
    found: dict[str, str] = {}  # lower-case name -> the file it came from
    for p, t in repo.files.items():
        if not isinstance(t, str) or not p.endswith(UI_EXT) or not _in_source(p):
            continue
        if not (DASHBOARD_RX.search(p) or CHART_RX.search(t)):
            continue
        name = _screen_name(p)
        if name and name.lower() not in found:
            found[name.lower()] = p
    names = [_screen_name(p) for p in sorted(found.values(), key=str.lower)]
    out["ui.dashboards"] = F("ui.dashboards", "data", "Dashboards in the application",
                             {"count": len(names), "names": names[:200]}, "inferred", sorted(found.values())[:200],
                             note="A page counts when its name or path says dashboard, analytics, metrics, KPI, scorecard, overview or insights, or when it draws a chart. Confirm the list with the team: a page named overview is not always a dashboard.")


def detect_services(repo: Repo, out: dict) -> None:
    """Services the code calls, grouped by what they do. Each one is listed with the files that show it."""
    hits: dict[tuple[str, str], set[str]] = defaultdict(set)
    for group, name, path_rx, text_rx in SERVICES:
        for p in repo.paths:
            if not _in_source(p):
                continue
            if path_rx and re.search(path_rx, p):
                hits[(group, name)].add(p)
            text = repo.files.get(p)
            if text_rx and isinstance(text, str) and not p.endswith(PROSE_EXT) and re.search(text_rx, text):
                hits[(group, name)].add(p)
    grouped: dict[str, list[str]] = defaultdict(list)
    evidence: set[str] = set()
    for (group, name), files in sorted(hits.items(), key=lambda kv: (kv[0][0], kv[0][1].lower())):
        grouped[group].append(f"{name} ({len(files)} file{'s' if len(files) != 1 else ''})")
        evidence |= files
    if grouped:
        out["hosting.services"] = F("hosting.services", "infrastructure", "Services the application uses",
                                    {group: items[:SERVICE_LIMIT] for group, items in grouped.items()}, "verified", evidence,
                                    note="Found in the project's code and configuration, not in its documents. Each service is listed with the number of files that use it. Check each one against the accounts the team actually holds.")


def app_domain(repo: Repo) -> str | None:
    """The domain the application is served from, from a GitHub Pages CNAME file or from a configured site address."""
    for p in ("CNAME", "public/CNAME", "docs/CNAME"):
        if p not in repo.paths:
            continue
        try:
            text = (repo.root / p).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            host = text.strip().splitlines()[0].strip().lower()
            if _public_host(host):
                return host
    counts: Counter = Counter()
    for p, t in repo.files.items():
        if isinstance(t, str) and _in_source(p) and not p.endswith(PROSE_EXT):
            for m in APP_DOMAIN_RX.finditer(t):
                if _public_host(m.group(1).lower()):
                    counts[m.group(1).lower()] += 1
    return counts.most_common(1)[0][0] if counts else None


def registrable(host: str) -> str:
    """The name a registrar sells: the last two labels. Multi-part public suffixes such as .co.uk are not handled."""
    return ".".join(host.split(".")[-2:])


def name_servers(domain: str) -> list[str] | None:
    """The name servers of a domain, from dig. None when dig is not installed or does not answer."""
    try:
        res = subprocess.run(["dig", "+short", "NS", domain], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    servers = sorted({line.strip().rstrip(".").lower() for line in res.stdout.splitlines() if line.strip()})
    return servers or None


def detect_registrar(repo: Repo, out: dict, lookup: bool) -> None:
    """The domain of the application. The registrar is looked up only when the user has turned the lookup on."""
    domain = app_domain(repo)
    if not domain:
        out["hosting.domain"] = F("hosting.domain", "infrastructure", "Domain of the application", None, "inferred", [],
                                  note="No domain was found in the code or configuration, so no registrar lookup was made.")
        return
    base = registrable(domain)
    if not lookup:
        out["hosting.domain"] = F("hosting.domain", "infrastructure", "Domain of the application", {"domain": base, "registrar": "not looked up"},
                                  "inferred", [], note="The registrar lookup is off by default. Turn it on to read the name servers of this domain.")
        return
    servers = name_servers(base)
    if servers is None:
        out["hosting.domain"] = F("hosting.domain", "infrastructure", "Domain of the application", {"domain": base, "registrar": "lookup unavailable"},
                                  "inferred", [], note="The name servers could not be read in this run, so the registrar is unknown.")
        return
    registrar = next((name for key, name in REGISTRAR_BY_NAME_SERVER if any(key in s for s in servers)), "unknown")
    out["hosting.domain"] = F("hosting.domain", "infrastructure", "Domain of the application",
                              {"domain": base, "registrar": registrar, "name_servers": servers}, "verified", [],
                              note="The name servers show who runs DNS for the domain. The registrar is usually the same company, but confirm it with the domain account.")


# ---- APIs, background workers and AI agents -------------------------------------------------------
# Routes the application exposes, jobs it runs without a user, calls it makes to an AI model, and agents it names.
API_PATTERNS = [
    # Express, Koa, Fastify and Cloudflare routers: app.get('/path', ...)
    re.compile(r"\b(?:app|router|server|fastify|api|route)\.(get|post|put|delete|patch)\(\s*['\"`](/[^'\"`\s]*)"),
    # FastAPI and Flask: @app.get('/path'), @app.route('/path')
    re.compile(r"@(?:app|router|bp|blueprint|api)\.(get|post|put|delete|patch|route)\(\s*['\"](/[^'\"]*)"),
    # Spring: @GetMapping("/path"), @RequestMapping(value = "/path")
    re.compile(r"@(Get|Post|Put|Delete|Patch|Request)Mapping\(\s*(?:value\s*=\s*|path\s*=\s*)?['\"](/[^'\"]*)"),
    # ASP.NET: [HttpGet("path")]
    re.compile(r"\[(HttpGet|HttpPost|HttpPut|HttpDelete|HttpPatch)\(\s*['\"]([^'\"]*)"),
]
WORKER_PATTERNS = [
    ("Scheduled job", re.compile(r"@Scheduled\b|\bcron\.schedule\(|\bnode-cron\b|\bschedule\.every\(|@scheduled_job|RecurringJob\.AddOrUpdate|\bsp_add_job\b|(?i:CREATE\s+EVENT)\b")),
    ("Queue consumer", re.compile(r"@(?:Jms|Kafka|Rabbit|Sqs)Listener\b|new\s+Worker\(|\bbullmq\b|\bshared_task\b|@app\.task\b|@celery\.task\b|async\s+queue\s*\(\s*batch")),
    ("Background service", re.compile(r"\bBackgroundService\b|\bIHostedService\b|async\s+scheduled\s*\(")),
]
AI_CALL_RX = re.compile(r"chat\.completions\.create\(|messages\.create\(|messages\.stream\(|responses\.create\(|generateContent\(|ChatCompletion\.create\(|\.converse\(|InvokeModel\(")
AGENT_DECLARATION_RX = re.compile(r"\b(?:class|def|function|interface|struct|const|let|var|void)\s+(\w*[Aa]gent\w*)")
SQL_AGENT_TABLE_RX = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?(?:[`\"\[]?\w+[`\"\]]?\s*\.\s*)?[`\"\[]?(\w*agent\w*)", re.I)
NOT_AGENTS = {"useragent", "user_agent"}


def _route_method(raw: str) -> str:
    raw = raw.replace("Http", "").replace("Mapping", "").lower()
    return "ANY" if raw in ("request", "route") else raw.upper()


def detect_apis(repo: Repo, out: dict) -> None:
    routes: set[str] = set()
    files: set[str] = set()
    for p, t in repo.files.items():
        if not isinstance(t, str) or not _in_source(p) or p.endswith(PROSE_EXT):
            continue
        for rx in API_PATTERNS:
            for m in rx.finditer(t):
                path = m.group(2) if m.lastindex and m.lastindex >= 2 else ""
                routes.add(f"{_route_method(m.group(1))} {path}".strip())
                files.add(p)
    names = sorted(routes, key=str.lower)
    out["build.apis"] = F("build.apis", "stack", "APIs the application exposes",
                          {"count": len(names), "names": names[:200]}, "verified" if names else "inferred", files,
                          note="Routes written in the code, for web frameworks and their annotations. Routes built at run time, or defined outside the project, are not found.")


def detect_workers(repo: Repo, out: dict) -> None:
    by_kind: Counter = Counter()
    where: set[str] = set()
    files: set[str] = set()
    for p, t in repo.files.items():
        if not isinstance(t, str) or not _in_source(p) or p.endswith(PROSE_EXT):
            continue
        for kind, rx in WORKER_PATTERNS:
            n = len(rx.findall(t))
            if n:
                by_kind[kind] += n
                where.add(f"{kind}: {p}")
                files.add(p)
    toml = repo.files.get("wrangler.toml")
    if isinstance(toml, str):
        m = re.search(r"crons\s*=\s*\[([^\]]*)\]", toml)
        if m:
            c = len(re.findall(r"['\"][^'\"]+['\"]", m.group(1)))
            if c:
                by_kind["Scheduled job (Cloudflare cron)"] += c
                where.add("Scheduled job (Cloudflare cron): wrangler.toml")
                files.add("wrangler.toml")
    total = sum(by_kind.values())
    out["build.workers"] = F("build.workers", "stack", "Background workers and scheduled jobs",
                             {"count": total, "names": sorted(where, key=str.lower)[:200], "by_kind": dict(by_kind)},
                             "verified" if total else "inferred", files,
                             note="Scheduled jobs, queue consumers and background services written in the code, counted by the number of definitions. Jobs defined in the database or on a server outside the project are not found.")


def detect_ai_agents(repo: Repo, out: dict) -> None:
    sites = 0
    site_files: set[str] = set()
    names: set[str] = set()
    name_files: set[str] = set()
    for p, t in repo.files.items():
        if not isinstance(t, str) or not _in_source(p) or p.endswith(PROSE_EXT):
            continue
        n = len(AI_CALL_RX.findall(t))
        if n:
            sites += n
            site_files.add(p)
        for m in AGENT_DECLARATION_RX.finditer(t):
            if m.group(1).lower() not in NOT_AGENTS:
                names.add(m.group(1))
                name_files.add(p)
        if p.lower().endswith(".sql"):
            for m in SQL_AGENT_TABLE_RX.finditer(t):
                names.add(m.group(1))
                name_files.add(p)
    out["build.ai_call_sites"] = F("build.ai_call_sites", "stack", "AI model calls in the code",
                                   {"count": sites, "files": len(site_files)}, "verified" if sites else "inferred", site_files,
                                   note="Calls to a model's chat, message or generate functions, counted by call. A call that goes through a wrapper function is counted once, where the wrapper is called.")
    unique = {}
    for n in sorted(names, key=str.lower):
        unique.setdefault(n.lower(), n)
    listed = sorted(unique.values(), key=str.lower)
    out["build.ai_agents"] = F("build.ai_agents", "stack", "AI agents named in the code",
                               {"count": len(listed), "names": listed[:200]}, "inferred", name_files,
                               note="Classes, functions and tables whose names contain 'agent'. Confirm the list with the team: a name with 'agent' is not always an AI agent.")


# ---- Edge functions, separate programs, email, personal data and capability names ------------------
EDGE_FUNCTION_DIRS = [
    (re.compile(r"^supabase/functions/([^/]+)/"), "Supabase"),
    (re.compile(r"^netlify/functions/([^/]+?)(?:\.\w+)?(?:/|$)"), "Netlify"),
    (re.compile(r"^functions/([^/]+)/"), "Firebase"),
    (re.compile(r"^api/([^/]+?)\.(?:js|ts|py)$"), "Vercel"),
]
SHARED_FUNCTION_NAMES = {"_shared", "shared"}
MANIFEST_KIND = {"package.json": "Node", "pyproject.toml": "Python", "setup.py": "Python", "requirements.txt": "Python",
                 "pom.xml": "Java", "build.gradle": "Java", "go.mod": "Go", "Cargo.toml": "Rust", "composer.json": "PHP", "Gemfile": "Ruby"}
POLL_RX = re.compile(r"setInterval\(|\bpoll\w*\(|while\s*\(\s*true\s*\)|while\s+True\s*:")
OUTBOUND_HTTP_RX = re.compile(r"\bfetch\(|https?://|\baxios\b|requests\.(?:get|post)\(|\bhttp\.request\(|HttpClient\b")
MAIL_PROVIDERS = [
    (re.compile(r"api\.resend\.com|\bresend\.emails\b"), "Resend"),
    (re.compile(r"api\.sendgrid\.com|@sendgrid/|\bSendGridClient\b"), "SendGrid"),
    (re.compile(r"api\.mailgun\.net"), "Mailgun"),
    (re.compile(r"\bnodemailer\b|\bsmtplib\b|\bSmtpClient\b|\bMailKit\b"), "SMTP"),
    (re.compile(r"\bsendmail\b|\bMailMessage\b"), "Sendmail or mail message"),
]
SENDER_SETTING_RX = re.compile(r"\b([A-Z][A-Z0-9_]*(?:FROM|SENDER)[A-Z0-9_]*)\b")
PERSONAL_COLUMN_RX = re.compile(r"e[-_]?mail|phone|mobile|address|first_?name|last_?name|full_?name|surname|birth|\bdob\b|\bssn\b|passport|national_?id|tax_?id|ip_?address|gender|nationality|salary", re.I)
AUDIT_TABLE_RX = re.compile(r"audit|usage|\blog|event|history|trace|activity", re.I)
CREATE_TABLE_BODY_RX = re.compile(r"create\s+table\s+(?:if\s+not\s+exists\s+)?(?:[`\"\[]?\w+[`\"\]]?\s*\.\s*)?[`\"\[]?(\w+)[`\"\]]?\s*\((.*?)\)\s*;", re.I | re.S)
COLUMN_SKIP = {"primary", "foreign", "unique", "constraint", "check", "index", "key", "exclude"}
CAPABILITY_STOP = {
    "test", "tests", "spec", "index", "main", "config", "utils", "util", "common", "shared", "component", "components", "page", "pages",
    "screen", "screens", "model", "models", "route", "routes", "type", "types", "service", "services", "library", "lib", "source", "app",
    "apps", "data", "user", "users", "admin", "auth", "login", "logout", "setting", "settings", "home", "list", "view", "views", "form",
    "forms", "table", "tables", "create", "update", "delete", "helper", "helpers", "style", "styles", "layout", "assets", "public",
    "static", "build", "dist", "node", "package", "readme", "license", "migration", "migrations", "supabase", "functions", "function",
    "handler", "handlers", "controller", "controllers", "repository", "repositories", "dashboard", "dashboards", "report", "reports",
    "status", "state", "event", "events", "audit", "usage", "project", "projects", "member", "members", "invite", "invites", "account",
    "accounts", "client", "clients", "server", "worker", "workers", "job", "jobs", "queue", "queues", "schema", "schemas", "default",
    "example", "examples", "sample", "samples", "temp", "tmp", "draft", "drafts", "copy", "backup", "agent", "agents", "connection",
    "connections", "connector", "connectors", "transfer", "transfers", "stage", "stages", "run", "runs", "item", "items", "file", "files",
    "key", "keys", "token", "tokens", "value", "values", "name", "names", "number", "text", "email", "emails", "time", "date", "dates",
    "start", "finish", "finished", "started", "error", "errors", "result", "results", "message", "messages", "config", "settings",
}


def _split_identifier(name: str) -> list[str]:
    parts = re.split(r"[-_.\s]+", re.sub(r"([a-z])([A-Z])", r"\1 \2", name))
    return [p.lower() for p in parts if p]


def _sql_tables(repo: Repo):
    """Each table created in the project's SQL: (table name, column names, the file it is in)."""
    for p, t in repo.files.items():
        if not isinstance(t, str) or not p.lower().endswith(".sql") or not _in_source(p):
            continue
        for m in CREATE_TABLE_BODY_RX.finditer(t):
            columns, depth, cur = [], 0, ""
            for ch in m.group(2):
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
                if ch == "," and depth == 0:
                    columns.append(cur)
                    cur = ""
                else:
                    cur += ch
            columns.append(cur)
            names = []
            for c in columns:
                tok = c.strip().split()
                if tok:
                    name = tok[0].strip('`"[]').lower()
                    if name and name not in COLUMN_SKIP:
                        names.append(name)
            yield m.group(1), names, p


def detect_edge_functions(repo: Repo, out: dict) -> None:
    names: set[str] = set()
    shared: set[str] = set()
    files: set[str] = set()
    for p in repo.paths:
        if not _in_source(p):
            continue
        for rx, label in EDGE_FUNCTION_DIRS:
            m = rx.match(p)
            if not m:
                continue
            fn = m.group(1)
            if fn.lower() in SHARED_FUNCTION_NAMES:
                shared.add(f"{fn} ({label})")
            else:
                names.add(f"{fn} ({label})")
            files.add(p)
    listed = sorted(names, key=str.lower)
    out["build.edge_functions"] = F("build.edge_functions", "stack", "Edge and serverless functions",
                                    {"count": len(listed), "names": listed[:200], "shared": sorted(shared, key=str.lower)[:50]},
                                    "verified" if listed else "inferred", files,
                                    note="Each function folder or file in a standard location (Supabase, Netlify, Firebase, Vercel). Shared code folders are listed separately because they are not functions themselves.")


def detect_separate_programs(repo: Repo, out: dict) -> None:
    programs = []
    for p in sorted(repo.paths):
        name = p.rsplit("/", 1)[-1]
        if "/" not in p or name not in MANIFEST_KIND or not _in_source(p):
            continue
        folder = p.rsplit("/", 1)[0]
        members = [f for f, t in repo.files.items() if f.startswith(folder + "/") and isinstance(t, str) and _in_source(f)]
        polls = any(POLL_RX.search(repo.files[f]) and OUTBOUND_HTTP_RX.search(repo.files[f]) for f in members)
        programs.append({"path": folder, "kind": MANIFEST_KIND[name], "polls_for_work": polls, "files": len(members)})
    labels = []
    for pr in programs:
        extra = ", polls for work over outbound HTTPS" if pr["polls_for_work"] else ""
        labels.append(f"{pr['path']} ({pr['kind']} program{extra})")
    out["build.programs"] = F("build.programs", "stack", "Separate programs in the project",
                              {"count": len(labels), "names": labels[:200], "details": programs[:50]},
                              "verified" if labels else "inferred", [pr["path"] for pr in programs],
                              note="A folder with its own package or build file is a separate program. 'Polls for work' means its code checks for work on a timer and reaches out over HTTP, not that it accepts incoming calls.")


def detect_email(repo: Repo, out: dict) -> None:
    sending = []
    providers: set[str] = set()
    for p, t in repo.files.items():
        if not isinstance(t, str) or not _in_source(p) or p.endswith(PROSE_EXT):
            continue
        found = [label for rx, label in MAIL_PROVIDERS if rx.search(t)]
        if not found:
            continue
        providers.update(found)
        settings = sorted(set(SENDER_SETTING_RX.findall(t)))
        sending.append({"path": p, "providers": found, "sender_settings": settings})
    labels = [f"{s['path']} via {', '.join(s['providers'])}" + (f" (sender from {', '.join(s['sender_settings'])})" if s["sender_settings"] else " (sender not set in this file)") for s in sending]
    out["build.email"] = F("build.email", "infrastructure", "Email the application sends",
                           {"count": len(sending), "providers": sorted(providers), "senders": labels[:200]},
                           "verified" if sending else "inferred", [s["path"] for s in sending],
                           note="Files that call a mail service or build a message. The sender is the setting the file reads (for example MAIL_FROM). A sender set somewhere else is not traced.")


def detect_personal_data(repo: Repo, out: dict) -> None:
    tables = []
    audit = []
    evidence: set[str] = set()
    for name, columns, p in _sql_tables(repo):
        personal = [c for c in columns if PERSONAL_COLUMN_RX.search(c)]
        if personal:
            tables.append({"table": name, "columns": personal})
            evidence.add(p)
        if AUDIT_TABLE_RX.search(name):
            audit.append(name)
            evidence.add(p)
    auth_users = any(isinstance(t, str) and "auth.users" in t for p, t in repo.files.items() if _in_source(p))
    out["data.personal"] = F("data.personal", "data", "Personal data stored",
                             {"count": len(tables), "tables": tables[:200], "audit_tables": sorted(set(audit))[:200], "sign_in_accounts": auth_users},
                             "verified" if tables or auth_users else "inferred", sorted(evidence)[:200],
                             note="Columns whose names suggest personal information (email, phone, name, address, date of birth, identifiers). The names are a guide: confirm each column with the team, because a column called address may hold a server address.")


def detect_capability_names(repo: Repo, out: dict) -> None:
    """Distinctive words that name features across the code: in file and folder names, edge functions and table names."""
    counts: dict[str, Counter] = defaultdict(Counter)
    for p in repo.paths:
        if not _in_source(p):
            continue
        for part in p.split("/")[:-1]:
            for tok in _split_identifier(part):
                counts[tok]["folder"] += 1
        stem = p.rsplit("/", 1)[-1].rsplit(".", 1)[0]
        for tok in _split_identifier(stem):
            counts[tok]["file"] += 1
    for name, _, _ in _sql_tables(repo):
        for tok in _split_identifier(name):
            counts[tok]["table"] += 1
    scored = []
    for tok, kinds in counts.items():
        if len(tok) < 4 or tok in CAPABILITY_STOP or tok.isdigit():
            continue
        total = sum(kinds.values())
        if len(kinds) >= 2 and total >= 4:
            scored.append((total, tok, kinds))
    scored.sort(key=lambda x: (-x[0], x[1]))
    names = [f"{tok.capitalize()} ({total} places in the code)" for total, tok, _ in scored[:40]]
    out["build.capability_names"] = F("build.capability_names", "stack", "Feature names found across the code",
                                      {"count": len(names), "names": names},
                                      "inferred", [], note="Distinctive words that appear in file, folder and table names across the project. Each one is a candidate feature. Confirm the list with the team, and add any feature the names do not show.")


def detect_build_and_hosting(repo: Repo, out: dict) -> None:
    lookup = os.environ.get("CUTOVER_LOOKUP_REGISTRAR", "0") == "1"
    detect_size(repo, out)
    detect_capabilities(out)
    detect_dashboards(repo, out)
    detect_services(repo, out)
    detect_registrar(repo, out, lookup)
    detect_apis(repo, out)
    detect_workers(repo, out)
    detect_ai_agents(repo, out)
    detect_edge_functions(repo, out)
    detect_separate_programs(repo, out)
    detect_email(repo, out)
    detect_personal_data(repo, out)
    detect_capability_names(repo, out)


def analyze(repo: Repo, root: Path, now: dt.datetime, source: dict, metadata: list[dict] | None = None) -> dict:
    out: dict = {}
    detect_stack(repo, out)
    detect_purpose(repo, out)
    detect_ui(repo, out)
    detect_data(repo, out)
    detect_legacy(repo, root, out, metadata or [])
    records, summary = inventory.build(root, repo.paths, repo.files, git_dates_for(root), now)
    out["legacy.inventory"] = F("legacy.inventory", "stack", "Every file, by kind and language", summary, "verified",
                                [r["path"] for r in records if r["identified_by"] == "none"][:EVIDENCE_LIMIT],
                                note="Each file is listed in inventory.json with its kind, language, age range and encoding. Unidentified files are named, never guessed at.")
    add_source_languages(records, out)
    detect_epic(repo, out)
    detect_links(repo, out)
    detect_containers(repo, out)
    detect_delivery(repo, out)
    detect_infrastructure(repo, out)
    detect_build_and_hosting(repo, out)
    for item in out.values():
        item["point"] = is_point(item)
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": source,
        "history": history_with_origin(root, now, repo.files),
        "findings": out,
        "flags": sorted(k for k, v in out.items() if v.get("severity")),
        "limitations": LIMITATIONS,
        "inventory": records,
    }


# --------------------------------------------------------------------------
# Report rendering
# --------------------------------------------------------------------------

CATEGORY_ORDER = ["stack", "data", "ui_portal", "security", "epic", "links", "privacy", "containers", "delivery", "infrastructure"]
CATEGORY_TITLES = {
    "stack": "Stack", "data": "Data model", "ui_portal": "User interface and portal",
    "security": "Roles and access", "epic": "Epic integration", "privacy": "Privacy",
    "containers": "Images and containers", "delivery": "Delivery", "infrastructure": "Infrastructure",
    "links": "Links and domains",
}


def fmt(v) -> str:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, dict):
        return "; ".join(f"{k}: {fmt(x)}" for k, x in v.items())
    if isinstance(v, list):
        if v and isinstance(v[0], dict):
            return "; ".join(", ".join(f"{k}={x}" for k, x in d.items()) for d in v)
        return ", ".join(str(x) for x in v) if v else "none"
    return str(v)


def render_md(report: dict, label: str) -> str:
    src = report["source"]
    hist = report["history"]
    lines = [f"# Discovery report: {label}", "",
             f"Generated {report['generated_at']}. Commit: {src.get('commit') or 'not available'}.", "",
             "## Age and history"]
    if hist.get("available"):
        lines += [
            f"- First commit: {hist['first_commit']} (about {hist['application_age_years']} years old)",
            f"- Last commit: {hist['last_commit']} ({hist['days_since_last_commit']} days ago)",
            f"- Commits: {hist['total_commits']} total, {hist['commits_last_12_months']} in the last 12 months",
            f"- Release tags: {hist['release_tag_count']} (latest: {hist['latest_release_tag'] or 'none'})",
            f"- Release tags per year: {fmt(hist['release_tags_per_year']) or 'none'}",
        ]
        if hist.get("history_truncated"):
            lines.append("- Warning: the clone is shallow, so these counts are incomplete.")
    else:
        lines.append(f"- Not available: {hist['reason']}")
    lines.append("")

    if report["flags"]:
        lines += ["## Flags", ""]
        for fid in report["flags"]:
            f = report["findings"][fid]
            lines.append(f"- **{f['severity'].upper()}** {f['title']}: {fmt(f['value'])}")
        lines.append("")

    for cat in CATEGORY_ORDER:
        items = [f for f in report["findings"].values() if f["category"] == cat]
        if not items:
            continue
        lines += [f"## {CATEGORY_TITLES[cat]}", ""]
        for f in items:
            lines.append(f"- **{f['title']}:** {fmt(f['value'])} _({f['confidence']})_")
            if f.get("note"):
                lines.append(f"  - {f['note']}")
            if f["evidence"]:
                lines.append(f"  - Evidence ({f['evidence_count']}): " + ", ".join(f["evidence"][:5]))
        lines.append("")

    lines += ["## Limitations", ""] + [f"- {x}" for x in report["limitations"]] + [""]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

# ---- Page screenshots: a real browser draws each static page, so the look is the page's own.
SHOT_SIZES = {"desktop": (1280, 900), "phone": (390, 844)}
SHOT_MAX_BYTES = 350_000
SHOT_MAX_HEIGHT = {"desktop": 2400, "phone": 2000}
SHOT_ALLOWED_HOSTS = ("fonts.googleapis.com", "fonts.gstatic.com", "cdn.tailwindcss.com", "cdnjs.cloudflare.com",
                      "cdn.jsdelivr.net", "unpkg.com")


def _allow_page_request(route) -> None:
    """Local files, inline data and a few font and style CDNs load. Everything else is blocked."""
    from urllib.parse import urlparse
    url = route.request.url
    if url.startswith(("file://", "data:")):
        route.continue_()
        return
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme == "https" and host in SHOT_ALLOWED_HOSTS:
        route.continue_()
    else:
        route.abort()


def add_screenshots(report: dict, root: Path) -> None:
    """Keep a JPEG of each static page at desktop and phone width. Dynamic pages are not captured."""
    finding = report["findings"].get("ui.page_preview")
    if not finding:
        return
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        report.setdefault("limitations", []).append("Page screenshots were not taken: the browser library is not installed.")
        return
    chrome = os.environ.get("CUTOVER_CHROME") or None
    pages = [pg for pg in finding["value"]["pages"] if pg.get("kind") == "static"]
    try:
        _capture_pages(sync_playwright, chrome, pages, root)
    except Exception as exc:  # a failed browser must not fail the analysis
        report.setdefault("limitations", []).append(f"Page screenshots were not taken: {type(exc).__name__}.")


def _capture_pages(sync_playwright, chrome, pages, root: Path) -> None:
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=chrome, args=["--no-sandbox", "--disable-gpu"])
        try:
            for pg in pages:
                shots = {}
                for name, (w, h) in SHOT_SIZES.items():
                    ctx = browser.new_context(viewport={"width": w, "height": h}, java_script_enabled=True)
                    try:
                        page = ctx.new_page()
                        page.route("**/*", _allow_page_request)
                        page.goto((root / pg["path"]).resolve().as_uri(), wait_until="networkidle", timeout=20000)
                        page.wait_for_timeout(1000)
                        tall = page.evaluate("document.documentElement.scrollHeight")
                        height = min(tall, SHOT_MAX_HEIGHT[name])
                        png = page.screenshot(full_page=True, type="jpeg", quality=70,
                                              clip={"x": 0, "y": 0, "width": w, "height": height})
                        if len(png) <= SHOT_MAX_BYTES:
                            shots[name] = base64.b64encode(png).decode("ascii")
                    except Exception:
                        pass
                    finally:
                        ctx.close()
                pg["shots"] = shots
        finally:
            browser.close()


def load_metadata(paths: list[str]) -> list[dict]:
    """Reads and checks each metadata file from the read-only script. A file with anything other than names,
    types, nullability and row counts is refused."""
    docs = []
    for p in paths:
        try:
            docs.append(legacy.validate_metadata(json.loads(Path(p).read_text(encoding="utf-8"))))
        except (OSError, json.JSONDecodeError, ValueError) as error:
            raise RuntimeError(f"{p}: {error}") from error
    return docs


def analyze_and_write(root: Path, label: str, out_dir: str, now: dt.datetime, source: dict,
                      shots: bool = False, metadata_paths: list[str] | None = None) -> int:
    repo = Repo(root)
    commit = None
    if is_repo_root(root):
        try:
            commit = git(root, "rev-parse", "HEAD").strip()
        except RuntimeError:
            commit = None
    report = analyze(repo, root, now, {**source, "commit": commit}, load_metadata(metadata_paths or []))
    # The deeper assessment is built from the findings just produced, so it adds no extra reads of the code.
    report["deeper"] = deeper_docs.build(report)
    file_records_all = report.pop("inventory", [])
    if shots:
        add_screenshots(report, root)
    safe_label = re.sub(r"[^\w.-]", "_", label)
    dest = Path(out_dir) / safe_label
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "findings.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    (dest / "report.md").write_text(render_md(report, label), encoding="utf-8")
    # One record per file, sent to the API in chunks by post_files.py.
    records = file_inventory.file_records(repo.paths, repo.files)
    (dest / "files.json").write_text(json.dumps(records, separators=(",", ":")), encoding="utf-8")
    (dest / "inventory.json").write_text(json.dumps(file_records_all, separators=(",", ":")), encoding="utf-8")
    print(f"Analyzed {label}: {len(report['findings'])} findings, {len(report['flags'])} flags, {len(records)} files")
    print(f"Wrote {dest / 'findings.json'} and {dest / 'report.md'}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="cutover_discover",
                                 description="Analyze an application repository and write discovery findings.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--repo", help="GitHub repository as owner/name, or an https clone URL")
    src.add_argument("--path", help="Local folder to analyze (a git repository also gets history)")
    ap.add_argument("--ref", help="Branch, tag or commit to check out (with --repo)")
    ap.add_argument("--out", default="reports", help="Output folder (default: reports)")
    ap.add_argument("--screenshots", action="store_true",
                    help="Keep a picture of each static page (needs Playwright and Chromium)")
    ap.add_argument("--db-metadata", action="append", default=[], metavar="FILE",
                    help="Metadata file from access_metadata.py (table and field names, row counts). Repeatable.")
    args = ap.parse_args(argv)

    now = dt.datetime.now(dt.timezone.utc)
    token = os.environ.get("GITHUB_TOKEN") or None

    if args.repo:
        url = resolve_url(args.repo)
        label = url.rstrip("/").rsplit("/", 1)[-1]
        if label.endswith(".git"):
            label = label[:-4]
        with tempfile.TemporaryDirectory(prefix="cutover-") as tmp:
            root = Path(tmp) / "source"
            clone_repo(url, root, args.ref, token)
            return analyze_and_write(root, label, args.out, now,
                                     {"type": "github", "url": url, "ref": args.ref}, shots=args.screenshots,
                                     metadata_paths=args.db_metadata)

    root = Path(args.path).expanduser().resolve()
    if not root.is_dir():
        ap.error("--path must be an existing folder")
    return analyze_and_write(root, root.name, args.out, now, {"type": "local", "ref": None}, shots=args.screenshots,
                             metadata_paths=args.db_metadata)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(2)
