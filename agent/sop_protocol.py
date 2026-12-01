"""Declarative library-only research workflows."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.runtime_snapshot import fingerprint
from evaluation.harness_contracts import SKILLS

Workflow = Literal['close_read','compare','review','coverage']
Skill = Literal['evidence_grounding','experimental_conditions','numerical_comparison','conflicting_evidence']

STEPS = {
    'close_read':['plan','read','answer','verify'],
    'compare':['plan','read','compare','verify'],
    'review':['plan','read','compare','verify','coverage','synthesize'],
    'coverage':['plan','read','compare','verify','coverage'],
}


class Definition(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    title: str = Field(min_length=1,max_length=80)
    workflow: Workflow
    steps: list[str] = Field(min_length=4,max_length=6)
    skills: list[Skill] = Field(default_factory=list,max_length=4)
    max_calls: int = Field(default=60,ge=4,le=100)
    max_seconds: int = Field(default=1200,ge=30,le=1800)
    rereads: int = Field(default=1,ge=0,le=1)

    @model_validator(mode='after')
    def supported_path(self):
        if self.steps != STEPS[self.workflow] or len(set(self.skills)) != len(self.skills):
            raise ValueError('步骤必须使用选定模板的白名单顺序，技能不可重复。')
        if self.workflow in {'close_read','compare'} and self.max_calls < 5 and self.rereads:
            raise ValueError('启用补读时须预留重复核验预算。')
        return self


class SopRun(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern=r'^(?:builtin_(?:close_read|compare|review|coverage)|sop_[0-9a-f]{32})$')
    revision: int = Field(ge=1)
    paper_ids: list[int] = Field(min_length=1,max_length=5)
    preview: bool = False

    @model_validator(mode='after')
    def paper_range(self):
        if len(set(self.paper_ids)) != len(self.paper_ids) or not all(1 <= paper <= 2147483647 for paper in self.paper_ids):
            raise ValueError('请选择有效且不重复的文献库论文编号。')
        return self


TITLES = {'close_read':'单篇精读','compare':'跨论文比较','review':'领域综述','coverage':'研究问题覆盖检查'}
TEMPLATES = {f'builtin_{name}':Definition(title=title,workflow=name,steps=STEPS[name]).model_dump()
             for name,title in TITLES.items()}


def skills_snapshot(definition):
    return [{'id':key,**SKILLS[key],'sha256':fingerprint(SKILLS[key])} for key in definition['skills']]
