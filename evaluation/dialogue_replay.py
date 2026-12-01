"""Replay individual dialogue stages using their production prompt and output schema."""
import json
import re
from typing import Literal

from pydantic import Field, model_validator

from agent import dialogue_protocol as dialogue
from agent.runtime_snapshot import canonical
from evaluation.task_quality import Citation, Finding, InvalidEvaluation, Strict
from evaluation.harness_contracts import skill_guidance

PROTOCOL = 'research-dialogue-stages-v1'
Stage = Literal['dialogue', 'dialogue_answer', 'dialogue_verify']


class Request(Strict):
    stage: Stage
    body: dict
    baseline_refs: list[str] = Field(max_length=20)
    priority_refs: list[str] = Field(default_factory=list, max_length=20)
    expected_refs: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode='after')
    def valid(self):
        fields = {
            'dialogue': {'request'},
            'dialogue_answer': {'questions'},
            'dialogue_verify': {'questions', 'claims'},
        }
        if set(self.body) != fields[self.stage]:
            raise ValueError('对话回放的阶段输入字段不符。')
        if self.stage == 'dialogue':
            request = self.body['request']
            if not isinstance(request, str) or not request.strip() or len(request) > 6000:
                raise ValueError('对话回放缺少有效的研究需求。')
        else:
            questions = self.body['questions']
            if (not isinstance(questions, list) or not 1 <= len(questions) <= 6
                    or any(not isinstance(question, str) or not question.strip() or len(question) > 6000
                           for question in questions)):
                raise ValueError('对话回放的研究问题格式无效。')
        for refs in (self.baseline_refs, self.priority_refs, self.expected_refs):
            if len(refs) != len(set(refs)):
                raise ValueError('对话回放证据编号重复。')
        if self.stage != 'dialogue_answer' and (self.priority_refs or self.expected_refs):
            raise ValueError('仅回答阶段可以调整阅读材料。')
        if self.stage == 'dialogue_answer' and not self.baseline_refs:
            raise ValueError('回答阶段缺少原运行已读材料。')
        if self.stage == 'dialogue_verify':
            claims = self.body['claims']
            if not isinstance(claims, list) or len(claims) != 1:
                raise ValueError('核验阶段需要一条待核对结论。')
            claim = claims[0]
            if (not isinstance(claim, dict) or set(claim) != {'claim_index', 'statement', 'evidence_ids'}
                    or type(claim['claim_index']) is not int or claim['claim_index'] != 0):
                raise ValueError('核验阶段的结论编号或格式无效。')
            value = dialogue.Claim.model_validate({key:claim[key] for key in ('statement', 'evidence_ids')})
            if (not value.statement.strip() or len(set(value.evidence_ids)) != len(value.evidence_ids)
                    or set(value.evidence_ids) - set(self.baseline_refs)):
                raise ValueError('核验阶段的结论与冻结材料不符。')
        return self


def check_case(case):
    request = Request.model_validate(case.dialogue_request)
    evidence = {m.id: m for m in case.materials}
    offered = set(request.baseline_refs + request.priority_refs)
    if offered - evidence.keys() or set(request.expected_refs) - offered:
        raise ValueError('对话回放缺少固定原文。')
    for ref in offered:
        paper = evidence[ref].paper_key
        if not re.fullmatch(r'P[1-9][0-9]{0,9}', paper) or not ref.startswith(paper + ':'):
            raise ValueError('对话回放的原文编号与论文归属不符。')
    return request


def prompt_for_strategy(prompt, strategy):
    guidance = skill_guidance(strategy.skills)
    if strategy.instructions:
        guidance += '\n' + strategy.instructions
    if guidance.strip():
        prompt += '\n离线候选通用指令：\n' + guidance
    return prompt


def request_for(case, strategy):
    request = check_case(case)
    prompt, schema = dialogue.CONTRACTS[request.stage]
    prompt = prompt_for_strategy(prompt, strategy)
    material = {m.id: m for m in case.materials}

    def source(ref):
        row = material[ref]
        return {'evidence_id': row.id, 'paper_id': int(row.paper_key[1:]),
                'paper_title': row.paper_title or case.topic, 'text': row.text, 'page_number': row.page_number}

    refs = request.baseline_refs
    if request.stage == 'dialogue_answer' and strategy.profile == 'conditions_first':
        # Same fragment count and total input character limit for both versions.
        refs = list(dict.fromkeys([*request.priority_refs, *refs]))[:len(refs)]
    body = dict(request.body)
    if request.stage == 'dialogue_answer':
        body['evidence'] = [source(ref) for ref in refs]
    if request.stage == 'dialogue_verify':
        body['claims'] = [{'claim_index': row['claim_index'], 'statement': row['statement'],
                           'evidence': [source(ref) for ref in row['evidence_ids']]}
                          for row in request.body['claims']]
    if len(canonical(body)) > strategy.max_input_chars:
        raise InvalidEvaluation('对话回放输入超预算。')
    return prompt, body, schema, refs


def materialize(case, response, refs):
    stage = case.dialogue_request['stage']
    value = dialogue.CONTRACTS[stage][1].model_validate(response).model_dump()
    if stage == 'dialogue_verify':
        expected = list(range(len(case.dialogue_request['body']['claims'])))
        if sorted(item['claim_index'] for item in value['verdicts']) != expected:
            raise InvalidEvaluation('核验结果未覆盖固定结论。')
    evidence = {m.id: m.text for m in case.materials if m.id in refs}
    findings = []
    for claim in value.get('claims', []):
        ids = claim['evidence_ids']
        if not claim['statement'].strip() or len(set(ids)) != len(ids) or set(ids) - evidence.keys():
            raise InvalidEvaluation('对话回答引用超出本次可读证据。')
        findings.append(Finding(statement=claim['statement'], citations=[
            Citation(material_id=ref, quote=evidence[ref], start_char=0, end_char=len(evidence[ref]))
            for ref in ids]))
    return json.dumps(value, ensure_ascii=False), findings


def checks(case, response):
    """Private frozen checks. Citation coverage does not establish semantic support."""
    request = Request.model_validate(case.dialogue_request)
    value = response or {}
    if request.stage == 'dialogue':
        return {'answer_intent': value.get('deliverable') == 'answer',
                'no_unneeded_clarification': bool(value) and value.get('clarification') is None}
    if request.stage == 'dialogue_verify':
        verdicts = value.get('verdicts', [])
        return {'observed_numbers_supported': len(verdicts) == 1
                and verdicts[0]['claim_index'] == 0 and verdicts[0]['verdict'] == 'supported'}
    cited = {ref for claim in value.get('claims', []) for ref in claim['evidence_ids']}
    return {f'cites_{ref}': ref in cited for ref in request.expected_refs}


def score_answer(case, answer):
    stage = case.dialogue_request['stage']
    try:
        parsed = dialogue.CONTRACTS[stage][1].model_validate_json(answer).model_dump()
    except ValueError:
        parsed = None
    return checks(case, parsed)
