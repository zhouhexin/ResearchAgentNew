"""Persist personal memory from member-authored messages without affecting research results."""
import json
import logging
import re

from fastapi import HTTPException
from pydantic import ValidationError

from agent import personal_memory as policy
from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from api import lab_memory, runtime_bindings, tasks
from evaluation.evolution_agent import parse_response

logger = logging.getLogger(__name__)


def user_messages(task):
    return {index:item['text'] for index, item in enumerate(task['dialogue']['messages'])
            if item['role'] == 'user' and not item.get('approval')}


def remember_explicit(task):
    notes, withheld = [], 0
    for index, message in user_messages(task).items():
        for position, passage in enumerate(policy.explicit_passages(message)):
            if not lab_memory.capture_safe(passage):
                withheld += 1
                continue
            limit = policy.NOTE_CHARACTERS
            for start in range(0, len(passage), limit):
                content = passage[start:start + limit].strip()
                if content:
                    notes.append(((index, position, start), lab_memory.Note(
                        kind='preference', title=f'重点 · {content[:74]}', content=content)))
    if not notes and not withheld:
        return
    task_id = task['id']
    try:
        saved = lab_memory.save_dialogue_notes(task_id, notes, explicit=True, compare=True)
        pending = [item['id'] for item in lab_memory.dialogue_notes(saved) if item['status'] == 'pending']
        state = {'ids':saved, 'withheld':withheld, 'failed':False, 'pending_ids':pending,
                 'comparison_authorized':bool(task.get('memory_consent', {}).get('compare_explicit'))}
    except Exception as exc:
        logger.warning('对话重点记忆写入失败 task=%s error_type=%s', task_id, type(exc).__name__)
        state = {'ids':task.get('explicit_memory_write', {}).get('ids', []), 'withheld':withheld, 'failed':True}
    tasks.update_task(task_id, explicit_memory_write=state)


def invoke(task, operation, schema, payload):
    bundle = task['runtime_bindings']
    binding = runtime_bindings.restore(bundle, operation)
    method = binding.settings['method']
    with binding.llm() as llm:
        lab_memory.check_consent(task.get('memory_consent'))
        response = llm.with_structured_output(schema, method=method, strict=True if method == 'json_schema' else None,
            include_raw=True).invoke([('system', binding.version.contract(operation)['prompt']),
                ('human', json.dumps(payload, ensure_ascii=False))])
    return parse_response(response, schema), binding


def automatic_candidates(task, state):
    bundle = task.get('runtime_bindings', {})
    status = task['dialogue']['status']
    used_intent = any(call['operation'] in {'dialogue', 'dialogue_memory_intent'} and call['status'] == 'completed'
                      for call in task['model_requests'])
    if (task['dialogue'].get('result') or {}).get('memory_lookup'):
        return
    if policy.OPERATION not in bundle or (status not in {'waiting', 'succeeded', 'partial'} and not used_intent):
        return
    messages = user_messages(task)
    candidates = {}
    for index, message in messages.items():
        if index <= state.get('through', -1) or policy.NO_MEMORY.search(message) or not lab_memory.capture_safe(message):
            continue
        remainder = policy.persistent_text(message)
        for passage in policy.explicit_passages(message):
            remainder = remainder.replace(passage, '\n')
        if remainder.strip(' ：:，,。；!?！？*\n\t'):
            candidates[index] = remainder
    if not candidates:
        return []
    state.update(through=max(candidates), status='running')
    tasks.update_task(task['id'], automatic_memory_write=state)
    model, binding = invoke(task, policy.OPERATION, policy.MemorySelections,
        {'messages':[{'message_index':index, 'text':message} for index, message in candidates.items()]})
    state.update(runtime_snapshot_id=binding.runtime.id, agent_version_id=binding.version.id)
    notes = []
    for selection in model.selections:
        quote = selection.quote.strip()
        index = selection.message_index
        if (not quote or quote not in candidates.get(index, '') or quote not in messages.get(index, '')
                or not all(lab_memory.capture_safe(text) for text in (quote, selection.title, *selection.topics))):
            continue
        try:
            note = lab_memory.Note(kind=selection.kind, title=selection.title,
                                   content=quote, topics=selection.topics)
        except ValidationError:
            continue
        brief = selection.brief.strip()
        if policy.grounded_brief(quote, brief) and lab_memory.capture_safe(brief):
            note._brief = brief
        notes.append((index, note))
    return sorted(notes, key=lambda item: (item[0], messages[item[0]].index(item[1].content)))


def memory_matches(task, candidates, active):
    # Compare a bounded set of relevant recent notes before changing any long-term state.
    def words(value):
        parts = re.findall(r'[a-z0-9]+|[\u4e00-\u9fff]+', value.casefold())
        return {term for part in parts for term in ([part] if part.isascii()
                  else [part[i:i+2] for i in range(len(part)-1)])}
    terms = set.union(*(words(note.content) for _, _, note in candidates))
    prior = sorted((item for item in active if lab_memory.capture_safe(item['note']['content'])),
                   key=lambda item:len(terms & words(item['note']['content'])), reverse=True)[:24]
    if not prior and not any(pending_id is None for _, pending_id, _ in candidates[1:]):
        return {}, prior, {}
    model, binding = invoke(task, policy.COMPARE_OPERATION, policy.MemoryMatches, {
        'candidates':[{'candidate_index':i, 'text':note.content, 'kind':note.kind, 'explicit':bool(pending_id)}
                      for i, (_, pending_id, note) in enumerate(candidates)],
        'memories':[{'memory_index':i, 'text':item['note']['content'], 'kind':item['note']['kind'],
                     'expires_at':item['note']['expires_at']} for i, item in enumerate(prior)],
    })
    matches = {}
    for match in model.matches:
        i, j = match.candidate_index, match.reference_index
        existing = match.reference_type == 'memory'
        if i >= len(candidates) or j >= (len(prior) if existing else i):
            raise RuntimeUnavailable('记忆比对返回了不在本次范围内的编号。')
        _, pending_id, note = candidates[i]
        reference = prior[j]['note'] if existing else candidates[j][2].model_dump(mode='json')
        if match.relation == 'conflict':
            if not existing or note.content == reference['content']:
                continue
        elif pending_id:
            continue
        elif match.relation == 'duplicate':
            if reference['expires_at']:
                continue
        elif note.kind != 'progress' or reference['kind'] != 'progress':
            continue
        matches.setdefault(i, []).append(match)
    return matches, prior, {'runtime_snapshot_id':binding.runtime.id, 'agent_version_id':binding.version.id}


def plan_ordinary_notes(candidates, matches, prior, conflicts):
    """Select current progress while retaining the original quotes as immutable revisions."""
    planned, candidate_targets = {}, {}
    for i, (source, pending_id, note) in enumerate(candidates):
        if pending_id or i in conflicts:
            continue
        relations = matches.get(i, ())
        if any(match.relation in {'duplicate', 'outdated_progress'} for match in relations):
            continue
        targets = set()
        for match in relations:
            if match.relation != 'progress_update':
                continue
            if match.reference_type == 'candidate':
                if match.reference_index in candidate_targets:
                    targets.add(candidate_targets[match.reference_index])
            else:
                identifier = prior[match.reference_index]['id']
                if identifier.startswith(policy.AUTOMATIC_PREFIX):
                    targets.add(identifier)
        # A later candidate may replace a planned update only if it advances that candidate too.
        target = i
        if len(targets) == 1:
            choice = next(iter(targets))
            if choice not in planned or any(
                    match.relation == 'progress_update' and match.reference_type == 'candidate'
                    and planned[choice][0] == match.reference_index for match in relations):
                target = choice
        planned[target] = (i, source, note)
        candidate_targets[i] = target
    inserts = [(source, note) for target, (_, source, note) in planned.items() if isinstance(target, int)]
    updates = {target:(source, note) for target, (_, source, note) in planned.items() if isinstance(target, str)}
    return inserts, updates


def remember_automatically(task):
    consent = task.get('memory_consent') or {}
    if (policy.COMPARE_OPERATION not in task.get('runtime_bindings', {})
            or not any(consent.get(key) for key in ('automatic_capture', 'compare_explicit'))):
        return
    task_id = task['id']
    prior_state = dict(task.get('automatic_memory_write', {}))
    state = {**prior_state, 'ids': prior_state.get('ids', [])}
    pending_ids = (task.get('explicit_memory_write', {}).get('pending_ids', [])
                   if consent.get('compare_explicit') else [])
    conflicts = task.get('memory_conflicts', {})
    compared_ids = {item['pending_id'] for item in conflicts.values() if item['pending_id']}
    try:
        lab_memory.check_consent(consent)
        automatic = (automatic_candidates(task, state) or []) if consent.get('automatic_capture') else []
    except Exception as exc:
        logger.warning('对话自动记忆提取未完成 task=%s error_type=%s', task_id, type(exc).__name__)
        state['status'] = 'failed'
        tasks.update_task(task_id, automatic_memory_write=state)
        automatic = []
    if not automatic and not (set(pending_ids) - compared_ids):
        if state.get('status') == 'running':
            tasks.update_task(task_id, automatic_memory_write={**state,'status':'completed'})
        return
    try:
        entries = lab_memory.dialogue_notes(pending_ids)
        active = [item for item in entries if item['status'] == 'active']
        candidates = [(None, item['id'], lab_memory.Note.model_validate(item['note'])) for item in entries
                      if item['status'] == 'pending' and item['id'] not in compared_ids]
        candidates.extend((index, None, note) for index, note in automatic)
        if not candidates:
            return
        matches, prior, fixed = memory_matches(task, candidates, active)
        conflicts = {}
        for i, relations in matches.items():
            for match in relations:
                if match.relation == 'conflict':
                    reference = prior[match.reference_index]
                    conflicts.setdefault(i, {})[reference['id']] = reference
        created = {}
        activate = []
        for i, (source, pending_id, note) in enumerate(candidates):
            if conflict := conflicts.get(i):
                references = [{**{key:item[key] for key in ('id','revision','sha256')},
                               'text':item['note']['content']} for item in conflict.values()]
                note_payload = note.model_dump(mode='json')
                identifier = fingerprint([task_id, pending_id, source, note_payload, references])[:32]
                created[identifier] = {'id':identifier, 'note':note_payload, 'pending_id':pending_id,
                                       'prior':references, 'comparison':fixed}
            elif pending_id:
                activate.append(pending_id)
        acceptable, updates = plan_ordinary_notes(candidates, matches, prior, conflicts)
        lab_memory.check_consent(consent)
        saved = lab_memory.save_dialogue_notes(task_id, acceptable, explicit=False,
            expected_active=[(item['id'], item['revision'], item['sha256']) for item in active], activate=activate,
            progress_updates=updates, consent=consent)
        if created:
            append_conflicts(task_id, created)
        if activate:
            explicit_state = tasks.get_task(task_id).get('explicit_memory_write', {})
            tasks.update_task(task_id, explicit_memory_write={**explicit_state,
                'pending_ids':[identifier for identifier in explicit_state.get('pending_ids', []) if identifier not in activate]})
        if state.get('status') == 'running':
            state.update(status='completed', ids=list(dict.fromkeys([*state['ids'], *saved])))
            if fixed:
                state['comparison'] = fixed
            tasks.update_task(task_id, automatic_memory_write=state)
    except Exception as exc:
        logger.warning('对话记忆冲突检查未完成 task=%s error_type=%s', task_id, type(exc).__name__)
        if state.get('status') == 'running':
            tasks.update_task(task_id, automatic_memory_write={**state,'status':'failed'})


def append_conflicts(task_id, proposals):
    with tasks.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        task = json.loads(db.execute('SELECT payload FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
        current = task.setdefault('memory_conflicts', {})
        for key, proposal in proposals.items():
            current.setdefault(key, proposal)
        db.execute('UPDATE tasks SET payload=? WHERE id=?', (json.dumps(task, ensure_ascii=False), task_id))


QUESTION = '这条信息和你的长期记忆冲突了。要更新长期记忆，还是仅在本次对话生效？'


def describe_conflicts(task):
    return [{'id':item['id'], 'question':QUESTION, 'incoming':item['note']['content'],
             'previous':[ref['text'] for ref in item['prior']], 'decision':item.get('decision')}
            for item in task.get('memory_conflicts', {}).values()]


def reply(task_id, prompt_id, *, update):
    with tasks.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        task = json.loads(db.execute('SELECT payload FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
        proposal = task.get('memory_conflicts', {}).get(prompt_id)
        if not proposal or proposal.get('decision'):
            raise HTTPException(409, detail='这条记忆确认已经处理或不存在，请刷新对话。')
        lab_memory.resolve_dialogue_conflict(task_id, proposal, update=update)
        proposal['decision'] = 'update' if update else 'this_dialogue'
        if proposal['pending_id'] and task.get('explicit_memory_write'):
            state = task['explicit_memory_write']
            state['pending_ids'] = [item for item in state.get('pending_ids', []) if item != proposal['pending_id']]
            if not update:
                state['ids'] = [item for item in state['ids'] if item != proposal['pending_id']]
        db.execute('UPDATE tasks SET payload=? WHERE id=?', (json.dumps(task, ensure_ascii=False), task_id))
