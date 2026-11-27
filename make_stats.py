#!/usr/bin/env python3
"""Build stats.svg: public commit activity, counted from the repositories themselves.

GitHub's counters, and the cards built on them, only see commits that sit on the
default branch of a repository that is not a fork. This script clones the public
repositories it is told about or discovers, reads every branch, and counts the
commits whose author matches AUTHORS. The result is a static SVG in the style of
banner.svg. The same repository state always gives the same file.

Usage (Python 3.9+, git 2.36+, no other dependency):

    python3 make_stats.py                   # scan, then write stats.svg next to this file
    python3 make_stats.py --json data.json  # also save the collected numbers
    python3 make_stats.py --from data.json  # redraw from saved numbers, no network
    python3 make_stats.py --strict          # fail rather than write a card from incomplete data

Set GITHUB_TOKEN (GitHub Actions provides one) to raise the search API limits.
"""
import argparse
import collections
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.sax.saxutils import escape

HERE = pathlib.Path(__file__).parent

# ── what to count ────────────────────────────────────────────────────────────
LOGIN = "QuentinDowsers"
ORGS = ["Dowsers"]  # every public repository of these organisations is scanned
REPOS = [  # always scanned, even if discovery through the API fails
    "QuentinDowsers/QuentinDowsers",
    "Dowsers/.github",
    "Dowsers/Scobelix",
    "Dowsers/plane",
    "Dowsers/odoo",
]
EXCLUDE_REPOS = []  # "owner/name" to leave out
SINCE = "2023-01-01"  # history older than this is not fetched

# A commit is yours when it matches every field of one rule (case-insensitive).
AUTHORS = [
    {"email_suffix": f"+{LOGIN}@users.noreply.github.com"},
    {"email": f"{LOGIN}@users.noreply.github.com"},
    {"name": LOGIN, "email_suffix": "@dowsers.finance"},
    # {"email": "root@plane"},  # uncomment if those commits are yours
]

# Extension -> language. Anything else (docs, data, lockfiles, images) is left
# out of the language split. ".v" is read as Coq, not Verilog.
LANGUAGES = {
    "py": "Python", "pyi": "Python", "ts": "TypeScript", "tsx": "TypeScript",
    "js": "JavaScript", "jsx": "JavaScript", "mjs": "JavaScript", "cjs": "JavaScript",
    "sol": "Solidity", "vy": "Vyper", "rs": "Rust", "go": "Go", "zig": "Zig",
    "c": "C", "h": "C", "cc": "C++", "cpp": "C++", "cxx": "C++", "hpp": "C++",
    "java": "Java", "kt": "Kotlin", "kts": "Kotlin", "scala": "Scala", "cs": "C#",
    "rb": "Ruby", "php": "PHP", "swift": "Swift", "dart": "Dart", "lua": "Lua",
    "sh": "Shell", "bash": "Shell", "zsh": "Shell", "ps1": "PowerShell", "sql": "SQL",
    "html": "HTML", "htm": "HTML", "css": "CSS", "scss": "SCSS", "less": "Less",
    "vue": "Vue", "svelte": "Svelte", "ml": "OCaml", "mli": "OCaml", "hs": "Haskell",
    "v": "Coq", "lean": "Lean", "thy": "Isabelle", "mlw": "WhyML", "why": "WhyML",
    "smt2": "SMT-LIB", "tla": "TLA+", "dfy": "Dafny", "agda": "Agda", "fst": "F*", "k": "K",
    "r": "R", "jl": "Julia", "ex": "Elixir", "exs": "Elixir", "erl": "Erlang", "nix": "Nix", "tf": "HCL",
}
FILENAMES = {"Dockerfile": "Dockerfile", "Makefile": "Makefile"}
SKIP_PATHS = re.compile(r"(^|/)(node_modules|vendor|third_party|dist|build)/|\.min\.(js|css)$")

# ── what to draw ─────────────────────────────────────────────────────────────
MAX_ROWS = 6  # repositories listed before the rest is folded into one line
MAX_LANGS = 4
LABELS = {
    "commits": "commits",
    "prs": "pull requests",
    "issues": "issues",
    "others": "other repositories",
    "other_lang": "other",
    "basis": "languages: share of code lines added",
    "scope": "public repos, all branches",
    "until": "to",
}
NAVY, CYAN, TEAL, MIST, WHITE = "#063374", "#08c5e0", "#0091a6", "#a3b9e0", "#ffffff"
FONT = "ui-monospace,SFMono-Regular,'SF Mono',Menlo,'Cascadia Mono',Consolas,'Liberation Mono',monospace"


# ── collecting ───────────────────────────────────────────────────────────────
class GitError(RuntimeError):
    pass


PROBLEMS = []  # anything that makes the numbers incomplete; --strict refuses to publish then


def warn(message):
    PROBLEMS.append(message)
    print(f"warning: {message}", file=sys.stderr)


def git(*args, cwd=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    p = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, errors="replace", timeout=1800
    )
    if p.returncode:
        raise GitError((p.stderr.strip().splitlines() or [f"git {args[0]} failed"])[-1])
    return p.stdout


def search(kind, query, page=1):
    """one page of the GitHub search API; waits and retries when rate-limited"""
    url = f"https://api.github.com/search/{kind}?q={urllib.parse.quote(query)}&per_page=100&page={page}"
    headers = {"Accept": "application/vnd.github+json", "User-Agent": f"{LOGIN}-make-stats"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as r:
                result = json.load(r)
            if result.get("incomplete_results"):
                warn(f"GitHub returned incomplete results for '{query}'")
            return result
        except urllib.error.HTTPError as e:
            if e.code in (403, 429) and attempt < 2:
                time.sleep(min(int(e.headers.get("Retry-After") or 65), 120))
                continue
            raise
    raise RuntimeError("unreachable")


def search_all(kind, query):
    for page in range(1, 11):  # the API never returns more than 1000 results
        items = search(kind, query, page).get("items", [])
        yield from items
        if len(items) < 100:
            return


def discover():
    """repositories to scan, as {"owner/name": is_fork or None}"""
    found = {name: None for name in REPOS}
    try:
        for scope in [f"user:{LOGIN}"] + [f"org:{org}" for org in ORGS]:
            for item in search_all("repositories", f"{scope} fork:true is:public"):
                found[item["full_name"]] = item["fork"]
        # repositories elsewhere in which GitHub already credits LOGIN with commits
        for item in search_all("commits", f"author:{LOGIN} is:public"):
            repo = item["repository"]
            if found.get(repo["full_name"]) is None:
                found[repo["full_name"]] = repo["fork"]
    except (urllib.error.URLError, OSError, ValueError) as e:
        warn(f"discovery through the GitHub API failed ({e}); scanning the listed repositories only")
    for name in EXCLUDE_REPOS:
        found.pop(name, None)
    return found


def count(query):
    try:
        return search("issues", query)["total_count"]
    except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
        warn(f"could not count '{query}' ({e})")
        return None


def is_mine(name, email):
    name, email = name.strip().lower(), email.strip().lower()
    for rule in AUTHORS:
        if "name" in rule and rule["name"].lower() != name:
            continue
        if "email" in rule and rule["email"].lower() != email:
            continue
        if "email_suffix" in rule and not email.endswith(rule["email_suffix"].lower()):
            continue
        return True
    return False


def fresh_clone(full_name, tmp, suffix):
    d = tmp / (full_name.replace("/", "__") + suffix)
    git("init", "-q", str(d))
    git("remote", "add", "origin", f"https://github.com/{full_name}.git", cwd=d)
    return d


def list_commits(full_name, tmp):
    """(sha, author name, author email, date, is_merge) for every commit on every branch since SINCE"""
    d = fresh_clone(full_name, tmp, ".log")
    try:  # commits only: no trees, no file contents
        git("fetch", "-q", "--no-tags", "--filter=tree:0", f"--shallow-since={SINCE}",
            "origin", "+refs/heads/*:refs/remotes/origin/*", cwd=d)
    except GitError as e:
        if "shallow info" in str(e):  # no branch has a commit newer than SINCE
            return []
        raise
    commits = []
    for line in git("log", "--remotes=origin", "--format=%H%x1f%an%x1f%ae%x1f%aI%x1f%P", cwd=d).splitlines():
        sha, name, email, date, parents = line.split("\x1f")
        commits.append((sha, name, email, date[:10], len(parents.split()) > 1))
    return commits


def language(path):
    base = path.rsplit("/", 1)[-1]
    if base in FILENAMES:
        return FILENAMES[base]
    return LANGUAGES.get(base.rsplit(".", 1)[-1].lower()) if "." in base else None


def count_lines(full_name, shas, tmp):
    """lines added and removed by these commits, and lines added per language"""
    d = fresh_clone(full_name, tmp, ".diff")
    for i in range(0, len(shas), 50):  # each commit with its parent, trees only; file contents come on demand
        git("fetch", "-q", "--no-tags", "--filter=blob:none", "--depth=2", "origin", *shas[i:i + 50], cwd=d)
    added = removed = 0
    langs = collections.Counter()
    for sha in shas:
        for line in git("show", "--numstat", "--format=", "-M", sha, cwd=d).splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3 or parts[0] == "-":  # "-" marks a binary file
                continue
            path = parts[2]
            if " => " in path:  # rename: keep the new path
                path = re.sub(r"\{[^{}]* => ([^{}]*)\}", r"\1", path) if "{" in path else path.split(" => ")[1]
                path = path.replace("//", "/")
            if SKIP_PATHS.search(path):
                continue
            added += int(parts[0])
            removed += int(parts[1])
            lang = language(path)
            if lang:
                langs[lang] += int(parts[0])
    return added, removed, langs


def collect():
    repos = discover()
    # non-forks first, so that a commit present in a fork and its parent is credited to the parent
    order = sorted(repos, key=lambda name: ({False: 0, None: 1, True: 2}[repos[name]], name.lower()))
    seen, rows, langs, last = set(), [], collections.Counter(), ""
    with tempfile.TemporaryDirectory() as t:
        tmp = pathlib.Path(t)
        for full_name in order:
            try:
                commits = [c for c in list_commits(full_name, tmp) if is_mine(c[1], c[2]) and c[0] not in seen]
                if not commits:
                    print(f"  {full_name}: no commit to count")
                    continue
                seen.update(c[0] for c in commits)
                plain = [c[0] for c in commits if not c[4]]  # merges carry no changes of their own
                added, removed, repo_langs = count_lines(full_name, plain, tmp) if plain else (0, 0, {})
            except (GitError, subprocess.TimeoutExpired) as e:
                warn(f"{full_name}: skipped ({e})")
                continue
            dates = sorted(c[3] for c in commits)
            rows.append({"name": full_name, "fork": repos[full_name], "commits": len(commits),
                         "merges": len(commits) - len(plain), "added": added, "removed": removed,
                         "first": dates[0], "last": dates[-1]})
            langs.update(repo_langs)
            last = max(last, dates[-1])
            print(f"  {full_name}: {len(commits)} commits, +{added} -{removed}")
    rows.sort(key=lambda r: (-r["commits"], r["name"].lower()))
    return {
        "login": LOGIN,
        "repos": rows,
        "commits": sum(r["commits"] for r in rows),
        "added": sum(r["added"] for r in rows),
        "removed": sum(r["removed"] for r in rows),
        "languages": dict(sorted(langs.items(), key=lambda kv: (-kv[1], kv[0]))),
        "prs": count(f"author:{LOGIN} type:pr is:public"),
        "issues": count(f"author:{LOGIN} type:issue is:public"),
        "last_commit": last,
    }


# ── drawing ──────────────────────────────────────────────────────────────────
def cw(px):
    """advance width of one monospace cell"""
    return px * 0.6


def f(v):
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def num(n):
    return f"{n:,}".replace(",", " ")


def text(x, y, s, px, cls="", anchor_end=False):
    """live text with an explicit width, so the layout does not depend on the viewer's font"""
    width = len(s) * cw(px)
    c = f' class="{cls}"' if cls else ""
    return f'<text x="{f(x - width if anchor_end else x)}" y="{f(y)}" textLength="{f(width)}"{c}>{escape(s)}</text>'


def percent(part, whole):
    p = 100 * part / whole
    return "<1%" if 0 < p < 0.5 else f"{round(p)}%"


def language_shares(data):
    """[(name, lines)], at most MAX_LANGS entries, the tail folded into one"""
    langs = list(data["languages"].items())
    if len(langs) > MAX_LANGS:
        langs = langs[:MAX_LANGS - 1] + [(LABELS["other_lang"], sum(v for _, v in langs[MAX_LANGS - 1:]))]
    return langs


def repo_rows(data):
    """[(owner or None, label, commits)], at most MAX_ROWS entries, the tail folded into one"""
    repos = data["repos"]
    shown, rest = (repos, []) if len(repos) <= MAX_ROWS else (repos[:MAX_ROWS - 1], repos[MAX_ROWS - 1:])
    rows = []
    for r in shown:
        owner, name = r["name"].split("/", 1)
        room = 30 - len(owner) - 1
        rows.append((owner, name if len(name) <= room else name[:room - 1] + "…", r["commits"]))
    if rest:
        rows.append((None, f"+ {len(rest)} {LABELS['others']}", sum(r["commits"] for r in rest)))
    return rows


def turnstile(x, y, px, stroke):
    """⊢ drawn as strokes, as in the banner; x = left edge, y = baseline"""
    cap, w = px * 0.70, px * 0.56
    return (f'<path d="M{f(x)},{f(y - cap)}v{f(cap)}M{f(x)},{f(y - cap / 2)}h{f(w)}" fill="none" '
            f'stroke="{CYAN}" stroke-width="{f(stroke)}"/>'), w


def language_bar(shares, x, y, width, height, clip_id):
    total = sum(v for _, v in shares) or 1
    colors = [(CYAN, 1), (TEAL, 1), (MIST, 1), (WHITE, 0.35)]
    out, pos = [], x
    for i, (_, lines) in enumerate(shares):
        w = width * lines / total
        fill, opacity = colors[i % len(colors)]
        out.append(f'<rect x="{f(pos)}" y="{f(y)}" width="{f(w)}" height="{f(height)}" fill="{fill}" fill-opacity="{opacity}"/>')
        pos += w
    return (f'<clipPath id="{clip_id}"><rect x="{f(x)}" y="{f(y)}" width="{f(width)}" height="{f(height)}" rx="{f(height / 2)}"/></clipPath>'
            f'<g clip-path="url(#{clip_id})">' + "".join(out) + "</g>")


def swatch(i, x, y, size):
    fill, opacity = [(CYAN, 1), (TEAL, 1), (MIST, 1), (WHITE, 0.35)][i % 4]
    return f'<rect x="{f(x)}" y="{f(y - size)}" width="{f(size)}" height="{f(size)}" rx="2" fill="{fill}" fill-opacity="{opacity}"/>'


def render(data):
    W, H = 840, 240
    rows, shares = repo_rows(data), language_shares(data)
    code_lines = sum(data["languages"].values())
    total = num(data["commits"])

    # wide layout: the commits are an addition on the left, the languages a ledger on the right
    XL, XR, XD, X2, X2R = 48, 372, 414, 456, 792
    ROW, STEP = 14, 21
    y_total, y_bar, y_foot = 192, 158, 216
    wide = []
    for i, (owner, label, commits) in enumerate(rows):
        y = y_bar - 14 - (len(rows) - 1 - i) * STEP
        x = XL
        if owner:
            wide.append(text(x, y, owner + "/", ROW, "m"))
            x += (len(owner) + 1) * cw(ROW)
        wide.append(text(x, y, label, ROW, "" if owner else "m"))
        x += len(label) * cw(ROW)
        n = num(commits)
        wide.append(text(XR, y, n, ROW, anchor_end=True))
        lead_from, lead_to = x + 10, XR - len(n) * cw(ROW) - 10
        if lead_to - lead_from > 12:
            wide.append(f'<path d="M{f(lead_from)},{f(y - 4.5)}H{f(lead_to)}" stroke="{MIST}" stroke-opacity=".4" '
                        'stroke-width="1.5" stroke-dasharray="0.1 6" stroke-linecap="round"/>')
    wide.append(f'<path d="M{XL},{y_bar}H{XR}" stroke="{MIST}" stroke-width="2"/>')
    ts, ts_w = turnstile(XL + 1.5, y_total, 28, 3.2)
    wide.append(ts + text(XL + ts_w + 16, y_total, total, 28, "h"))
    wide.append(text(XL + ts_w + 16 + len(total) * cw(28) + 12, y_total, LABELS["commits"], ROW, "m"))
    if shares or data.get("prs") is not None or data.get("issues") is not None:
        wide.append(f'<path d="M{XD},29V{y_total + 4}" stroke="{WHITE}" stroke-opacity=".14"/>')
    if shares:
        wide.append(language_bar(shares, X2, 29, X2R - X2, 10, "lw"))
        for i, (name, lines) in enumerate(shares):
            y = 66 + i * STEP
            wide.append(swatch(i, X2, y - 1, 9) + text(X2 + 20, y, name, ROW))
            wide.append(text(X2R, y, percent(lines, code_lines), ROW, anchor_end=True))
        wide.append(text(X2, y_foot, LABELS["basis"], 12, "s"))
    x = X2
    for key in ("prs", "issues"):  # on the same baseline as the commit total
        if data.get(key) is not None:
            n = num(data[key])
            wide.append(text(x, y_total, n, 20, "b") + text(x + len(n) * cw(20) + 8, y_total, LABELS[key], ROW, "m"))
            x += len(n) * cw(20) + 8 + len(LABELS[key]) * cw(ROW) + 32
    scope = LABELS["scope"] + (f", {LABELS['until']} {data['last_commit']}" if data.get("last_commit") else "")
    wide.append(text(XL, y_foot, scope, 12, "s"))

    # narrow layout (rendered width <= 520px): four large lines
    narrow = []
    nts, nts_w = turnstile(XL + 2, 78, 52, 5.5)
    narrow.append(nts + text(XL + nts_w + 24, 78, total, 52, "nh"))
    narrow.append(text(XL + nts_w + 24 + len(total) * cw(52) + 20, 78, LABELS["commits"], 28, "nm"))
    if shares:
        narrow.append(language_bar(shares, XL, 106, X2R - XL, 16, "ln"))
        x = XL
        for i, (name, lines) in enumerate(shares[:3]):
            label = f"{name} {percent(lines, code_lines)}"
            if x + 26 + len(label) * cw(24) > X2R:
                break
            narrow.append(swatch(i, x, 160, 16) + text(x + 26, 162, label, 24, "n"))
            x += 26 + len(label) * cw(24) + 30
    x = XL
    for key in ("prs", "issues"):
        if data.get(key) is not None:
            n = num(data[key])
            narrow.append(text(x, 210, n, 28, "nb") + text(x + len(n) * cw(28) + 12, 210, LABELS[key], 24, "nm2"))
            x += len(n) * cw(28) + 12 + len(LABELS[key]) * cw(24) + 40

    title = f"Public GitHub activity of {data['login']}"
    desc = (f"{total} commits across {len(data['repos'])} public repositories, counting every branch: "
            + ", ".join(f"{r['name']} {r['commits']}" for r in data["repos"]) + ".")
    if data.get("prs") is not None and data.get("issues") is not None:
        desc += f" {data['prs']} pull requests and {data['issues']} issues."
    if shares:
        desc += " Share of code lines added: " + ", ".join(f"{n} {percent(v, code_lines)}" for n, v in shares) + "."
    css = (
        f"text{{font:14px {FONT};fill:{WHITE}}}"
        f".m,.s,.nm,.nm2{{fill:{MIST}}}.s{{font-size:12px}}"
        ".h{font-size:28px;font-weight:700}.b{font-size:20px;font-weight:700}"
        ".n,.nm2{font-size:24px}.nm{font-size:28px}.nh{font-size:52px;font-weight:700}.nb{font-size:28px;font-weight:700}"
        "@media (max-width:520px){.w{display:none}.n-only{display:inline}}"
    )
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" aria-labelledby="t d">\n'
        "<!-- generated by make_stats.py: edit the settings there and re-run, rather than editing this file -->\n"
        f'<title id="t">{escape(title)}</title>\n<desc id="d">{escape(desc)}</desc>\n'
        f"<style>{css}</style>\n"
        f'<rect width="{W}" height="{H}" rx="14" fill="{NAVY}"/>\n'
        '<g class="w">' + "".join(wide) + "</g>\n"
        '<g class="n-only" display="none">' + "".join(narrow) + "</g>\n"
        "</svg>\n"
    )


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("output", nargs="?", default=str(HERE / "stats.svg"))
    ap.add_argument("--json", metavar="FILE", help="also write the collected numbers to FILE")
    ap.add_argument("--from", dest="source", metavar="FILE", help="draw from numbers saved with --json")
    ap.add_argument("--strict", action="store_true", help="fail rather than write a card from incomplete data")
    args = ap.parse_args()
    if args.source:
        data = json.loads(pathlib.Path(args.source).read_text(encoding="utf-8"))
    else:
        print(f"scanning public repositories for commits by {LOGIN} since {SINCE}")
        data = collect()
        if not data["repos"]:
            sys.exit(f"error: no commit found; {args.output} left untouched")
        if args.strict and PROBLEMS:
            sys.exit(f"error: {len(PROBLEMS)} problem(s) while collecting; {args.output} left untouched")
    if args.json:
        pathlib.Path(args.json).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    pathlib.Path(args.output).write_text(render(data), encoding="utf-8")
    print(f"wrote {args.output}: {data['commits']} commits in {len(data['repos'])} repositories")


if __name__ == "__main__":
    main()
