# This fork: branch, updates and daily job

`frigiddesert/FreeHand` is a fork of `microsoft/FreeHand`. It adds Claude subscription sign-in (`freehand login claude`).

- `main` mirrors upstream. Do not commit to it.
- `claude-oauth` is upstream plus the fork's changes. Machines install from this branch, so `freehand update` only
  brings what has been merged into it.

## Set up a machine (Linux or macOS)

Needs [`uv`](https://docs.astral.sh/uv/). To merge upstream from this machine, also sign in with `gh auth login`,
then `gh auth refresh -s workflow`.

```bash
curl -fsSL https://raw.githubusercontent.com/frigiddesert/FreeHand/claude-oauth/scripts/fork-autoupdate.sh | bash -s install
```

This installs Freehand from `claude-oauth` and a daily job (a systemd user timer, or cron where there is no systemd).
The job syncs `main` from upstream, merges it into `claude-oauth` on GitHub, and upgrades Freehand. Without a signed-in
`gh` it only upgrades. Native Windows is not covered.

The installed script is a copy at `~/.local/bin/freehand-autoupdate`. Rerun the command above to pick up changes to it.

## Check it

```bash
systemctl --user list-timers freehand-autoupdate.timer   # cron: crontab -l
~/.local/bin/freehand-autoupdate                         # run now; output goes to the log
tail -20 ~/.local/state/freehand-autoupdate.log
```

## When the merge fails

The log says `MERGE FAILED` and upstream changes stop arriving. In a checkout:

```bash
git fetch origin
git switch claude-oauth && git pull
git merge origin/main      # resolve, then run the checks in AGENTS.md
git commit
git push origin claude-oauth
```

In the 0.2.0 merge the conflicts were in `session.py`, `ui.py` and `test_server.py`: keep both sides' imports, and
the fork's "No Anthropic API key" message that mentions `freehand login claude`.

## Limits

- A merge without conflicts is installed untested.
- To go back, run `uv tool install --force "git+https://github.com/frigiddesert/FreeHand@<commit>"`. This pins the
  version; rerun the setup command to resume updates.
- In WSL the job runs only while WSL is running.
- An upgrade can happen while Freehand is open. Restart a session that behaves oddly.
