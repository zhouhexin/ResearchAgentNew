"""Explicit member consent and authenticated review of laboratory releases."""
from fastapi import APIRouter, HTTPException
from pydantic import Field
from sqlalchemy import select

from agent.runtime_snapshot import RuntimeUnavailable
from api import tasks
from evaluation import lab_contributions, lab_release
from evaluation.task_quality import Strict
from storage import lab

router = APIRouter(prefix='/api/v1/lab-evaluation', tags=['实验室评测授权'])


def actor():
    if not lab.enabled():
        raise HTTPException(404, detail='实验室模式下可用。')
    return lab.actor()


def unavailable(exc):
    return HTTPException(409, detail={'code':'LAB_EVALUATION_BLOCKED', 'message':str(exc)})


class Grant(Strict):
    task_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    confirmed: bool


@router.get('/contributions')
def list_own():
    member = actor()
    with lab.transaction() as db:
        rows = db.scalars(select(lab.EvaluationContribution).where(lab.EvaluationContribution.owner_id == member.id)
                          .order_by(lab.EvaluationContribution.created_at.desc()))
        return {'items':[lab_contributions.project(row) for row in rows]}


@router.post('/contributions', status_code=201)
def permit(body:Grant):
    member = actor()
    if not body.confirmed:
        raise HTTPException(422, detail='请先确认愿意贡献这个任务的研究问题和来源材料。')
    try:
        return lab_contributions.grant(tasks.get_task(body.task_id), member)
    except RuntimeUnavailable as exc:
        raise unavailable(exc) from None
    except ValueError:
        raise HTTPException(422, detail='评测材料包含敏感配置或无效输入。') from None


@router.post('/contributions/{identifier}/revoke')
def withdraw(identifier:str):
    result = lab_contributions.revoke(identifier, actor())
    if not result:
        raise HTTPException(404, detail='找不到本人的该条评测授权。')
    return result


@router.get('/release')
def channel():
    return lab_release.status(actor())


@router.get('/release/decisions/{identifier}')
def decision(identifier:str):
    from storage.research_experiments import lab_artifact
    member = actor()
    try:
        with lab.transaction() as db:
            lab_release.admin(db,member)
            value = lab_artifact(db,identifier,'lab_gate_decision')
            return {key:value[key] for key in ('eligible','reasons','candidate_binding_id','policy_sha256','metrics')}
    except RuntimeUnavailable as exc:
        raise unavailable(exc) from None


@router.post('/release/publish')
def publish(body:lab_release.Approval):
    try:
        return lab_release.publish(actor(), body)
    except RuntimeUnavailable as exc:
        raise unavailable(exc) from None


@router.post('/release/rollback')
def rollback(body:lab_release.Rollback):
    try:
        return lab_release.rollback(actor(), body)
    except RuntimeUnavailable as exc:
        raise unavailable(exc) from None
