
import argparse
import os
import json

from pathlib import Path
from dotenv import load_dotenv
from agent.llm_runtime import validate_model_configuration

from review.loader import load_analyses
from review.db_guard import verify_sources
from review.matrix import write_matrix



def main():
    parser = argparse.ArgumentParser(
        description="ResearchPilot 第七课"
    )

    parser.add_argument(
        "files",
        nargs="+",
        help="2～5 个第六课分析 JSON",
    )

    parser.add_argument(
        "--out",
        default="outputs/review07",
    )

    parser.add_argument(
        "--topic",
        default="",
        help="综述研究主题",
    )

    args = parser.parse_args()

    load_dotenv()
    validate_model_configuration()

    # 1. 加载已有分析
    papers = load_analyses(
        args.files
    )
    print("输入论文：")
    for paper in papers:
        print(f"  P{paper.paper_id}: {paper.title}")
    print(f"综述主题：{args.topic or '所选论文的共同研究主题'}")

    database_url = os.environ[
        "DATABASE_URL"
    ]

    # 2. 与 PostgreSQL 核对证据
    verify_sources(
        database_url,
        papers,
    )

    # 3. 生成确定性的比较矩阵
    out = Path(args.out)

    out.mkdir(
        parents=True,
        exist_ok=True,
    )

    write_matrix(
        papers,
        out / "comparison_matrix.csv",
    )

    print("比较矩阵已生成。")

    # 与网页共用冻结配置、草稿保存、强制独立审查和最终发布入口。
    from api import reviews, tasks, runtime_bindings
    from agent.runtime_snapshot import fingerprint
    snapshots = [json.loads(Path(file).read_text(encoding='utf-8')) for file in args.files]
    for snapshot in snapshots:
        original_id = snapshot.get('id')
        snapshot['id'] = 'file_snapshot_' + fingerprint(snapshot)
        if original_id:snapshot['claimed_source_analysis_id'] = original_id
        snapshot['document']['source_url'] = reviews.safe_source(snapshot['document']['source_url'])
        for evidence in snapshot['evidence_index'].values():
            evidence['source_url'] = reviews.safe_source(evidence['source_url'])
    bundle = runtime_bindings.capture_bundle(('review','report_review'))
    binding = runtime_bindings.restore(bundle, 'review')
    audit = runtime_bindings.restore(bundle, 'report_review')
    from api.report_checks import StartCheck
    budget = StartCheck(kind='independent_review', max_calls=audit.settings['max_calls'],
                        total_seconds=audit.settings['total_seconds'])
    task = tasks.create_task(task_type='review_generation', stage='等待生成与强制独立审查', metadata={
        **runtime_bindings.metadata(bundle,'review'), 'input_snapshots':snapshots,
        'paper_ids':[p.paper_id for p in papers], 'analysis_ids':[s['id'] for s in snapshots],
        'topic':args.topic or '所选论文的共同研究主题',
        'publication_budget':budget.model_dump(include={'max_calls','total_seconds'})})
    reviews.run_review(task['id'], snapshots, papers, args.topic or '所选论文的共同研究主题', binding.settings)
    result = tasks.get_task(task['id'])
    print(json.dumps({'task_id':task['id'],'status':result['status'],'draft_id':result.get('draft_id'),
                      'result_id':result.get('result_id'),'error':result.get('error')},ensure_ascii=False))
    if result['status'] != 'succeeded':
        raise SystemExit('综述尚未发布；草稿、原请求与审查记录已保留，可在页面回放或交接。')
    saved = reviews.get_review(result['result_id'])
    (out / 'literature_review.json').write_text(json.dumps(saved['draft'],ensure_ascii=False,indent=2),encoding='utf-8')
    (out / 'literature_review.md').write_bytes(reviews.download_review(result['result_id'],'md').body)
    (out / 'literature_review_provenance.json').write_bytes(reviews.download_review(result['result_id'],'json').body)
    print(f'生成与独立审查完成：{out}')


if __name__ == "__main__":
    main()
