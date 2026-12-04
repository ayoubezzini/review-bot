# review-bot

A pull request reviewer that runs on your own machine. It reads a pull request from GitHub, reviews each changed
file against the rules in `rules.md` with a local model served by [Ollama](https://ollama.com), and writes a
report. Your code never leaves the machine.

This is a proof of concept: it gives a first pass, not a replacement for a human review.

## Requirements

- Python 3.10+ (no extra packages)
- [GitHub CLI](https://cli.github.com), logged in (`gh auth login`) with access to the repository
- Ollama, with at least one model:

```bash
brew install ollama
brew services start ollama
ollama pull qwen2.5-coder:3b   # 1.9 GB, fast, fits on a 4 GB server
ollama pull qwen2.5-coder:7b   # 4.7 GB, better, needs about 6 GB of memory
```

## Usage

### Review one pull request

```bash
python3 review.py review OWNER/REPO 25
python3 review.py review OWNER/REPO 25 --model qwen2.5-coder:3b
```

The report is written to `reports/pr25-<model>.md` (plus a `.json` with the raw data).

### Post the findings on the pull request

```bash
python3 review.py review OWNER/REPO 25 --post
```

Posts one review with an inline comment per finding. Nothing is posted without `--post`.

### Simulate a small server

```bash
python3 review.py review OWNER/REPO 25 --cpu-threads 2
```

Turns off the GPU and limits the model to 2 CPU threads, close to a 2 vCPU cloud server. A laptop CPU is faster
than a shared cloud CPU, so treat the times as a best case.

### Benchmark models on past pull requests

```bash
python3 review.py bench OWNER/REPO 21 22 25 --models qwen2.5-coder:3b,qwen2.5-coder:7b --cpu-threads 2
```

Reviews every pull request with every model and writes `reports/bench-<date>/`:

- one report per pull request and model, with the comments humans left on that pull request next to the bot's
- `summary.md`: time, tokens and findings per review, memory per model, and the compute hours needed for
  `--runs-per-day` reviews (default 30)

## Options

| Option | Default | What it does |
|---|---|---|
| `--model` | `qwen2.5-coder:7b` | Model to use (`review` only) |
| `--models` | `qwen2.5-coder:3b,qwen2.5-coder:7b` | Comma-separated models (`bench` only) |
| `--cpu-threads` | off | CPU only with N threads |
| `--ctx` | `8192` | Context window in tokens |
| `--min-severity` | `low` | Drop findings below `high`, `medium` or `low` |
| `--max-findings` | `10` | Most findings kept per pull request, most severe first |
| `--max-files` | `25` | Most files reviewed per pull request |
| `--max-diff-chars` | `12000` | Size of one chunk of changes sent to the model |
| `--max-context-lines` | `250` | Files up to this length are sent whole, for context |
| `--runs-per-day` | `30` | Reviews per day used in the benchmark projection (`bench` only) |

## How it works

1. Fetches the pull request and its changed files with `gh`. Removed files, lock files, compiled assets
   (`public/js`, `public/css`, `public/build`), `vendor`, `node_modules` and images are skipped.
2. Numbers every changed line with its line number in the new file. Small files are also sent whole, for context.
3. Sends `rules.md` and the changes to the model and asks for JSON: line, severity, category, message, suggestion.
4. Drops findings that do not point at a changed line, so the model cannot comment on code it made up.
5. Sorts by severity, keeps at most `--max-findings`, and writes the report.

## Changing the rules

`rules.md` is the reviewer's checklist. Edit it to change what gets flagged, and keep it short: small models follow
a few clear rules better than a long list. Change it through a pull request, so the team agrees on the standard.

## Sample report

A real run with `qwen2.5-coder:7b` on a pull request of 18 files (laptop GPU):

```markdown
# PR #14: Findle integration

| | |
|---|---|
| Model | `qwen2.5-coder:7b` (laptop GPU (Metal)) |
| Model memory | 4.8 GB |
| Time | 1.2 min (10 model calls) |
| Tokens read / written | 18693 / 148 |
| Speed read / write | 356 / 20.2 tokens/s |
| Files reviewed / skipped | 10 / 8 |
| Findings kept | 1 |
| Dropped | 0 not on a changed line, 0 below severity, 0 over the limit |
| Invalid model answers | 0 |

## Findings

- `app/Models/User.php:49` **low** · standards: The method name `getIsAdminAttribute` is not descriptive enough.
  It should clearly indicate what the method does.
  **Suggestion:** Consider renaming the method to something like `isAdmin`.
```

This finding is wrong: `getIsAdminAttribute` is Laravel's accessor naming convention, and renaming it would break
`$user->is_admin`. It shows the main limit of small models: they miss framework conventions and can suggest
harmful changes. Always check a finding before acting on it.

## Real case: a pull request with planted problems

[Pull request #1](https://github.com/ayoubezzini/review-bot/pull/1) adds `examples/PostsController.php`, a small
Laravel controller with 7 problems planted on purpose and no hint in the code. Both models reviewed it and posted
their findings on the pull request.

| Planted problem | Line | 3B | 7B |
|---|---|---|---|
| SQL injection (string concatenation) | 32 | ✅ | ✅ |
| Mass assignment (`$request->all()`) | 39 | ✅ (pointed at line 40) | ❌ |
| Missing authorization on `destroy` | 46–54 | ✅ (generic) | ❌ |
| `if ($post = null)`: an assignment instead of a comparison | 50 | ❌ | ✅ (labelled "security", vague fix) |
| N+1 query (`$post->author`, `$post->comments` in a loop) | 22–23 | ❌ | ❌ |
| `env()` used in a controller | 41 | ❌ | ❌ |
| Mail sent during the request instead of queued | 41 | ❌ | ❌ |
| **Caught** | | **3 / 7** | **2 / 7** |
| Noise | | none | 1 duplicate, 1 wrong ("wrap the delete in a transaction") |
| Time (laptop GPU) | | 12 s | 24 s |

What it shows:

- The bigger model was not better: the 7B found the real bug the 3B missed, but missed two security problems and
  added noise.
- The 3B's comments are mostly copied word for word from `rules.md`: it matches the checklist rather than
  understanding the code.
- Neither model caught the N+1 query, one of the most common problems in Laravel code, even though it is in the rules.
- Line numbers can be off by one.

## Results so far

| Model | Memory | Time on a 4-file PR, CPU only, 2 threads | Planted problems caught |
|---|---|---|---|
| `qwen2.5-coder:3b` | 2.6 GB | 2.4 min | 3 / 7 |
| `qwen2.5-coder:7b` | 5.3 GB | 9.3 min | 2 / 7 |

On three real pull requests of the reviewed repository, the 7B made one finding, a false positive (the sample above).
Both models run fast enough for fewer than 10 pull requests a day, but their review quality is far below commercial
AI code review tools. The reports in `reports/` are not committed: they contain code from the reviewed repository.
