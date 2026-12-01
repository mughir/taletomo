from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Tuple

NodeKey = Tuple[str, str]

_RELATIONSHIP_WEIGHTS: Dict[str, float] = {
    "hostile": 1.0,
    "tense": 0.9,
    "complex": 0.85,
    "friendly": 0.7,
    "neutral": 0.5,
}


@dataclass(frozen=True)
class GraphEdge:
    """Typed weighted edge between two canonical entities."""

    source: NodeKey
    target: NodeKey
    relation: str
    weight: float
    description: str = ""


class CanonGraph:
    """In-memory canonical knowledge graph built from TaleTomo's typed models.

    Provides 1-hop relevance propagation, shortest-path queries, and connected
    component inspection without requiring an external graph database.
    """

    def __init__(self) -> None:
        self._adj: Dict[NodeKey, List[GraphEdge]] = defaultdict(list)
        self._edge_keys: set[Tuple[NodeKey, NodeKey, str]] = set()
        self._labels: Dict[NodeKey, str] = {}

    def add_node(self, entity_type: str, entity_id: Any, label: str = "") -> NodeKey:
        """Register a canonical node and return its normalized key."""
        key: NodeKey = (entity_type, str(entity_id))
        if key not in self._adj:
            self._adj[key] = []
        if label:
            self._labels[key] = label
        return key

    def _append_directed_edge(
        self,
        source: NodeKey,
        target: NodeKey,
        relation: str,
        weight: float,
        description: str,
    ) -> None:
        edge_id = (source, target, relation)
        if edge_id in self._edge_keys:
            return
        self._edge_keys.add(edge_id)
        self._adj[source].append(
            GraphEdge(
                source=source,
                target=target,
                relation=relation,
                weight=weight,
                description=description,
            )
        )

    def add_edge(
        self,
        source: NodeKey,
        target: NodeKey,
        relation: str,
        weight: float,
        description: str = "",
        bidirectional: bool = True,
    ) -> None:
        """Add a weighted edge (undirected by default) between two nodes, deduplicated per relation."""
        if source == target or weight <= 0.0:
            return
        self._append_directed_edge(source, target, relation, weight, description)
        if bidirectional:
            self._append_directed_edge(target, source, relation, weight, description)

    def label_of(self, key: NodeKey) -> str:
        """Return the human-readable label for a node key."""
        return self._labels.get(key, f"{key[0]}:{key[1]}")

    def neighbors(self, entity_type: str, entity_id: Any) -> List[GraphEdge]:
        """Return all outgoing edges from a given canonical entity."""
        return list(self._adj.get((entity_type, str(entity_id)), ()))

    def node_count(self) -> int:
        return len(self._adj)

    def edge_count(self) -> int:
        """Return the total number of directed adjacency edges."""
        return sum(len(edges) for edges in self._adj.values())

    @classmethod
    def from_entities(
        cls,
        *,
        characters: Iterable[Any] = (),
        relationships: Iterable[Any] = (),
        locations: Iterable[Any] = (),
        factions: Iterable[Any] = (),
        threads: Iterable[Any] = (),
        items: Iterable[Any] = (),
        facts: Iterable[Any] = (),
        chapter_number: Optional[int] = None,
    ) -> "CanonGraph":
        """Construct a CanonGraph from already-loaded project entities in O(1) DB queries."""
        graph = cls()
        name_index: Dict[str, List[NodeKey]] = defaultdict(list)

        def _index_name(raw_name: Any, key: NodeKey) -> None:
            if not isinstance(raw_name, str):
                return
            normalized = raw_name.strip().lower()
            if normalized and key not in name_index[normalized]:
                name_index[normalized].append(key)

        for char in characters:
            key = graph.add_node("character", char.id, getattr(char, "name", ""))
            _index_name(getattr(char, "name", ""), key)
            for alias in getattr(char, "aliases", None) or []:
                _index_name(alias, key)

        for loc in locations:
            key = graph.add_node("location", loc.id, getattr(loc, "name", ""))
            _index_name(getattr(loc, "name", ""), key)

        for fac in factions:
            key = graph.add_node("faction", fac.id, getattr(fac, "name", ""))
            _index_name(getattr(fac, "name", ""), key)

        for thread in threads:
            graph.add_node("thread", thread.id, getattr(thread, "title", ""))

        for item in items:
            item_key = graph.add_node("item", item.id, getattr(item, "name", ""))
            _index_name(getattr(item, "name", ""), item_key)

            # Respect temporal anti-leakage: only treat an item as destroyed if
            # its destruction chapter is on or before the current chapter.
            is_destroyed_now = bool(getattr(item, "is_destroyed", False))
            destroyed_ch = getattr(item, "destroyed_at_chapter", None)
            if (
                is_destroyed_now
                and chapter_number is not None
                and destroyed_ch is not None
                and destroyed_ch > chapter_number
            ):
                is_destroyed_now = False

            holder_id = getattr(item, "current_holder_id", None)
            if holder_id:
                holder_key: NodeKey = ("character", str(holder_id))
                if holder_key in graph._adj:
                    holder_name = graph.label_of(holder_key)
                    graph.add_edge(
                        holder_key,
                        item_key,
                        relation="holds_item",
                        weight=0.55 if is_destroyed_now else 0.9,
                        description=f"held by {holder_name}",
                    )

            loc_id = getattr(item, "current_location_id", None)
            if loc_id:
                loc_key: NodeKey = ("location", str(loc_id))
                if loc_key in graph._adj:
                    loc_name = graph.label_of(loc_key)
                    graph.add_edge(
                        loc_key,
                        item_key,
                        relation="located_item",
                        weight=0.45 if is_destroyed_now else 0.7,
                        description=f"located at {loc_name}",
                    )

            thread_id = getattr(item, "plot_thread_id", None)
            if thread_id:
                thread_key: NodeKey = ("thread", str(thread_id))
                if thread_key in graph._adj:
                    thread_title = graph.label_of(thread_key)
                    graph.add_edge(
                        thread_key,
                        item_key,
                        relation="thread_item",
                        weight=0.9,
                        description=f"linked to plot thread '{thread_title}'",
                    )

        for rel in relationships:
            src_id = getattr(rel, "source_character_id", None)
            tgt_id = getattr(rel, "target_character_id", None)
            if not src_id or not tgt_id:
                continue
            src_key: NodeKey = ("character", str(src_id))
            tgt_key: NodeKey = ("character", str(tgt_id))
            if src_key not in graph._adj or tgt_key not in graph._adj:
                continue
            status = getattr(rel, "dynamic_status", "neutral")
            weight = _RELATIONSHIP_WEIGHTS.get(status, 0.5)
            rel_type = getattr(rel, "relationship_type", "connected")
            graph.add_edge(
                src_key,
                tgt_key,
                relation=f"relationship:{status}",
                weight=weight,
                description=f"{rel_type} ({status})",
            )

        for fac in factions:
            fac_key: NodeKey = ("faction", str(fac.id))
            for member_name in getattr(fac, "members", None) or []:
                if not isinstance(member_name, str):
                    continue
                for target_key in name_index.get(member_name.strip().lower(), ()):
                    if target_key[0] == "character":
                        graph.add_edge(
                            fac_key,
                            target_key,
                            relation="faction_member",
                            weight=0.75,
                            description=f"member of {fac.name}",
                        )
            for ally_name in getattr(fac, "alliances", None) or []:
                if not isinstance(ally_name, str):
                    continue
                for target_key in name_index.get(ally_name.strip().lower(), ()):
                    if target_key[0] == "faction":
                        graph.add_edge(
                            fac_key,
                            target_key,
                            relation="faction_alliance",
                            weight=0.6,
                            description=f"allied with {fac.name}",
                        )

        for fact in facts:
            fact_key = graph.add_node("fact", fact.id, getattr(fact, "subject", ""))
            subj_norm = str(getattr(fact, "subject", "")).strip().lower()
            if not subj_norm:
                continue
            for entity_key in name_index.get(subj_norm, ()):
                if entity_key[0] != "fact":
                    graph.add_edge(
                        entity_key,
                        fact_key,
                        relation="fact_about",
                        weight=0.8,
                        description=f"canon fact about {graph.label_of(entity_key)}",
                    )

        return graph

    def expand_scores(
        self,
        seed_scores: Dict[NodeKey, int],
        hop_decay: float = 0.6,
    ) -> Tuple[Dict[NodeKey, int], Dict[NodeKey, str]]:
        """Propagate 1-hop relevance boosts from positive-score seed nodes.

        Only nodes directly reachable from a positive-score seed receive a boost,
        and boosted scores remain strictly below high-scoring seeds so direct
        contract matches retain priority.
        """
        boosts: Dict[NodeKey, int] = {}
        reasons: Dict[NodeKey, str] = {}

        for seed_key, s_score in seed_scores.items():
            if s_score <= 0:
                continue
            seed_label = self.label_of(seed_key)
            for edge in self._adj.get(seed_key, ()):
                raw_boost = int(round(s_score * edge.weight * hop_decay))
                if s_score >= 2:
                    boost = min(s_score - 1, max(1, raw_boost))
                else:
                    boost = 1

                if boost > boosts.get(edge.target, 0):
                    boosts[edge.target] = boost
                    reasons[edge.target] = (
                        f"via {seed_label} ({edge.description})"
                        if edge.description
                        else f"via {seed_label}"
                    )

        return boosts, reasons

    def shortest_path(
        self, source: NodeKey, target: NodeKey, max_depth: int = 4
    ) -> Optional[List[NodeKey]]:
        """Find the shortest path between two canonical nodes using BFS."""
        if source == target:
            return [source]
        if source not in self._adj or target not in self._adj:
            return None

        queue: deque[Tuple[NodeKey, List[NodeKey]]] = deque([(source, [source])])
        visited = {source}
        while queue:
            current, path = queue.popleft()
            if len(path) - 1 >= max_depth:
                continue
            for edge in self._adj.get(current, ()):
                if edge.target == target:
                    return [*path, target]
                if edge.target not in visited:
                    visited.add(edge.target)
                    queue.append((edge.target, [*path, edge.target]))
        return None

    def connected_components(self) -> List[List[NodeKey]]:
        """Return connected node clusters sorted largest-first."""
        visited = set()
        components: List[List[NodeKey]] = []
        for node in self._adj:
            if node in visited:
                continue
            comp: List[NodeKey] = []
            queue = deque([node])
            visited.add(node)
            while queue:
                curr = queue.popleft()
                comp.append(curr)
                for edge in self._adj.get(curr, ()):
                    if edge.target not in visited:
                        visited.add(edge.target)
                        queue.append(edge.target)
            components.append(comp)
        components.sort(key=len, reverse=True)
        return components
