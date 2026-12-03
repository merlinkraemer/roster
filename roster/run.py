"""Orchestrator for `roster run` - prepares execution and monitors progress."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .config import get_roster_dir
from .models import Agent, Assignment, SplitPlan
from .prompts import write_prompts


class RunError(Exception):
    """Raised when run preparation fails."""

    pass


def _slugify(text: str) -> str:
    """Convert text to a filesystem-safe slug."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    return text[:60]


def prepare_run(
    repo: Path,
    plan_path: Path,
    roster: list[Agent],
    assignments: list[Assignment],
) -> dict:
    """
    Finalize a parallel agent run: save plan, write prompts.

    Args:
        repo: Path to the git repository (contains .roster/ dir)
        plan_path: Path to the plan file or directory
        roster: Confirmed agent roster
        assignments: Confirmed work assignments

    Returns:
        dict with keys:
            - "plan": SplitPlan
            - "prompts": dict[str, str]
            - "prompts_dir": Path to .roster/prompts/
            - "coordination_path": Path to .roster/COORDINATION.md
    """
    roster_dir = get_roster_dir(repo)

    plan = SplitPlan(source=str(plan_path), assignments=assignments)
    _save_split_plan(plan, roster_dir)

    agent_prompts = write_prompts(plan, roster, repo)

    return {
        "plan": plan,
        "prompts": agent_prompts,
        "prompts_dir": roster_dir / "prompts",
        "coordination_path": roster_dir / "COORDINATION.md",
    }


def _save_split_plan(plan: SplitPlan, roster_dir: Path) -> None:
    """Save the split plan to .roster/split-plan.json."""
    roster_dir.mkdir(parents=True, exist_ok=True)
    path = roster_dir / "split-plan.json"
    data = {
        "source": plan.source,
        "assignments": [
            {"agent": a.agent, "work": a.work, "files": a.files}
            for a in plan.assignments
        ],
    }
    path.write_text(json.dumps(data, indent=2))


class Monitor:
    """
    Passive git monitor for parallel agent runs.

    Shows real-time file changes across the repo.
    Type 'done' to generate a cycle summary and exit.
    """

    REFRESH_INTERVAL = 30  # seconds between auto-polls

    def __init__(self, repo: Path, plan: SplitPlan):
        self.repo = repo
        self.plan = plan
        self.console = Console()

        # Flat git tracking
        self.commits: list[dict] = []
        self.changed_files: list[tuple[str, str]] = []  # (status, path)
        self.seen_commits: set[str] = set()

        # Capture initial git state
        self.baseline_commit = self._get_head_commit()

        self._running = True
        self._lock = threading.Lock()

    def start(self) -> None:
        """Main loop: auto-poll in background, accept commands from stdin."""
        self.console.print(
            "\n[dim]Monitoring repo changes. "
            "'done' to write cycle summary, 'q' to quit.[/dim]\n"
        )
        self._render()

        poll_thread = threading.Thread(target=self._auto_poll, daemon=True)
        poll_thread.start()

        while self._running:
            try:
                line = input("> ").strip()
            except (KeyboardInterrupt, EOFError):
                self._running = False
                break

            if not line:
                self._render()
            elif line.lower() in ("q", "quit", "exit"):
                self._running = False
                self.console.print("[dim]stopped.[/dim]")
            elif line.lower() == "done":
                path = self._write_cycle_summary()
                self.console.print(f"\n[green]cycle summary → {path}[/green]")
                self._running = False

    def _auto_poll(self) -> None:
        """Background thread: poll git every REFRESH_INTERVAL seconds."""
        while self._running:
            time.sleep(self.REFRESH_INTERVAL)
            if not self._running:
                break
            with self._lock:
                new_commits = self._poll_git()
                self._poll_files()
            if new_commits:
                self._display_new_commits(new_commits)
                self._render()

    def _render(self) -> None:
        """Print the status table showing changed files."""
        table = Table(show_header=True, header_style="bold", show_lines=False)
        table.add_column("Status", width=6)
        table.add_column("File")

        status_styles = {
            "A": "[green]A[/green]",
            "M": "[yellow]M[/yellow]",
            "D": "[red]D[/red]",
            "R": "[blue]R[/blue]",
        }

        for status, path in self.changed_files:
            styled = status_styles.get(status, status)
            table.add_row(styled, path)

        n_commits = len(self.commits)
        n_files = len(self.changed_files)
        title = f"[bold]Changes[/] ({n_commits} commits, {n_files} files)"

        self.console.print(Panel(table, title=title, border_style="blue"))

    def _write_cycle_summary(self) -> Path:
        """Write a cycle summary markdown file to .roster/."""
        roster_dir = get_roster_dir(self.repo)

        now = datetime.now()
        slug = self._derive_slug()
        filename = f"{now.strftime('%Y-%m-%d-%H%M')}-{slug}.md"
        path = roster_dir / filename

        lines = [
            f"# {slug.replace('-', ' ').title()}",
            "",
            f"Date: {now.strftime('%Y-%m-%d %H:%M')}",
            f"Baseline: `{self.baseline_commit[:7]}`",
            "",
        ]

        if self.commits:
            lines += ["## Commits", ""]
            for c in self.commits:
                dt = datetime.fromtimestamp(c["timestamp"]).strftime("%H:%M")
                lines.append(f"- `{c['hash']}` {dt} {c['message']}")
            lines.append("")

        if self.changed_files:
            lines += ["## Files", ""]
            for status, fpath in self.changed_files:
                lines.append(f"- `{status}` {fpath}")
            lines.append("")

        path.write_text("\n".join(lines))
        return path

    def _derive_slug(self) -> str:
        """Derive a filename slug from the plan context."""
        source = Path(self.plan.source)
        stem = source.stem
        if stem and stem.lower() not in ("plan", "split-plan", "roster"):
            return _slugify(stem)

        for assignment in self.plan.assignments:
            if assignment.work:
                return _slugify(" ".join(assignment.work[0].split()[:4]))

        return "cycle"

    def _get_head_commit(self) -> str:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        return result.stdout.strip()

    def _poll_git(self) -> list[dict]:
        """Check for new commits since baseline. Returns only unseen commits."""
        result = subprocess.run(
            [
                "git",
                "log",
                "--pretty=format:%H %at %s",
                f"{self.baseline_commit}..HEAD",
            ],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )

        if not result.stdout.strip():
            return []

        new_commits = []
        for line in result.stdout.strip().split("\n"):
            if not line:
                continue
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            commit_hash, timestamp_str, message = parts[0], parts[1], parts[2]

            if commit_hash in self.seen_commits:
                continue
            self.seen_commits.add(commit_hash)

            try:
                timestamp = float(timestamp_str)
            except ValueError:
                timestamp = time.time()

            commit_info = {
                "hash": commit_hash[:7],
                "message": message,
                "timestamp": timestamp,
            }
            new_commits.append(commit_info)

        self.commits.extend(new_commits)
        return new_commits

    def _poll_files(self) -> list[str]:
        """Check for changed files since baseline with status."""
        result = subprocess.run(
            ["git", "diff", "--name-status", self.baseline_commit],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )

        if not result.stdout.strip():
            return []

        files = []
        for line in result.stdout.strip().split("\n"):
            parts = line.split("\t", 1)
            if len(parts) == 2:
                files.append((parts[0].strip(), parts[1].strip()))
            elif len(parts) == 1 and parts[0]:
                files.append(("?", parts[0].strip()))

        self.changed_files = files
        return [f[1] for f in files]

    def _display_new_commits(self, commits: list[dict]) -> None:
        """Print new commits as they arrive."""
        for c in commits:
            self.console.print(f"[green]{c['hash']}[/green] {c['message']}")
