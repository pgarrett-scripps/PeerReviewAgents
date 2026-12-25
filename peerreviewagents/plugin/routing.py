"""Which program runs which agent: Claude Code, unless its model is OpenAI's.

This is the runner a review uses when the caller brings none. It runs nothing
itself. A plan with no OpenAI model in it never looks for Codex, so a machine
without one runs exactly as it always did.
"""

from __future__ import annotations

from . import models as model_plan
from .claude_code import ClaudeCodeRunner
from .codex import CodexRunner
from .runner import Runner


class RoutingRunner(Runner):
    """Hands each task to the runner that can run its model, and to no other."""

    remote = True

    def __init__(self, claude=None, codex=None):
        self.claude = claude or ClaudeCodeRunner()
        self.codex = codex or CodexRunner()
        #: Whether the plan this runner was asked about needs Codex at all.
        self.uses_codex = False

    def run(self, task):
        return (self.codex if model_plan.is_openai(task.model) else self.claude).run(task)

    def unavailable(self, models):
        """Both programs' answers, each about its own models.

        Asked with no models it is only about Claude Code, which every run
        needs: the reader, the specialists and the editor run nowhere else.
        """
        theirs = {slot: model for slot, model in models.items() if model_plan.is_openai(model)}
        ours = {slot: model for slot, model in models.items() if slot not in theirs}
        problems = self.claude.unavailable(ours)
        if theirs:
            self.uses_codex = True
            problems = problems + self.codex.unavailable(theirs)
        return problems

    def programs(self):
        return {**self.claude.programs(), **(self.codex.programs() if self.uses_codex else {})}

    def describe(self):
        return self.claude.describe() + (f'; {self.codex.describe()}' if self.uses_codex else '')
