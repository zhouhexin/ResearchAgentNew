"""Read bounded local materials and preserve source identity for dialogue runs."""
import hashlib
import os
import re

from sqlalchemy import exists, func, or_, select, tuple_
from sqlalchemy.exc import SQLAlchemyError

from agent.runtime_snapshot import RuntimeUnavailable
from api import documents
from api.analysis_results import load_results, with_current_state
from storage.database import make_db
from storage.db_models import DocumentChunkRecord, PaperDocumentRecord, PaperRecord
from storage.venue_models import PaperPublicationRecord, VenueRecord


class LibraryQueryError(RuntimeError):
    pass


def terms_for(intent, plan):
    values = [*intent['terms'], *plan.get('search_queries', [])]
    terms = []
    for value in values:
        terms.extend([value.strip(), *re.split(r'[\s,，;；]+', value.strip())])
    return list(dict.fromkeys(term[:90] for term in terms if len(term) >= 2))[:16]


def match_terms(column, terms):
    return or_(*(column.contains(term, autoescape=True) if column is DocumentChunkRecord.text
                 else column.icontains(term, autoescape=True) for term in terms))


def library_documents(session, paper_ids, analyses, *, fixed_text):
    doc = PaperDocumentRecord
    pinned = [(paper_id, analysis['document']['id']) for paper_id, analysis in analyses.items()]
    defaults = [paper_id for paper_id in paper_ids if paper_id not in analyses]
    latest = select(doc.id.label('document_id'), func.row_number().over(
        partition_by=doc.paper_id, order_by=((doc.source_type=='pdf').desc(),doc.id.desc())).label('position')
    ).where(doc.paper_id.in_(defaults)).subquery()
    has_chunks = exists(select(DocumentChunkRecord.id).where(DocumentChunkRecord.document_id == doc.id))
    fields = [doc.paper_id, doc.id, doc.content_sha256]
    if fixed_text:
        fields.append(doc.content)
    rows = session.execute(select(*fields).where(
        or_(tuple_(doc.paper_id,doc.id).in_(pinned), doc.id.in_(select(latest.c.document_id).where(latest.c.position == 1))),
        has_chunks))
    return {row.paper_id:row for row in rows}


def library(scope, terms, explicit_ids, *, fixed_text=False):
    engine = None
    try:
        engine, Session = make_db(os.environ['DATABASE_URL'])
        with Session() as session:
            chunks = (exists(select(DocumentChunkRecord.id).join(PaperDocumentRecord)
                             .where(PaperDocumentRecord.paper_id == PaperRecord.id,
                                    match_terms(DocumentChunkRecord.text,terms)))
                      if terms else False)
            stmt = select(PaperRecord).where(exists(select(PaperDocumentRecord.id).where(
                PaperDocumentRecord.paper_id == PaperRecord.id,
                exists(select(DocumentChunkRecord.id).where(DocumentChunkRecord.document_id == PaperDocumentRecord.id)))))
            slugs = scope.get('venue_slugs') or ([scope['venue_slug']] if scope.get('venue_slug') else [])
            if slugs or scope.get('verified_main_only'):
                publication = select(PaperPublicationRecord.id).join(VenueRecord).where(
                    PaperPublicationRecord.paper_id == PaperRecord.id)
                if slugs:
                    publication = publication.where(VenueRecord.slug.in_(slugs))
                if scope.get('verified_main_only'):
                    publication = publication.where(PaperPublicationRecord.verification_status=='official_verified',
                        PaperPublicationRecord.track.in_(['main','journal']))
                if scope.get('start_year'):
                    publication = publication.where(PaperPublicationRecord.publication_year >= scope['start_year'])
                if scope.get('end_year'):
                    publication = publication.where(PaperPublicationRecord.publication_year <= scope['end_year'])
                stmt = stmt.where(exists(publication))
            else:
                if scope.get('start_year'):
                    stmt = stmt.where(PaperRecord.year >= scope['start_year'])
                if scope.get('end_year'):
                    stmt = stmt.where(PaperRecord.year <= scope['end_year'])
            if explicit_ids:
                stmt = stmt.where(PaperRecord.id.in_(explicit_ids))
            elif terms:
                stmt = stmt.where(or_(match_terms(PaperRecord.title,terms),
                    match_terms(PaperRecord.abstract,terms),chunks))
            if terms and not explicit_ids:
                stmt = stmt.order_by(match_terms(PaperRecord.title,terms).desc(),
                                     match_terms(PaperRecord.abstract,terms).desc())
            records = session.scalars(stmt.order_by(PaperRecord.id.desc()).limit(40)).all()
            if not records:
                return []
            paper_ids = [paper.id for paper in records]
            analyses = {}
            for analysis in with_current_state(load_results(paper_ids=paper_ids),session):
                if analysis['is_current']:
                    analyses.setdefault(analysis['paper']['id'], analysis)
            documents_by_paper = library_documents(session, paper_ids, analyses, fixed_text=fixed_text)
            result = []
            for paper in records:
                analysis = analyses.get(paper.id)
                document = documents_by_paper.get(paper.id)
                if document is not None:
                    row={'paper_id':paper.id,'title':paper.title,'year':paper.year,
                        'abstract':(paper.abstract or '')[:850],'analysis_id':analysis['id'] if analysis else None,
                        'document_id':document.id,'document_sha256':document.content_sha256}
                    if fixed_text:
                        row['document_text_sha256']=hashlib.sha256(document.content.encode()).hexdigest()
                    result.append(row)
            return result
    except SQLAlchemyError as exc:
        raise LibraryQueryError('查询站内文献库失败，请检查后端数据库连接后重新发起研究。') from exc
    finally:
        if engine is not None:
            engine.dispose()


def evidence_for(selection, terms, exclude=()):
    """Select full chunks with a small per-paper quota and verify them against the saved document."""
    engine, Session = make_db(os.environ['DATABASE_URL'])
    result = []
    try:
        with Session() as session:
            for fixed in selection:
                paper_id = fixed['paper_id']
                paper = session.get(PaperRecord,paper_id)
                document = session.get(PaperDocumentRecord,fixed['document_id'])
                if (paper is None or paper.title != fixed['title'] or document is None
                        or document.paper_id != paper_id or document.content_sha256 != fixed['document_sha256']):
                    raise RuntimeUnavailable('本轮选定的全文已变化，请重新研究。')
                analysis = next((row for row in load_results(paper_id)
                                 if row['id'] == fixed['analysis_id']), None) if fixed['analysis_id'] else None
                text_hash = hashlib.sha256(document.content.encode()).hexdigest()
                if fixed.get('document_text_sha256',text_hash)!=text_hash:
                    raise RuntimeUnavailable('本轮固定全文的文本指纹已变化，请新建任务。')
                chunks = session.scalars(select(DocumentChunkRecord).where(DocumentChunkRecord.document_id==document.id)
                    .order_by(DocumentChunkRecord.chunk_index)).all()
                preferred = set(analysis['evidence_index']) if analysis else set()
                def rank(chunk):
                    return (sum(term.casefold() in chunk.text.casefold() for term in terms),
                            f'E{chunk.id}' in preferred, -chunk.chunk_index)
                eligible = (chunk for chunk in chunks if f'P{paper_id}:E{chunk.id}' not in exclude and len(chunk.text)<=4500)
                selected = sorted(eligible,key=rank,reverse=True)[:4]
                pdf_url = documents.pdf_preview_url(document, chunks=selected) if selected else None
                for chunk in selected:
                    value = documents.evidence_payload(chunk,document,paper,preview=False)
                    if value['verification'] != 'location_verified':
                        raise RuntimeUnavailable('原文证据位置未通过核验。')
                    value.update(evidence_id=f'P{paper_id}:E{chunk.id}', pdf_file_url=pdf_url,
                                 document_sha256=document.content_sha256,
                                 document_text_sha256=text_hash)
                    value.pop('source_url',None)
                    result.append(value)
    finally:
        engine.dispose()
    return result


def verify_selection(selection):
    engine, Session = make_db(os.environ['DATABASE_URL'])
    try:
        with Session() as session:
            for fixed in selection:
                paper=session.get(PaperRecord,fixed['paper_id'])
                document=session.get(PaperDocumentRecord,fixed['document_id'])
                if (not paper or paper.title!=fixed['title'] or not document or document.paper_id!=paper.id
                        or document.content_sha256!=fixed['document_sha256']
                        or hashlib.sha256(document.content.encode()).hexdigest()!=fixed['document_text_sha256']):
                    raise RuntimeUnavailable('SOP 固定的论文原文已变化，请发起新任务。')
    finally:
        engine.dispose()


def verify_evidence(evidence):
    if not evidence:
        return
    engine, Session = make_db(os.environ['DATABASE_URL'])
    try:
        with Session() as session:
            text_hashes = {}
            for item in evidence:
                document = session.get(PaperDocumentRecord,item['document_id'])
                chunk = session.get(DocumentChunkRecord,item['id'])
                paper = session.get(PaperRecord,item['paper_id'])
                if document is not None and document.id not in text_hashes:
                    text_hashes[document.id] = hashlib.sha256(document.content.encode()).hexdigest()
                if (paper is None or paper.title != item['paper_title'] or document is None or chunk is None
                        or document.paper_id != item['paper_id'] or document.page_count != item['page_count']
                        or item['evidence_id'] != f"P{item['paper_id']}:E{item['id']}"
                        or chunk.document_id != document.id or document.content_sha256 != item['document_sha256']
                        or text_hashes[document.id] != item['document_text_sha256']
                        or not 0 <= chunk.start_char < chunk.end_char <= len(document.content)
                        or chunk.text != item['text'] or chunk.page_number != item['page_number']
                        or chunk.start_char != item['start_char'] or chunk.end_char != item['end_char']
                        or document.content[chunk.start_char:chunk.end_char] != item['text']):
                    raise RuntimeUnavailable('原文证据已变化，请重新研究。')
    finally:
        engine.dispose()
