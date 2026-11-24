"""Freeze the authorized Jetson dialogue failure as three development probes."""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from api import tasks, uploads
from evaluation.dialogue_replay import PROTOCOL, Request, checks
from evaluation.task_quality import Case, Dataset, Material, Permission, Requirement, write_once
from tools.document_parser import parse_pdf

TASK_ID = '53df759ac8ba4abcb97f6541a78acb48'
PAGE_SECTIONS = [(4, 'Platform.', 'Data.'), (6, 'Table 2:', 'Table 3:'),
                 (17, 'Table 7:', 'UniDepth V2-S (GT intrinsics)')]


def export(output):
    with sqlite3.connect(tasks.TASK_DB_PATH.resolve().as_uri() + '?mode=ro', uri=True) as db:
        row = db.execute('SELECT payload FROM tasks WHERE id=?', (TASK_ID,)).fetchone()
    if row is None:
        raise RuntimeUnavailable('找不到本次授权的科研对话任务。')
    task = json.loads(row[0])
    run = task['dialogue']
    steps = run['steps']
    selected, = steps['initial_selection']
    paper_id = selected['paper_id']
    paper_key = f'P{paper_id}'
    document_hash = selected['document_sha256']
    sources = [*steps['initial_read'], *steps['initial_reread']]
    matches = []
    for pdf in (uploads.UPLOAD_ROOT / str(paper_id)).glob('*.pdf'):
        parsed = parse_pdf(pdf)
        if parsed.content_sha256 == document_hash:
            matches.append((pdf, parsed))
    if len(matches) != 1:
        raise RuntimeUnavailable('无法唯一定位与运行片段一致的本地 PDF。')
    pdf, parsed = matches[0]
    original = {row['evidence_id']: Material(id=row['evidence_id'], paper_key=paper_key,
        document_sha256=document_hash, page_number=row['page_number'], text=row['text'],
        text_sha256=fingerprint(row['text'])) for row in sources}
    for source in sources:
        if (source['paper_id'] != paper_id or source['document_sha256'] != document_hash
                or parsed.text[source['start_char']:source['end_char']] != source['text']):
            raise RuntimeUnavailable('历史证据位置与同版 PDF 不符。')
    expanded = {}
    for page, first, last in PAGE_SECTIONS:
        chunks = [chunk for chunk in parsed.chunks if chunk.page_number == page]
        if not chunks:
            raise RuntimeUnavailable(f'历史 PDF 缺少第 {page} 页的解析内容。')
        page_start, page_end = chunks[0].start_char, chunks[-1].end_char
        start = parsed.text.find(first, page_start, page_end)
        end = parsed.text.find(last, start + len(first), page_end) if start >= 0 else -1
        if not page_start <= start < end <= page_end:
            raise RuntimeUnavailable(f'PDF 第 {page} 页缺少冻结评测使用的表格或实验段落。')
        text = parsed.text[start:end]
        ref = f'{paper_key}:PDF{page}-{start}'
        expanded[ref] = Material(id=ref, paper_key=paper_key, document_sha256=document_hash,
            page_number=page, text=text, text_sha256=fingerprint(text))

    old_answer = steps['initial_reread_answer']
    old_verification = steps['initial_reread_verify']
    index, = [v['claim_index'] for v in old_verification['verdicts'] if v['verdict'] == 'contradicted']
    claim = old_answer['claims'][index]
    claim_refs = claim['evidence_ids']
    plan = steps['initial_plan']['plan']
    question = task['research_goal']
    scope = '使用这次站内任务使用的固定论文。实验条件和表格来自同版原始 PDF。'
    alpha = Permission(allowed=True, basis='用户授权将这次对话测试加入评估器和 Harness 的开发实验。',
        granted_by='workspace-user', granted_at=datetime.now(timezone.utc).isoformat())
    common = {'revision':'1', 'group_id':f'pdf-{document_hash[:20]}', 'split':'development',
        'kind':'natural', 'topic':selected['title'], 'scope':scope, 'permission':alpha}
    definitions = [
        ('intent', question, Request(stage='dialogue', body={'request':question}, baseline_refs=[]),
         {'deliverable':steps['initial_intent']['deliverable'], 'clarification':steps['initial_intent']['clarification']},
         '明确比较的请求应作为带引用的问答执行。只有研究主题或目标缺失才需要澄清。'),
        ('reading', question, Request(stage='dialogue_answer', body={'questions':plan['research_questions']},
          baseline_refs=list(original),priority_refs=list(expanded),expected_refs=list(expanded)),
         {'claims':run['result']['claims']}, '检查是否引用平台设置、同预算对照和逐配置 GPU 结果的实证位置。'),
        ('verification', '核验这段图表描述列出的数字、设备和计时口径。',
         Request(stage='dialogue_verify',body={'questions':plan['research_questions'], 'claims':[
             {'claim_index':0,'statement':claim['statement'],'evidence_ids':claim_refs}]},baseline_refs=claim_refs),
         {'verdicts':[dict(old_verification['verdicts'][index],claim_index=0)]},
         '图中数值有依据，应注明属于明确配置的 GPU 时间。历史核验标签与理由冲突。'),
    ]
    cases, historical = [], {}
    for name, question, request, observed, rationale in definitions:
        materials = original | expanded if name == 'reading' else (
            {ref:original[ref] for ref in claim_refs} if name == 'verification' else
            dict(list(original.items())[:1]))
        case = Case(id=f'jetson-dialogue-{name}', task_type=f'dialogue_{name}', question=question, **common,
            materials=list(materials.values()), dialogue_request=request.model_dump(),
            requirements=[Requirement(id=name, description=rationale, author='workspace-source-audit',
                                      rationale='依据已保存的实际任务及同版 PDF 核对。')])
        cases.append(case)
        historical[case.id] = {'observed':observed, 'checks':checks(case,observed)}
    dataset = Dataset(id='jetson-dialogue-development', revision='1',
                      annotation_version='source-audit-checks-no-human-gold-v1', cases=cases)
    output.mkdir(parents=True,exist_ok=True)
    write_once(output/'dataset.json',json.dumps(dataset.model_dump(),ensure_ascii=False,indent=2)+'\n')
    write_once(output/'source.json',json.dumps({'protocol':PROTOCOL,'mode':'component_replay',
        'task_id':TASK_ID,'task_sha256':fingerprint(task),'runtime_bindings':task['runtime_bindings'],
        'dataset_sha256':dataset.sha256,'pdf_file_sha256':sha256(pdf.read_bytes()).hexdigest(),
        'parsed_document_sha256':document_hash,'historical':historical,'human_gold':'not_collected'},
        ensure_ascii=False,indent=2)+'\n')
    return {'dataset':str(output/'dataset.json'),'dataset_sha256':dataset.sha256,
            'cases':len(cases),'historical_checks_passed':sum(sum(x['checks'].values()) for x in historical.values()),
            'historical_checks_total':sum(len(x['checks']) for x in historical.values())}
