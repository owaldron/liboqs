#!/usr/bin/env python3
"""Check the agent's comment before it is posted, and neutralize what's left.

Usage: validate_comment.py <agent-output> <out.md> <repo>

The agent's output is the only channel an injected instruction can reach, so
this is the main defence. It rejects HTML, images, and links outside the
allowlist, and stops @mentions from notifying anyone. A rejected comment is
replaced by a short notice that points at the run logs; it never fails the job.
"""

import re
import sys

MARKER = "<!-- release-notes-agent -->"
MAX_LEN = 6_000
FENCE = re.compile(r"(^(`{3,})[^\n]*\n.*?^\2[ \t]*$)", re.S | re.M)


def main():
    src, out, repo = sys.argv[1:4]
    # Other OQS repos are allowed only upstream, so a fork never links (and so
    # cross-references) upstream issues and PRs.
    allowed = (f"https://github.com/{repo}/",)
    if repo.startswith("open-quantum-safe/"):
        allowed += ("https://github.com/open-quantum-safe/",)
    raw = open(src, encoding="utf-8", errors="replace").read()

    def reject(why):
        print(f"::warning::release-notes comment rejected: {why}")
        open(out, "w", encoding="utf-8").write(
            f"{MARKER}\n**Release notes:** the agent's output was rejected ({why}) "
            "and not posted. See the workflow run logs.\n"
        )
        sys.exit(0)

    start = raw.find(MARKER)
    if start < 0:
        reject("missing marker")
    body = raw[start + len(MARKER):].strip()
    if not body:
        reject("empty")
    if len(body) > MAX_LEN:
        reject("too long")

    # Split into prose and fenced code; FENCE has two groups, so re.split
    # returns [prose, fence, fence-delimiter, prose, ...].
    pieces = FENCE.split(body)
    prose = pieces[0::3]
    fences = pieces[1::3]

    prose_text = "\n".join(re.sub(r"`[^`\n]*`", "", p) for p in prose)
    if re.search(r"<[A-Za-z!/?]", prose_text):
        reject("HTML")
    if "![" in prose_text:
        reject("image")
    for url in re.findall(r"https?://[^\s)>\]`\"']+", body):
        if not url.startswith(allowed):
            reject(f"link outside allowlist: {url[:80]}")

    # Mentions in prose notify people; a zero-width space after @ prevents it.
    prose = [re.sub(r"@(?=[A-Za-z0-9])", "@​", p) for p in prose]
    rebuilt = []
    for i, p in enumerate(prose):
        rebuilt.append(p)
        if i < len(fences):
            rebuilt.append(fences[i])
    open(out, "w", encoding="utf-8").write(f"{MARKER}\n{''.join(rebuilt).strip()}\n")
    print("comment accepted")


if __name__ == "__main__":
    main()
