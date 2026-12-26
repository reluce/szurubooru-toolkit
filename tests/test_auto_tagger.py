import threading

import pytest

import szurubooru_toolkit

# The scripts read module-level globals normally created by setup_clients();
# provide stand-ins so the modules can be imported in tests.
szurubooru_toolkit.szuru = None
szurubooru_toolkit.config = None

from szurubooru_toolkit.boorus import BooruPost  # noqa: E402
from szurubooru_toolkit.config import Config  # noqa: E402
from szurubooru_toolkit.saucenao import SauceNaoCooldown  # noqa: E402
from szurubooru_toolkit.scripts import auto_tagger  # noqa: E402
from szurubooru_toolkit.scripts import tag_posts  # noqa: E402
from szurubooru_toolkit.szurubooru import Post  # noqa: E402
from szurubooru_toolkit.szurubooru import TagNotFoundError  # noqa: E402


class StubSzuru:
    def __init__(self, posts=()):
        self.posts = list(posts)
        self.updated = []

    def get_posts(self, query, pagination=True, videos=False, max_results=None):
        if self.posts:
            yield str(len(self.posts))
            yield from self.posts

    def get_tag(self, name):
        raise TagNotFoundError('TagNotFoundError', f'{name} not found')

    def update_post(self, post):
        self.updated.append(post)


def make_post():
    post = Post()
    post.id, post.tags, post.source, post.safety, post.md5, post.type = '1', ['tagme'], '', 'safe', 'abc', 'image'
    post.content_url = 'http://szuru.local/data/1.jpg'
    return post


@pytest.fixture
def szuru(monkeypatch):
    szuru = StubSzuru()
    config = Config()
    # Config() also reads the local config.toml; pin everything these tests depend on
    config.tag_categories['enabled'] = False
    config.globals['public'] = False
    config.auto_tagger.update(wd_tagger_forced=False, dry_run=False, update_relations=False, safety_overrides={})
    monkeypatch.setattr(auto_tagger, 'szuru', szuru)
    monkeypatch.setattr(auto_tagger, 'config', config)
    return szuru


def run(post, limit_reached=False):
    limit_event = threading.Event()
    if limit_reached:
        limit_event.set()
    auto_tagger.process_post(post, None, SauceNaoCooldown(), limit_event, [], [], '', None)


def test_md5_search_keeps_running_after_saucenao_limit(monkeypatch, szuru):
    auto_tagger.config.auto_tagger.update(saucenao=True, md5_search=True, wd_tagger=False)
    searches = []

    def fake_search(booru, query, *args, **kwargs):
        searches.append(query)
        return {'danbooru': [BooruPost(id=1, tags='megumin', rating='general')]}

    monkeypatch.setattr(auto_tagger, 'search_boorus', fake_search)

    run(make_post(), limit_reached=True)

    assert searches == ['md5:abc']
    assert 'megumin' in szuru.updated[0].tags


def test_failed_download_skips_wd_tagger(monkeypatch, szuru):
    auto_tagger.config.auto_tagger.update(saucenao=False, md5_search=False, wd_tagger=True)

    class ExplodingTagger:
        def tag_image(self, *args):
            raise AssertionError('WD tagger must not run without an image')

    monkeypatch.setattr(auto_tagger, 'wd_tagger', ExplodingTagger())
    monkeypatch.setattr(auto_tagger, 'download_media', lambda url, md5: None)

    run(make_post())

    assert set(szuru.updated[0].tags) == {'tagme'}


def test_tag_posts_update_implications_with_new_tag(monkeypatch):
    szuru = StubSzuru([make_post()])
    config = Config()
    config.tag_posts['update_implications'] = True
    monkeypatch.setattr(tag_posts, 'szuru', szuru)
    monkeypatch.setattr(tag_posts, 'config', config)
    monkeypatch.setattr('szurubooru_toolkit.szuru', szuru)

    tag_posts.main('1', add_tags=['brand_new_tag'])

    assert 'brand_new_tag' in szuru.updated[0].tags


@pytest.mark.parametrize('add_tags,updates', [(['tagme'], 0), (['new_tag'], 1)])
def test_tag_posts_skips_posts_which_would_not_change(monkeypatch, add_tags, updates):
    szuru = StubSzuru([make_post()])
    config = Config()
    config.tag_posts.update(mode='append', update_implications=False)
    monkeypatch.setattr(tag_posts, 'szuru', szuru)
    monkeypatch.setattr(tag_posts, 'config', config)

    tag_posts.main('1', add_tags=add_tags)

    assert len(szuru.updated) == updates


def test_failed_download_skips_saucenao_when_not_public(monkeypatch, szuru):
    auto_tagger.config.globals['public'] = False
    auto_tagger.config.auto_tagger.update(saucenao=True, md5_search=False, wd_tagger=False)
    monkeypatch.setattr(auto_tagger, 'download_media', lambda url, md5: None)
    monkeypatch.setattr(
        auto_tagger,
        'get_saucenao_results',
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError('SauceNAO must not be called with private URL')),
    )

    run(make_post())


def test_wd_tagger_preserves_booru_rating_and_existing_safety_on_failure(monkeypatch, szuru):
    auto_tagger.config.auto_tagger.update(saucenao=False, md5_search=True, wd_tagger=True, wd_tagger_forced=True)
    monkeypatch.setattr(
        auto_tagger,
        'search_boorus',
        lambda *args, **kwargs: {'danbooru': [BooruPost(id=1, tags='megumin', rating='explicit')]},
    )
    monkeypatch.setattr(auto_tagger, 'download_media', lambda url, md5: b'img')

    class SafeTagger:
        def tag_image(self, image, default_safety, *args):
            return ['solo'], 'safe'

    monkeypatch.setattr(auto_tagger, 'wd_tagger', SafeTagger())
    post = make_post()
    run(post)

    assert post.safety == 'unsafe'


def test_tag_posts_overwrite_does_not_mutate_shared_add_tags(monkeypatch):
    post1 = make_post()
    post2 = make_post()
    post2.id = '2'
    szuru = StubSzuru([post1, post2])
    config = Config()
    config.tag_posts.update(mode='overwrite', update_implications=True, workers=2)
    monkeypatch.setattr(tag_posts, 'szuru', szuru)
    monkeypatch.setattr(tag_posts, 'config', config)
    monkeypatch.setattr(tag_posts, 'get_cached_implications', lambda tag: ['implied_tag'] if tag == 'char' else [])

    shared = ['char']
    tag_posts.main('1 2', add_tags=shared)

    assert shared == ['char']
    assert 'implied_tag' in post1.tags
    assert 'implied_tag' in post2.tags


def test_wd_tagger_not_loaded_when_no_posts_need_it(monkeypatch, szuru):
    # Neither an empty query nor posts already tagged by MD5 should load the ONNX model
    auto_tagger.config.auto_tagger.update(saucenao=False, md5_search=True, wd_tagger=True, wd_tagger_forced=False, workers=1)
    monkeypatch.setattr(auto_tagger, 'wd_tagger', None)

    from szurubooru_toolkit import wdtagger as wdtagger_module

    def fail_init(*args, **kwargs):
        raise AssertionError('WDTagger should not be instantiated when no post falls through to it')

    monkeypatch.setattr(wdtagger_module, 'WDTagger', fail_init)
    monkeypatch.setattr(
        auto_tagger,
        'search_boorus',
        lambda *args, **kwargs: {'danbooru': [BooruPost(id=1, tags='megumin', rating='general')]},
    )
    monkeypatch.setattr(auto_tagger, 'download_media', lambda url, md5: b'img')

    # Empty query
    auto_tagger.main('tagme')
    assert auto_tagger.wd_tagger is None

    # Non-empty query where MD5 search supplies tags
    szuru.posts = [make_post()]
    auto_tagger.main('tagme')
    assert auto_tagger.wd_tagger is None
    assert 'megumin' in szuru.updated[0].tags
