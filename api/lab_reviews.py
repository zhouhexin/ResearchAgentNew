"""Immutable, revocable laboratory copies of published literature reviews."""
from csv import writer
from dataclasses import replace
from hashlib import sha256
from io import StringIO
from time import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, tuple_

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint, safe_manifest
from api.documents import evidence_payload
from api.lab_library import shared_dependencies, sharing_transaction
from api.pdf_files import PdfResponse, PdfSourceChanged, local_pdf_path, pdf_digest, source_pdf_digest
from review.citations import build_citation_index, snapshot_papers
from review.db_guard import verify_sources_in_session
from review.matrix import COLUMNS, safe_csv_cell
from review.synthesis import ReviewDraft, point_references, render_review_md, validate_review
from storage import lab
from storage.db_models import DocumentChunkRecord, PaperDocumentRecord, PaperRecord
from storage.lab_operations import audit

PREFIX = 'lab_review_'
SOURCE_LABEL = '实验室文献库原文'


def unavailable():
    return HTTPException(404, detail={'code':'LAB_REVIEW_SHARE_UNAVAILABLE',
                                     'message':'实验室综述已撤回或不可访问。'})


def check_dependencies(db, keys):
    if not keys:
        return
    rows = list(db.scalars(select(lab.SharedAnalysis).where(lab.SharedAnalysis.id.in_(keys),
        lab.SharedAnalysis.revoked_at.is_(None))))
    if len(rows) != len(keys) or any(fingerprint(row.payload)!=row.content_sha256 for row in rows):
        raise unavailable()


def check_quote(db, reference, document, paper):
    chunk = db.get(DocumentChunkRecord, int(reference.split(':E')[1]))
    if chunk is None or chunk.document_id != document.id:
        raise ValueError('证据不属于冻结文档。')
    value = evidence_payload(chunk,document,paper,preview=False)
    if value['verification'] != 'location_verified':
        raise ValueError('原文字符范围或页码无法通过核验。')
    return {**value, 'source_url':SOURCE_LABEL, 'pdf_file_url':None}


def preview(db, source):
    from api.review_drafts import publication_records
    from api.reviews import verify_linked_review_context

    publication_records(source)
    verify_linked_review_context(source.get('research_context'))
    papers = snapshot_papers(source)
    frozen = []
    documents = {}
    metadata = {}
    for paper in papers:
        doc = db.get(PaperDocumentRecord,paper.document_id)
        if doc is None or paper.paper_id in documents:
            raise ValueError('原文文档缺失或论文重复。')
        documents[paper.paper_id] = doc
        frozen.append(replace(paper,source_url=doc.source_url))
        path = local_pdf_path(doc)
        raw_digest = pdf_digest(path) if path is not None else None
        named_digest = source_pdf_digest(doc.source_url)
        if named_digest and named_digest != raw_digest:
            raise PdfSourceChanged()
        metadata[str(paper.paper_id)] = {
            'text_sha256':sha256(doc.content.encode()).hexdigest(),
            'page_count':doc.page_count,'source_type':doc.source_type,
            'pdf_sha256':raw_digest}
    verify_sources_in_session(db,frozen)
    draft = ReviewDraft.model_validate(source['draft'])
    validate_review(draft,set(source['evidence_index']))
    index = build_citation_index(draft,papers)
    evidence = {}
    for ref, citation in index.items():
        paper = db.get(PaperRecord,citation['paper_id'])
        doc = documents[paper.id]
        entry = check_quote(db,ref,doc,paper)
        if any(quote not in entry['text'] for quote in citation['quotes']):
            raise ValueError('原文引句与当前段落不符。')
        evidence[ref] = entry
        citation['source_url'] = SOURCE_LABEL
    public = {'created_at':source['created_at'],'topic':source['topic'],'paper_ids':source['paper_ids'],
              'draft':draft.model_dump(mode='json'), 'citation_index':index,
              'matrix':[{'paper_id':paper.paper_id,'title':paper.title,'doi':paper.doi,
                         'document_id':paper.document_id,'content_sha256':paper.document_hash,
                         'analysis':{key:[] for key in COLUMNS}} for paper in papers]}
    return safe_manifest({'report':public,'sources':metadata,'evidence':evidence,
                          'dependencies':sorted(shared_dependencies(source))})


def state(source_id, *, approved_hash=None, revoke_id=None):
    from api.review_results import load_owned

    if not lab.enabled():
        raise unavailable()
    owner = lab.actor()
    stored = load_owned(source_id)
    if stored is None:
        raise HTTPException(404, detail='可共享的本人综述不存在。')
    with sharing_transaction(lab.SharedReview) as db:
        member = db.get(lab.Member,owner.id,with_for_update=approved_hash is not None or revoke_id is not None)
        if not member or not member.active:
            raise HTTPException(401, detail='成员账号已停用。')
        active = db.scalar(select(lab.SharedReview).where(lab.SharedReview.member_id==owner.id,
            lab.SharedReview.source_id==source_id,lab.SharedReview.revoked_at.is_(None)))
        if revoke_id is not None:
            if active is None or active.id != revoke_id:
                raise HTTPException(409, detail='共享版本已变化，请刷新后撤回。')
            active.revoked_at = time()
            audit(db,'revoke_review',active.id,actor=f'member:{owner.id}')
            return {'active_share_id':None}
        if active is not None:
            return {'active_share_id':active.id}
        source = stored[0]
        check_dependencies(db,shared_dependencies(source))
        try:
            snapshot = preview(db,source)
        except (ValueError, RuntimeUnavailable, KeyError, OSError):
            raise HTTPException(422, detail='综述的独立审查、原文或引用未通过共享核验。') from None
        except HTTPException as exc:
            if exc.status_code >= 500:
                raise
            raise HTTPException(422, detail='原综述所绑定的审查或来源已不可用。') from None
        digest = fingerprint(snapshot)
        if approved_hash is None:
            return {'active_share_id':None,'preview':snapshot['report'],'preview_sha256':digest}
        if digest != approved_hash:
            raise HTTPException(409, detail='预览内容已变化，请重新核对。')
        identifier = PREFIX+uuid4().hex
        shared_at = time()
        snapshot['report'].update(id=identifier,lab_share={'author':owner.username,'shared_at':shared_at})
        db.add(lab.SharedReview(id=identifier,member_id=owner.id,source_id=source_id,payload=snapshot,
                    content_sha256=fingerprint(snapshot),shared_at=shared_at))
        audit(db,'share_review',identifier,actor=f'member:{owner.id}')
        return {'active_share_id':identifier}


def checked(db, identifier):
    if not lab.enabled():
        raise unavailable()
    lab.actor()
    row = db.get(lab.SharedReview,identifier)
    if row is None:
        raise unavailable()
    return checked_snapshot(db, row)


def checked_snapshot(db, row, pdf_hashes=None):
    if (row.revoked_at is not None or fingerprint(row.payload)!=row.content_sha256
            or row.payload['report']['id']!=row.id):
        raise unavailable()
    snapshot = row.payload
    check_dependencies(db,snapshot['dependencies'])
    documents = {}
    if pdf_hashes is None:
        pdf_hashes = {}
    for item in snapshot['report']['matrix']:
        doc = db.get(PaperDocumentRecord,item['document_id'])
        paper = db.get(PaperRecord,item['paper_id'])
        proof = snapshot['sources'][str(item['paper_id'])]
        if (doc is None or paper is None or doc.paper_id!=paper.id or paper.title!=item['title']
                or paper.doi!=item['doi'] or doc.content_sha256!=item['content_sha256']
                or doc.page_count!=proof['page_count'] or doc.source_type!=proof['source_type']
                or sha256(doc.content.encode()).hexdigest()!=proof['text_sha256']):
            raise unavailable()
        path = None
        named_digest = source_pdf_digest(doc.source_url)
        if named_digest and named_digest != proof['pdf_sha256']:
            raise unavailable()
        if proof['pdf_sha256'] is not None:
            path = local_pdf_path(doc)
            if path is None:
                raise unavailable()
            try:
                if path not in pdf_hashes:
                    pdf_hashes[path] = pdf_digest(path)
            except OSError:
                raise unavailable() from None
            if pdf_hashes[path] != proof['pdf_sha256']:
                raise unavailable()
        documents[paper.id] = (doc, paper, path)
    for ref, entry in snapshot['evidence'].items():
        document, paper, _ = documents[entry['paper_id']]
        try:
            current = check_quote(db,ref,document,paper)
        except ValueError:
            raise unavailable() from None
        if current != entry:
            raise unavailable()
    return snapshot,documents


def listing(*, limit: int, after: str | None):
    if not lab.enabled():
        raise unavailable()
    reader = lab.actor()
    shares = lab.SharedReview
    items = []
    pdf_hashes = {}
    with sharing_transaction(shares) as db:
        query = select(shares).where(shares.revoked_at.is_(None))
        if after is not None:
            cursor = db.get(shares, after)
            if cursor is None:
                raise unavailable()
            query = query.where(tuple_(shares.shared_at, shares.id) < (cursor.shared_at, cursor.id))
        query = query.order_by(shares.shared_at.desc(), shares.id.desc())
        # Verify only as many snapshots as needed for this page and the next-page flag.
        with db.scalars(query.execution_options(yield_per=limit + 1)) as rows:
            for row in rows:
                try:
                    snapshot, _ = checked_snapshot(db, row, pdf_hashes)
                except HTTPException as exc:
                    if exc.status_code == 404:
                        continue
                    raise
                if len(items) == limit:
                    return {'items': items, 'next_cursor': items[-1]['id']}
                report = snapshot['report']
                summary = {'id': row.id, 'title': report['draft']['title'], 'topic': report['topic'],
                           'paper_count': len(report['paper_ids']), 'lab_share': report['lab_share']}
                if row.member_id == reader.id:
                    summary['owned_review_id'] = row.source_id
                items.append(summary)
    return {'items': items, 'next_cursor': None}


def view(identifier):
    if not lab.enabled():
        raise unavailable()
    with sharing_transaction(lab.SharedReview) as db:
        snapshot,_ = checked(db,identifier)
        return snapshot['report']


def source(identifier, ref, *, pdf=False):
    if not lab.enabled():
        raise unavailable()
    with sharing_transaction(lab.SharedReview) as db:
        snapshot,documents = checked(db,identifier)
        if ref not in snapshot['evidence']:
            raise unavailable()
        entry = snapshot['evidence'][ref]
        doc, _, path = documents[entry['paper_id']]
        if not pdf:
            url = f'/api/v1/reviews/{identifier}/evidence/{ref}/pdf' if path else None
            return {**entry,'pdf_file_url':url}
        if path is None:
            raise unavailable()
        try:
            return PdfResponse(doc, path, expected=snapshot['sources'][str(doc.paper_id)]['pdf_sha256'])
        except (OSError, PdfSourceChanged):
            raise unavailable() from None


def exports(report, format):
    draft = ReviewDraft.model_validate(report['draft'])
    if format == 'md':
        markdown = render_review_md(draft,snapshot_papers({**report,'evidence_index':{}}),
                                    citation_index=report['citation_index'])
        share = report['lab_share']
        return markdown+f"\n## 实验室共享版本\n\n- 编号 `{report['id']}`\n- 作者 {share['author']}\n"
    content = StringIO(newline='')
    csv = writer(content)
    csv.writerow(['综述比较结论','原文编号'])
    for point in draft.comparisons:
        csv.writerow([safe_csv_cell(point.claim),' '.join(point_references(point))])
        for paragraph in point.paragraphs:
            csv.writerow([safe_csv_cell(paragraph.text),' '.join(paragraph.evidence_refs)])
    return content.getvalue()
