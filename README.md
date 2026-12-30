# state-model-checking

A small [Python model checker](skills/state-model-checking/scripts/bfs_check.py) and an [Agent Skill](skills/state-model-checking/SKILL.md) for finding races, deadlocks and endless retries. Python 3.10+, standard library only.

I can usually write a regression test for a race once I know where to pause one operation and what to run while it waits. Finding that order of events is the hard part.

## How it works

The skill helps a coding agent turn a small part of a program into a Python model. The model describes a finite set of states, the steps each participant can take and the rules that must hold. It keeps details that can change the outcome, such as who owns a resource or which requests are still waiting.

The checker follows every allowed move in breadth-first order. If two paths reach the same state, it only needs to explore that state once. When it finds a failure, it prints the steps that led there.

The agent then tries to replay those steps in a test against the real implementation. A lock the model missed or a callback that runs synchronously can make the whole sequence impossible.

## When is it worth the effort?

I use it when the cost of a failure is high and I can describe what the code must guarantee more easily than I can list the tests. This often comes up when operations share state across an `await`, wait on each other or retry after a failure. Even on a single thread, the state that justified a decision can change before the code acts on it.

If the failing order is already clear, a deterministic test is usually enough.

I wrote the first checkers while working on two Compose Multiplatform PRs, [the coroutine dispatcher (#3753)](https://github.com/JetBrains/compose-multiplatform-core/pull/3753) and [an experimental Metal renderer for iOS (#3755)](https://github.com/JetBrains/compose-multiplatform-core/pull/3755). In my renderer prototype, a new frame could run out of retries on its first attempt. The previous frame had used them all. [Two consecutive steps in the trace](examples/README.md#who-spent-the-new-frames-retries) told me exactly when to change the scene in a test.

## Can a refresh put the token back after logout?

A request starts refreshing a token. The user logs out while the network is busy. The reply arrives and the app saves it. [The model](examples/tutorials/01_bug_hunt_token_refresh.py) has three fields and three possible actions.

Run from the repository root. This example is intentionally broken, so **exit code 1 is expected**.

```bash
python3 -I -B skills/state-model-checking/scripts/bfs_check.py --quick examples/tutorials/01_bug_hunt_token_refresh.py
```

```text
[1] start refresh -> {refresh='pending'}
[2] log out -> {signed_in=False, has_token=False}
[3] save reply -> {has_token=True, refresh='done'}
```

A test that stops at step 2 passes. What if the app checks that someone is signed in before saving the reply? The [asyncio replay](examples/tutorials/replay_refresh.py) holds the reply for session A until the test releases it.

```bash
python3 -I -B examples/tutorials/replay_refresh.py
```

```text
When the reply arrives   Always save   Signed in?    Same session?   Expected
Still in A               A.new         A.new         A.new           A.new
Logged out               A.new         empty         empty           empty
Now in B                 A.new         A.new         B.current       B.current
```

In the last row, someone **is** signed in. It's B. The [fixed model](examples/tutorials/02_fix_verify_token_refresh.py) compares the current session to the one that started the request. The first row matters too. A fix that throws away every reply would pass the other two rows.

## Using the skill

Install from GitHub with the [skills CLI](https://github.com/vercel-labs/skills).

```bash
npx skills add PhBogdanov/state-model-checking
```

The [local installer](scripts/install.sh) also works from a clone. `./scripts/install.sh --codex` uses `$CODEX_HOME/skills` when set and `~/.agents/skills` otherwise. Other targets are `--claude`, `--cursor`, `--antigravity` and `--agents`.

For a project install, `./scripts/install.sh --project /path/to/project --with-claude` copies the skill into `.agents/skills` and links it from `.claude/skills`. Replacing an installation requires `--force`.

### Example prompt

> Use state-model-checking to review token refresh. A reply must only update the session that requested it, and every caller must finish even on a network error. Show me a failing order of events if one exists, then try to reproduce it in a test against our client.

## What a passing run means

The checker can only explore the actions and bounds in the model. A safety violation or a dead end that fails a check comes with a shortest trace. For a livelock, the report shows how to enter a cycle and go around it once without making progress. The search assumes sequential consistency and no scheduler fairness. Hitting `STATE_LIMIT` leaves the search incomplete.

For a quick bug hunt, `--quick` accepts a model without deliberately broken variants. A strict run checks those variants (mutants) against the failures they should trigger. It also checks that specific states (witnesses) are reachable. A useful model reaches both the risky overlap and a normal successful outcome. `[UNCOVERED]` lists checks that caught no mutant, even in a passing run.

Models are executable Python. Only run code you trust.

## More examples

| Question | Where to start |
| --- | --- |
| Can a worker sleep through new work or retry forever? | [Check a queue design](examples/tutorials/README.md#3-check-a-design) |
| Can an old read refill an invalidated cache? | [Check a cache fix](examples/tutorials/README.md#4-try-a-cache) |
| Can a dispatcher report failure and still run the task? | [Five steps and a JVM test](examples/README.md#did-the-dispatcher-report-failure-before-the-task-ran) |
| Can a model pass after losing the race it was meant to check? | [A runnable template and six modeling pitfalls](skills/state-model-checking/references/examples.md) |

[All tutorials](examples/tutorials/README.md) · [Compose Multiplatform case studies](examples/README.md) · [Run the test suite](examples/README.md#run-all-checks) · [MIT](LICENSE)
