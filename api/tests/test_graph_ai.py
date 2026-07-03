"""Tests for AI-powered graph entity extraction and graph generation."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.ai.schemas import GraphEntity, GraphEntityExtraction


# ── Task 1.1: Schema tests (RED → GREEN → TRIANGULATE) ──────────

class TestGraphEntitySchema:
    """GraphEntity model creation and validation."""

    def test_create_graph_entity(self):
        """Create a GraphEntity with all required fields."""
        entity = GraphEntity(
            name="Transformer",
            entity_type="technology",
            description="A neural network architecture for sequence modeling",
            evidence="Transformer models have revolutionized NLP",
        )
        assert entity.name == "Transformer"
        assert entity.entity_type == "technology"
        assert entity.description == "A neural network architecture for sequence modeling"
        assert entity.evidence == "Transformer models have revolutionized NLP"

    def test_graph_entity_with_different_types(self):
        """Create entities with different valid entity_type values."""
        entity = GraphEntity(
            name="CRISPR-Cas9",
            entity_type="tool",
            description="Gene editing tool",
            evidence="CRISPR-Cas9 enables precise genome editing",
        )
        assert entity.entity_type == "tool"

        entity2 = GraphEntity(
            name="Deep Learning",
            entity_type="method",
            description="ML method using neural networks",
            evidence="Deep learning approaches have shown promise",
        )
        assert entity2.entity_type == "method"


class TestGraphEntityExtractionSchema:
    """GraphEntityExtraction model with entity lists."""

    def test_empty_extraction(self):
        """GraphEntityExtraction can have an empty entities list."""
        extraction = GraphEntityExtraction(entities=[])
        assert extraction.entities == []

    def test_extraction_with_multiple_entities(self):
        """GraphEntityExtraction holds multiple GraphEntity items."""
        entities = [
            GraphEntity(name="AI", entity_type="concept", description="Artificial Intelligence", evidence="AI is mentioned"),
            GraphEntity(name="Python", entity_type="tool", description="Programming language", evidence="Python is used"),
        ]
        extraction = GraphEntityExtraction(entities=entities)
        assert len(extraction.entities) == 2
        assert extraction.entities[0].name == "AI"
        assert extraction.entities[1].name == "Python"


# ── Task 1.3: Service method tests ────────────────────────────

class TestExtractGraphEntities:
    """AnalysisService.extract_graph_entities method."""

    @pytest.mark.asyncio
    async def test_empty_abstract_returns_empty(self):
        """Empty abstract returns GraphEntityExtraction with no entities and no AI call."""
        from app.ai.service import AnalysisService

        service = AnalysisService(api_key="test-key")
        # Mock _get_client to fail if called — empty abstract should short-circuit
        service._get_client = MagicMock(side_effect=AssertionError("Should not call AI on empty abstract"))

        result = await service.extract_graph_entities(title="Test", abstract="")
        assert isinstance(result, GraphEntityExtraction)
        assert result.entities == []

    @pytest.mark.asyncio
    async def test_whitespace_abstract_returns_empty(self):
        """Whitespace-only abstract is treated as empty."""
        from app.ai.service import AnalysisService

        service = AnalysisService(api_key="test-key")
        service._get_client = MagicMock(
            side_effect=AssertionError("Should not call AI on whitespace-only abstract")
        )

        result = await service.extract_graph_entities(title="Test", abstract="   \n  \t  ")
        assert isinstance(result, GraphEntityExtraction)
        assert result.entities == []

    @pytest.mark.asyncio
    async def test_valid_extraction_calls_ai_client(self):
        """Valid title and abstract calls AIClient.structured."""
        from app.ai.service import AnalysisService

        mock_client = AsyncMock()
        mock_client.structured = AsyncMock(return_value=GraphEntityExtraction(
            entities=[
                GraphEntity(name="GNN", entity_type="technology", description="Graph Neural Network", evidence="GNNs are effective"),
            ]
        ))

        service = AnalysisService(api_key="test-key")
        service._get_client = MagicMock(return_value=mock_client)

        result = await service.extract_graph_entities(
            title="Advances in GNN",
            abstract="Graph Neural Networks (GNNs) are effective for node classification.",
        )

        assert len(result.entities) == 1
        assert result.entities[0].name == "GNN"
        assert result.entities[0].entity_type == "technology"
        mock_client.structured.assert_awaited_once()


# ── Phase 2: Graph generation logic tests ─────────────────────

class TestEntityDedupLogic:
    """Entity deduplication by (name.lower(), entity_type.lower())."""

    @staticmethod
    def _deduplicate_entities(docs_with_entities: list[tuple[str, str, list[GraphEntity]]]) -> dict:
        """Extracted dedup logic for testing — mirrors the generate() approach."""
        from collections import defaultdict

        entity_index: dict[tuple[str, str], dict] = {}
        doc_entity_map: dict[str, set[tuple[str, str]]] = defaultdict(set)

        for doc_id, doc_title, entities in docs_with_entities:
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
                entity_index[key]["docs"].append(doc_id)
                entity_index[key]["evidence"].append(ent.evidence)
                doc_entity_map[doc_id].add(key)

        return {"entity_index": dict(entity_index), "doc_entity_map": dict(doc_entity_map)}

    def test_same_entity_across_docs_is_deduplicated(self):
        """Same entity in 2 docs → 1 entry with 2 doc references."""
        docs = [
            ("doc1", "Title 1", [
                GraphEntity(name="Transformer", entity_type="technology", description="NN architecture", evidence="Transformers are key"),
            ]),
            ("doc2", "Title 2", [
                GraphEntity(name="Transformer", entity_type="technology", description="NN architecture", evidence="Transformer models used"),
            ]),
        ]
        result = self._deduplicate_entities(docs)
        entity_index = result["entity_index"]

        key = ("transformer", "technology")
        assert key in entity_index
        assert len(entity_index[key]["docs"]) == 2
        assert "doc1" in entity_index[key]["docs"]
        assert "doc2" in entity_index[key]["docs"]

    def test_case_insensitive_dedup(self):
        """Entities differing only in case are merged."""
        docs = [
            ("doc1", "Title 1", [
                GraphEntity(name="Transformer", entity_type="technology", description="NN architecture", evidence="Transformers are key"),
            ]),
            ("doc2", "Title 2", [
                GraphEntity(name="transformer", entity_type="technology", description="NN architecture", evidence="transformer models"),
            ]),
        ]
        result = self._deduplicate_entities(docs)
        key = ("transformer", "technology")
        assert key in result["entity_index"]
        assert len(result["entity_index"][key]["docs"]) == 2

    def test_different_types_are_separate(self):
        """Same name but different entity_type → separate entries."""
        docs = [
            ("doc1", "Title 1", [
                GraphEntity(name="Transformer", entity_type="technology", description="NN architecture", evidence="Transformers"),
                GraphEntity(name="Transformer", entity_type="concept", description="A device", evidence="Transformer concept"),
            ]),
        ]
        result = self._deduplicate_entities(docs)
        assert ("transformer", "technology") in result["entity_index"]
        assert ("transformer", "concept") in result["entity_index"]
        assert len(result["entity_index"]) == 2


class TestCentralityCalculation:
    """Centrality score = doc_count / total_docs."""

    @staticmethod
    def _calculate_centrality(doc_count: int, total_docs: int) -> float:
        if total_docs <= 0:
            return 0.0
        return round(doc_count / total_docs, 4)

    def test_entity_in_all_docs(self):
        """Entity mentioned in all docs → centrality = 1.0."""
        assert self._calculate_centrality(5, 5) == 1.0

    def test_entity_in_half_docs(self):
        """Entity mentioned in half the docs → centrality = 0.5."""
        assert self._calculate_centrality(3, 6) == 0.5

    def test_entity_in_single_doc(self):
        """Entity mentioned in 1 document → low centrality."""
        assert self._calculate_centrality(1, 10) == 0.1

    def test_zero_total_docs(self):
        """Edge case: no documents → centrality = 0."""
        assert self._calculate_centrality(0, 0) == 0.0


class TestRelatedToThreshold:
    """Related-to edges only for entities co-occurring in >= 2 docs."""

    @staticmethod
    def _build_related_edges(entity_index: dict, entity_node_map: dict) -> list[tuple]:
        """Mirrors the related_to edge logic from generate()."""
        edges = []
        entity_docs = {key: info["docs"] for key, info in entity_index.items()}
        keys_list = list(entity_index.keys())
        for i in range(len(keys_list)):
            for j in range(i + 1, len(keys_list)):
                key_i = keys_list[i]
                key_j = keys_list[j]
                shared = set(entity_docs[key_i]) & set(entity_docs[key_j])
                if len(shared) >= 2:
                    edges.append((key_i, key_j, len(shared)))
        return edges

    def test_cooccur_in_two_docs_creates_edge(self):
        """Entities co-occurring in ≥2 docs get a related_to edge."""
        entity_index = {
            ("ai", "concept"): {"docs": ["doc1", "doc2", "doc3"]},
            ("ml", "concept"): {"docs": ["doc1", "doc2", "doc4"]},  # shared: doc1, doc2
        }
        edges = self._build_related_edges(entity_index, {})
        assert len(edges) == 1
        assert edges[0][2] == 2  # weight = 2 shared docs

    def test_cooccur_in_one_doc_no_edge(self):
        """Entities co-occurring in only 1 doc → no edge."""
        entity_index = {
            ("ai", "concept"): {"docs": ["doc1"]},
            ("ml", "concept"): {"docs": ["doc1"]},  # shared: only doc1
        }
        edges = self._build_related_edges(entity_index, {})
        assert len(edges) == 0

    def test_no_cooccurrence_no_edge(self):
        """Entities with no shared docs → no edge."""
        entity_index = {
            ("ai", "concept"): {"docs": ["doc1"]},
            ("python", "tool"): {"docs": ["doc2"]},
        }
        edges = self._build_related_edges(entity_index, {})
        assert len(edges) == 0
