#!/usr/bin/env python3
"""Review GitHub pull requests with a local model served by Ollama.

Review one PR and write a markdown report (add --post to comment on the PR):
    python3 review.py review OWNER/REPO 25 --model qwen2.5-coder:7b

Simulate a small CPU-only server (no GPU, N threads):
    python3 review.py review OWNER/REPO 25 --cpu-threads 2

Benchmark several PRs and models, next to the comments humans left on them:
    python3 review.py bench OWNER/REPO 21 22 25 --models qwen2.5-coder:3b,qwen2.5-coder:7b --cpu-threads 2

Needs: gh (logged in) and Ollama running locally (`brew services start ollama`).
"""

import argparse
import base64
import json
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OLLAMA_URL = "http://localhost:11434"
SEVERITIES = ["high", "medium", "low"]
CATEGORIES = ["bug", "security", "performance", "standards", "readability", "tests"]

SKIPPED_PATHS = re.compile(
    r"(^|/)(vendor|node_modules|dist|public/(build|js|css|vendor))/"
    r"|\.(lock|min\.js|min\.css|map|svg|png|jpe?g|gif|webp|ico|woff2?|ttf|eot|pdf|zip)$"
    r"|(^|/)package-lock\.json$"
)
HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer"},
                    "severity": {"type": "string", "enum": SEVERITIES},
                    "category": {"type": "string", "enum": CATEGORIES},
                    "message": {"type": "string"},
                    "suggestion": {"type": "string"},
                },
                "required": ["line", "severity", "category", "message"],
            },
        }
    },
    "required": ["findings"],
}


def gh(*args: str, stdin: str | None = None) -> str:
    result = subprocess.run(["gh", *args], input=stdin, capture_output=True, text=True)

    if result.returncode != 0:
        sys.exit(f"gh {' '.join(args)} failed:\n{result.stderr}")

    return result.stdout


def gh_json(*args: str):
    return json.loads(gh(*args))


def ollama(path: str, payload: dict | None = None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(f"{OLLAMA_URL}{path}", data=body, headers={"Content-Type": "application/json"})

    with urllib.request.urlopen(request, timeout=3600) as response:
        return json.loads(response.read())


def model_memory(model: str) -> int:
    for loaded in ollama("/api/ps").get("models", []):
        if loaded["name"] == model or loaded["model"] == model:
            return loaded["size"]

    return 0


def parse_patch(patch: str) -> list[dict]:
    """Number every line with its line number in the new file, so the model can point at it."""
    hunks = []
    current = None
    new_line = 0

    for raw in patch.splitlines():
        header = HUNK_HEADER.match(raw)

        if header:
            new_line = int(header.group(1))
            current = {"lines": [raw], "added": set()}
            hunks.append(current)
            continue

        if current is None or raw.startswith("\\"):
            continue

        tag, text = raw[:1], raw[1:]

        if tag == "-":
            current["lines"].append(f"{'':>5} - {text}")
            continue

        if tag == "+":
            current["added"].add(new_line)

        marker = "+" if tag == "+" else " "
        current["lines"].append(f"{new_line:>5} {marker} {text}")
        new_line += 1

    return [hunk for hunk in hunks if hunk["added"]]


def chunk_hunks(hunks: list[dict], max_chars: int) -> list[dict]:
    chunks = []
    current = {"text": "", "added": set()}

    for hunk in hunks:
        text = "\n".join(hunk["lines"])[:max_chars]

        if current["text"] and len(current["text"]) + len(text) > max_chars:
            chunks.append(current)
            current = {"text": "", "added": set()}

        current["text"] += f"{text}\n"
        current["added"] |= hunk["added"]

    if current["text"]:
        chunks.append(current)

    return chunks


def file_at_ref(repo: str, path: str, ref: str) -> str | None:
    try:
        content = gh_json("api", f"repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}")
    except SystemExit:
        return None

    if content.get("encoding") != "base64":
        return None

    return base64.b64decode(content["content"]).decode("utf-8", errors="replace")


def build_prompt(pr: dict, path: str, status: str, chunk: str, full_file: str | None) -> str:
    description = (pr.get("body") or "").strip()[:1500] or "(none)"
    context = ""

    if full_file:
        numbered = "\n".join(f"{number:>5}  {line}" for number, line in enumerate(full_file.splitlines(), 1))
        context = f"Full file after the change, for context only:\n```\n{numbered}\n```\n\n"

    return (
        f"Pull request: {pr['title']}\nDescription: {description}\n\n"
        f"File: {path} ({status})\n\n{context}"
        "Changes to review. Format: `LINE + code` is added, `LINE   code` is unchanged, `      - code` is removed.\n"
        "Only report problems on lines marked `+`.\n"
        f"```diff\n{chunk}```\n\n"
        'Answer with JSON: {"findings": [...]}. Use {"findings": []} when nothing is worth flagging.'
    )


def ask_model(model: str, system: str, prompt: str, args) -> tuple[list[dict], dict]:
    options = {"temperature": 0, "num_ctx": args.ctx}

    if args.cpu_threads:
        options |= {"num_thread": args.cpu_threads, "num_gpu": 0}

    response = ollama("/api/chat", {
        "model": model,
        "stream": False,
        "format": FINDINGS_SCHEMA,
        "options": options,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
    })

    stats = {
        "prompt_tokens": response.get("prompt_eval_count", 0),
        "output_tokens": response.get("eval_count", 0),
        "prompt_seconds": response.get("prompt_eval_duration", 0) / 1e9,
        "output_seconds": response.get("eval_duration", 0) / 1e9,
        "load_seconds": response.get("load_duration", 0) / 1e9,
    }

    try:
        findings = json.loads(response["message"]["content"]).get("findings", [])
    except (json.JSONDecodeError, AttributeError):
        findings = []
        stats["invalid_json"] = 1

    return findings, stats


def review_pr(repo: str, number: int, model: str, args) -> dict:
    pr = gh_json("pr", "view", str(number), "-R", repo, "--json", "title,body,url,headRefOid,additions,deletions")
    files = gh_json("api", f"repos/{repo}/pulls/{number}/files?per_page=100")
    system = (ROOT / "rules.md").read_text()

    totals = {"prompt_tokens": 0, "output_tokens": 0, "prompt_seconds": 0.0, "output_seconds": 0.0,
              "load_seconds": 0.0, "invalid_json": 0, "model_calls": 0}
    dropped = {"not_on_changed_line": 0, "below_severity": 0, "over_limit": 0}
    reviewed, skipped, findings = [], [], []
    started = time.monotonic()

    for file in files:
        path, status = file["filename"], file["status"]

        if status == "removed" or "patch" not in file or SKIPPED_PATHS.search(path):
            skipped.append(path)
            continue

        if len(reviewed) >= args.max_files:
            skipped.append(path)
            continue

        hunks = parse_patch(file["patch"])

        if not hunks:
            skipped.append(path)
            continue

        reviewed.append(path)
        full_file = file_at_ref(repo, path, pr["headRefOid"])

        if full_file and (full_file.count("\n") > args.max_context_lines or len(full_file) > 12000):
            full_file = None

        for chunk in chunk_hunks(hunks, args.max_diff_chars):
            print(f"  {model} · {path} ({len(chunk['added'])} changed lines)…", flush=True)
            prompt = build_prompt(pr, path, status, chunk["text"], full_file)
            raw_findings, stats = ask_model(model, system, prompt, args)
            totals["model_calls"] += 1

            for key, value in stats.items():
                totals[key] += value

            for finding in raw_findings:
                if finding.get("line") not in chunk["added"]:
                    dropped["not_on_changed_line"] += 1
                    continue

                findings.append({"path": path, **finding})

    rank = {severity: index for index, severity in enumerate(SEVERITIES)}
    threshold = rank[args.min_severity]
    kept = [finding for finding in findings if rank.get(finding.get("severity"), 2) <= threshold]
    dropped["below_severity"] = len(findings) - len(kept)
    kept.sort(key=lambda finding: rank.get(finding["severity"], 2))
    dropped["over_limit"] = max(0, len(kept) - args.max_findings)

    return {
        "repo": repo,
        "number": number,
        "title": pr["title"],
        "url": pr["url"],
        "model": model,
        "cpu_threads": args.cpu_threads,
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "reviewed_files": reviewed,
        "skipped_files": skipped,
        "findings": kept[: args.max_findings],
        "dropped": dropped,
        "stats": totals,
        "wall_seconds": time.monotonic() - started,
        "model_memory_bytes": model_memory(model),
    }


def human_comments(repo: str, number: int) -> list[str]:
    inline = gh_json("api", f"repos/{repo}/pulls/{number}/comments?per_page=100")
    reviews = gh_json("api", f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    lines = [f"- `{comment['path']}:{comment.get('line') or comment.get('original_line')}`: {comment['body'].strip()}"
             for comment in inline]
    lines += [f"- (review) {review['body'].strip()}" for review in reviews if (review.get("body") or "").strip()]

    return lines


def comment_body(finding: dict) -> str:
    body = f"**{finding['severity']}** · {finding['category']}: {finding['message']}"

    if finding.get("suggestion"):
        body += f"\n\n**Suggestion:** {finding['suggestion']}"

    return body


def render_report(result: dict, humans: list[str] | None = None) -> str:
    stats = result["stats"]
    generated = stats["output_tokens"] / stats["output_seconds"] if stats["output_seconds"] else 0
    read = stats["prompt_tokens"] / stats["prompt_seconds"] if stats["prompt_seconds"] else 0
    hardware = f"CPU only, {result['cpu_threads']} threads" if result["cpu_threads"] else "laptop GPU (Metal)"

    lines = [
        f"# PR #{result['number']}: {result['title']}",
        "",
        f"{result['url']} · +{result['additions']} / -{result['deletions']}",
        "",
        "| | |",
        "|---|---|",
        f"| Model | `{result['model']}` ({hardware}) |",
        f"| Model memory | {result['model_memory_bytes'] / 1e9:.1f} GB |",
        f"| Time | {result['wall_seconds'] / 60:.1f} min ({stats['model_calls']} model calls) |",
        f"| Tokens read / written | {stats['prompt_tokens']} / {stats['output_tokens']} |",
        f"| Speed read / write | {read:.0f} / {generated:.1f} tokens/s |",
        f"| Files reviewed / skipped | {len(result['reviewed_files'])} / {len(result['skipped_files'])} |",
        f"| Findings kept | {len(result['findings'])} |",
        f"| Dropped | {result['dropped']['not_on_changed_line']} not on a changed line, "
        f"{result['dropped']['below_severity']} below severity, {result['dropped']['over_limit']} over the limit |",
        f"| Invalid model answers | {stats['invalid_json']} |",
        "",
        "## Findings",
        "",
    ]

    if not result["findings"]:
        lines.append("_No findings._")

    for finding in result["findings"]:
        lines.append(f"- `{finding['path']}:{finding['line']}` {comment_body(finding)}".replace("\n\n", "  \n  "))

    if humans is not None:
        lines += ["", "## What humans commented on this PR", ""]
        lines += humans or ["_No human review comments._"]

    return "\n".join(lines) + "\n"


def post_review(result: dict) -> None:
    payload = {
        "event": "COMMENT",
        "body": f"Automated review by `{result['model']}`: {len(result['findings'])} finding(s).",
        "comments": [{"path": finding["path"], "line": finding["line"], "side": "RIGHT", "body": comment_body(finding)}
                     for finding in result["findings"]],
    }
    gh("api", "--method", "POST", f"repos/{result['repo']}/pulls/{result['number']}/reviews", "--input", "-",
       stdin=json.dumps(payload))


def save(result: dict, report: str, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    name = f"pr{result['number']}-{result['model'].replace(':', '-').replace('/', '-')}"
    (folder / f"{name}.json").write_text(json.dumps(result, indent=2))
    (folder / f"{name}.md").write_text(report)

    return folder / f"{name}.md"


def run_review(args) -> None:
    result = review_pr(args.repo, args.pr, args.model, args)
    path = save(result, render_report(result), ROOT / "reports")
    print(f"\n{len(result['findings'])} finding(s) in {result['wall_seconds'] / 60:.1f} min → {path}")

    if args.post:
        post_review(result)
        print(f"Posted on {result['url']}")


def run_bench(args) -> None:
    folder = ROOT / "reports" / f"bench-{datetime.now():%Y%m%d-%H%M}"
    humans = {number: human_comments(args.repo, number) for number in args.prs}
    rows = []

    for model in args.models.split(","):
        for number in args.prs:
            print(f"PR #{number} with {model}", flush=True)
            result = review_pr(args.repo, number, model, args)
            save(result, render_report(result, humans[number]), folder)
            rows.append(result)

    summary = [
        "# Benchmark",
        "",
        f"Repo `{args.repo}` · "
        + (f"CPU only, {args.cpu_threads} threads" if args.cpu_threads else "laptop GPU (Metal)")
        + f" · context {args.ctx} tokens",
        "",
        "| Model | PR | Files | Tokens read | Tokens written | Minutes | Findings | Human comments |",
        "|---|---|---|---|---|---|---|---|",
    ]
    summary += [
        f"| `{row['model']}` | #{row['number']} | {len(row['reviewed_files'])} | {row['stats']['prompt_tokens']} "
        f"| {row['stats']['output_tokens']} | {row['wall_seconds'] / 60:.1f} | {len(row['findings'])} "
        f"| {len(humans[row['number']])} |"
        for row in rows
    ]
    summary += ["", "## Per model", "",
                f"Projection for {args.runs_per_day} reviews a day (one review per push), run one after another:", "",
                "| Model | Memory | Avg minutes per review | Compute hours per day |",
                "|---|---|---|---|"]

    for model in args.models.split(","):
        runs = [row for row in rows if row["model"] == model]
        average = sum(row["wall_seconds"] for row in runs) / len(runs) / 60
        memory = max(row["model_memory_bytes"] for row in runs) / 1e9
        summary.append(f"| `{model}` | {memory:.1f} GB | {average:.1f} | {average * args.runs_per_day / 60:.1f} |")

    summary += ["", "Laptop CPU cores are faster than shared cloud vCPUs, so treat server times as a lower bound."]
    (folder / "summary.md").write_text("\n".join(summary) + "\n")
    print(f"\nDone → {folder / 'summary.md'}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    review = commands.add_parser("review", help="review one pull request")
    review.add_argument("repo")
    review.add_argument("pr", type=int)
    review.add_argument("--model", default="qwen2.5-coder:7b")
    review.add_argument("--post", action="store_true", help="post the findings as an inline review on the PR")

    bench = commands.add_parser("bench", help="benchmark models on past pull requests")
    bench.add_argument("repo")
    bench.add_argument("prs", type=int, nargs="+")
    bench.add_argument("--models", default="qwen2.5-coder:3b,qwen2.5-coder:7b")
    bench.add_argument("--runs-per-day", type=int, default=30)

    for command in (review, bench):
        command.add_argument("--cpu-threads", type=int, default=0, help="force CPU only with N threads (server simulation)")
        command.add_argument("--ctx", type=int, default=8192, help="context window in tokens")
        command.add_argument("--min-severity", choices=SEVERITIES, default="low")
        command.add_argument("--max-findings", type=int, default=10)
        command.add_argument("--max-files", type=int, default=25)
        command.add_argument("--max-diff-chars", type=int, default=12000)
        command.add_argument("--max-context-lines", type=int, default=250)

    args = parser.parse_args()
    run_review(args) if args.command == "review" else run_bench(args)


if __name__ == "__main__":
    main()
