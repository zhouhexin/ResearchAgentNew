"""Quiescent application snapshots and non-overwriting PostgreSQL restore drills."""
from contextlib import closing, contextmanager
from datetime import date, datetime
from decimal import Decimal
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

from sqlalchemy import DateTime, Numeric, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from storage import lab
from storage import lab_operations as ops
from storage.database import Base, make_db
from storage.db_models import PaperDocumentRecord

RESTORE_RECEIPT = 'restore-binding.json'
RESTORE_COMMENT = 'researchpilot-restore-v1:'


class BackupDatabaseError(RuntimeError):
    def __init__(self, phase, error, table=None):
        driver = getattr(error, 'orig', None)
        sqlstate = getattr(driver, 'sqlstate', None) or getattr(driver, 'pgcode', None)
        sqlstate = sqlstate if isinstance(sqlstate, str) and re.fullmatch(r'[0-9A-Z]{5}', sqlstate) else None
        messages = {
            '42P01':'目标 schema 缺少所需表。',
            '42703':'表结构与当前代码需要的列不一致。',
            '42501':'数据库角色缺少执行此步骤的权限。',
            '25001':'数据库事务配置与此步骤冲突。',
            '3D000':'数据库不存在。',
            '28P01':'数据库认证失败。',
        }
        message = messages.get(sqlstate, '数据库操作未完成，请核对失败阶段及数据库连接。')
        super().__init__(message)
        self.diagnostic = {'code':'LAB_BACKUP_DATABASE_ERROR', 'phase':phase, 'sqlstate':sqlstate,
                           'error_type':type(error).__name__, 'message':message}
        if isinstance(error, OperationalError) and sqlstate is None and driver:
            hints = {'operation not permitted':'connection_denied', 'permission denied':'connection_denied',
                     'connection refused':'connection_refused', 'timeout expired':'connection_timeout',
                     'could not translate host name':'name_resolution_failed'}
            description = str(driver).lower()
            reason = next((reason for hint, reason in hints.items() if hint in description), None)
            if reason:
                self.diagnostic['reason'] = reason
        if table:
            self.diagnostic['table'] = table
        detail = getattr(driver, 'diag', None)
        for key in ('schema_name', 'table_name', 'column_name'):
            name = getattr(detail, key, None)
            if isinstance(name, str) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,62}', name):
                self.diagnostic[key] = name


class BackupPreflightError(ValueError):
    def __init__(self, missing_tables, unmatched_workspaces):
        message = '备份源未通过检查，请核对数据库 schema 和实验室状态目录。'
        super().__init__(message)
        self.diagnostic = {'code':'LAB_BACKUP_PREFLIGHT_FAILED', 'phase':'backup_preflight',
                           'message':message, 'missing_tables':missing_tables,
                           'unmatched_member_workspaces':unmatched_workspaces}


@contextmanager
def database_stage(phase, table=None):
    try:
        yield
    except SQLAlchemyError as exc:
        raise BackupDatabaseError(phase, exc, table) from None


def application_tables():
    from storage import coverage_reports, research_provenance, runtime_versions
    # The imports above register the application's fixed table definitions.
    return Base.metadata.sorted_tables


def write_json(path, value):
    with path.open('x', encoding='utf-8') as file:
        json.dump(value, file, ensure_ascii=False, sort_keys=True, default=encode_scalar)


def encode_scalar(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError('快照含未知的数据库字段类型。')


def digest(path):
    with path.open('rb') as file:
        return file_digest(file, 'sha256').hexdigest()


def copy_state(source, destination, *, root=True):
    from agent.web_model_credentials import DIRECTORY as MODEL_CREDENTIALS
    destination.mkdir(mode=0o700)
    if not source.exists():
        return
    for item in source.iterdir():
        if item.is_symlink():
            raise ValueError('状态目录含符号链接，请核对后再备份。')
        if (root and item.name in {'restored-pdfs', 'uploads', RESTORE_RECEIPT, MODEL_CREDENTIALS}) or item.name.endswith(('-wal', '-shm', '-journal')):
            continue
        target = destination / item.name
        if item.is_dir():
            copy_state(item, target, root=False)
        elif item.is_file() and item.suffix in {'.sqlite', '.sqlite3', '.db'}:
            with closing(sqlite3.connect(item.as_uri() + '?mode=ro', uri=True)) as db, closing(sqlite3.connect(target)) as copy:
                db.backup(copy)
                if copy.execute('PRAGMA quick_check').fetchone() != ('ok',):
                    raise ValueError('备份的 SQLite 未通过完整性检查。')
        elif item.is_file():
            shutil.copyfile(item, target)
        else:
            raise ValueError('状态目录含非普通文件。')


def export_tables(connection, folder):
    folder.mkdir(mode=0o700)
    counts = {}
    for table in application_tables():
        count = 0
        with (folder / (table.name + '.jsonl')).open('x', encoding='utf-8') as file:
            with database_stage('backup_table', table.name):
                statement = select(table).order_by(*table.primary_key.columns).execution_options(yield_per=200)
                with connection.execute(statement) as result:
                    for row in result.mappings():
                        file.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True, default=encode_scalar) + '\n')
                        count += 1
        counts[table.name] = count
    return counts


def copy_pdfs(db, folder):
    from api.pdf_files import local_pdf_path, source_pdf_digest
    folder.mkdir(mode=0o700)
    for doc in db.scalars(select(PaperDocumentRecord).where(PaperDocumentRecord.source_type == 'pdf')):
        if doc.source_url.lower().startswith('file:'):
            source = local_pdf_path(doc)
            if not source:
                raise ValueError(f'本地 PDF 文档 {doc.id} 不可读取，备份未完成。')
            copy = folder / f'{doc.id}.pdf'
            shutil.copyfile(source, copy)
            expected = source_pdf_digest(doc.source_url)
            if expected and digest(copy) != expected:
                raise ValueError(f'本地 PDF 文档 {doc.id} 的字节指纹不匹配，备份未完成。')


def inventory(root):
    result = {}
    for path in root.rglob('*'):
        if path.is_symlink():
            raise ValueError('恢复包含符号链接。')
        if path.is_file() and path != root / 'manifest.json':
            result[path.relative_to(root).as_posix()] = digest(path)
        elif not path.is_dir() and not path.is_file():
            raise ValueError('恢复包含非普通文件。')
    return result


def check_backup_source():
    with database_stage('backup_preflight'), lab.transaction() as db:
        inspector = inspect(db.connection())
        missing = sorted(table.name for table in application_tables() if not inspector.has_table(table.name))
        members = lab.state_dir() / 'members'
        unmatched = None
        if lab.Member.__tablename__ not in missing:
            known = set(db.scalars(select(lab.Member.id)))
            directories = (path for path in members.iterdir() if path.is_dir() and not path.is_symlink()) if members.is_dir() else ()
            unmatched = sum(path.name not in known and any(path.iterdir()) for path in directories)
        if missing or unmatched:
            raise BackupPreflightError(missing, unmatched)


def backup(destination):
    destination = destination.resolve()
    if destination.is_relative_to(lab.state_dir()):
        raise ValueError('备份目录须位于实验室状态目录之外。')
    if not destination.parent.is_dir():
        raise ValueError('备份目录的上一级目录不存在。请从仓库根目录使用 outputs/lab_backup_001 等新路径。')
    if destination.exists():
        raise ValueError('备份目录已存在，请选择新的名称。')
    check_backup_source()
    with database_stage('backup_audit', lab.AuditEvent.__tablename__), ops.file_action('backup_lab', 'lab'):
        destination.mkdir(mode=0o700)
        try:
            with database_stage('backup_snapshot'), lab.transaction() as db:
                options = {'isolation_level':'REPEATABLE READ'} if db.bind.dialect.name == 'postgresql' else {}
                with database_stage('backup_connection'):
                    connection = db.connection(execution_options=options)
                with database_stage('backup_quiescence'):
                    ops.require_quiet(db)
                counts = export_tables(connection, destination / 'tables')
                copy_state(lab.state_dir(), destination / 'state')
                with database_stage('backup_pdf_index', PaperDocumentRecord.__tablename__):
                    copy_pdfs(db, destination / 'restored-pdfs')
            manifest = {'format':1, 'rows':counts, 'sha256':inventory(destination)}
            write_json(destination / 'manifest.json', manifest)
        except BaseException:
            shutil.rmtree(destination)
            raise
    return {'rows':counts, 'files':len(manifest['sha256'])}


OPTIONAL_TABLE_GROUPS = [{model.__tablename__ for model in group} for group in (
    *lab.MEMORY_TABLE_PAIRS,
    (lab.MemoryConsent,),
    (lab.Invitation,),
    (lab.EvaluationContribution, lab.EvaluationPartition, lab.AnswerRelease, lab.AnswerObservation),
    (lab.ResearchSop, lab.ResearchSopRevision),
)]
ADDED_LAB_TABLES = {lab.SharedAnalysis.__tablename__, lab.SharedReview.__tablename__}.union(*OPTIONAL_TABLE_GROUPS)


def verify(source):
    manifest_path = source / 'manifest.json'
    if manifest_path.is_symlink():
        raise ValueError('恢复包清单不能是符号链接。')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    tables = {table.name for table in application_tables()}
    recorded = set(manifest.get('rows', {}))
    if (manifest.get('format') != 1 or recorded - tables or tables - recorded - ADDED_LAB_TABLES
            or any(recorded & group and not group <= recorded for group in OPTIONAL_TABLE_GROUPS)
            or manifest['sha256'] != inventory(source)):
        raise ValueError('恢复包版本或文件校验不一致。')
    return manifest


def rows_for(table, folder):
    with (folder / (table.name + '.jsonl')).open(encoding='utf-8') as file:
        for line in file:
            row = json.loads(line)
            if row.keys() != {col.name for col in table.columns}:
                raise ValueError('恢复包的数据库结构与当前版本不符。')
            for col in table.columns:
                if row[col.name] is not None:
                    if isinstance(col.type, DateTime):
                        row[col.name] = datetime.fromisoformat(row[col.name])
                    elif isinstance(col.type, Numeric) and col.type.asdecimal:
                        row[col.name] = Decimal(row[col.name])
            yield row


def import_tables(connection, folder, counts, *, schema=None):
    for table in application_tables():
        if table.name in ADDED_LAB_TABLES and table.name not in counts:
            continue
        count = 0
        with database_stage('restore_table', table.name):
            for row in rows_for(table, folder):
                connection.execute(table.insert(), row)
                count += 1
        if count != counts[table.name]:
            raise ValueError('恢复行数不同于备份清单。')
        if schema and count:
            with database_stage('restore_sequence', table.name):
                reset_sequences(connection, table, schema)


def reset_sequences(connection, table, schema):
    for key in table.primary_key.columns:
        sequence = connection.scalar(text(
            "SELECT pg_get_serial_sequence(format('%I.%I', CAST(:namespace AS text), CAST(:relation AS text)), :column)"),
            {'namespace':schema, 'relation':table.name, 'column':key.name})
        if sequence:
            maximum = connection.scalar(select(func.max(key)))
            connection.execute(text('SELECT setval(CAST(:sequence AS regclass), :maximum)'),
                               {'sequence':sequence, 'maximum':maximum})


def validate_documents(connection, folder):
    from api.pdf_files import source_pdf_digest
    documents = PaperDocumentRecord.__table__
    from storage.db_models import DocumentChunkRecord
    chunks = DocumentChunkRecord.__table__
    for row in connection.execute(select(documents)).mappings():
        if sha256(row['content'].encode()).hexdigest() != row['content_sha256']:
            raise ValueError(f"文档 {row['id']} 的文本哈希不一致。")
        if row['source_type'] == 'pdf' and row['source_url'].lower().startswith('file:'):
            file = folder / f"{row['id']}.pdf"
            with file.open('rb') as stream:
                if stream.read(5) != b'%PDF-':
                    raise ValueError(f"文档 {row['id']} 的 PDF 无效。")
            expected = source_pdf_digest(row['source_url'])
            if expected and digest(file) != expected:
                raise ValueError(f"文档 {row['id']} 的 PDF 字节指纹不一致。")
        for chunk in connection.execute(select(chunks).where(chunks.c.document_id == row['id'])).mappings():
            if (not 0 <= chunk['start_char'] < chunk['end_char'] <= len(row['content'])
                    or row['content'][chunk['start_char']:chunk['end_char']] != chunk['text']
                    or (chunk['page_number'] is not None and
                        (row['page_count'] is None or not 1 <= chunk['page_number'] <= row['page_count']))):
                raise ValueError(f"证据 E{chunk['id']} 原文位置不一致。")


def validate_restore_target(url, schema):
    if url.get_backend_name() != 'postgresql' or url.database != 'researchpilot_test':
        raise ValueError('恢复演练只允许在 researchpilot_test 创建独立 schema。')
    if not re.fullmatch(r'rp_lab_restore_[a-z0-9_]{1,40}', schema):
        raise ValueError('演练 schema 必须使用 rp_lab_restore_ 前缀。')


def read_restore_binding(state, schema=None):
    path = state / RESTORE_RECEIPT
    if not (state / 'restored-pdfs').is_dir() or path.is_symlink() or not path.is_file():
        raise ValueError('恢复目录缺少配对凭证，请使用已核验的备份在新 schema 和目录重新恢复。')
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if (not re.fullmatch(r'rp_lab_restore_[a-z0-9_]{1,40}', value['schema'])
                or not re.fullmatch(r'[a-f0-9]{32}', value['restore_id'])):
            raise ValueError()
    except (KeyError, ValueError, TypeError) as exc:
        raise ValueError('恢复目录的配对凭证无效，请使用已核验的备份重新恢复。') from exc
    if schema is not None and value['schema'] != schema:
        raise ValueError('恢复 schema 与状态目录属于不同的恢复，请核对两个参数。')
    return value


def restore(source, schema, state):
    validate_restore_target(make_url(os.environ['DATABASE_URL']), schema)
    source, state = source.resolve(), state.resolve()
    if state == lab.state_dir() or state.is_relative_to(lab.state_dir()) or state.is_relative_to(source):
        raise ValueError('请选择新的独立演练状态目录。')
    manifest = verify(source)
    restore_id = uuid4().hex
    engine, _ = make_db(os.environ['DATABASE_URL'])
    try:
        with database_stage('restore_audit', lab.AuditEvent.__tablename__), ops.file_action('restore_drill', schema):
            state.mkdir(mode=0o700)
            try:
                with database_stage('restore_transaction'), engine.begin() as connection:
                    with database_stage('restore_schema'):
                        if inspect(connection).has_schema(schema):
                            raise ValueError('演练 schema 已存在，请选择新名称。')
                        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                        # Both interpolated values are strictly constrained above.
                        connection.execute(text(f"""COMMENT ON SCHEMA "{schema}" IS '{RESTORE_COMMENT}{restore_id}'"""))
                        restored = connection.execution_options(schema_translate_map={None:schema})
                        Base.metadata.create_all(restored, tables=application_tables())
                    import_tables(restored, source / 'tables', manifest['rows'], schema=schema)
                    with database_stage('restore_verify'):
                        validate_documents(restored, source / 'restored-pdfs')
                        restored.execute(lab.LoginSession.__table__.delete())
                        invitations = lab.Invitation.__table__
                        restored.execute(invitations.delete().where(invitations.c.redeemed_by.is_(None)))
                    shutil.copytree(source / 'state', state, dirs_exist_ok=True)
                    shutil.copytree(source / 'restored-pdfs', state / 'restored-pdfs')
                    write_json(state / RESTORE_RECEIPT, {'schema':schema, 'restore_id':restore_id})
            except BaseException:
                shutil.rmtree(state)
                raise
    finally:
        engine.dispose()
    return {'schema':schema, 'rows':manifest['rows'], 'files':len(manifest['sha256'])}
