"""Collection : lecture tolérante, doublons, mode collection des jours de l'année."""

from __future__ import annotations

from datetime import UTC

import httpx
import pytest

from src.core.api import WikiMastersAPI
from tests.test_integration import make_client, make_context


def copy(oid: str, card: str, title: str | None = None) -> dict:
    return {"id": oid, "card_id": card, "card": {"id": card, "wikipedia_title": title or card, "rarity": "C"}}


@pytest.mark.asyncio
async def test_collection_read_survives_changes_during_paging(tmp_path):
    """Une carte gagnée pendant la lecture décale les pages : l'exemplaire revu est ignoré."""
    page0 = [copy(f"o{i}", f"c{i}") for i in range(50)]
    page1 = [copy("o49", "c49"), copy("o50", "c50")]  # o49 revu à cause du décalage

    def handler(request):
        page = int(request.url.params["page"])
        return httpx.Response(200, json={"collection": page0 if page == 0 else page1})

    client, _ = make_client(tmp_path, handler)
    rows = await WikiMastersAPI(client).load_collection()
    assert [r.id for r in rows] == [f"o{i}" for i in range(51)]


@pytest.mark.asyncio
async def test_duplicates_priced_within_quota(tmp_path):
    """Pas plus de DUPLICATES_QUOTES_PER_RUN cotes demandées ; les autres cartes : ventes observées."""
    from src.workers.inventory_manager import InventoryManager, select_for_sale
    from tests.test_integration import seed_observed
    from tests.test_session import cookie_for

    rows = [copy("a1", "A"), copy("a2", "A"), copy("a3", "A"), copy("b1", "B"), copy("b2", "B"),
            copy("c1", "C"), copy("c2", "C")]
    lookups = []

    def handler(request):
        if request.url.path == "/api/my-collection":
            return httpx.Response(200, json={"collection": rows})
        if request.url.path == "/api/trades":
            return httpx.Response(200, json={"trades": []})
        if request.url.path.endswith("/sales"):
            lookups.append(request.url.path)
            return httpx.Response(200, json={"summary": {"C": {"average": 80}}})
        raise AssertionError(f"route inattendue {request.url}")

    client, notifier = make_client(tmp_path, handler, duplicates_quotes_per_run=1)
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    await seed_observed(db, "B", [60, 70])
    inv = InventoryManager(ctx)
    groups, excluded, quotes, _ = await inv.snapshot()
    assert len(lookups) == 1  # A (3 exemplaires, prioritaire) : la cote seule, 1 seule carte
    assert quotes["C"] == {}  # ni cote ni vente observée : ignorée ce passage
    sales = select_for_sale(groups, quotes, excluded, client.settings)
    assert sorted((c.owned.catalog_id, c.price) for c in sales) == [("A", 80), ("A", 80), ("B", 65)]
    await db.close()


@pytest.mark.asyncio
async def test_live_messages_have_no_dry_run_prefix():
    import json

    from src.core.notifier import DiscordNotifier, Level, _Message

    titles = []

    def handler(request):
        titles.append(json.loads(request.content)["embeds"][0]["title"])
        return httpx.Response(204)

    notifier = DiscordNotifier("https://discord.test/webhook", dry_run=True)
    notifier._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await notifier._deliver(_Message(Level.SUCCESS, "Tirage remarquable !", "", {}, live=True))
    await notifier._deliver(_Message(Level.INFO, "Enchère simulée", ""))
    assert titles == ["Tirage remarquable !", "[DRY RUN] Enchère simulée"]


def test_year_days_and_title_keys():
    from src.workers.collection import collection_key, year_days

    days = year_days()
    assert len(days) == 366 and days[0] == "1er janvier" and "29 février" in days and days[-1] == "31 décembre"
    assert collection_key("1er Janvier") == collection_key("1 janvier") == "1 janvier"
    assert collection_key("14 Octobre") == "14 octobre"


@pytest.mark.asyncio
async def test_collection_refresh_finds_owned_days(tmp_path):
    from src.workers.collection import refresh

    def handler(request):
        q = request.url.params.get("q", "")
        rows = {"janvier": [copy("o1", "d1", "1er janvier"), copy("o2", "d1", "1er janvier"),
                            copy("o3", "r1", "Révolution de janvier"), copy("o4", "d3", "3 Janvier")],
                "octobre": [copy("o5", "d14", "14 octobre"), copy("o6", "x", "14 octobre 1066")]}.get(q, [])
        return httpx.Response(200, json={"collection": rows})

    client, notifier = make_client(tmp_path, handler, collection_sets=["jours"])
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    state = await refresh(ctx)
    assert state["owned"] == ["1 janvier", "14 octobre", "3 janvier"] and len(state["missing"]) == 363
    assert state["unmatched"] == ["14 octobre 1066"]
    assert (await db.kv_get("collection"))["total"] == 366
    await db.close()


@pytest.mark.asyncio
async def test_sniper_completes_collection_one_auction_at_a_time(tmp_path):
    from datetime import datetime, timedelta

    from src.workers.auction_sniper import AuctionSniper

    now = datetime.now(UTC)

    def sale(aid, title, base, seconds):
        return {"id": aid, "card": {"id": f"card-{title}", "wikipedia_title": title, "rarity": "R"},
                "seller_id": "22222222-2222-2222-2222-222222222222", "status": "active",
                "end_at": (now + timedelta(seconds=seconds)).isoformat(), "base_amount": base,
                "current_bid": None, "current_bidder_id": None}

    market = [sale("a1", "14 octobre", 20, 15), sale("a2", "14 octobre", 10, 16), sale("a3", "2 mars", 80, 15),
              sale("a4", "3 mars", 30, 15)]

    def handler(request):
        if request.url.path == "/api/wikibidous":
            return httpx.Response(200, json={"balance": 3000})
        if "mine" in request.url.params:
            return httpx.Response(200, json={"bidding": [], "selling": []})
        if request.url.path == "/api/marketplace/mine":
            return httpx.Response(200, json={"sellingCount": 0, "maxConcurrentAuctions": 5})
        if request.url.path == "/api/marketplace":
            return httpx.Response(200, json={"auctions": market, "hasMore": False})
        if request.url.path.endswith("/sales"):
            return httpx.Response(404, json={})
        raise AssertionError(f"route inattendue {request.url}")

    client, notifier = make_client(tmp_path, handler, collection_sets=["jours"], collection_max_price=50)
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    await db.kv_set("collection", {"owned": ["3 mars"], "missing": ["14 octobre", "2 mars"], "total": 366})
    sniper = AuctionSniper(ctx)
    await sniper.setup()
    await sniper.step()
    rows = await db._all("SELECT auction_id, amount, reason FROM bids")
    # 14 octobre : une seule des deux ventes ; 2 mars : 80 > 50 WB ; 3 mars : déjà possédé.
    assert len(rows) == 1 and rows[0]["auction_id"] in ("a1", "a2") and rows[0]["reason"].startswith("collection")
    await sniper.step()
    assert len(await db._all("SELECT * FROM bids")) == 1  # pas de mise sur l'autre vente du 14 octobre
    await db._exec("UPDATE bids SET status = 'sim_won', closed = 1")
    await sniper._load_collection()
    assert "14 octobre" not in sniper._collection_missing  # gagnée : plus recherchée
    await db.close()


@pytest.mark.asyncio
async def test_owned_days_get_the_date_tag(tmp_path):
    import json as jsonlib

    from src.workers.collection import refresh
    from tests.test_session import cookie_for

    inserted = []

    def day(oid, title, tags=(), starred=False):
        row = copy(oid, f"card-{title}", title)
        row.update(tags=[{"id": 1, "name": t} for t in tags], starred=starred)
        return row

    def handler(request):
        if request.url.host.endswith("supabase.co"):
            assert request.headers["apikey"] == "anon-key" and request.headers["authorization"] == "Bearer a1"
            if request.method == "GET":
                assert request.url.path == "/rest/v1/tags"
                return httpx.Response(200, json=[{"id": 3, "name": "Pokémon"}, {"id": 7, "name": "Date"}])
            inserted.append(jsonlib.loads(request.content))
            return httpx.Response(201)
        rows = {"janvier": [day("o1", "1er janvier"), day("o2", "1er janvier", starred=True),
                            day("o3", "2 janvier", tags=["date"])]}.get(request.url.params.get("q", ""), [])
        return httpx.Response(200, json={"collection": rows})

    client, notifier = make_client(tmp_path, handler, dry_run=False, collection_sets=["Jours"],
                                   supabase_anon_key="anon-key", wm_cookie=cookie_for("a1", "r1", 3600))
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    state = await refresh(ctx)
    assert state["owned"] == ["1 janvier", "2 janvier"] and state["unknown_sets"] == []
    # 1er janvier : l'exemplaire favori est étiqueté ; 2 janvier l'est déjà.
    assert inserted == [{"user_card_id": "o2", "tag_id": 7}] and state["tagged"] == 1 and state["to_tag"] == 0
    await db.close()


@pytest.mark.asyncio
async def test_collection_from_file_reads_everything_and_uses_its_own_tag(tmp_path, monkeypatch):
    """Une collection de config/collections.yaml : toute la collection est lue (requêtes de fond), son
    avancement est suivi à part et son étiquette est posée sur ses cartes, celle des jours sur les jours."""
    import json as jsonlib

    from src.workers import collection
    from tests.test_session import cookie_for

    path = tmp_path / "collections.yaml"
    path.write_text("elements:\n  nom: Éléments chimiques\n  etiquette: élément\n"
                    "  titres: [Hydrogène, Hélium, Mercure (chimie)]\n", encoding="utf-8")
    monkeypatch.setattr(collection, "COLLECTIONS_FILE", path)
    queries, inserted = [], []

    def handler(request):
        if request.url.host.endswith("supabase.co"):
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": 7, "name": "date"}, {"id": 9, "name": "Élément"}])
            inserted.append(jsonlib.loads(request.content))
            return httpx.Response(201)
        queries.append(request.url.params.get("q", ""))
        return httpx.Response(200, json={"collection": [copy("o1", "h", "Hydrogène"), copy("o2", "m", "Mercure"),
                                                         copy("o3", "d", "1er janvier")]})

    client, notifier = make_client(tmp_path, handler, dry_run=False, collection_sets=["Jours", "elements", "pays"],
                                   supabase_anon_key="anon-key", wm_cookie=cookie_for("a1", "r1", 3600))
    ctx = await make_context(tmp_path, client, notifier)
    state = await collection.refresh(ctx)
    assert queries == [""]  # une seule lecture complète, pas de recherche par mois
    assert state["owned"] == ["1 janvier", "hydrogene"] and state["unknown_sets"] == ["pays"]
    assert state["sets"] == {"Jours de l'année": [1, 366], "Éléments chimiques": [1, 3]}
    assert sorted(i["tag_id"] for i in inserted) == [7, 9] and state["tagged"] == 2
    assert "elements" in collection.unknown_text(client.settings, ["pays"])
    await ctx.db.close()


def test_completion_tracks_when_each_card_was_obtained():
    from datetime import datetime, timedelta

    from src.workers.collection import first_owned, progress_lines

    now = datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    first = first_owned({}, {"1 janvier", "2 janvier"}, now - timedelta(days=10))
    assert first == {"1 janvier": None, "2 janvier": None}  # déjà là au 1er relevé : date inconnue
    later = first_owned({"first_owned": first}, {"1 janvier", "2 janvier", "14 octobre"}, now - timedelta(days=1))
    assert later["14 octobre"] == (now - timedelta(days=1)).isoformat() and later["1 janvier"] is None
    state = {"owned": sorted(later), "total": 368, "first_owned": later,
             "sets": {"Jours de l'année": [3, 366], "Titres": [0, 2]}}
    assert progress_lines(state, {"14 octobre": "14 octobre"}, now) == [
        "Jours de l'année : 3/366 (0,8 %)", "Titres : 0/2 (0,0 %)", "+1 en 7 jours : 14 octobre (14/10)"]


@pytest.mark.asyncio
async def test_profile_command_reads_the_rpc_and_hides_personal_fields(tmp_path):
    from src.main import profile_text
    from tests.test_session import cookie_for

    def handler(request):
        assert request.url.host.endswith("supabase.co") and request.url.path == "/rest/v1/rpc/get_my_profile"
        assert request.method == "POST" and request.headers["authorization"] == "Bearer a1"
        return httpx.Response(200, json={"packs_remaining": 3, "pity_counter": 7, "email": "moi@exemple.fr"})

    client, _ = make_client(tmp_path, handler, supabase_anon_key="anon-key", wm_cookie=cookie_for("a1", "r1", 3600))
    status, data = await client.supabase("POST", "rpc/get_my_profile", json_body={})
    text = profile_text(data)
    assert status == 200 and "pity_counter = 7" in text and "packs_remaining = 3" in text
    assert "email = ***" in text and "exemple.fr" not in text
    assert "Réponse inattendue" in profile_text(None)


@pytest.mark.asyncio
async def test_tag_moves_to_the_highest_rarity_copy(tmp_path):
    import json as jsonlib

    from src.workers.collection import refresh
    from tests.test_session import cookie_for

    calls = []

    def day(oid, title, rarity, tags=()):
        row = copy(oid, f"card-{title}", title)
        row.update(snapshot_rarity=rarity, tags=[{"id": 7, "name": t} for t in tags])
        return row

    def handler(request):
        if request.url.host.endswith("supabase.co"):
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": 7, "name": "Date"}])
            calls.append((request.method, jsonlib.loads(request.content) if request.content
                          else dict(request.url.params)))
            return httpx.Response(201 if request.method == "POST" else 204)
        rows = {"janvier": [day("o1", "1er janvier", "R", tags=["date"]), day("o2", "1er janvier", "SR"),
                            day("o3", "2 janvier", "UR", tags=["date"])]}.get(request.url.params.get("q", ""), [])
        return httpx.Response(200, json={"collection": rows})

    client, notifier = make_client(tmp_path, handler, dry_run=False, collection_sets=["jours"],
                                   supabase_anon_key="anon-key", wm_cookie=cookie_for("a1", "r1", 3600))
    ctx = await make_context(tmp_path, client, notifier)
    state = await refresh(ctx)
    assert state["best"] == {"1 janvier": "SR", "2 janvier": "UR"}
    # Le SR gagné reprend l'étiquette, puis le R la perd (il peut partir).
    assert calls == [("POST", {"user_card_id": "o2", "tag_id": 7}),
                     ("DELETE", {"user_card_id": "eq.o1", "tag_id": "eq.7"})]
    assert state["tagged"] == 1 and state["untagged"] == 1
    await ctx.db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("upgrade", [True, False])
async def test_sniper_bids_on_a_higher_rarity_of_an_owned_card(tmp_path, upgrade):
    from datetime import datetime, timedelta

    from src.workers.auction_sniper import AuctionSniper

    now = datetime.now(UTC)

    def sale(aid, title, rarity, base):
        return {"id": aid, "card": {"id": f"card-{title}", "wikipedia_title": title, "rarity": rarity},
                "seller_id": "22222222-2222-2222-2222-222222222222", "status": "active",
                "end_at": (now + timedelta(seconds=15)).isoformat(), "base_amount": base,
                "current_bid": None, "current_bidder_id": None}

    market = [sale("a1", "3 mars", "R", 10), sale("a2", "3 mars", "SR", 20), sale("a3", "4 mars", "SR", 20)]

    def handler(request):
        if request.url.path == "/api/wikibidous":
            return httpx.Response(200, json={"balance": 3000})
        if "mine" in request.url.params:
            return httpx.Response(200, json={"bidding": [], "selling": []})
        if request.url.path == "/api/marketplace/mine":
            return httpx.Response(200, json={"sellingCount": 0, "maxConcurrentAuctions": 5})
        if request.url.path == "/api/marketplace":
            return httpx.Response(200, json={"auctions": market, "hasMore": False})
        if request.url.path.endswith("/sales"):
            return httpx.Response(404, json={})
        raise AssertionError(f"route inattendue {request.url}")

    client, notifier = make_client(tmp_path, handler, collection_sets=["jours"], collection_max_price=50,
                                   collection_upgrade=upgrade)
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    await db.kv_set("collection", {"owned": ["3 mars", "4 mars"], "missing": [], "total": 366,
                                   "best": {"3 mars": "R", "4 mars": "UR"}})
    sniper = AuctionSniper(ctx)
    await sniper.setup()
    await sniper.step()
    rows = await db._all("SELECT id, auction_id, title, rarity, reason FROM bids")
    if not upgrade:
        assert rows == [] and sniper._collection_best == {}
        await db.close()
        return
    # 3 mars : le SR monte le R possédé, le R n'apporte rien ; 4 mars : déjà en UR.
    assert [(r["auction_id"], r["reason"]) for r in rows] == [("a2", "collection : rareté R → SR ≤ 50")]
    await sniper._close_bid(await db.last_bid("a2"), won=True, simulated=False)
    assert sniper._collection_best["3 mars"] == 3
    assert (await db.kv_get("collection"))["best"]["3 mars"] == "SR"
    await db.close()


def test_long_collection_titles_come_from_a_file(tmp_path, monkeypatch):
    from src.config import Settings
    from src.workers import collection

    path = tmp_path / "collections.yaml"
    path.write_text("gifs:\n  nom: GIF animés\n  titres: [Premier]\n  fichier: liste.txt\n", encoding="utf-8")
    (tmp_path / "liste.txt").write_text("Royaumes francs\n\n  Big Crunch \n", encoding="utf-8")
    monkeypatch.setattr(collection, "COLLECTIONS_FILE", path)
    assert collection.defined(Settings())["gifs"].titles == ("Premier", "Royaumes francs", "Big Crunch")


def test_gif_collection_is_shipped_without_its_own_tag():
    """« GIF » est posée par le worker etiquettes d'après l'image de chaque carte : deux poseurs se contrediraient."""
    from src.config import Settings
    from src.workers import collection

    gifs = collection.defined(Settings())["gifs"]
    assert gifs.tag == "" and "Royaumes francs" in gifs.titles and len(gifs.titles) == len(set(gifs.titles))
    assert {"Cuisine du Yémen", "Déclin de l’Empire byzantin", "Shitposting"} <= set(gifs.titles)  # vues chez un autre joueur


def test_gif_list_reads_the_dump_and_keeps_only_animated_articles():
    import asyncio

    from src.core.wikidata import Wikidata
    from src.tools.gif_list import animated_articles, lead_gifs

    pages = lead_gifs(["INSERT INTO `page_props` VALUES (1,'page_image_free','Anim.gif',NULL),"
                       "(2,'page_image','L\\'Anim.GIF',NULL),(3,'page_image_free','Photo.jpg',NULL),"
                       "(4,'wikibase_item','Q1.gif',NULL),(5,'page_image_free','Fixe.gif',NULL),"
                       "(6,'page_image_free','Anim.gif',NULL);"])
    assert pages == {1: "Anim.gif", 2: "L'Anim.GIF", 5: "Fixe.gif", 6: "Anim.gif"}

    def wiki(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("prop") == "imageinfo":
            return httpx.Response(200, json={"query": {"pages": [
                {"title": f"File:{f}", "imageinfo": [{"metadata": [{"name": "frameCount", "value": n}]}]}
                for f, n in (("Anim.gif", 17), ("L'Anim.GIF", 2), ("Fixe.gif", 1))]}})
        return httpx.Response(200, json={"query": {"pages": [
            {"pageid": 1, "ns": 0, "title": "Zèbre"}, {"pageid": 2, "ns": 0, "title": "Anim"},
            {"pageid": 6, "ns": 2, "title": "Utilisateur:X"}]}})

    wikidata = Wikidata(httpx.AsyncClient(transport=httpx.MockTransport(wiki)), spacing=0)
    assert asyncio.run(animated_articles(pages, wikidata)) == ["Anim", "Zèbre"]


def _wishlist_site(wished: list[dict], notifications: list[dict], market: dict | None = None, calls=None,
                   refuse_add: bool = False, refuse_read: bool = False):
    import json

    catalogue = {"14 octobre": "c-14", "2 mars": "c-2", "Mars (planète), étude": "c-m"}

    def handler(request):
        path = request.url.path
        if calls is not None:
            calls.append((request.method, path))
        if "mine" in request.url.params:
            return httpx.Response(200, json={"bidding": [], "selling": []})
        if path == "/rest/v1/cards":
            return httpx.Response(200, json=[{"id": cid, "wikipedia_title": t} for t, cid in catalogue.items()
                                             if f'"{t}"' in request.url.params["wikipedia_title"]])
        if path == "/rest/v1/wishlist_items":
            if request.method == "GET":
                return httpx.Response(200, json=[{"card_id": w["card_id"]} for w in wished])
            if request.method == "POST":
                if refuse_add:
                    return httpx.Response(400, json={"message": "limite"})
                wished.extend(json.loads(request.content))
                return httpx.Response(201)
            ids = request.url.params["card_id"]
            wished[:] = [w for w in wished if f'"{w["card_id"]}"' not in ids]
            return httpx.Response(204)
        if path == "/rest/v1/notifications":
            if "read" in request.url.params:
                unread = [n for n in notifications if not n.get("read")]
                start, size = int(request.url.params["offset"]), int(request.url.params["limit"])
                return httpx.Response(200, json=unread[start:start + size])
            cursor = request.url.params["created_at"][3:]
            return httpx.Response(200, json=[n for n in notifications if n["created_at"] > cursor])
        if path == "/api/notifications":
            if refuse_read:
                return httpx.Response(400, json={"error": "non"})
            for n in notifications:
                n["read"] = n.get("read") or n.get("id") in json.loads(request.content)["ids"]
            return httpx.Response(200, json={"ok": True})
        if market and path.startswith("/api/marketplace/") and path.rsplit("/", 1)[1] in market:
            return httpx.Response(200, json={"auction": market[path.rsplit("/", 1)[1]]})
        raise AssertionError(f"route inattendue {request.method} {request.url}")
    return handler


def _wishlist_client(tmp_path, handler, **settings):
    from tests.test_session import cookie_for

    settings.setdefault("dry_run", False)
    return make_client(tmp_path, handler, supabase_anon_key="anon-key", wm_cookie=cookie_for("a1", "r1", 3600),
                       collection_sets=["jours"], collection_wishlist=True, **settings)


@pytest.mark.asyncio
async def test_wishlist_follows_missing_cards_and_keeps_the_players_own(tmp_path):
    from src.workers import wishlist

    wished = [{"card_id": "c-2"}, {"card_id": "c-joueur"}]  # le joueur a déjà mis « 2 mars » et une autre carte
    client, notifier = _wishlist_client(tmp_path, _wishlist_site(wished, []))
    ctx = await make_context(tmp_path, client, notifier)
    titles = {"14 octobre": "14 octobre", "2 mars": "2 mars", "inconnue": "Inconnue"}

    done = await wishlist.sync(ctx, ["14 octobre", "2 mars", "inconnue"], titles)
    assert (done["added"], done["removed"], done["covered"], done["unknown"]) == (1, 0, 2, 1)
    assert {w["card_id"] for w in wished} == {"c-2", "c-joueur", "c-14"}
    assert await wishlist.covered(ctx) == {"14 octobre", "2 mars"}

    # Toutes deux gagnées : seule celle ajoutée par le bot part.
    done = await wishlist.sync(ctx, [], titles)
    assert (done["added"], done["removed"], done["covered"]) == (0, 1, 0)
    assert {w["card_id"] for w in wished} == {"c-2", "c-joueur"}
    await ctx.db.close()


@pytest.mark.asyncio
async def test_wishlist_refused_keeps_the_title_search(tmp_path):
    from src.workers import wishlist

    client, notifier = _wishlist_client(tmp_path, _wishlist_site([], [], refuse_add=True))
    ctx = await make_context(tmp_path, client, notifier)
    done = await wishlist.sync(ctx, ["14 octobre"], {"14 octobre": "14 octobre"})
    assert "HTTP 400" in done["error"] and done["covered"] == 0
    assert await wishlist.covered(ctx) == set()
    await ctx.db.close()


@pytest.mark.asyncio
async def test_wishlist_writes_nothing_when_simulated(tmp_path):
    from src.workers import wishlist

    wished: list[dict] = []
    calls: list = []
    client, notifier = _wishlist_client(tmp_path, _wishlist_site(wished, [], calls=calls), dry_run=True)
    ctx = await make_context(tmp_path, client, notifier)
    done = await wishlist.sync(ctx, ["14 octobre"], {"14 octobre": "14 octobre"})
    assert wished == [] and done["covered"] == 0 and {m for m, _ in calls} == {"GET"}
    await ctx.db.close()


@pytest.mark.asyncio
async def test_listings_are_read_once_and_only_for_missing_cards(tmp_path):
    from datetime import datetime, timedelta

    from src.workers import wishlist

    start = datetime.now(UTC)
    at = lambda s: (start + timedelta(seconds=s)).isoformat()
    def note(s, title, aid, kind="marketplace_wishlist_listed"):
        return {"id": f"n{s}", "type": kind, "created_at": at(s),
                "data": {"auction_id": aid, "card_id": "x", "card_title": title}}
    notes = [note(1, "14 octobre", "a1"), note(2, "Carte du joueur", "a2"), note(3, "14 Octobre", "a1")]
    client, notifier = _wishlist_client(tmp_path, _wishlist_site([], notes))
    ctx = await make_context(tmp_path, client, notifier)

    assert await wishlist.new_listings(ctx, {"14 octobre"}, start) == ["a1"]
    assert await wishlist.new_listings(ctx, {"14 octobre"}, start) == []  # curseur avancé
    notes.append(note(4, "14 octobre", "a3"))
    assert await wishlist.new_listings(ctx, {"14 octobre"}, start) == ["a3"]  # après un redémarrage aussi : en base
    # Une surenchère sur une carte de collection : marquée comme lue, mais pas une vente à suivre.
    notes.append(note(5, "14 octobre", "a4", "marketplace_outbid"))
    assert await wishlist.new_listings(ctx, {"14 octobre"}, start) == []
    assert {n["id"] for n in notes if n.get("read")} == {"n1", "n3", "n4", "n5"}  # pas la carte hors collection
    await ctx.db.close()


@pytest.mark.asyncio
async def test_old_collection_notifications_are_cleared_once(tmp_path):
    from src.workers import wishlist

    def note(i, title):
        return {"id": f"n{i}", "type": "marketplace_wishlist_listed", "created_at": f"2026-11-04T10:{i % 60:02}:00",
                "data": {"auction_id": f"a{i}", "card_id": "x", "card_title": title}}
    # Plus d'une page, avec des cartes hors collection à laisser non lues.
    notes = [note(i, "14 octobre" if i % 3 else "Carte du joueur") for i in range(250)]
    calls: list = []
    client, notifier = _wishlist_client(tmp_path, _wishlist_site([], notes, calls=calls))
    ctx = await make_context(tmp_path, client, notifier)

    assert await wishlist.clear_backlog(ctx) == 166
    assert all(n.get("read") == (n["data"]["card_title"] == "14 octobre") for n in notes)
    calls.clear()
    assert await wishlist.clear_backlog(ctx) == 0 and calls == []  # une seule fois
    await ctx.db.close()


@pytest.mark.asyncio
async def test_refused_marking_does_not_lose_a_sale(tmp_path):
    from datetime import datetime, timedelta

    from src.workers import wishlist

    start = datetime.now(UTC)
    notes = [{"id": "n1", "type": "marketplace_wishlist_listed", "created_at": (start + timedelta(seconds=1)).isoformat(),
              "data": {"auction_id": "a1", "card_title": "14 octobre"}}]
    client, notifier = _wishlist_client(tmp_path, _wishlist_site([], notes, refuse_read=True))
    ctx = await make_context(tmp_path, client, notifier)
    assert await wishlist.new_listings(ctx, {"14 octobre"}, start) == ["a1"]
    assert await wishlist.clear_backlog(ctx) == 0
    assert await ctx.db.kv_get(wishlist.BACKLOG_KEY) is None  # réessayé plus tard
    await ctx.db.close()


@pytest.mark.asyncio
async def test_sniper_follows_an_announced_sale_without_searching_its_title(tmp_path):
    from datetime import datetime, timedelta

    from src.workers import wishlist
    from src.workers.auction_sniper import AuctionSniper, snipe_params

    now = datetime.now(UTC)
    sale = {"id": "a1", "card": {"id": "c-14", "wikipedia_title": "14 octobre", "rarity": "R"},
            "seller_id": "22222222-2222-2222-2222-222222222222", "status": "active",
            "end_at": (now + timedelta(hours=1)).isoformat(), "base_amount": 5, "current_bid": None,
            "current_bidder_id": None}
    notes = [{"id": "n1", "type": "marketplace_wishlist_listed", "created_at": (now + timedelta(seconds=1)).isoformat(),
              "data": {"auction_id": "a1", "card_id": "c-14", "card_title": "14 octobre"}}]
    client, notifier = _wishlist_client(tmp_path, _wishlist_site([], notes, {"a1": sale}), collection_max_price=50)
    ctx = await make_context(tmp_path, client, notifier)
    await ctx.db.kv_set("collection", {"owned": [], "missing": ["14 octobre", "2 mars"], "total": 366})
    await ctx.db.kv_set(wishlist.KV_KEY, {"covered": ["14 octobre"]})
    await ctx.db.kv_set(wishlist.CURSOR_KEY, now.isoformat())
    sniper = AuctionSniper(ctx)
    await sniper.setup()
    await sniper._load_collection()
    assert sniper._searched() == {"2 mars"}  # annoncée par le site : plus cherchée par son titre
    await sniper._read_wishlist(snipe_params(ctx.settings, False), now)
    assert "a1" in sniper._targets
    await ctx.db.close()


@pytest.mark.asyncio
async def test_a_card_you_wishlist_yourself_is_bought_up_to_its_quote_and_tagged(tmp_path):
    """12/11 : une carte ajoutée à la main à la liste de souhaits est achetée par le sniper, sans /sniper demander : toute
    rareté au-dessus de celle possédée, jusqu'à sa cote et au plus WISH_MAX_PRICE ; gagnée, elle est étiquetée et
    sort de la liste (22/11 : plus de mise une fois obtenue). Les cartes mises dans la liste par le bot ne comptent
    pas."""
    import json

    from datetime import datetime, timedelta

    from src.core.models import Auction
    from src.workers import wishes
    from src.workers.auction_sniper import AuctionSniper, Target
    from tests.test_integration import seed_observed
    from tests.test_session import cookie_for
    from tests.test_sniper_discovery import sale

    market = {"w1": sale("w1", "Ada Lovelace", "SR", 300, base=40), "w0": sale("w0", "Ada Lovelace", "R", 300, base=5),
              "w2": sale("w2", "Ada Lovelace", "UR", 300, base=300)}
    for aid in market:
        market[aid]["card"]["id"] = "c-ada"
    owned = [{"id": "o-r", "card_id": "c-ada", "obtained_at": "2026-10-01T10:00:00+00:00",
              "card": {"id": "c-ada", "wikipedia_title": "Ada Lovelace", "rarity": "R"}}]
    tagged, unwished = [], []

    def handler(request):
        path, params = request.url.path, request.url.params
        if path == "/rest/v1/wishlist_items" and request.method == "DELETE":
            unwished.append(params["card_id"])
            return httpx.Response(204)
        if path == "/rest/v1/wishlist_items":
            return httpx.Response(200, json=[{"card_id": "c-ada"}, {"card_id": "c-14"}])
        if path == "/rest/v1/cards":
            assert params["id"] == "in.(c-ada)"  # c-14 : mise par le bot pour une collection
            return httpx.Response(200, json=[{"id": "c-ada", "wikipedia_title": "Ada Lovelace"}])
        if path == "/rest/v1/notifications":
            return httpx.Response(200, json=[])
        if path == "/rest/v1/tags":
            return httpx.Response(200, json=[{"id": "t-wish", "name": "souhait"}])
        if path == "/rest/v1/user_card_tags":
            tagged.append(json.loads(request.content))
            return httpx.Response(201)
        if path == "/api/my-collection":
            return httpx.Response(200, json={"collection": owned})
        if path == "/api/wikibidous":
            return httpx.Response(200, json={"balance": 5000})
        if "mine" in params:
            return httpx.Response(200, json={"bidding": [], "selling": []})
        if path == "/api/marketplace/mine":
            return httpx.Response(200, json={"sellingCount": 0, "maxConcurrentAuctions": 5})
        if path.endswith("/sales"):
            return httpx.Response(404, json={})
        if path.endswith("/bid"):
            return httpx.Response(200, json={"current_bid": 40, "bidder_balance": 4960})
        if path.startswith("/api/marketplace/"):
            return httpx.Response(200, json={"auction": market[path.rsplit("/", 1)[1]]})
        if path == "/api/marketplace":
            return httpx.Response(200, json={"auctions": list(market.values()) if params.get("q") else [],
                                             "hasMore": False})
        raise AssertionError(f"route inattendue {request.method} {request.url}")

    client, notifier = make_client(tmp_path, handler, sniper_resale_rarities=["L"], wish_max_price=200,
                                   dry_run=False, supabase_anon_key="k", wm_cookie=cookie_for("a1", "r1", 3600))
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    await db.kv_set("collection_wishlist", {"added": {"14 octobre": "c-14"}})
    await seed_observed(db, "c-ada", [60, 64, 62], rarity="SR")
    await db.db.executemany(
        "INSERT INTO observed_sales (auction_id, card_id, title, rarity, price, ended_at) VALUES (?, 'c-ada', 't', "
        "'UR', ?, ?)", [(f"ur-{i}", p, (datetime.now(UTC) - timedelta(hours=i + 1)).isoformat())
                        for i, p in enumerate([900, 950, 920])])
    await db.db.commit()
    watch = wishes.WishWatch(ctx)
    await watch.setup()
    await watch.step()
    wanted = await wishes.load(db, 200)
    assert [(s.title, s.above, s.max_price) for s in wanted.values()] == [("Ada Lovelace", 2, 200)]  # possédée en R
    assert ("INFO", "Cartes souhaitées suivies") in notifier.sent

    sniper = AuctionSniper(ctx)
    await sniper.setup()
    for _ in range(6):
        await sniper.step()
    assert "w1" in sniper._targets and "w0" not in sniper._targets  # R : déjà possédée
    now = datetime.now(UTC)
    for aid in ("w1", "w2"):
        market[aid]["end_at"] = (now + timedelta(seconds=16)).isoformat()
        sniper._targets[aid] = Target(Auction.model_validate(market[aid]), now - timedelta(seconds=30))
    for _ in range(4):
        await sniper.step()
    bids = await db._all("SELECT * FROM bids")
    # SR : cote ~62, sous WISH_MAX_PRICE. UR : cote ~920 ramenée à 200, sous la mise minimale de 300.
    assert {(b["auction_id"], b["amount"]) for b in bids} == {("w1", 40)}
    assert bids[0]["reason"].startswith(f"{wishes.REASON} ≤ 6")

    await sniper._close_bid(bids[0], won=True, simulated=False)
    assert (await db.get_bid(bids[0]["id"]))["closed"] == 1  # gardée, pas une position à revendre
    assert ("SUCCESS", "Carte souhaitée obtenue !") in notifier.sent
    assert sniper._wishes == {}  # obtenue : plus de mise, même sur l'UR
    owned.append({"id": "o-sr", "card_id": "c-ada", "obtained_at": datetime.now(UTC).isoformat(),
                  "card": {"id": "c-ada", "wikipedia_title": "Ada Lovelace", "rarity": "SR"}})
    await watch.step()
    assert tagged == [{"user_card_id": "o-sr", "tag_id": "t-wish"}]
    assert unwished == ["in.(c-ada)"]  # retirée de ta liste de souhaits ; la carte du bot (c-14) n'est pas touchée
    assert ("INFO", "Cartes souhaitées obtenues") in notifier.sent
    state = await db.kv_get(wishes.KV_KEY)
    assert state["to_tag"] == [] and state["cards"] == {}
    await db.close()


def test_set_price_rules_parse_and_apply_to_their_collection_only(monkeypatch):
    """20/11 : COLLECTION_SET_MAX_PRICE et COLLECTION_SET_QUOTE_RATIO, par clé de collection (nom=valeur ou nom:valeur)."""
    from src.config import Settings
    from src.workers.collection import PriceRule, price_rules

    monkeypatch.setenv("COLLECTION_SET_MAX_PRICE", "Elements=100")
    monkeypatch.setenv("COLLECTION_SET_QUOTE_RATIO", "pays:0.8")
    s = Settings(_env_file=None, collection_sets=["jours", "elements", "pays"])
    assert s.collection_set_max_price == {"Elements": 100} and s.collection_set_quote_ratio == {"pays": 0.8}
    rules = price_rules(s)
    assert rules["hydrogene"] == [PriceRule(100, None)] and rules["france"] == [PriceRule(None, 0.8)]
    assert "14 octobre" not in rules  # les jours gardent COLLECTION_MAX_PRICE
    assert len([k for k, v in rules.items() if v == [PriceRule(None, 0.8)]]) == 197
    assert len([k for k, v in rules.items() if v == [PriceRule(100, None)]]) == 118
    assert PriceRule(None, 0.8).fixed(50) is None and PriceRule(300, 0.8).fixed(50) == 300 and PriceRule().fixed(50) == 50
    monkeypatch.delenv("COLLECTION_SET_MAX_PRICE")
    monkeypatch.delenv("COLLECTION_SET_QUOTE_RATIO")
    assert price_rules(Settings(_env_file=None, collection_sets=["pays"])) == {}


@pytest.mark.asyncio
async def test_quoted_collection_is_bid_below_its_quote_and_never_resold(tmp_path):
    """20/11 : la collection « pays » est misée jusqu'à sa cote × COLLECTION_SET_QUOTE_RATIO (comme une revente, mais
    gardée) ; sans cote, pas de mise ; « elements » a son plafond fixe."""
    from datetime import datetime, timedelta

    from src.workers.auction_sniper import AuctionSniper
    from tests.test_integration import seed_observed

    now = datetime.now(UTC)

    def sale(aid, title, rarity, base, seconds=15):
        return {"id": aid, "card": {"id": f"card-{title}", "wikipedia_title": title, "rarity": rarity},
                "seller_id": "22222222-2222-2222-2222-222222222222", "status": "active",
                "end_at": (now + timedelta(seconds=seconds)).isoformat(), "base_amount": base,
                "current_bid": None, "current_bidder_id": None}

    # France : cote 1000 → plafond 800. Japon : 900 > 800. Italie : sans cote. Fer : plafond fixe 100.
    market = [sale("fr", "France", "L", 700), sale("jp", "Japon", "L", 900, 16), sale("it", "Italie", "UR", 10, 17),
              sale("fe", "Fer", "R", 90, 18)]

    def handler(request):
        if request.url.path == "/api/wikibidous":
            return httpx.Response(200, json={"balance": 30000})
        if "mine" in request.url.params:
            return httpx.Response(200, json={"bidding": [], "selling": []})
        if request.url.path == "/api/marketplace/mine":
            return httpx.Response(200, json={"sellingCount": 0, "maxConcurrentAuctions": 5})
        if request.url.path == "/api/marketplace":
            return httpx.Response(200, json={"auctions": market, "hasMore": False})
        if request.url.path.endswith("/sales"):
            return httpx.Response(404, json={})
        raise AssertionError(f"route inattendue {request.url}")

    client, notifier = make_client(tmp_path, handler, collection_sets=["pays", "elements"], collection_max_price=50,
                                   collection_set_max_price={"elements": 100},
                                   collection_set_quote_ratio={"pays": 0.8}, sniper_resale_rarities=["L"],
                                   collection_bids_per_check=0, sniper_max_concurrent_bids=0)
    ctx = await make_context(tmp_path, client, notifier)
    db = ctx.db
    for card in ("card-France", "card-Japon"):
        await seed_observed(db, card, [1000] * 5, rarity="L")
    await db.kv_set("collection", {"owned": [], "missing": ["france", "japon", "italie", "fer"], "total": 315})
    sniper = AuctionSniper(ctx)
    await sniper.setup()
    for _ in range(4):
        await sniper.step()
    rows = await db._all("SELECT auction_id, amount, reason FROM bids")
    assert {r["auction_id"]: r["amount"] for r in rows} == {"fr": 700, "fe": 90}
    assert all(r["reason"].startswith("collection") for r in rows)  # gardées, pas des reventes
    assert sniper._outcomes["jp"] == "collection : trop chère"
    assert sniper._outcomes["it"] == "collection : sans cote, pas de mise"
    assert {a.id: cap for a, cap, _ in sniper.watched()}.get("it", None) is None
    await db.close()


def test_collection_names_accept_singular_and_accents():
    """21/11 : COLLECTION_SETS=jours,element,pays donnait « ensemble inconnu » et laissait les éléments de côté."""
    from src.config import Settings
    from src.workers.collection import collections

    active, unknown = collections(Settings(_env_file=None, collection_sets=["jours", "Élément", "countries", "gif"]))
    assert set(active) == {"days", "elements", "countries", "gifs"} and unknown == []
    assert collections(Settings(_env_file=None, collection_sets=["planetes"]))[1] == ["planetes"]


@pytest.mark.asyncio
@pytest.mark.parametrize("showcase_ok", [True, False])
async def test_showcase_tag_follows_showcases_only(tmp_path, showcase_ok):
    """22/11 : « Vitrine » seulement sur les cartes exposées, plus sur les centaines de cartes des collections
    (elles ont l'étiquette de leur collection, et les favoris les protègent)."""
    import json as jsonlib

    from src.workers.collection import refresh
    from tests.test_session import cookie_for

    calls = []

    def row(oid, title, rarity, tags=()):
        out = copy(oid, f"card-{title}", title)
        out.update(snapshot_rarity=rarity, tags=[{"id": 9, "name": t} for t in tags])
        return out

    def handler(request):
        if request.url.host.endswith("supabase.co"):
            if request.method == "GET":
                return httpx.Response(200, json=[{"id": 9, "name": "🏛️ Vitrine"}])
            calls.append((request.method, jsonlib.loads(request.content) if request.content
                          else dict(request.url.params)))
            return httpx.Response(201 if request.method == "POST" else 204)
        if request.url.path == "/api/showcase":
            if not showcase_ok:
                return httpx.Response(500, json={})
            return httpx.Response(200, json={"showcase": [
                {"position": 0, "gallery_index": 0, "user_card": {"id": "s1", "card": {"wikipedia_title": "Khéops"}}}]})
        if request.url.params.get("tag_id") == "9":
            # o1 : ancien exemplaire gardé ; x9 : sorti d'une vitrine.
            return httpx.Response(200, json={"collection": [row("o1", "1er janvier", "R", ["Vitrine"]),
                                                            row("x9", "Sphinx de Gizeh", "L", ["Vitrine"])]})
        rows = {"janvier": [row("o1", "1er janvier", "R", ["Vitrine"]), row("o2", "1er janvier", "SR")]}
        return httpx.Response(200, json={"collection": rows.get(request.url.params.get("q", ""), [])})

    client, notifier = make_client(tmp_path, handler, dry_run=False, collection_sets=["jours"], tag_days="",
                                   tag_showcase="Vitrine", supabase_anon_key="anon-key",
                                   wm_cookie=cookie_for("a1", "r1", 3600))
    ctx = await make_context(tmp_path, client, notifier)
    state = await refresh(ctx)
    if showcase_ok:
        # La carte exposée la reçoit ; la carte de collection (o1) et la carte sortie de la vitrine la perdent.
        assert calls == [("POST", {"user_card_id": "s1", "tag_id": 9}),
                         ("DELETE", {"user_card_id": "eq.o1", "tag_id": "eq.9"}),
                         ("DELETE", {"user_card_id": "eq.x9", "tag_id": "eq.9"})]
        assert state["showcase"] == {"tag": "Vitrine", "tagged": 1, "untagged": 2, "to_tag": 0}
    else:
        assert calls == [] and "rien n'est retiré" in state["showcase"]["error"]
    await ctx.db.close()


def test_showcase_copy_ids():
    from src import showcases

    data = {"showcase": [{"user_card": {"id": "a"}}, {"user_card": None}, "?", {"user_card": {"id": 7}}]}
    assert showcases.copy_ids(data) == {"a", "7"} and showcases.copy_ids({}) == set()


def test_old_french_keys_of_the_config_files_are_still_read(tmp_path, monkeypatch):
    """Fichiers de config modifiés à la main avant le renommage du 22/11 (forks) : anciennes clés encore lues."""
    from src.config import Settings
    from src.workers import collection, themes

    path = tmp_path / "collections.yaml"
    path.write_text("vieux:\n  nom: Vieille liste\n  etiquette: Vieux\n  titres: [Premier]\n  fichier: liste.txt\n",
                    encoding="utf-8")
    (tmp_path / "liste.txt").write_text("Second\n", encoding="utf-8")
    monkeypatch.setattr(collection, "COLLECTIONS_FILE", path)
    assert collection.defined(Settings())["vieux"] == collection.Collection("Vieille liste", ("Premier", "Second"), "Vieux")
    rules = tmp_path / "rules.yaml"
    rules.write_text("themes:\n  Ancien:\n    natures: [Q1]\n    taxons: [Q2]\n    metiers: [Q3]\n    sauf: [Autre]\n"
                     "    seul: true\n    retirer: true\n", encoding="utf-8")
    theme = themes.load_rules(rules).themes[0]
    assert (theme.natures, theme.taxa, theme.jobs, theme.unless, theme.alone, theme.removable) == (
        frozenset({"Q1"}), frozenset({"Q2"}), frozenset({"Q3"}), ("Autre",), True, True)


@pytest.mark.asyncio
async def test_wished_card_from_a_pack_leaves_the_wishlist_but_an_older_copy_does_not(tmp_path):
    """22/11 : « enlever les cartes de la liste de souhaits une fois obtenues ». Une carte déjà possédée avant son
    ajout reste souhaitée (rareté plus haute) ; un exemplaire arrivé ensuite (paquet, échange) la retire. Simulé :
    rien n'est retiré du site, mais la carte n'est plus misée."""
    from datetime import datetime, timedelta

    from src.workers import wishes
    from tests.test_session import cookie_for

    owned = [{"id": "o-r", "card_id": "c-ada", "obtained_at": "2026-10-01T10:00:00+00:00",
              "card": {"id": "c-ada", "wikipedia_title": "Ada Lovelace", "rarity": "R"}}]
    unwished = []

    def handler(request):
        path = request.url.path
        if path == "/rest/v1/wishlist_items" and request.method == "DELETE":
            unwished.append(request.url.params["card_id"])
            return httpx.Response(204)
        if path == "/rest/v1/wishlist_items":
            return httpx.Response(200, json=[{"card_id": "c-ada"}])
        if path == "/rest/v1/cards":
            return httpx.Response(200, json=[{"id": "c-ada", "wikipedia_title": "Ada Lovelace"}])
        if path == "/api/my-collection":
            return httpx.Response(200, json={"collection": owned})
        raise AssertionError(f"route inattendue {request.method} {request.url}")

    for simulated in (True, False):
        client, notifier = make_client(tmp_path / str(simulated), handler, dry_run=False, wish_max_price=200,
                                       simulate=["wishes"] if simulated else [], supabase_anon_key="k",
                                       wm_cookie=cookie_for("a1", "r1", 3600))
        ctx = await make_context(tmp_path / str(simulated), client, notifier)
        start = datetime.now(UTC)
        assert (await wishes.sync(ctx, start))["obtained"] == []
        assert list(await wishes.load(ctx.db, 200)) and unwished == []  # la R d'avant l'ajout ne compte pas
        owned.append({"id": "o-ur", "card_id": "c-ada", "obtained_at": (start + timedelta(hours=1)).isoformat(),
                      "card": {"id": "c-ada", "wikipedia_title": "Ada Lovelace", "rarity": "UR"}})
        changed = await wishes.sync(ctx, start + timedelta(hours=7))
        assert await wishes.load(ctx.db, 200) == {}
        if simulated:
            assert changed["obtained"] == [] and unwished == []
        else:
            assert changed["obtained"] == ["Ada Lovelace"] and unwished == ["in.(c-ada)"]
        owned.pop()
        await ctx.db.close()


@pytest.mark.asyncio
async def test_full_collection_read_is_shared_until_the_bot_writes(tmp_path, monkeypatch):
    """07/12 : 26 500 exemplaires (≈ 70 Mio), relus en entier par six workers, parfois en même temps. Une lecture
    sert à ceux qui la demandent dans les minutes qui suivent, sauf si le bot a écrit depuis (étiquette, vente)."""
    import asyncio

    from src.core import api as api_module

    reads = []

    def handler(request):
        if request.url.path == "/api/my-collection":
            reads.append(request.url.params.get("q", ""))
            return httpx.Response(200, json={"collection": [copy("o1", "c1"), copy("o2", "c2")]})
        return httpx.Response(200, json={})

    client, _ = make_client(tmp_path, handler)
    api = WikiMastersAPI(client)
    first, second = await asyncio.gather(api.load_collection(), api.load_collection(background=True))
    assert [r.id for r in first] == [r.id for r in second] == ["o1", "o2"]
    assert reads == [""]  # deux workers en même temps : une seule lecture du site
    first.clear()  # chaque appelant a sa propre liste
    assert len(await api.load_collection()) == 2 and reads == [""]
    await api.load_collection(q="janvier")  # une recherche n'est jamais réutilisée
    assert reads == ["", "janvier"]
    client.writes += 1  # une écriture du bot (étiquette, vente, défausse) : la lecture gardée est fausse
    await api.load_collection()
    assert reads == ["", "janvier", ""]
    monkeypatch.setattr(api_module.time, "monotonic", lambda: 1e12)  # bien plus tard : relue
    await api.load_collection()
    assert reads == ["", "janvier", "", ""]


def test_own_collection_rows_keep_only_what_the_bot_reads():
    from src.core.models import CollectionPage

    item = {"id": "o1", "card_id": "c1", "count": 1, "user_id": "u", "is_shiny": True, "starred": True,
            "snapshot_rarity": "SR", "obtained_at": "2026-11-20T10:11:12.000Z",
            "tags": [{"id": "t1", "name": "Vitrine", "color": "#f00", "user_id": "u", "created_at": "2026-11-01"}],
            "card": {"id": "c1", "wikipedia_title": "Paris", "rarity": "C", "atk": 120, "def": 80, "q_score": 0.7,
                     "lang": "fr", "pageviews": 12, "category": "Ville", "image_url": "https://x/a.gif"}}
    row = CollectionPage(collection=[item]).own_rows()[0]
    assert (row.id, row.catalog_id, row.title, row.rarity, row.is_shiny, row.starred) == \
        ("o1", "c1", "Paris", "SR", True, True)
    assert row.tags == ["Vitrine"] and row.tag_names == CollectionPage(collection=[item]).rows()[0].tag_names
    assert row.card.pageviews == 12 and row.card.category == "Ville" and row.card.is_gif
    assert not row.model_extra and not row.card.model_extra  # atk, def, q_score, lang, count : pas gardés
