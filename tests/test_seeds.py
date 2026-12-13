from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from release_watch.catalog import sync_catalog
from release_watch.config import DEFAULT_EXCLUDED_PRODUCTS
from release_watch.discovery.seeds import load_seeds
from release_watch.models import NewsSource, WatchedSource
from tests.fakes import FakeDocExtractor

TWO_ENTRIES = """
watched_sources:
  - vendor: Zerto
    product: Zerto
    url: https://help.zerto.com/changelog
    kind: entry_page
    title: Zerto changelog
    notes: "Public changelog"
news_sources:
  - vendor: Commvault
    product: null
    url: https://www.commvault.com/news
    kind: listing
    notes: "Press releases"
"""


@pytest.fixture
async def catalog(session_factory):
    with session_factory() as s:
        await sync_catalog(FakeDocExtractor(), s, DEFAULT_EXCLUDED_PRODUCTS, datetime(2026, 11, 3, tzinfo=UTC))
    return session_factory


def write(tmp_path, text):
    path = tmp_path / "sources.yaml"
    path.write_text(text)
    return path


def test_seed_inserts_candidates(catalog, tmp_path):
    with catalog() as s:
        counts = load_seeds(s, write(tmp_path, TWO_ENTRIES))
        watched = s.scalars(select(WatchedSource)).one()
        news = s.scalars(select(NewsSource)).one()
    assert counts == {"watched_new": 1, "news_new": 1, "unchanged": 0, "skipped_rejected": 0, "configured": 0}
    assert (watched.state, watched.origin, watched.notes) == ("candidate", "seed", "Public changelog")
    assert watched.product_de_id is not None
    assert (news.state, news.origin, news.kind) == ("candidate", "seed", "listing")


def test_seed_idempotent(catalog, tmp_path):
    path = write(tmp_path, TWO_ENTRIES)
    with catalog() as s:
        load_seeds(s, path)
        counts = load_seeds(s, path)
        assert s.scalar(select(func.count()).select_from(WatchedSource)) == 1
    assert counts["unchanged"] == 2


def test_seed_rejected_not_reopened(catalog, tmp_path):
    path = write(tmp_path, TWO_ENTRIES)
    with catalog() as s:
        load_seeds(s, path)
        s.scalars(select(WatchedSource)).one().state = "rejected"
        s.commit()
        counts = load_seeds(s, path)
        assert s.scalars(select(WatchedSource)).one().state == "rejected"
    assert counts["skipped_rejected"] == 1


def test_seed_unknown_vendor_errors(catalog, tmp_path):
    bad = "watched_sources:\n  - vendor: Nope\n    url: https://nope.com\n    kind: entry_page\n"
    with catalog() as s, pytest.raises(ValueError, match="entry 0"):
        load_seeds(s, write(tmp_path, bad))


def test_section_key_includes_selector(catalog, tmp_path):
    two_sections = """
watched_sources:
  - {vendor: Zerto, url: "https://help.zerto.com/updates", kind: section, selector: "#updates"}
  - {vendor: Zerto, url: "https://help.zerto.com/updates", kind: section, selector: "#pmc"}
"""
    with catalog() as s:
        counts = load_seeds(s, write(tmp_path, two_sections))
        keys = sorted(r.url_key for r in s.scalars(select(WatchedSource)))
    assert counts["watched_new"] == 2
    assert keys == ["https://help.zerto.com/updates#selector=#pmc", "https://help.zerto.com/updates#selector=#updates"]


def test_source_config_with_a_selector_configures_that_section(catalog, tmp_path):
    # Keepit: two sections and the plain page share one URL; a config naming "#pmc" is for the #pmc section
    seed = """
watched_sources:
  - {vendor: Zerto, url: "https://help.zerto.com/updates", kind: section, selector: "#updates"}
  - {vendor: Zerto, url: "https://help.zerto.com/updates", kind: section, selector: "#pmc"}
  - {vendor: Zerto, url: "https://help.zerto.com/updates", kind: entry_page}
source_config:
  - {url: "https://help.zerto.com/updates", selector: "#pmc", split_rule: {heading_regex: "^1"}}
"""
    with catalog() as s:
        load_seeds(s, write(tmp_path, seed))
        rows = {r.url_key: r for r in s.scalars(select(WatchedSource))}
    assert rows["https://help.zerto.com/updates#selector=#pmc"].split_rule == {"heading_regex": "^1"}
    assert rows["https://help.zerto.com/updates#selector=#updates"].split_rule is None
    plain = rows["https://help.zerto.com/updates"]
    assert (plain.selector, plain.split_rule) == (None, None)


def test_section_without_selector_errors(catalog, tmp_path):
    bad = "watched_sources:\n  - {vendor: Zerto, url: 'https://help.zerto.com/u', kind: section}\n"
    with catalog() as s, pytest.raises(ValueError, match="selector"):
        load_seeds(s, write(tmp_path, bad))


def test_seed_malformed_yaml_is_value_error(catalog, tmp_path):
    with catalog() as s, pytest.raises(ValueError, match="not valid YAML"):
        load_seeds(s, write(tmp_path, "watched_sources:\n- vendor: Zerto\nnews_sources:\n  - [unclosed\n"))


CONFIG = TWO_ENTRIES + """
source_config:
  - url: https://help.zerto.com/changelog/
    selector: "#content"
    split_rule: {heading_level: 3}
    follow: {mode: entry, pick: {type: links, href_regex: "/rn/"}}
"""


def test_source_config_applies_fields(catalog, tmp_path):
    with catalog() as s:
        counts = load_seeds(s, write(tmp_path, CONFIG))
        w = s.scalars(select(WatchedSource)).one()
    assert counts["configured"] == 1
    assert (w.selector, w.split_rule, w.follow["mode"]) == ("#content", {"heading_level": 3}, "entry")
    assert w.title == "Zerto changelog"


def test_source_config_only_sets_given_fields(catalog, tmp_path):
    with catalog() as s:
        load_seeds(s, write(tmp_path, CONFIG))
        load_seeds(s, write(tmp_path, TWO_ENTRIES + "\nsource_config:\n  - url: https://help.zerto.com/changelog\n    kind: index_page\n"))
        w = s.scalars(select(WatchedSource)).one()
    assert (w.kind, w.selector) == ("index_page", "#content")


def test_source_config_unknown_url_raises(catalog, tmp_path):
    with catalog() as s, pytest.raises(ValueError, match="source_config entry 0: no source with url"):
        load_seeds(s, write(tmp_path, TWO_ENTRIES + "\nsource_config:\n  - url: https://nope.com/x\n    selector: a\n"))


def test_source_config_bad_pick_type_raises(catalog, tmp_path):
    bad = TWO_ENTRIES + "\nsource_config:\n  - url: https://help.zerto.com/changelog\n    follow: {pick: {type: magic}}\n"
    with catalog() as s, pytest.raises(ValueError, match="pick.type"):
        load_seeds(s, write(tmp_path, bad))


def test_source_config_skips_rejected(catalog, tmp_path):
    with catalog() as s:
        load_seeds(s, write(tmp_path, TWO_ENTRIES))
        w = s.scalars(select(WatchedSource)).one()
        w.state = "rejected"
        s.commit()
        counts = load_seeds(s, write(tmp_path, CONFIG))
        assert s.scalars(select(WatchedSource)).one().selector is None
    assert counts["configured"] == 0


def test_source_config_sets_login_walled(catalog, tmp_path):
    cfg = TWO_ENTRIES + "\nsource_config:\n  - url: https://help.zerto.com/changelog\n    login_walled: true\n"
    with catalog() as s:
        load_seeds(s, write(tmp_path, cfg))
        assert s.scalars(select(WatchedSource)).one().login_walled is True


def test_changed_rules_reset_the_baseline(catalog, tmp_path):
    from release_watch.models import Entry

    with catalog() as s:
        load_seeds(s, write(tmp_path, CONFIG))
        w = s.scalars(select(WatchedSource)).one()
        s.add(Entry(source_id=w.id, key="k", heading="k", body="b", body_hash="h"))
        s.commit()
        load_seeds(s, write(tmp_path, CONFIG))  # same rules: entries kept
        assert s.scalar(select(func.count()).select_from(Entry)) == 1
        changed = CONFIG.replace("heading_level: 3", "heading_level: 2")
        load_seeds(s, write(tmp_path, changed))  # new split rule: re-baseline, no false "new" entries
        assert s.scalar(select(func.count()).select_from(Entry)) == 0
