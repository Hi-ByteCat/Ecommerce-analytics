"""Lightweight read-only SkillRegistry for the pure Agent Harness layer.

Skills provide structured analytical playbooks matched by task keywords and
injected into planning context without ever overriding ActorScope boundaries.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..contracts import ActorScope

PLAYBOOKS_DIR = Path(__file__).resolve().parent / 'playbooks'


@dataclass(frozen=True)
class SkillSpec:
    name: str
    title: str
    description: str
    keywords: tuple[str, ...]
    recommended_tools: tuple[str, ...]
    playbook_file: str
    admin_only: bool = False

    def load_content(self) -> str:
        path = PLAYBOOKS_DIR / self.playbook_file
        return path.read_text(encoding='utf-8').strip()


class SkillRegistry:
    """Keyword-matched registry of read-only analytical playbook skills."""

    def __init__(self, skills: list[SkillSpec]) -> None:
        self._skills: dict[str, SkillSpec] = {s.name: s for s in skills}

    @property
    def skill_names(self) -> tuple[str, ...]:
        return tuple(self._skills.keys())

    def get(self, name: str) -> SkillSpec | None:
        return self._skills.get(name)

    def match(
        self,
        question: str,
        actor: ActorScope,
        *,
        max_skills: int = 2,
    ) -> list[SkillSpec]:
        text = (question or '').lower()
        scored: list[tuple[int, int, SkillSpec]] = []
        for idx, skill in enumerate(self._skills.values()):
            if skill.admin_only and not actor.admin:
                continue
            hits = sum(1 for kw in skill.keywords if kw.lower() in text)
            if hits > 0:
                scored.append((hits, -idx, skill))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return [item[2] for item in scored[:max_skills]]

    def render_prompt_block(self, skills: list[SkillSpec]) -> str:
        if not skills:
            return ''
        sections = [
            '【已加载只读分析剧本 Skill】以下工作流仅为分析步骤指引，严禁覆盖服务端 ActorScope 权限边界或编造未查询的数据：'
        ]
        for skill in skills:
            sections.append(f'--- Skill: {skill.name} ({skill.title}) ---\n{skill.load_content()}')
        return '\n\n'.join(sections)


def build_default_skill_registry() -> SkillRegistry:
    return SkillRegistry([
        SkillSpec(
            name='channel_attribution',
            title='渠道与地区贡献归因',
            description='对比周期波动并按渠道/地区拆解贡献来源的标准归因剧本。',
            keywords=('渠道', '贡献', '归因', '下降', '上升', '环比', '波动', '结构', '占比', '异动', '拆解'),
            recommended_tools=('query_metric', 'breakdown_metric', 'get_overview'),
            playbook_file='channel_attribution.md',
            admin_only=False,
        ),
        SkillSpec(
            name='refund_spike_diagnosis',
            title='退款激增与跨月诊断',
            description='定位退款升高来源地区/渠道并排查跨月退款的标准诊断剧本。',
            keywords=('退款', '售后', '跨月', '退货', '飙升', '激增', '升高'),
            recommended_tools=('query_metric', 'breakdown_metric', 'get_overview'),
            playbook_file='refund_spike_diagnosis.md',
            admin_only=False,
        ),
        SkillSpec(
            name='reconciliation_audit',
            title='退款对账差额审计',
            description='管理员拉取对账报告并按异常类型分类定位差异订单的标准审计剧本。',
            keywords=('对账', '账单', '差额', '差异', '多记', '漏单', '平账', '核对'),
            recommended_tools=('list_reconciliations', 'get_reconciliation_detail'),
            playbook_file='reconciliation_audit.md',
            admin_only=True,
        ),
    ])
