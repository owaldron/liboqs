#!/usr/bin/env python3
"""Turn the agent's JSON verdict into the PR comment, a suggestion and a patch.

Usage: render.py <agent-output> <context.json> <repo> <run-id> <out-dir>

Writes to <out-dir>:
- comment.md: the sticky PR comment (always).
- suggestion.json: a review comment with a one-click suggestion, when the
  lines it needs to change are part of the PR's diff.
- release-notes.patch: a patch against the PR head's RELEASE.md, when there is
  an entry to add or fix.

The agent's output is untrusted. Its fields are validated here, and everything
about placement (line numbers, wrapping, the patch) is computed here rather
than by the model. A rejected output becomes a short notice; it never fails
the job.
"""

import difflib
import json
import os
import re
import sys
import textwrap

MARKER = "<!-- release-notes-agent -->"
SUGGESTION_MARKER = "<!-- release-notes-agent:suggestion -->"
VERDICTS = {"not_needed", "needed", "probably_needed", "existing_ok", "existing_fix"}
NEEDS_ENTRY = {"needed", "probably_needed", "existing_fix"}


class Rejected(Exception):
    pass


def outside_code(text):
    """Text with fenced blocks and inline code spans removed."""
    text = re.sub(r"^```.*?^```", "", text, flags=re.S | re.M)
    return re.sub(r"`[^`\n]*`", "", text)


def check_markdown(text, allowed, what, allow_mentions):
    plain = outside_code(text)
    if re.search(r"<[A-Za-z!/?]", plain):
        raise Rejected(f"HTML in {what}")
    if "![" in plain:
        raise Rejected(f"image in {what}")
    if "```" in text:
        raise Rejected(f"code fence in {what}")
    if re.search(r"^\s*#", text, re.M):
        raise Rejected(f"heading in {what}")
    if not allow_mentions and re.search(r"@[A-Za-z0-9]", plain):
        raise Rejected(f"@mention in {what}")
    for url in re.findall(r"https?://[^\s)>\]`\"']+", text):
        if not url.startswith(allowed):
            raise Rejected(f"link outside allowlist in {what}: {url[:80]}")


def no_pings(text):
    return re.sub(r"@(?=[A-Za-z0-9])", "@​", text)


def parse(raw, allowed):
    match = re.search(r"\{.*\}", raw, re.S)
    if not match:
        raise Rejected("no JSON object")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        raise Rejected("invalid JSON")
    verdict = data.get("verdict")
    if verdict not in VERDICTS:
        raise Rejected("unknown verdict")
    reason = data.get("reason") or ""
    notes = data.get("notes") or []
    entry = data.get("entry")
    if not isinstance(reason, str) or len(reason) > 600:
        raise Rejected("bad reason")
    if not isinstance(notes, list) or len(notes) > 3 or not all(isinstance(n, str) and len(n) <= 400 for n in notes):
        raise Rejected("bad notes")
    for i, text in enumerate([reason, *notes]):
        check_markdown(text, allowed, "reason" if i == 0 else "notes", allow_mentions=True)
    if verdict in NEEDS_ENTRY:
        if not isinstance(entry, str) or not entry.strip() or len(entry) > 2000:
            raise Rejected("missing or oversized entry")
        check_markdown(entry, allowed, "entry", allow_mentions=False)
    else:
        entry = None
    return verdict, no_pings(reason.strip()), [no_pings(n.strip()) for n in notes], entry


def rewrap(entry):
    """Wrap the bullet to 80 columns, keeping the PR link line on its own."""
    lines = [line.strip() for line in entry.strip().splitlines() if line.strip()]
    link = None
    if lines and re.fullmatch(r"(\[#\d+\]\([^)\s]+\)[,\s]*)+", lines[-1]):
        link = lines.pop()
    text = " ".join(lines)
    if not text.startswith("- ") or not text[2:].strip():
        raise Rejected("entry is not a single bullet")
    out = textwrap.wrap(
        text[2:].strip(), width=80, initial_indent="- ", subsequent_indent="  ",
        break_long_words=False, break_on_hyphens=False,
    )
    if link:
        out.append("  " + link)
    return out


def upcoming_section(lines):
    """(heading index, end index) of `## Upcoming changes`, or None."""
    for h, line in enumerate(lines):
        if line.strip() == "## Upcoming changes":
            end = next((i for i in range(h + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
            return h, end
    return None


def find_entry(lines, pr):
    """0-based [start, end) of the bullet under Upcoming changes linking this PR."""
    section = upcoming_section(lines)
    if not section:
        return None
    pattern = re.compile(rf"/pull/{pr}\b|\[#{pr}\]")
    h, end = section
    for i in range(h + 1, end):
        if not pattern.search(lines[i]):
            continue
        start = i
        while start > h and not lines[start].startswith("- ") and lines[start].startswith("  "):
            start -= 1
        if not lines[start].startswith("- "):
            continue
        stop = i + 1
        while stop < end and lines[stop].startswith("  ") and lines[stop].strip():
            stop += 1
        return start, stop
    return None


def insertion(lines, entry_lines):
    """Edit (start, end, new_lines) that appends the entry to Upcoming changes."""
    section = upcoming_section(lines)
    if section:
        h, end = section
        last = max(i for i in range(h, end) if lines[i].strip())
        has_bullets = any(lines[i].startswith("- ") for i in range(h + 1, end))
        new = entry_lines if has_bullets else ["", *entry_lines]
        return last + 1, last + 1, new
    # No section yet: add one before the first second-level heading.
    pos = next((i for i, line in enumerate(lines) if line.startswith("## ")), len(lines))
    return pos, pos, ["## Upcoming changes", "", *entry_lines, ""]


def describe(lines, edit, created_section):
    start, end, new = edit
    n = len(new)
    count = f"{n} line{'s' if n != 1 else ''}"
    if end > start:
        span = f"line {start + 1}" if end - start == 1 else f"lines {start + 1}–{end}"
        return f"Replace {span} of `RELEASE.md` (this PR's entry) with these {count}:"
    if created_section:
        return (f"`RELEASE.md` has no `## Upcoming changes` section. Add these {count} "
                f"before line {start + 1} (`{lines[start].strip()}`):" if start < len(lines)
                else f"`RELEASE.md` has no `## Upcoming changes` section. Add these {count} at the end of the file:")
    return (f"Add these {count} to `RELEASE.md` after line {start} (the end of the "
            f"last entry under `## Upcoming changes`), so they become lines {start + 1}–{start + n}:")


def suggestion(lines, edit, commentable, head_sha, reason_line):
    """A review comment payload, if the lines to change are in the diff."""
    start, end, new = edit
    if end > start:
        anchor, body = list(range(start + 1, end + 1)), new
    elif start >= 1:
        anchor, body = [start], [lines[start - 1], *new]
    else:
        return None
    if not set(anchor) <= set(commentable):
        return None
    payload = {
        "path": "RELEASE.md",
        "commit_id": head_sha,
        "side": "RIGHT",
        "line": anchor[-1],
        "body": f"{SUGGESTION_MARKER}\n{reason_line}\n\n```suggestion\n" + "\n".join(body) + "\n```\n",
    }
    if len(anchor) > 1:
        payload.update(start_line=anchor[0], start_side="RIGHT")
    return payload


PATCH_URL = "{{release-notes-patch-url}}"


def commit_command(ctx, repo, run_id, verdict):
    """Comment section with two commands: apply the patch, then commit and push.

    The workflow replaces PATCH_URL with the artifact's download link once the
    patch has been uploaded.
    """
    pr, sha = ctx["pr"], ctx["head_sha"]
    action = "Fix" if verdict == "existing_fix" else "Add"
    return (
        f"Or apply it from your checkout of this PR's branch. This stops if `HEAD` "
        f"doesn't contain `{sha[:7]}`, the commit this was generated for:\n\n"
        "```sh\n"
        f"git merge-base --is-ancestor {sha} HEAD \\\n"
        f"  || {{ echo 'Check out the PR branch first: gh pr checkout {pr} -R {repo}'; false; }} \\\n"
        f'  && d=$(mktemp -d) && gh run download {run_id} -R {repo} -n release-notes-patch -D "$d" \\\n'
        f'  && git apply "$d/release-notes.patch"\n'
        "```\n\n"
        "Check it with `git diff RELEASE.md`, then commit it yourself, or commit (with "
        "`Signed-off-by`) and push with:\n\n"
        "```sh\n"
        f'git commit -s -m "{action} RELEASE.md entry for #{pr}" -- RELEASE.md && git push\n'
        "```\n\n"
        f"The patch is also [available to download]({PATCH_URL}) (sign-in required)."
    )


def main():
    src, ctx_path, repo, run_id, out_dir = sys.argv[1:6]
    os.makedirs(out_dir, exist_ok=True)
    # Other OQS repos are allowed only upstream, so a fork never links (and so
    # cross-references) upstream issues and PRs.
    allowed = (f"https://github.com/{repo}/",)
    if repo.startswith("open-quantum-safe/"):
        allowed += ("https://github.com/open-quantum-safe/",)
    ctx = json.load(open(ctx_path, encoding="utf-8"))

    def write(name, text):
        open(os.path.join(out_dir, name), "w", encoding="utf-8").write(text)

    try:
        verdict, reason, notes, entry = parse(open(src, encoding="utf-8", errors="replace").read(), allowed)
        entry_lines = rewrap(entry) if entry else None
    except Rejected as e:
        print(f"::warning::release-notes output rejected: {e}")
        write("comment.md", f"{MARKER}\n**Release notes:** the agent's output was rejected ({e}) "
                            "and not posted. See the workflow run logs.\n")
        return

    heads = {
        "not_needed": "no `RELEASE.md` entry needed.",
        "needed": "this PR needs an entry under `## Upcoming changes` in `RELEASE.md`.",
        "probably_needed": "this PR probably needs an entry under `## Upcoming changes` in `RELEASE.md`.",
        "existing_ok": "the `RELEASE.md` entry in this PR looks right.",
        "existing_fix": "the `RELEASE.md` entry in this PR needs a fix.",
    }
    parts = [f"{MARKER}\n**Release notes:** {heads[verdict]} {reason}".rstrip()]

    text = ctx.get("release_md")
    if entry_lines and text is not None and text.endswith("\n"):
        lines = text.splitlines()
        found = find_entry(lines, ctx["pr"]) if verdict == "existing_fix" else None
        edit = (found[0], found[1], entry_lines) if found else insertion(lines, entry_lines)
        created = not found and upcoming_section(lines) is None
        new_lines = lines[:edit[0]] + edit[2] + lines[edit[1]:]
        patch = "".join(difflib.unified_diff(
            [line + "\n" for line in lines], [line + "\n" for line in new_lines],
            "a/RELEASE.md", "b/RELEASE.md"))
        write("release-notes.patch", patch)

        review = suggestion(lines, edit, ctx["commentable_lines"], ctx["head_sha"],
                            "**Release notes:** suggested `RELEASE.md` entry for this PR.")
        if review:
            json.dump(review, open(os.path.join(out_dir, "suggestion.json"), "w", encoding="utf-8"))
            anchor = review.get("start_line", review["line"])
            where = (f"line {anchor}" if anchor == review["line"] else f"lines {anchor}–{review['line']}")
            parts.append(f"I left a suggestion on {where} of `RELEASE.md` in this PR. "
                         "Use **Commit suggestion** on it in the *Files changed* tab to apply it.")
        else:
            parts.append(describe(lines, edit, created))
            parts.append("```markdown\n" + "\n".join(edit[2]) + "\n```")
        parts.append(
            commit_command(ctx, repo, run_id, verdict))
    elif entry_lines:
        parts.append("Suggested entry:\n\n```markdown\n" + "\n".join(entry_lines) + "\n```")

    parts.extend(f"- {n}" for n in notes)
    if verdict in ("needed", "probably_needed"):
        parts.append("Add the `skip-release-notes` label if this PR doesn't need an entry.")
    write("comment.md", "\n\n".join(parts) + "\n")
    print(f"rendered: {verdict}, suggestion={'yes' if os.path.exists(os.path.join(out_dir, 'suggestion.json')) else 'no'}")


if __name__ == "__main__":
    main()
