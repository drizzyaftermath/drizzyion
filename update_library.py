"""
DrizzyIon library updater agent.

Researches new Aion 2 patches, guides and your saved findings, then PROPOSES updated
library files. Nothing changes until you review and apply.

  python update_library.py                   # research everything -> library/proposed/
  python update_library.py --topic ranger    # just one file (general, sources, or a class name)
  python update_library.py --diff            # show what the proposals would change
  python update_library.py --apply           # apply proposals (old files backed up to library/history/)
  python update_library.py --discard         # throw proposals away
"""

import argparse
import datetime as dt
import difflib
import json
import os
import re
import shutil
import sys

MODEL = "claude-opus-5-5"
ROOT = os.path.dirname(os.path.abspath(__file__))
LIB = os.path.join(ROOT, "library")
PROPOSED = os.path.join(LIB, "proposed")
HISTORY = os.path.join(LIB, "history")
META = os.path.join(LIB, "meta.json")

SYSTEM = """You maintain a reference library for an Aion 2 (NCSoft, Global version) build-advisor app.
The app feeds these files to another model that advises players live, so accuracy matters more than volume.

Rules:
- Research with web search/fetch. Prefer, in order: official NCSoft/Aion 2 patch notes and notices, client-data
  sites (e.g. metabot.gg), then reputable community guides. Note the date/patch of what you use.
- Only change things you have evidence for. Keep everything else as is. Never invent skill/item names or numbers.
- If sources conflict, keep both, say which is newer/more reliable.
- Findings tagged [you] were confirmed in game by the player: treat as true and fold them in.
  Findings tagged [advisor] were read off screenshots: fold in if plausible/verified, otherwise leave them.
- Summarize in your own words. No copied paragraphs. Keep the file's structure, headings and terse style,
  and keep it about the same length unless real new content justifies more.
- Update the header note with the newest patch the file now covers.
"""

TASK = """Today is {today}. The library was last updated {last_updated}, covering patch: {patch}.

Update the file `{name}` below. Look for: patch notes / balance changes released after that patch, new or
corrected guide info for this topic, and anything in the findings that belongs in this file.
{extra}
Reply in exactly this format:
<changes>
- one bullet per change, with the source URL (or "no changes needed")
</changes>
<patch>newest patch/date the file now covers</patch>
<file>
...the complete updated file...
</file>

--- FINDINGS (findings.md) ---
{findings}

--- CURRENT SOURCES LIST ---
{sources}

--- CURRENT FILE: {name} ---
{content}
"""


def read(path, default=""):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return default


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def targets(topic):
    files = {"general": "general.md", "rules": "rules.json", "sources": "sources.md"}
    for fn in sorted(os.listdir(os.path.join(LIB, "classes"))):
        if fn.endswith(".md"):
            files[fn[:-3]] = f"classes/{fn}"
    if topic in (None, "all"):
        # markdown first, then rules.json (synced from them), then sources
        return [v for k, v in files.items() if k not in ("sources", "rules")] + ["rules.json", "sources.md"]
    if topic not in files:
        sys.exit(f"Unknown topic '{topic}'. Choose from: all, {', '.join(files)}")
    return [files[topic]]


def research(client, rel, meta, changes_so_far):
    content = read(os.path.join(LIB, rel))
    extra = ""
    if rel == "rules.json":
        md = [read(os.path.join(LIB, "general.md"))]
        for fn in sorted(os.listdir(os.path.join(LIB, "classes"))):
            md.append(read(os.path.join(LIB, "classes", fn)))
        extra = ("This is the machine-readable rules file for the FREE offline advisor. Keep it VALID JSON with the "
                 "exact same structure and keys. Sync stat weights (5 = top priority), weapons, content gates, level "
                 "unlocks, shop rules, enchant numbers and plan template with the library files below (as already "
                 "updated in this run). Don't research; just sync.\n\n" + "\n\n".join(md))
    if rel == "sources.md":
        extra = ("This is the sources list: add every new source URL used in this run (listed below) with its date, "
                 "update the 'Not yet read' section, and the collected date.\n\nChanges made this run:\n"
                 + "\n".join(changes_so_far))
    prompt = TASK.format(
        today=dt.date.today().isoformat(), last_updated=meta.get("last_updated", "?"),
        patch=meta.get("patch_covered", "?"), name=rel, extra=extra,
        findings=read(os.path.join(LIB, "findings.md")), sources=read(os.path.join(LIB, "sources.md")),
        content=content,
    )
    messages = [{"role": "user", "content": prompt}]
    tools = [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": 8},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": 8},
    ]
    if rel in ("sources.md", "rules.json"):
        tools = []  # bookkeeping / sync only
    final = None
    for _ in range(8):  # continue on pause_turn
        kwargs = dict(model=MODEL, max_tokens=32000, system=SYSTEM, thinking={"type": "adaptive"},
                      output_config={"effort": "high"}, betas=["server-side-fallback-2026-07-01"],
                      fallbacks="default", messages=messages)
        if tools:
            kwargs["tools"] = tools
        with client.beta.messages.stream(**kwargs) as stream:
            for event in stream:
                if event.type == "content_block_start" and event.content_block.type == "server_tool_use":
                    inp = getattr(event.content_block, "input", None) or {}
                    print(f"    {event.content_block.name} {inp.get('query') or inp.get('url') or ''}".rstrip())
            final = stream.get_final_message()
        messages.append({"role": "assistant", "content": final.content})
        if final.stop_reason != "pause_turn":
            break
    if final.stop_reason == "refusal":
        raise RuntimeError("model declined")
    text = "".join(b.text for b in final.content if b.type == "text")
    m_file = re.search(r"<file>\s*(.*?)\s*</file>", text, re.S)
    if not m_file:
        raise RuntimeError("no <file> block in reply")
    if rel.endswith(".json"):
        json.loads(m_file.group(1))  # refuse broken JSON
    m_changes = re.search(r"<changes>\s*(.*?)\s*</changes>", text, re.S)
    m_patch = re.search(r"<patch>\s*(.*?)\s*</patch>", text, re.S)
    return (m_file.group(1).strip() + "\n", m_changes.group(1).strip() if m_changes else "",
            m_patch.group(1).strip() if m_patch else "")


def cmd_research(topic):
    files = targets(topic)  # validate before the slow import
    import anthropic  # slow import; only needed when researching

    client = anthropic.Anthropic()
    meta = json.loads(read(META, "{}") or "{}")
    log, patches = [], []
    for rel in files:
        print(f"\n== {rel}")
        try:
            new, changes, patch = research(client, rel, meta, log)
        except Exception as e:  # noqa: BLE001
            print(f"    FAILED: {e}")
            continue
        print("    " + changes.replace("\n", "\n    "))
        if new.strip() != read(os.path.join(LIB, rel)).strip():
            write(os.path.join(PROPOSED, rel), new)
            log.append(f"[{rel}]\n{changes}")
            if patch:
                patches.append(patch)
        else:
            print("    (unchanged)")
    if log:
        write(os.path.join(PROPOSED, "_changes.md"),
              f"# Proposed {dt.date.today().isoformat()}\npatch: {patches[-1] if patches else ''}\n\n"
              + "\n\n".join(log) + "\n")
        print(f"\nProposals saved in library/proposed/. Review with --diff, then --apply or --discard.")
    else:
        print("\nNo changes proposed.")


def proposed_files():
    out = []
    for dirpath, _, files in os.walk(PROPOSED):
        for fn in files:
            if fn.endswith((".md", ".json")) and fn != "_changes.md":
                out.append(os.path.relpath(os.path.join(dirpath, fn), PROPOSED).replace("\\", "/"))
    return sorted(out)


def cmd_diff():
    files = proposed_files()
    if not files:
        print("No proposals.")
        return
    print(read(os.path.join(PROPOSED, "_changes.md")))
    for rel in files:
        old = read(os.path.join(LIB, rel)).splitlines(keepends=True)
        new = read(os.path.join(PROPOSED, rel)).splitlines(keepends=True)
        sys.stdout.writelines(difflib.unified_diff(old, new, f"library/{rel}", f"proposed/{rel}"))


def cmd_apply():
    files = proposed_files()
    if not files:
        print("No proposals.")
        return
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    changes = read(os.path.join(PROPOSED, "_changes.md"))
    for rel in files:
        if rel.endswith(".json"):
            try:
                json.loads(read(os.path.join(PROPOSED, rel)))
            except ValueError as e:
                sys.exit(f"Refusing to apply: proposed/{rel} is not valid JSON ({e}). Nothing was changed.")
    for rel in files:
        cur = os.path.join(LIB, rel)
        if os.path.exists(cur):
            dst = os.path.join(HISTORY, stamp, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(cur, dst)
        write(cur, read(os.path.join(PROPOSED, rel)))
        print(f"applied {rel}")
    meta = json.loads(read(META, "{}") or "{}")
    meta["version"] = meta.get("version", 0) + 1
    meta["last_updated"] = dt.date.today().isoformat()
    m = re.search(r"^patch:\s*(.+)$", changes, re.M)
    if m and m.group(1).strip():
        meta["patch_covered"] = m.group(1).strip()
    write(META, json.dumps(meta, indent=2) + "\n")
    with open(os.path.join(LIB, "changelog.md"), "a", encoding="utf-8") as f:
        f.write(f"\n## v{meta['version']} - {meta['last_updated']}\n{changes}\n")
    shutil.rmtree(PROPOSED)
    print(f"Library is now v{meta['version']}. Old files backed up in library/history/{stamp}/")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--topic", help="all (default), general, sources, or a class name")
    ap.add_argument("--diff", action="store_true")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--discard", action="store_true")
    a = ap.parse_args()
    if a.diff:
        cmd_diff()
    elif a.apply:
        cmd_apply()
    elif a.discard:
        shutil.rmtree(PROPOSED, ignore_errors=True)
        print("Proposals discarded.")
    else:
        cmd_research(a.topic)


if __name__ == "__main__":
    main()
