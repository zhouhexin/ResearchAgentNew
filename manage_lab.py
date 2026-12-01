"""Provision ResearchPilot laboratory accounts and run the durable worker."""
import argparse
from datetime import date
from getpass import getpass
import json
from pathlib import Path
from time import monotonic, sleep

from dotenv import load_dotenv


def restored_environment(schema, state):
    import os
    from sqlalchemy.engine import make_url
    from storage.lab_backup import read_restore_binding, validate_restore_target

    url = make_url(os.environ['TEST_DATABASE_URL'])
    validate_restore_target(url, schema)
    state = state.resolve()
    read_restore_binding(state, schema)
    options = (url.query.get('options', '') + f' -csearch_path={schema}').strip()
    url = url.update_query_dict({'options':options})
    return {'DATABASE_URL':url.render_as_string(hide_password=False),
            'RESEARCHPILOT_LAB_STATE_DIR':str(state), 'RESEARCHPILOT_LAB_MODE':'true',
            'RESEARCHPILOT_LAB_ORIGIN':'http://127.0.0.1:5173'}


def serve_restored(schema, state):
    import os
    import socket
    import subprocess
    import sys
    import uvicorn
    from storage import lab_operations as ops

    environment = restored_environment(schema, state)
    try:
        listener = socket.create_server(('127.0.0.1', 8001))
    except OSError as exc:
        import errno
        if exc.errno == errno.EADDRINUSE:
            raise ValueError('8001 端口已占用，请先停止占用该端口的 API。') from None
        raise
    with listener:
        os.environ.update(environment)
        ops.set_intake(False, restore_schema=schema)
        print(f'researchpilot_test / {schema} intake=open', flush=True)
        worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), 'worker'], start_new_session=True)
        try:
            server = uvicorn.Server(uvicorn.Config('api.main:app', host='127.0.0.1', port=8001))
            server.run(sockets=[listener])
        finally:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()
    return 0 if server.started else 1


def main():
    load_dotenv(Path(__file__).resolve().parent / '.env')
    from storage import lab
    from storage import lab_operations as ops
    from api import lab_auth

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('init')
    commands.add_parser('status')
    commands.add_parser('pause-intake')
    commands.add_parser('resume-intake')
    usage = commands.add_parser('usage')
    usage.add_argument('--day', type=date.fromisoformat)
    limit = commands.add_parser('set-daily-limit')
    limit.add_argument('username')
    limit.add_argument('calls', type=int)
    audit = commands.add_parser('audit')
    audit.add_argument('--limit', type=int, default=50)
    migration = commands.add_parser('migrate-legacy')
    migration.add_argument('source', type=Path)
    migration.add_argument('--owner', required=True)
    migration.add_argument('--review-dir', type=Path)
    migration.add_argument('--report-checkpoints', type=Path)
    migration.add_argument('--archive-missing-evidence', metavar='ANALYSIS_ID', action='append', default=[])
    migration.add_argument('--apply', metavar='SHA256')
    commands.add_parser('backup').add_argument('destination', type=Path)
    restore = commands.add_parser('restore-drill')
    restore.add_argument('source', type=Path)
    restore.add_argument('--schema', required=True)
    restore.add_argument('--state-dir', required=True, type=Path)
    for command in ('init-restored', 'serve-restored'):
        restored = commands.add_parser(command)
        restored.add_argument('--schema', required=True)
        restored.add_argument('--state-dir', required=True, type=Path)
    create = commands.add_parser('create-member')
    create.add_argument('username')
    role = commands.add_parser('set-member-role')
    role.add_argument('username')
    role.add_argument('role', choices=('member','admin'))
    role.add_argument('--schema')
    role.add_argument('--state-dir', type=Path)
    for name in ('enable-member', 'disable-member', 'reset-password'):
        commands.add_parser(name).add_argument('username')
    share = commands.add_parser('share-analyses')
    share.add_argument('source', type=Path)
    selection = share.add_mutually_exclusive_group(required=True)
    selection.add_argument('--id', action='append')
    selection.add_argument('--all', action='store_true')
    worker = commands.add_parser('worker')
    worker.add_argument('--once', action='store_true')
    args = parser.parse_args()
    if args.command == 'serve-restored':
        return serve_restored(args.schema, args.state_dir)
    if args.command == 'init-restored':
        import os
        os.environ.update(restored_environment(args.schema, args.state_dir))
        lab.initialize(restore_schema=args.schema)
        print(f'researchpilot_test / {args.schema} 实验室数据表已补齐。')
        return 0
    if args.command == 'set-member-role':
        if bool(args.schema) != bool(args.state_dir):
            parser.error('--schema 与 --state-dir 须同时提供。')
        if args.schema:
            import os
            os.environ.update(restored_environment(args.schema, args.state_dir))
    if not lab.enabled():
        parser.error('请先设置 RESEARCHPILOT_LAB_MODE=true。')
    if args.command == 'init':
        lab.origin()
        lab.initialize()
        print('实验室账号与队列表已初始化。')
    elif args.command == 'status':
        from sqlalchemy import func, select
        with lab.transaction() as db:
            print('intake=paused' if ops.paused(db) else 'intake=open')
            rows = db.execute(select(lab.Member.username, lab.Dispatch.state, func.count(), func.sum(lab.Dispatch.calls))
                .select_from(lab.Member)
                .join(lab.Dispatch, lab.Dispatch.member_id == lab.Member.id)
                .group_by(lab.Member.username, lab.Dispatch.state).order_by(lab.Member.username, lab.Dispatch.state))
            for username, state, count, calls in rows:
                print(f'{username}: {state}, jobs={count}, model_calls_reserved={calls}')
    elif args.command in {'pause-intake', 'resume-intake'}:
        ops.set_intake(args.command == 'pause-intake')
        print('实验室任务接收状态已更新。')
    elif args.command == 'usage':
        day = args.day.isoformat() if args.day else ops.utc_day()
        print(json.dumps({'day_utc':day, 'members':ops.usage_for_day(day)}, ensure_ascii=False))
    elif args.command == 'set-daily-limit':
        ops.set_limit(lab_auth.normalized_name(args.username), args.calls)
        print('成员日额度已更新。')
    elif args.command == 'audit':
        from sqlalchemy import select
        if not 1 <= args.limit <= 1000:
            parser.error('--limit 须为 1–1000。')
        with lab.transaction() as db:
            events = db.scalars(select(lab.AuditEvent).order_by(
                lab.AuditEvent.occurred_at.desc(), lab.AuditEvent.id).limit(args.limit))
            for event in events:
                print(json.dumps({key:getattr(event, key) for key in
                    ('id','actor','action','target','outcome','occurred_at')}, ensure_ascii=False))
    elif args.command in {'create-member', 'reset-password'}:
        password = getpass('密码：')
        if password != getpass('重复密码：'):
            parser.error('两次密码不一致。')
        if args.command == 'create-member':
            lab_auth.create_member(args.username, password)
        else:
            lab_auth.update_member(args.username, password=password)
        print('成员凭据已保存。')
    elif args.command in {'enable-member', 'disable-member'}:
        lab_auth.update_member(args.username, active=args.command == 'enable-member')
        print('成员状态已更新。')
    elif args.command == 'set-member-role':
        lab_auth.update_member(args.username, role=args.role, restore_schema=args.schema)
        print('成员角色已更新，请重新登录。')
    elif args.command == 'share-analyses':
        from api.lab_library import import_analyses
        with ops.file_action('share_analyses', 'lab'):
            print(f'已登记 {import_analyses(args.source, args.id)} 份实验室共享分析。')
    elif args.command == 'migrate-legacy':
        from storage.lab_migration import LegacyEvidenceMismatch, migrate
        try:
            result = migrate(args.source, lab_auth.normalized_name(args.owner), expected_sha256=args.apply,
                             review_directory=args.review_dir, report_database=args.report_checkpoints,
                             archive_missing=args.archive_missing_evidence)
        except LegacyEvidenceMismatch as exc:
            print(json.dumps(exc.diagnostic, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
    elif args.command in {'backup', 'restore-drill'}:
        from storage.lab_backup import BackupDatabaseError, BackupPreflightError, backup, restore
        try:
            result = backup(args.destination) if args.command == 'backup' else restore(args.source, args.schema, args.state_dir)
        except (BackupDatabaseError, BackupPreflightError) as exc:
            print(json.dumps(exc.diagnostic, ensure_ascii=False))
            return 1
        print(json.dumps(result, ensure_ascii=False))
    else:
        from api.lab_dispatch import recover_orphans, run_once
        import logging
        lab.verify_restore_configuration()
        next_recovery = 0
        while True:
            try:
                if monotonic() >= next_recovery:
                    recover_orphans()
                    next_recovery = monotonic() + 120
                worked = run_once()
            except Exception as exc:
                logging.warning('实验室队列暂不可用 error_type=%s', type(exc).__name__)
                if args.once:
                    return 1
                worked = False
            if args.once:
                break
            if not worked:
                sleep(2)
    return 0


if __name__ == '__main__':
    from sqlalchemy.exc import SQLAlchemyError
    try:
        raise SystemExit(main())
    except SQLAlchemyError:
        raise SystemExit('数据库操作未完成，请核对连接和表结构。') from None
    except (ValueError, OSError) as exc:
        raise SystemExit(str(exc)) from None
