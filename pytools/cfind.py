#!/usr/bin/env python3
"""cfind [-s] [-t] TERM [TERM ...] — find a past claude session and resume it.

Default: sessions matching all terms, ranked by where terms hit + recency.
-s: smart mode — any-term match, then Claude (haiku) reranks; TERMS can be a description.
-t: open in a ct tmux session (an ephemeral <repo>/~<title> one if it has no alias).
A session already live in tmux is always attached to rather than resumed twice."""

import json
import math
import os
import re
import shutil
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from colorstrings import blue_str, bold_str, grey_str, red_str, yellow_str

PROJECTS = Path.home() / ".claude" / "projects"
BRANCH_SESSIONS = Path.home() / ".claude" / "branch_sessions"
PAGE = 10


def fuzzy_regex(term):
    """Regex matching term within one edit (insert/delete/substitute/transpose)."""
    e, n = re.escape, len(term)
    alts = [e(term[:i]) + "." + e(term[i:]) for i in range(n + 1)]
    alts += [e(term[:i]) + ".?" + e(term[i + 1 :]) for i in range(n)]
    alts += [e(term[:i] + term[i + 1] + term[i] + term[i + 2 :]) for i in range(n - 1)]
    return "|".join(alts)


def files_matching(term, fuzzy=False):
    """Top-level session transcripts containing term (case-insensitive)."""
    pattern = fuzzy_regex(term) if fuzzy and len(term) >= 4 else re.escape(term)
    if shutil.which("rg"):
        args = ["rg", "-l", "-i", "--max-depth", "2", "-g", "*.jsonl", "-e", pattern]
    else:
        print(
            yellow_str("rg not found, using grep (slower; install ripgrep)"),
            file=sys.stderr,
        )
        args = ["grep", "-rliE", "--include=*.jsonl", "-e", pattern]
    out = subprocess.run(
        [*args, str(PROJECTS)], check=False, capture_output=True, text=True
    ).stdout
    return {Path(p) for p in out.splitlines() if Path(p).parent.parent == PROJECTS}


def session_aliases():
    """sid -> ct keys (e.g. repo/branch, repo/~name) from branch_sessions."""
    aliases = {}
    if BRANCH_SESSIONS.exists():
        for line in BRANCH_SESSIONS.read_text().splitlines():
            key, _, sid = line.partition(" ")
            aliases.setdefault(sid.strip(), []).append(key)
    return aliases


def session_info(path, terms):
    info = {
        "prompts": [],
        "hits": dict.fromkeys(terms, 0),
        "sid": path.stem,
        "title": "",
        "prompt": "",
        "cwd": "",
        "branch": "",
        "ts": "",
    }
    with open(path, errors="replace") as f:
        for line in f:
            low = line.lower()
            for t in terms:
                info["hits"][t] += low.count(t)
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = d.get("type")
            if t == "ai-title":
                info["title"] = d.get("aiTitle", "")
            elif t == "last-prompt":
                info["prompt"] = d.get("lastPrompt", "")
            elif t == "user" and isinstance(d.get("message", {}).get("content"), str):
                info["prompts"].append(d["message"]["content"])
            if d.get("cwd"):
                info["cwd"], info["branch"] = d["cwd"], d.get("gitBranch", "")
            info["ts"] = d.get("timestamp") or info["ts"]
    info["prompt"] = info["prompt"] or next(iter(info["prompts"]), "")
    return info


def score(s, terms, aliases):
    """Term hits in title/alias/branch > in user prompts > anywhere, plus recency."""
    meta = " ".join([s["title"], s["branch"], *aliases.get(s["sid"], [])]).lower()
    prompts = " ".join(s["prompts"]).lower()
    rel = sum(
        3 * (t in meta) + 2 * (t in prompts) + math.log1p(s["hits"][t]) for t in terms
    )
    ts = s["ts"] and datetime.fromisoformat(s["ts"])
    age = (datetime.now(UTC) - ts).days if ts else 365
    return rel / len(terms) + 2 * 0.5 ** (age / 14)


def claude_rerank(query, found, terms):
    """Reorder found by asking haiku which sessions best fit query."""
    clip = lambda x: " ".join(x.split())[:200]
    blocks = []
    for i, s in enumerate(found, 1):
        hits = [p for p in s["prompts"] if any(t in p.lower() for t in terms)][:3]
        blocks.append(
            f"[{i}] {s['ts'][:10]} {s['title']} | {s['cwd']} {s['branch']}\n"
            + "".join(f"  - {clip(p)}\n" for p in [*s["prompts"][:1], *hits])
        )
    prompt = (
        f"The user is searching their past Claude Code sessions for: {query!r}\n"
        "Rank the candidates below by how likely each is the session they want. "
        "Reply with only candidate numbers, best first, comma-separated.\n\n"
        + "\n".join(blocks)
    )
    try:
        out = subprocess.run(
            ["claude", "-p", "--model", "haiku", "--no-session-persistence"],
            input=prompt,
            capture_output=True,
            text=True,
            timeout=90,
            check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        print(
            yellow_str(f"Claude rerank failed ({e}); using heuristic order"),
            file=sys.stderr,
        )
        return found
    order = dict.fromkeys(
        int(n) - 1 for n in re.findall(r"\d+", out) if 0 < int(n) <= len(found)
    )
    return [found[i] for i in order] + [
        s for i, s in enumerate(found) if i not in order
    ]


def print_session(i, s, aliases):
    when = (
        datetime.fromisoformat(s["ts"]).astimezone().strftime("%Y-%m-%d %H:%M")
        if s["ts"]
        else "?"
    )
    names = ", ".join(aliases.get(s["sid"], []))
    print(
        f"{bold_str(f'{i:>2}.')} {grey_str(when)}  {bold_str(s['title'] or '(untitled)')}  {yellow_str(names)}"
    )
    print(f"     {blue_str(s['cwd'])} {grey_str(s['branch'])}  {grey_str(s['sid'])}")
    print(f"     {' '.join(s['prompt'].split())[:100]}\n")


def tmux_live(key):
    cmd = ["tmux", "has-session", "-t", f"={key}"]
    return (
        shutil.which("tmux")
        and subprocess.run(cmd, check=False, capture_output=True).returncode == 0
    )


def ct_key(s):
    """Ephemeral ct key <repo>/~<title-slug>, registered in branch_sessions."""
    git = [
        "git",
        "-C",
        s["cwd"],
        "rev-parse",
        "--path-format=absolute",
        "--git-common-dir",
    ]
    common = subprocess.run(
        git, check=False, capture_output=True, text=True
    ).stdout.strip()
    repo = Path(common).parent.name if common else Path(s["cwd"]).name
    slug = re.sub(r"[^a-z0-9]+", "-", (s["title"] or s["sid"]).lower()).strip("-")[:30]
    key = f"{repo}/~{slug}"
    with open(BRANCH_SESSIONS, "a") as f:
        f.write(f"{key} {s['sid']}\n")
    return key


def set_tab_title(name):
    """Mirrors bashrc's tab naming: Apple Terminal tab, tmux window, else window title."""
    if os.environ.get("TMUX"):
        subprocess.run(["tmux", "rename-window", name], check=False)
    else:
        code = 1 if os.environ.get("TERM_PROGRAM") == "Apple_Terminal" else 0
        print(f"\033]{code};{name}\a", end="", flush=True)


def open_in_tmux(s, key):
    if not tmux_live(key):
        srpub = Path(__file__).resolve().parent.parent
        run = f"source '{srpub}/bashrc' && claude_resume_or_new '{key}'"
        subprocess.run(
            ["tmux", "new", "-d", "-s", key, "-c", s["cwd"], run], check=True
        )
    verb = "switch-client" if os.environ.get("TMUX") else "attach"
    print(grey_str(f"tmux {verb} -t {key}"))
    os.execvp("tmux", ["tmux", verb, "-t", f"={key}"])


def main():
    args = sys.argv[1:]
    smart, use_tmux = "-s" in args, "-t" in args
    query = " ".join(a for a in args if a not in ("-s", "-t"))
    if not query or args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return
    terms = query.lower().split()
    if smart:  # drop short filler words from a description
        terms = [t for t in terms if len(t) >= 4] or terms
    aliases = session_aliases()
    sets = [files_matching(t) for t in terms]
    if smart:  # any-term match; parse only the 100 best-covered candidates
        counts = Counter(p for s in sets for p in s)
        paths = set(sorted(counts, key=lambda p: (counts[p], p.stat().st_mtime))[-100:])
    else:
        paths = set.intersection(*sets)
    if not paths and not smart:
        print(yellow_str("No exact matches, trying fuzzy (1 typo per term)..."))
        paths = set.intersection(*(files_matching(t, fuzzy=True) for t in terms))
    # Also match sessions whose ct alias contains every term
    for sid, keys in aliases.items():
        if all(any(t.lower() in k.lower() for k in keys) for t in terms):
            paths |= set(PROJECTS.glob(f"*/{sid}.jsonl"))
    sessions = {}
    for p in paths:
        # worktree-linked project dirs duplicate the real one
        if not p.parent.is_symlink():
            info = session_info(p, terms)
            sessions[info["sid"]] = info
    if not sessions:
        print(red_str(f"No claude sessions match: {query}"))
        return
    found = sorted(sessions.values(), key=lambda s: -score(s, terms, aliases))
    if smart and shutil.which("claude"):
        print(grey_str("Asking Claude to rerank..."), file=sys.stderr)
        found = claude_rerank(query, found[:30], terms)

    shown = 0
    while True:
        for i, s in enumerate(found[shown : shown + PAGE], shown + 1):
            print_session(i, s, aliases)
        shown = min(shown + PAGE, len(found))
        more = ", m for more" if shown < len(found) else ""
        try:
            choice = input(f"Resume which? [1-{shown}{more}, Enter to cancel]: ")
        except (EOFError, KeyboardInterrupt):
            choice = ""
        if not (more and choice.strip() == "m"):
            break
    choice = choice.strip()
    if not choice.isdigit() or not 1 <= int(choice) <= shown:
        print("Cancelled.")
        return
    s = found[int(choice) - 1]
    keys = aliases.get(s["sid"], [])
    live = next((k for k in keys if tmux_live(k)), None)
    if live or (use_tmux and shutil.which("tmux") and os.path.isdir(s["cwd"])):
        open_in_tmux(s, live or (keys[0] if keys else ct_key(s)))
    if use_tmux:
        print(
            yellow_str("tmux or original dir missing; resuming here"), file=sys.stderr
        )
    # --resume only finds sessions from the cwd they were started in
    if s["cwd"] and os.path.isdir(s["cwd"]):
        os.chdir(s["cwd"])
    else:
        print(
            yellow_str(
                f"Original dir {s['cwd'] or '?'} is gone; resume may fail from here."
            ),
            file=sys.stderr,
        )
    print(grey_str(f"cd {os.getcwd()} && claude --resume {s['sid']}"))
    set_tab_title((s["title"] or s["sid"])[:40])
    os.execvp("claude", ["claude", "--resume", s["sid"]])


if __name__ == "__main__":
    main()
