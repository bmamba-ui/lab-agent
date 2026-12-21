"""第十阶段：生产级可复用 Skills 注册中心与渐进式按需加载引擎。

安全与工程约束：
1. 仅从固定内置目录加载随代码发布的 `*/SKILL.md`，严格校验路径越界与目录名一致性，不执行任何动态脚本。
2. 强类型 YAML Frontmatter（name / description / role / task_types / triggers / tools / priority）。
3. 严格遵守 RBAC：`role == "admin"` 的技能对普通学生用户完全不可见、不可触发。
4. 按当前用户意图 + 统一 TaskContext 渐进式按需加载（最多加载 max_skills 个），并执行总字符预算控制。
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.ai.task_context import TaskContext

DEFAULT_SKILLS_ROOT = Path(__file__).resolve().parent / "catalog"


class SkillMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=64)
    description: str = Field(min_length=1, max_length=512)
    role: Literal["any", "admin"] = "any"
    task_types: list[str] = Field(default_factory=list)
    triggers: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    priority: int = Field(default=50, ge=1, le=100)


@dataclass(frozen=True)
class LoadedSkill:
    metadata: SkillMetadata
    instructions: str
    path: Path


def _parse_skill_file(path: Path) -> tuple[SkillMetadata, str]:
    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError(f"技能文件缺少 YAML 头: {path}")
    frontmatter_lines: list[str] = []
    body_start = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            body_start = idx + 1
            break
        frontmatter_lines.append(lines[idx])
    if body_start < 0:
        raise ValueError(f"技能文件 YAML 头未闭合: {path}")
    parsed = yaml.safe_load("".join(frontmatter_lines))
    if not isinstance(parsed, dict):
        raise ValueError(f"技能文件 YAML 头格式非法: {path}")
    meta = SkillMetadata.model_validate(parsed)
    body = "".join(lines[body_start:]).strip()
    if not body:
        raise ValueError(f"技能正文为空: {path}")
    return meta, body


class SkillRegistry:
    """只读内存技能注册表：启动时校验并缓存所有合规 SKILL.md。"""

    def __init__(self, root: Path | None = None):
        self.root = (root or DEFAULT_SKILLS_ROOT).resolve(strict=True)
        self._skills: dict[str, LoadedSkill] = {}
        self._load_all()

    def _load_all(self) -> None:
        for path in sorted(self.root.glob("*/SKILL.md")):
            folder = path.parent.resolve(strict=True)
            if folder.parent != self.root:
                raise ValueError(f"技能目录越界: {folder}")
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(folder) or not resolved.is_file():
                raise ValueError(f"技能文件路径越界: {path}")
            meta, body = _parse_skill_file(resolved)
            if meta.name != folder.name:
                raise ValueError(f"技能目录名 {folder.name!r} 与 frontmatter name {meta.name!r} 不一致")
            if meta.name in self._skills:
                raise ValueError(f"重复注册技能: {meta.name}")
            self._skills[meta.name] = LoadedSkill(metadata=meta, instructions=body, path=resolved)

    def list_skills(self, user_role: str = "student") -> list[LoadedSkill]:
        is_admin = user_role == "admin"
        return sorted(
            (s for s in self._skills.values() if is_admin or s.metadata.role != "admin"),
            key=lambda s: (-s.metadata.priority, s.metadata.name),
        )

    def get(self, name: str, *, user_role: str = "student") -> LoadedSkill | None:
        skill = self._skills.get(name)
        if skill is None:
            return None
        if skill.metadata.role == "admin" and user_role != "admin":
            return None
        return skill

    def catalog_summary(self, user_role: str = "student") -> str:
        items = self.list_skills(user_role=user_role)
        if not items:
            return ""
        return "\n".join(f"- {s.metadata.name}: {s.metadata.description}" for s in items)

    def select_skills(
        self,
        *,
        user_query: str,
        task_context: TaskContext | dict[str, Any] | None = None,
        user_role: str = "student",
        has_attachments: bool = False,
        max_skills: int = 2,
    ) -> list[LoadedSkill]:
        """根据当前用户输入与统一任务状态，确定性挑选最相关的 0~max_skills 个专业技能。"""
        query = (user_query or "").strip()
        query_lower = query.casefold()
        ctx: TaskContext | None = None
        if isinstance(task_context, TaskContext):
            ctx = task_context
        elif isinstance(task_context, dict) and task_context:
            try:
                ctx = TaskContext.model_validate(task_context)
            except Exception:
                ctx = None

        scored: list[tuple[int, int, str, LoadedSkill]] = []
        for skill in self.list_skills(user_role=user_role):
            meta = skill.metadata
            score = 0

            # 1. 强信号：当前进行中任务类型直接命中
            if ctx is not None and ctx.stage not in ("idle", "completed", "cancelled"):
                if ctx.task_type in meta.task_types:
                    score += 40
                if ctx.recovery is not None and meta.name == "conflict-recovery":
                    score += 55
                if ctx.source_reservation is not None and meta.name == "reservation-rescheduling":
                    score += 50

            # 2. 用户本轮文本关键词 / 正则触发词命中
            trigger_hits = 0
            for pattern in meta.triggers:
                if not pattern:
                    continue
                if pattern.startswith("re:"):
                    if re.search(pattern[3:], query, flags=re.IGNORECASE):
                        trigger_hits += 1
                elif pattern.casefold() in query_lower:
                    trigger_hits += 1
            if trigger_hits:
                score += 20 + min(trigger_hits, 4) * 10

            # 3. 多模态附件辅助信号
            if has_attachments:
                if meta.name == "equipment-disruption" and re.search(
                    r"报错|故障|异常|维修|坏|错误|error|fail|协调|换机", query, flags=re.IGNORECASE
                ):
                    score += 20
                elif meta.name == "reservation-planning" and re.search(
                    r"排期|预约|安排|实验室|找|课表|计划", query, flags=re.IGNORECASE
                ):
                    score += 18

            if score > 0:
                scored.append((score, meta.priority, meta.name, skill))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [item[3] for item in scored[: max(0, max_skills)]]

    def render_skill_context(
        self,
        selected: list[LoadedSkill],
        *,
        max_chars: int = 2400,
    ) -> str:
        """将已激活技能的正文按字符预算紧凑拼装进本轮系统提示词。"""
        if not selected:
            return ""
        blocks: list[str] = ["\n\n【本轮按需激活的专业技能规范（Progressive Skills）】"]
        used = len(blocks[0])
        for skill in selected:
            header = f"\n### Skill: {skill.metadata.name}\n"
            body = skill.instructions.strip()
            remaining = max_chars - used - len(header)
            if remaining <= 80:
                break
            if len(body) > remaining:
                body = body[: remaining - 12].rstrip() + "\n...(已截断)"
            block = header + body
            blocks.append(block)
            used += len(block)
        return "".join(blocks) + "\n"


@lru_cache(maxsize=1)
def get_skill_registry() -> SkillRegistry:
    return SkillRegistry(DEFAULT_SKILLS_ROOT)
