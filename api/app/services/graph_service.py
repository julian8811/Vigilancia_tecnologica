"""Graph service — orchestrates AI-powered knowledge-graph generation."""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict
from datetime import datetime, UTC

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from structlog import get_logger

from app.ai.schemas import GraphEntity, GraphEntityExtraction
from app.ai.service import AnalysisService
from app.models.graph import GraphEdge, GraphNode, GraphRun
from app.repositories.graph_repository import GraphEdgeRepository, GraphNodeRepository, GraphRunRepository
from app.repositories.project_repository import ProjectRepository
from app.schemas.graph import (
    GraphEdgeListResponse,
    GraphEdgeResponse,
    GraphGenerateResponse,
    GraphNodeListResponse,
    GraphNodeResponse,
    GraphQueryRequest,
    GraphQueryResponse,
    GraphRunListResponse,
    GraphRunResponse,
)

logger = get_logger(__name__)


class GraphService:
    """Orchestrates knowledge-graph generation via AI entity extraction.

    Flow:
      1. Load documents with abstracts from DB
      2. Create GraphRun record
      3. Import document nodes
      4. Extract entities per document via AI (concurrent, semaphore=5)
      5. Deduplicate entities by (name.lower(), entity_type.lower())
      6. Create entity GraphNode rows
      7. Create "mentions" edges: paper → entity
      8. Create "related_to" edges: entity ↔ entity (co-occurrence >= 2 docs)
      9. Update run stats and mark completed
    """

    def __init__(self, db: AsyncSession) -> None:
        self.db = db
        self.run_repo = GraphRunRepository(db)
        self.node_repo = GraphNodeRepository(db)
        self.edge_repo = GraphEdgeRepository(db)
        self.project_repo = ProjectRepository(db)

    async def generate(self, project_id: uuid.UUID, org_id: uuid.UUID) -> GraphGenerateResponse:
        """Start async graph generation. Returns immediately with run_id."""
        project = await self.project_repo.get_with_org_check(project_id, org_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Proyecto no encontrado")

        from app.models.document import Document
        from sqlalchemy import select
        docs_result = await self.db.execute(
            select(Document).where(Document.project_id == project_id).where(Document.abstract.isnot(None)).limit(200)
        )
        docs = list(docs_result.scalars().all())
        if not docs:
            raise HTTPException(status_code=400, detail="No hay documentos con resúmenes disponibles")

        run = GraphRun(
            project_id=project_id,
            status="running",
            started_at=datetime.now(UTC),
        )
        self.db.add(run)
        await self.db.flush()
        await self.db.refresh(run)
        run_id = run.id

        # Launch background task (non-blocking)
        _background_task = asyncio.create_task(
            self._generate_background(run_id, project_id)
        )

        return GraphGenerateResponse(
            message="Generación de grafo iniciada en segundo plano",
            run_id=run_id,
            status="running",
        )

    async def _generate_background(self, run_id: uuid.UUID, project_id: uuid.UUID) -> None:
        """Process graph generation in the background."""
        from app.db.session import async_session_factory
        from app.models.document import Document
        from sqlalchemy import select

        async with async_session_factory() as db:
            try:
                run = await db.get(GraphRun, run_id)
                if run is None:
                    return

                docs_result = await db.execute(
                    select(Document).where(Document.project_id == project_id).where(Document.abstract.isnot(None)).limit(200)
                )
                docs = list(docs_result.scalars().all())
                if not docs:
                    run.status = "failed"
                    run.error_message = "No hay documentos con resúmenes disponibles"
                    run.finished_at = datetime.now(UTC)
                    await db.flush()
                    return

                # Import document nodes
                papers_imported = await self._import_document_nodes_background(db, run_id)

                # Extract entities via AI (concurrent with semaphore)
                ai_service = AnalysisService()
                semaphore = asyncio.Semaphore(5)

                async def extract_entities(doc: Document) -> list[GraphEntity] | None:
                    if not doc.abstract:
                        return None
                    async with semaphore:
                        try:
                            result = await ai_service.extract_graph_entities(
                                title=doc.title or "",
                                abstract=doc.abstract,
                            )
                            return result.entities
                        except Exception as exc:
                            logger.warning("ai_extraction_failed", doc_id=str(doc.id), error=str(exc))
                            return None

                tasks_list = [extract_entities(doc) for doc in docs]
                results = await asyncio.gather(*tasks_list)
                await ai_service.close()

                # Build entity index
                entity_index: dict[tuple[str, str], dict] = {}
                doc_entity_map: dict[str, set[tuple[str, str]]] = defaultdict(set)

                for doc_idx, doc in enumerate(docs):
                    entities = results[doc_idx]
                    if not entities:
                        continue
                    for ent in entities:
                        key = (ent.name.lower().strip(), ent.entity_type.lower().strip())
                        if key not in entity_index:
                            entity_index[key] = {
                                "name": ent.name.strip(),
                                "entity_type": ent.entity_type.strip(),
                                "docs": [],
                                "evidence": [],
                            }
                        entity_index[key]["docs"].append(str(doc.id))
                        entity_index[key]["evidence"].append(ent.evidence)
                        doc_entity_map[str(doc.id)].add(key)

                if not entity_index:
                    run.status = "failed"
                    run.error_message = "No se pudieron extraer entidades de ningún documento"
                    run.finished_at = datetime.now(UTC)
                    await db.flush()
                    return

                total_docs = len(docs)

                # Create entity nodes
                entity_node_map: dict[tuple[str, str], uuid.UUID] = {}
                for key, info in entity_index.items():
                    centrality = len(info["docs"]) / total_docs if total_docs > 0 else 0.0
                    safe_name = info["name"].lower().replace(" ", "_").replace("/", "_")[:200]
                    ext_id = f"entity_{info['entity_type']}_{safe_name}"

                    node = GraphNode(
                        run_id=run_id,
                        external_node_id=ext_id,
                        label=info["name"][:500],
                        node_type=info["entity_type"][:50],
                        community_id=None,
                        centrality_score=round(centrality, 4),
                        metadata_json={
                            "evidence": info["evidence"][:5],
                            "document_count": len(info["docs"]),
                            "total_documents": total_docs,
                        },
                    )
                    db.add(node)
                    await db.flush()
                    await db.refresh(node)
                    entity_node_map[key] = node.id

                # Build doc → DB id map for edges
                doc_node_map: dict[str, uuid.UUID] = {}
                doc_nodes_result = await db.execute(
                    select(GraphNode).where(
                        GraphNode.run_id == run_id,
                        GraphNode.node_type == "paper",
                    )
                )
                for node in doc_nodes_result.scalars().unique().all():
                    doc_id = node.external_node_id.replace("doc_", "")
                    doc_node_map[doc_id] = node.id

                # Create edges
                edges_imported = 0
                for doc_id, entity_keys in doc_entity_map.items():
                    paper_id = doc_node_map.get(doc_id)
                    if paper_id is None:
                        continue
                    for key in entity_keys:
                        entity_id = entity_node_map.get(key)
                        if entity_id is None:
                            continue
                        edge = GraphEdge(
                            run_id=run_id,
                            source_node_id=paper_id,
                            target_node_id=entity_id,
                            edge_type="mentions",
                            weight=1.0,
                            metadata_json={"doc_id": doc_id},
                        )
                        db.add(edge)
                        edges_imported += 1

                # related_to edges for co-occurrence >= 2
                entity_docs = {key: info["docs"] for key, info in entity_index.items()}
                entity_keys_list = list(entity_index.keys())
                for i in range(len(entity_keys_list)):
                    for j in range(i + 1, len(entity_keys_list)):
                        key_i = entity_keys_list[i]
                        key_j = entity_keys_list[j]
                        shared_docs = set(entity_docs[key_i]) & set(entity_docs[key_j])
                        if len(shared_docs) >= 2:
                            source_id = entity_node_map.get(key_i)
                            target_id = entity_node_map.get(key_j)
                            if source_id and target_id:
                                edge = GraphEdge(
                                    run_id=run_id,
                                    source_node_id=source_id,
                                    target_node_id=target_id,
                                    edge_type="related_to",
                                    weight=float(len(shared_docs)),
                                    metadata_json={
                                        "shared_document_count": len(shared_docs),
                                        "shared_document_ids": list(shared_docs)[:10],
                                    },
                                )
                                db.add(edge)
                                edges_imported += 1

                run.status = "completed"
                run.finished_at = datetime.now(UTC)
                run.node_count = papers_imported + len(entity_node_map)
                run.edge_count = edges_imported
                run.graphify_version = "ai-extraction"
                run.stats = {
                    "nodes_imported": run.node_count,
                    "edges_imported": run.edge_count,
                    "entity_count": len(entity_node_map),
                    "document_count": total_docs,
                    "papers_imported": papers_imported,
                    "extraction_method": "ai-entity-extraction",
                }

                await db.commit()
                logger.info("ai_graph_generation_completed",
                    run_id=run_id, nodes=run.node_count, edges=run.edge_count, documents=total_docs)

            except Exception as exc:
                logger.exception("graph_generation_background_failed", run_id=str(run_id), error=str(exc))
                try:
                    run = await db.get(GraphRun, run_id)
                    if run:
                        run.status = "failed"
                        run.error_message = str(exc)[:500]
                        run.finished_at = datetime.now(UTC)
                        await db.commit()
                except Exception:
                    pass

    async def _import_document_nodes_background(self, db: AsyncSession, run_id: uuid.UUID) -> int:
        """Import source documents as 'paper' nodes for background processing."""
        from app.models.document import Document
        from app.models.graph import GraphRun as GraphRunModel
        from sqlalchemy import select

        run_obj = await db.get(GraphRunModel, run_id)
        if run_obj is None:
            return 0

        project_id = run_obj.project_id
        docs_result = await db.execute(
            select(Document).where(Document.project_id == project_id).where(Document.abstract.isnot(None))
        )
        documents = docs_result.scalars().all()

        imported = 0
        for doc in documents:
            existing = await db.execute(
                select(GraphNode).where(
                    (GraphNode.run_id == run_id) &
                    (GraphNode.external_node_id == f"doc_{doc.id}")
                )
            )
            if existing.scalar_one_or_none():
                continue

            metadata = {
                "title": doc.title or "",
                "abstract": doc.abstract or "",
                "url": doc.url or "",
                "doi": doc.doi or "",
                "authors": doc.authors if isinstance(doc.authors, list) else [],
                "year": doc.publication_year,
                "source": doc.source_name or "",
            }

            paper = GraphNode(
                run_id=run_id,
                external_node_id=f"doc_{doc.id}",
                label=str(doc.title or "Sin título")[:500],
                node_type="paper",
                community_id=None,
                centrality_score=None,
                metadata_json=metadata,
            )
            db.add(paper)
            imported += 1

        return imported

    async def get_latest(self, project_id: uuid.UUID, org_id: uuid.UUID) -> GraphRunResponse | None:
        """Return the most recent completed graph run for a project."""
        project = await self.project_repo.get_with_org_check(project_id, org_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Proyecto no encontrado")

        run = await self.run_repo.get_latest_by_project(project_id)
        if run is None:
            return None
        return GraphRunResponse.model_validate(run)

    async def list_runs(
        self,
        project_id: uuid.UUID,
        org_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> GraphRunListResponse:
        """Paginated list of graph runs for a project."""
        project = await self.project_repo.get_with_org_check(project_id, org_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Proyecto no encontrado")

        items, total = await self.run_repo.list_by_project(project_id, page=page, page_size=page_size)
        total_pages = max(1, (total + page_size - 1) // page_size)
        return GraphRunListResponse(
            items=[GraphRunResponse.model_validate(r) for r in items],
            total=total, page=page, page_size=page_size, total_pages=total_pages,
        )

    async def list_nodes(
        self,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 50,
        node_type: str | None = None,
        search: str | None = None,
        min_centrality: float | None = None,
        community_id: int | None = None,
    ) -> GraphNodeListResponse:
        """Paginated list of graph nodes with filters."""
        run = await self._get_run_with_org_check(run_id, org_id)
        items, total = await self.node_repo.list_by_run(
            run_id,
            page=page,
            page_size=page_size,
            node_type=node_type,
            search=search,
            min_centrality=min_centrality,
            community_id=community_id,
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        return GraphNodeListResponse(
            items=[GraphNodeResponse.model_validate(n) for n in items],
            total=total, page=page, page_size=page_size, total_pages=total_pages,
        )

    async def list_edges(
        self,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        *,
        page: int = 1,
        page_size: int = 50,
        edge_type: str | None = None,
    ) -> GraphEdgeListResponse:
        """Paginated list of graph edges."""
        run = await self._get_run_with_org_check(run_id, org_id)
        items, total = await self.edge_repo.list_by_run(
            run_id, page=page, page_size=page_size, edge_type=edge_type,
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        return GraphEdgeListResponse(
            items=[GraphEdgeResponse.model_validate(e) for e in items],
            total=total, page=page, page_size=page_size, total_pages=total_pages,
        )

    async def query_graph(
        self,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        query: GraphQueryRequest,
    ) -> GraphQueryResponse:
        """Query the knowledge graph with filters."""
        run = await self._get_run_with_org_check(run_id, org_id)

        nodes, total_nodes = await self.node_repo.list_by_run(
            run_id,
            page=1,
            page_size=query.limit or 50,
            node_type=query.node_types[0] if query.node_types else None,
            search=query.search,
            min_centrality=query.min_centrality,
            community_id=query.community_id,
        )

        edges, total_edges = await self.edge_repo.list_by_run(
            run_id,
            page=1,
            page_size=query.limit or 50,
        )

        return GraphQueryResponse(
            nodes=[GraphNodeResponse.model_validate(n) for n in nodes],
            edges=[GraphEdgeResponse.model_validate(e) for e in edges],
            total_nodes=total_nodes,
            total_edges=total_edges,
        )

    async def find_path(
        self,
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        source_node_id: uuid.UUID,
        target_node_id: uuid.UUID,
        max_depth: int = 5,
    ) -> list[GraphEdgeResponse]:
        """BFS path finding between two nodes."""
        run = await self._get_run_with_org_check(run_id, org_id)
        edges = await self.edge_repo.find_path(source_node_id, target_node_id, run_id, max_depth)
        return [GraphEdgeResponse.model_validate(e) for e in edges]

    # ── Internal helpers ──────────────────────────────────────────

    async def get_run(self, run_id: uuid.UUID) -> GraphRun:
        """Fetch a graph run by ID (no org check — caller must verify)."""
        run = await self.run_repo.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Ejecución de grafo no encontrada")
        return run

    async def _get_run_with_org_check(self, run_id: uuid.UUID, org_id: uuid.UUID) -> GraphRun:
        """Verify a graph run belongs to the user's org via its project."""
        run = await self.run_repo.get(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Ejecución de grafo no encontrada")

        project = await self.project_repo.get_with_org_check(run.project_id, org_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Ejecución de grafo no encontrada")

        return run
