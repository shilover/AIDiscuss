"""讨论过程中所有结构化数据的定义。"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Stance = Literal["propose", "agree", "disagree", "conditional"]


class Claim(BaseModel):
    text: str
    evidence: list[str] = Field(default_factory=list)
    unverified: bool = False


class Speech(BaseModel):
    """通用发言：architect / implementer / tester 使用。"""

    role: str
    stance: Stance = "conditional"
    proposal: str = ""
    claims: list[Claim] = Field(default_factory=list)
    risks: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    confidence: float = 0.5
    request_context: list[str] = Field(default_factory=list)


class CounterExample(BaseModel):
    scenario: str
    failure: str
    evidence: list[str] = Field(default_factory=list)
    verdict: Literal["valid", "invalid", "unknown"] = "unknown"
    reason: str = ""
    by: str = ""  # 几个模型一起挑错时，记下是谁提的


class SkepticReport(BaseModel):
    role: str = "skeptic"
    counterexamples: list[CounterExample] = Field(default_factory=list)


class HostReport(BaseModel):
    converged: bool = False
    unresolved: list[str] = Field(default_factory=list)
    summary: str = ""


class Decision(BaseModel):
    issue: str
    decision: str
    reason: str
    overruled: str = ""


class CounterExampleVerdict(BaseModel):
    id: str = ""          # 对应发言里的反例编号（CE-1/CE-2），用于稳定对齐
    scenario: str = ""
    verdict: Literal["valid", "invalid", "unknown"] = "unknown"
    reason: str = ""


class Judgment(BaseModel):
    decisions: list[Decision] = Field(default_factory=list)
    final_approach: str = ""
    biggest_weakness: str = ""
    reservations: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    adopted_from: list[str] = Field(default_factory=list)
    counterexample_verdicts: list[CounterExampleVerdict] = Field(default_factory=list)

class FileSelection(BaseModel):
    """scout 阶段的产物：模型从文件列表里挑出的相关文件。"""

    files: list[str] = Field(default_factory=list)
    reason: str = ""


# ---------------------------------------------------------------- 执行阶段


class Task(BaseModel):
    """一个可以独立实现、独立验收的任务。文件路径相对 --repo。"""

    id: str
    title: str = ""
    goal: str = ""
    files: list[str] = Field(default_factory=list)       # 允许修改或删除
    new_files: list[str] = Field(default_factory=list)   # 允许新建
    depends_on: list[str] = Field(default_factory=list)
    acceptance: list[str] = Field(default_factory=list)
    counterexamples: list[str] = Field(default_factory=list)
    assignee: str = ""  # 空 = 本机；"笔记本/codex" = 对方回传改好的文件；"笔记本/工位名" = 对方在自己电脑上做


class SkippedCounterExample(BaseModel):
    id: str
    reason: str = ""


class TaskPlan(BaseModel):
    tasks: list[Task] = Field(default_factory=list)
    skipped_counterexamples: list[SkippedCounterExample] = Field(default_factory=list)


class ReviewIssue(BaseModel):
    text: str
    evidence: list[str] = Field(default_factory=list)
    severity: Literal["blocking", "minor"] = "blocking"


class CounterExampleCheck(BaseModel):
    id: str
    covered: bool = False
    reason: str = ""


class ReviewReport(BaseModel):
    verdict: Literal["pass", "changes"] = "changes"
    summary: str = ""
    issues: list[ReviewIssue] = Field(default_factory=list)
    counterexamples: list[CounterExampleCheck] = Field(default_factory=list)
