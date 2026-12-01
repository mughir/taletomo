import pytest
from django.contrib.auth import get_user_model

from taletomo.canon.models import (
    CanonFact,
    Character,
    CharacterRelationship,
    Faction,
    Item,
    Location,
    PlotThread,
    PlotThreadBreadcrumb,
)
from taletomo.context.graph import CanonGraph
from taletomo.context.retrieval import ContextAssembler
from taletomo.planning.models import Chapter, ChapterPlan
from taletomo.planning.services import PlanningService

User = get_user_model()


def _make_project(user, title, target_chapters=6):
    return PlanningService.create_project_with_scaffold(
        owner=user,
        title=title,
        premise="Graph retrieval test chronicle.",
        target_chapters=target_chapters,
    )


@pytest.mark.django_db
def test_canon_graph_shortest_path_and_connected_components():
    user = User.objects.create(username="graph_unit_user")
    project = _make_project(user, "Graph Topology")

    alice = Character.objects.create(project=project, name="Alice", aliases=["Silver Fox"])
    bob = Character.objects.create(project=project, name="Bob")
    hermit = Character.objects.create(project=project, name="Hermit")
    thread = PlotThread.objects.create(project=project, title="The Sunken Vault", setup_chapter=1)
    key = Item.objects.create(
        project=project,
        name="Brass Key",
        current_holder=bob,
        plot_thread=thread,
    )
    rel = CharacterRelationship.objects.create(
        project=project,
        source_character=alice,
        target_character=bob,
        relationship_type="Rival",
        dynamic_status=CharacterRelationship.DynamicStatus.HOSTILE,
    )
    fact = CanonFact.objects.create(
        project=project,
        subject="Silver Fox",
        predicate="knows",
        value="the vault password",
        provenance="Chapter 1",
    )

    graph = CanonGraph.from_entities(
        characters=[alice, bob, hermit],
        relationships=[rel],
        threads=[thread],
        items=[key],
        facts=[fact],
        chapter_number=2,
    )

    path = graph.shortest_path(("character", str(alice.id)), ("thread", str(thread.id)))
    assert path == [
        ("character", str(alice.id)),
        ("character", str(bob.id)),
        ("item", str(key.id)),
        ("thread", str(thread.id)),
    ]
    assert graph.shortest_path(("character", str(alice.id)), ("character", str(hermit.id))) is None

    components = graph.connected_components()
    assert len(components) == 2
    assert len(components[0]) == 5
    assert components[1] == [("character", str(hermit.id))]

    boosts, reasons = graph.expand_scores({("character", str(alice.id)): 6})
    assert boosts[("character", str(bob.id))] > 0
    assert boosts[("character", str(bob.id))] < 6
    assert boosts[("fact", str(fact.id))] > 0
    assert ("character", str(hermit.id)) not in boosts
    assert "Alice" in reasons[("character", str(bob.id))]


@pytest.mark.django_db
def test_graph_expansion_surfaces_connected_rival_under_tight_budget():
    user = User.objects.create(username="graph_budget_user")
    project = _make_project(user, "Graph Tight Budget")

    raven = Character.objects.create(
        project=project,
        name="Raven Nightwhisper",
        role="protagonist",
        goals="Infiltrate the lantern harbor before midnight",
    )
    malakar = Character.objects.create(
        project=project,
        name="Malakar Stone",
        role="antagonist",
        goals="Guard the northern sea wall with iron vigilance",
    )
    CharacterRelationship.objects.create(
        project=project,
        source_character=raven,
        target_character=malakar,
        relationship_type="Sworn Nemesis",
        dynamic_status=CharacterRelationship.DynamicStatus.HOSTILE,
    )

    # Add fillers that would otherwise crowd out a zero-overlap connected character.
    for idx in range(30):
        Character.objects.create(
            project=project,
            name=f"Aaa Harbor Guard {idx:02d}",
            role="neutral",
            goals=(
                "Stands watch along the outer stone pier and logs incoming merchant barges "
                f"with routine paperwork number {idx}"
            ),
        )

    chapter = project.chapters.get(chapter_number=1)
    plan = chapter.plan
    plan.objectives = ["Raven Nightwhisper infiltrates the lantern harbor alone."]
    plan.save()

    package = ContextAssembler.assemble_chapter_context(
        chapter,
        model_context_limit=8000,
        requested_output_tokens=1000,
    )

    assert "Raven Nightwhisper" in package.user_prompt
    assert "Malakar Stone" in package.user_prompt
    assert "Relationship: Raven Nightwhisper is Sworn Nemesis of Malakar Stone" in package.user_prompt

    entries = {e["id"]: e for e in package.manifest.source_entries if e["category"] == "state"}
    assert entries[str(raven.id)]["score"] > entries[str(malakar.id)]["score"] > 0


@pytest.mark.django_db
def test_graph_links_chekhov_items_breadcrumbs_and_respects_anti_leakage():
    user = User.objects.create(username="graph_chekhov_user")
    project = _make_project(user, "Graph Chekhov Novel")

    thread = PlotThread.objects.create(
        project=project,
        title="The Starlight Cipher",
        setup_chapter=1,
        last_mentioned_chapter=2,
    )
    PlotThreadBreadcrumb.objects.create(
        project=project,
        plot_thread=thread,
        chapter_number=2,
        breadcrumb_type=PlotThreadBreadcrumb.BreadcrumbType.CLUE,
        description="The brass astrolabe chimes when pointed north.",
    )
    PlotThreadBreadcrumb.objects.create(
        project=project,
        plot_thread=thread,
        chapter_number=5,
        breadcrumb_type=PlotThreadBreadcrumb.BreadcrumbType.PAYOFF,
        description="Future secret: the cipher opens the sky vault.",
    )

    astrolabe = Item.objects.create(
        project=project,
        name="Celestial Astrolabe",
        description="An antique brass instrument.",
        plot_thread=thread,
        is_destroyed=True,
        destroyed_at_chapter=5,
    )
    unrelated_item = Item.objects.create(
        project=project,
        name="Wooden Spoon",
        description="A plain kitchen utensil.",
    )

    chapter3 = project.chapters.get(chapter_number=3)
    plan, _ = ChapterPlan.objects.get_or_create(chapter=chapter3)
    plan.objectives = ["Decode The Starlight Cipher before dawn."]
    plan.save()

    package = ContextAssembler.assemble_chapter_context(chapter3)

    assert "The brass astrolabe chimes when pointed north." in package.user_prompt
    assert "Future secret: the cipher opens the sky vault." not in package.user_prompt
    assert "Linked Thread: The Starlight Cipher." in package.user_prompt
    assert "Item: Celestial Astrolabe. Status: Intact. Unheld. Linked Thread: The Starlight Cipher." in package.user_prompt
    assert "Destroyed in Ch 5" not in package.user_prompt

    entries = {e["id"]: e for e in package.manifest.source_entries if e["category"] == "state"}
    assert entries[str(astrolabe.id)]["score"] > entries[str(unrelated_item.id)]["score"]
    assert entries[str(unrelated_item.id)]["score"] == 0


@pytest.mark.django_db
def test_graph_boosts_faction_and_alias_facts():
    user = User.objects.create(username="graph_faction_user")
    project = _make_project(user, "Graph Faction Novel")

    kaelen = Character.objects.create(
        project=project,
        name="Kaelen Thorne",
        aliases=["Stormwalker"],
        role="protagonist",
        goals="Cross the glass desert",
    )
    guild = Faction.objects.create(
        project=project,
        name="Aegis Cartographers",
        goals="Chart every shifting dune",
        members=["Kaelen Thorne"],
    )
    alias_fact = CanonFact.objects.create(
        project=project,
        subject="Stormwalker",
        predicate="carries",
        value="a cracked compass",
        provenance="Chapter 1",
        canonical_status=CanonFact.Status.CONFIRMED,
    )

    chapter2 = project.chapters.get(chapter_number=2)
    plan, _ = ChapterPlan.objects.get_or_create(chapter=chapter2)
    plan.objectives = ["Kaelen Thorne crosses the glass desert."]
    plan.save()

    package = ContextAssembler.assemble_chapter_context(chapter2)

    state_entries = {e["id"]: e for e in package.manifest.source_entries if e["category"] == "state"}
    retrieval_entries = {e["id"]: e for e in package.manifest.source_entries if e["category"] == "retrieval"}

    assert state_entries[str(kaelen.id)]["score"] > 0
    assert state_entries[str(guild.id)]["score"] > 0
    assert retrieval_entries[str(alias_fact.id)]["score"] > 0
    assert "a cracked compass" in package.user_prompt


@pytest.mark.django_db
def test_canon_graph_deduplicates_edges_and_skips_unregistered_nodes():
    user = User.objects.create(username="graph_dedup_user")
    project = _make_project(user, "Graph Dedup Novel")

    alice = Character.objects.create(project=project, name="Alice", aliases=["Alice", "Fox"])
    guild = Faction.objects.create(
        project=project,
        name="Watchers",
        members=["Alice", "Fox", "Alice"],
    )
    future_thread = PlotThread.objects.create(
        project=project,
        title="Future Betrayal",
        setup_chapter=5,
    )
    relic = Item.objects.create(
        project=project,
        name="Sun Relic",
        current_holder=alice,
        plot_thread=future_thread,
    )

    # Omit future_thread from threads list (as ContextAssembler does for Ch 2).
    graph = CanonGraph.from_entities(
        characters=[alice],
        factions=[guild],
        threads=[],
        items=[relic],
        chapter_number=2,
    )

    # Future thread must NOT appear as a dangling node in the graph.
    assert ("thread", str(future_thread.id)) not in dict(
        (k, True) for comp in graph.connected_components() for k in comp
    )
    # Alice <-> Watchers (2 directed edges) + Alice <-> Sun Relic (2 directed edges) = 4, no duplicates.
    assert graph.edge_count() == 4


@pytest.mark.django_db
def test_graph_boost_preserves_dense_rrf_tie_order():
    user = User.objects.create(username="graph_rrf_order_user")
    project = _make_project(user, "Graph RRF Order")

    # Both have identical integer score (sparse=0, dense int(0.05*10)=0 or int(0.25*10)=2),
    # yet "Zebra" has much stronger cosine similarity than "Aardvark".
    query_emb = [1.0, 0.0, 0.0, 0.0]
    aardvark = Character.objects.create(
        project=project,
        name="Aardvark",
        role="neutral",
        goals="Minds the orchard",
        embedding=[0.21, 0.97, 0.0, 0.0],
    )
    zebra = Character.objects.create(
        project=project,
        name="Zebra",
        role="neutral",
        goals="Guards the vault",
        embedding=[0.29, 0.95, 0.0, 0.0],
    )
    # Unrelated active graph seed so graph_boosts is non-empty.
    hero = Character.objects.create(
        project=project,
        name="Hero",
        role="protagonist",
        goals="Find the lantern",
        embedding=[0.0, 0.0, 0.0, 0.0],
    )
    sidekick = Character.objects.create(
        project=project,
        name="Sidekick",
        role="ally",
        goals="Watch the road",
        embedding=[0.0, 0.0, 0.0, 0.0],
    )
    CharacterRelationship.objects.create(
        project=project,
        source_character=hero,
        target_character=sidekick,
        relationship_type="Partner",
        dynamic_status=CharacterRelationship.DynamicStatus.FRIENDLY,
    )

    chapter = project.chapters.get(chapter_number=1)
    plan = chapter.plan
    plan.objectives = ["Hero searches for the lantern."]
    plan.save()

    package = ContextAssembler.assemble_chapter_context(chapter, query_embedding=query_emb)

    # Zebra (higher cosine sim, despite alphabetical disadvantage) must still precede Aardvark
    # even when graph_boosts is non-empty!
    zebra_pos = package.user_prompt.index("Character: Zebra")
    aardvark_pos = package.user_prompt.index("Character: Aardvark")
    assert zebra_pos < aardvark_pos
    assert "Character: Sidekick" in package.user_prompt
    assert str(sidekick.id) in {e["id"] for e in package.manifest.source_entries}
    assert str(zebra.id) in {e["id"] for e in package.manifest.source_entries}
    assert str(aardvark.id) in {e["id"] for e in package.manifest.source_entries}
