"""Import an explicitly assigned single-user workspace into one member's private history."""
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

from sqlalchemy import or_, select

from storage import lab
from storage import lab_operations as ops
from storage.coverage_reports import CoverageArtifact
from storage.db_models import DocumentChunkRecord, PaperDocumentRecord
from storage.research_provenance import InteractionRecord, PlanRevisionRecord, save_once


class LegacyEvidenceMismatch(ValueError):
    def __init__(self, issues):
        super().__init__('历史分析的证据预检未通过，请核对目标库的原文版本和片段编号。')
        self.diagnostic = {
            'code':'LEGACY_EVIDENCE_MISMATCH', 'message':str(self),
            'affected_analyses':len({item['analysis_id'] for item in issues}),
            'issue_count':len(issues),
            'counts_by_reason':dict(Counter(item['reason'] for item in issues)), 'issues':issues[:12],
        }


def tables(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def initialize_sqlite(db):
    from api import abstract_translations, analysis_results, claim_reviews, plan_reports, review_results, supplement_search
    from storage import reread_budget
    db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
    for module in (abstract_translations, analysis_results, claim_reviews, review_results,
                   plan_reports, supplement_search, reread_budget):
        module.initialize(db)


def history_snapshot(source, target):
    from storage.analysis_batches import AnalysisBatchStore
    store = AnalysisBatchStore(target)
    with store.connection() as destination:
        initialize_sqlite(destination)
        expected = tables(destination)
        result = {}
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema = OFF')
            db.execute('BEGIN')
            present = tables(db)
            if 'tasks' not in present or db.execute('PRAGMA quick_check').fetchone() != ('ok',):
                raise ValueError('历史工作区无任务表或未通过 SQLite 完整性检查。')
            for name in sorted(expected & present):
                # Table and column names come only from the application's schema.
                columns = [row[1] for row in destination.execute(f'PRAGMA table_info("{name}")')]
                spec = ','.join(f'"{col}"' for col in columns)
                result[name] = (columns, db.execute(f'SELECT {spec} FROM "{name}" ORDER BY {spec}').fetchall())
    return result


def check_analyses(db, report, archive_missing=()):
    issues = []
    for identifier, _, _, payload in report.get('analyses', ([], []))[1]:
        value = json.loads(payload)
        paper, document = value['paper']['id'], value['document']['id']
        identity = {'analysis_id':identifier, 'paper_id':paper, 'document_id':document}
        doc = db.get(PaperDocumentRecord, document)
        if value['id'] != identifier:
            reason = 'analysis_id_mismatch'
        elif doc is None:
            reason = 'document_missing'
        elif doc.paper_id != paper:
            reason = 'document_paper_mismatch'
        elif doc.content_sha256 != value['document']['content_sha256']:
            reason = 'document_hash_mismatch'
        else:
            reason = None
        if reason:
            issues.append(dict(identity, reason=reason))
            continue

        evidence = {}
        for reference, source in value['evidence_index'].items():
            if not re.fullmatch(r'E[1-9][0-9]{0,9}', reference) or int(reference[1:]) > 2**31 - 1:
                issues.append(dict(identity, reason='invalid_evidence_id'))
                continue
            if (not isinstance(source, dict) or not isinstance(source.get('text'), str)
                    or (source.get('page_number') is not None and type(source['page_number']) is not int)):
                issues.append(dict(identity, evidence_id=reference, reason='invalid_evidence_snapshot'))
                continue
            evidence[int(reference[1:])] = source
        if not evidence:
            continue
        rows = db.scalars(select(DocumentChunkRecord).where(or_(
            DocumentChunkRecord.document_id == document, DocumentChunkRecord.id.in_(evidence)
        )).order_by(DocumentChunkRecord.id)).all()
        original = defaultdict(list)
        by_id = {row.id:row for row in rows}
        for row in rows:
            if row.document_id == document and matches_offsets(row, doc.content):
                original[row.page_number, row.text].append(f'E{row.id}')
        for chunk_id, source in evidence.items():
            row = by_id.get(chunk_id)
            ref = dict(identity, evidence_id=f'E{chunk_id}')
            if row is None:
                reason = 'evidence_missing'
            elif row.document_id != document:
                reason = 'evidence_other_document'
                ref['actual_document_id'] = row.document_id
            elif row.text != source.get('text'):
                reason = 'evidence_text_mismatch'
            elif row.page_number != source.get('page_number'):
                reason = 'evidence_page_mismatch'
                ref.update(saved_page=source.get('page_number'), actual_page=row.page_number)
            elif not matches_offsets(row, doc.content):
                reason = 'evidence_position_mismatch'
            else:
                continue
            candidates = original.get((source.get('page_number'), source.get('text')), [])
            if candidates:
                ref['matching_evidence_ids'] = candidates[:3]
            issues.append(dict(ref, reason=reason))
    failed = defaultdict(list)
    for issue in issues:
        failed[issue['analysis_id']].append(issue)
    archival = {}
    for identifier in sorted(set(archive_missing)):
        if identifier not in failed:
            raise ValueError('指定归档的分析不存在或证据已通过核验，请移除对应归档参数。')
        if all(issue['reason'] == 'evidence_missing' for issue in failed[identifier]):
            archival[identifier] = sorted(issue['evidence_id'] for issue in failed.pop(identifier))
    if failed:
        raise LegacyEvidenceMismatch([issue for group in failed.values() for issue in group])
    return archival


def matches_offsets(row, content):
    return (0 <= row.start_char < row.end_char <= len(content)
            and content[row.start_char:row.end_char] == row.text)


def linked_artifacts(db, report):
    from agent.runtime_snapshot import fingerprint
    records = []
    tasks = {key: json.loads(payload) for key, payload in report['tasks'][1]}
    interactions = {value['interaction_id'] for value in tasks.values() if value.get('interaction_id')}
    revisions = {row[2]:row[:2] for row in report.get('research_plan_revision_links', ([], []))[1]}
    for model, identifiers in ((InteractionRecord, interactions), (PlanRevisionRecord, revisions)):
        for key in sorted(identifiers):
            row = db.get(model, key)
            if not row:
                raise ValueError('历史任务的交互或计划修订快照缺失。')
            if model is InteractionRecord:
                if row.payload.get('root_task_id') not in tasks:
                    raise ValueError('历史交互的根任务归属无法核对。')
            else:
                content = row.payload['content']
                if (content['id'], content['revision']) != revisions[key] or fingerprint(content) != row.payload['content_sha256']:
                    raise ValueError('历史计划修订标识或校验值不一致。')
            records.append((model, key, row.payload))
    # Only adopt online coverage records whose root or source can be traced to this approved workspace.
    for row in db.scalars(select(CoverageArtifact).where(~CoverageArtifact.id.startswith('lab_', autoescape=True))
                          .order_by(CoverageArtifact.id)):
        content = row.payload.get('content', {})
        if (content.get('kind') != 'research_experiment'
                and (content.get('source_task_id') in tasks or content.get('interaction_id') in interactions)):
            if content['id'] != row.id or fingerprint(content) != row.payload['content_sha256']:
                raise ValueError('历史覆盖产物校验值不一致。')
            records.append((CoverageArtifact, row.id, row.payload))
    return records


def owned_task(row, owner):
    task = json.loads(row[1])
    task['owner_id'] = owner
    if task['status'] in ('queued', 'running') and task.get('dialogue', {}).get('status') != 'waiting':
        task.update(status='failed', stage='历史任务执行已中断',
                    error={'code':'LEGACY_EXECUTION_INTERRUPTED', 'message':'历史检查点已保存。'})
        if task.get('dialogue'):
            task['dialogue'].update(status='failed', pending=None)
    return row[0], json.dumps(task, ensure_ascii=False)


def merge_rows(db, report, owner=None):
    db.execute('BEGIN IMMEDIATE')
    for table, (columns, rows) in report.items():
        spec = ','.join(f'"{col}"' for col in columns)
        keys = [item[1] for item in sorted(db.execute(f'PRAGMA table_info("{table}")'), key=lambda row:row[5]) if item[5]]
        predicate = ' AND '.join(f'"{key}"=?' for key in keys)
        for row in rows:
            if table == 'tasks':
                row = owned_task(row, owner)
            if table in {'analyses', 'archived_analyses'}:
                other = 'archived_analyses' if table == 'analyses' else 'analyses'
                if db.execute(f'SELECT 1 FROM "{other}" WHERE id = ?', (row[0],)).fetchone():
                    raise ValueError('成员工作区已有同编号的正式分析或历史归档。')
            existing = db.execute(f'SELECT {spec} FROM "{table}" WHERE {predicate}',
                                  tuple(row[columns.index(key)] for key in keys)).fetchone()
            if existing is not None and existing != row:
                raise ValueError(f'成员工作区的 {table} 已有同编号不同内容。')
            if existing is None:
                placeholders = ','.join('?' for _ in columns)
                db.execute(f'INSERT INTO "{table}" ({spec}) VALUES ({placeholders})', row)


def report_checkpoints(report, source):
    if source is None:
        return {}
    source = source.resolve()
    if not source.is_file() or source.is_relative_to(lab.state_dir()):
        raise ValueError('请选择旧的综述检查点库。')
    ids = sorted({value['report_check_request_id'] for _, raw in report['tasks'][1]
                  if (value := json.loads(raw)).get('report_check_request_id')})
    jobs, items = [], []
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema = OFF')
        db.execute('BEGIN')
        if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
            raise ValueError('综述检查点库未通过完整性检查。')
        for identifier in ids:
            row = db.execute('SELECT id,payload FROM experiment_jobs WHERE id=?', (identifier,)).fetchone()
            if row:
                # A historical execution lease never grants permission in the member's workspace.
                jobs.append((*row, None, 0))
                items.extend(db.execute('SELECT job_id,key,payload FROM experiment_items WHERE job_id=? ORDER BY key', (identifier,)))
    return {'experiment_jobs':(('id','payload','lease','lease_until'), jobs),
            'experiment_items':(('job_id','key','payload'), items)}


def review_items(report, source):
    files = {}
    if source is None:
        return files
    source = source.resolve()
    if not source.is_dir() or source.is_relative_to(lab.state_dir()):
        raise ValueError('请选择旧的独立评审产物目录。')
    for identifier, _, _, payload in report.get('claim_reviews', ([], []))[1]:
        review = json.loads(payload)
        key = review['run_key']
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', identifier) or review['id'] != identifier or not re.fullmatch(r'[a-f0-9]{64}', key):
            raise ValueError('历史评审编号或版本无效。')
        for item in review['items']:
            sample = item['sample_id']
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', sample):
                raise ValueError('历史评审样本编号无效。')
            relative = Path(identifier) / key[:20] / 'items' / f'{sample}.json'
            path = (source / relative).resolve()
            if not path.is_relative_to(source):
                raise ValueError('历史评审产物路径超出所选目录。')
            if path.is_file():
                raw = path.read_bytes()
                cached = json.loads(raw)
                if (cached.get('sample_id'), cached.get('run_key'), cached.get('input_hash')) != (sample, key, item['input_hash']):
                    raise ValueError('历史评审检查点未通过输入版本核对。')
                files[relative] = raw
    return files


def copy_review_items(files):
    from api.claim_reviews import RUN_ROOT
    from evaluation.claim_quality import atomic_json
    root = lab.private_path(RUN_ROOT)
    for relative, raw in files.items():
        target = root / relative
        if target.exists() and json.loads(target.read_bytes()) != json.loads(raw):
            raise ValueError('评审产物已有同编号不同内容。')
    for relative, raw in files.items():
        target = root / relative
        if not target.exists():
            atomic_json(target, json.loads(raw))


def migrate(source, username, *, expected_sha256=None, review_directory=None, report_database=None,
            archive_missing=()):
    from contextlib import ExitStack
    from tempfile import TemporaryDirectory
    from api import analysis_results, report_checks, tasks
    from storage.analysis_batches import AnalysisBatchStore
    from storage.research_experiments import Checkpoints
    source = source.resolve()
    if not source.is_file() or source.is_relative_to(lab.state_dir()):
        raise ValueError('请选择实验室状态目录之外的旧单用户工作区。')
    with TemporaryDirectory(prefix='researchpilot-legacy-') as scratch:
        report = history_snapshot(source, Path(scratch) / 'schema.sqlite3')
    for _, payload in report['tasks'][1]:
        data = json.loads(payload)
        if data.get('owner_id') or data.get('type') == 'evaluation_replay':
            raise ValueError('来源包含已有归属或离线评测记录，须先准备获准的旧单用户工作区。')
    review_files = review_items(report, review_directory)
    report_files = report_checkpoints(report, report_database)
    with lab.transaction() as db:
        if expected_sha256:
            ops.require_quiet(db)
        member = db.scalar(select(lab.Member).where(lab.Member.username == username).with_for_update())
        if not member:
            raise ValueError('未找到实验室成员。')
        who = lab.Actor(member.id, member.username, member.role)
        archival = check_analyses(db, report, archive_missing)
        if archival:
            columns, rows = report['analyses']
            report['analyses'] = (columns, [row for row in rows if row[0] not in archival])
            report['archived_analyses'] = ([*columns, 'missing_evidence'], [
                (*row, json.dumps(archival[row[0]])) for row in rows if row[0] in archival])
        artifacts = linked_artifacts(db, report)
        from agent.runtime_snapshot import canonical
        file_hashes = {path.as_posix():sha256(raw).hexdigest() for path, raw in review_files.items()}
        signature = sha256(canonical([who.id, report, [(m.__tablename__, k, p) for m,k,p in artifacts],
                                      file_hashes, report_files]).encode()).hexdigest()
        if expected_sha256:
            if expected_sha256 != signature:
                raise ValueError('历史工作区内容已变化，请重新预检。')
            with lab.scope(who), ExitStack() as stack:
                for model, key, value in artifacts:
                    save_once(db, model, lab.artifact_key(key), value)
                destination = stack.enter_context(AnalysisBatchStore(tasks.database_path()).connection())
                initialize_sqlite(destination)
                analysis_results.initialize_archive(destination)
                merge_rows(destination, report, who.id)
                if report_files:
                    checks = stack.enter_context(Checkpoints(lab.private_path(report_checks.CHECKPOINTS)).db())
                    merge_rows(checks, report_files)
                copy_review_items(review_files)
            ops.audit(db, 'migrate_legacy', username)
    return {'member':username, 'sha256':signature, 'applied':bool(expected_sha256),
            'rows':{table:len(value[1]) for table,value in report.items()}, 'linked_artifacts':len(artifacts),
            'archived_analyses':[{'analysis_id':key, 'missing_evidence_ids':missing} for key, missing in archival.items()],
            'review_checkpoints':len(review_files),
            'report_checkpoints':len(report_files.get('experiment_items', ([], []))[1])}
