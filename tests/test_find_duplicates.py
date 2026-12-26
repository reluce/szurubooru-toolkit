import szurubooru_toolkit

# find_duplicates reads module-level globals normally created by setup_clients();
# provide stand-ins so the module can be imported in tests.
szurubooru_toolkit.szuru = None
szurubooru_toolkit.config = None

from szurubooru_toolkit.scripts.find_duplicates import candidate_pairs  # noqa: E402
from szurubooru_toolkit.scripts.find_duplicates import find_duplicate_clusters  # noqa: E402


def test_candidate_pairs_never_misses_within_distance():
    # Pigeonhole guarantee: every pair within max_distance must be a candidate
    base = 0x0123456789ABCDEF
    hashes = {0: base}
    for index in range(1, 9):
        hashes[index] = base ^ ((1 << (index * 7)) | (1 << (index * 3)))  # 2 flipped bits each

    pairs = candidate_pairs(hashes, max_distance=4)

    for index in range(1, 9):
        assert (0, index) in pairs


def test_find_duplicate_clusters_exact_distance_check():
    hashes = {
        1: 0b0000_0000,
        2: 0b0000_0011,  # distance 2 from post 1: duplicate
        3: 0b1111_1111,  # far from both
        4: 0b0000_0111,  # distance 3 from post 1, distance 1 from post 2: same cluster
    }

    clusters = find_duplicate_clusters(hashes, max_distance=3)

    assert clusters == [{1, 2, 4}]


def test_find_duplicate_clusters_transitive():
    # 1-2 and 2-3 are within distance, 1-3 is not: still one cluster via transitivity
    hashes = {
        1: 0b0000_0000,
        2: 0b0000_1111,
        3: 0b1111_1111,
    }

    clusters = find_duplicate_clusters(hashes, max_distance=4)

    assert clusters == [{1, 2, 3}]


def test_use_thumbnails_downloads_thumbnail_url_without_md5(monkeypatch):
    from szurubooru_toolkit.config import Config
    from szurubooru_toolkit.scripts import find_duplicates
    from szurubooru_toolkit.szurubooru import Post

    p1 = Post()
    p1.id = '1'
    p1.content_url = 'http://szuru.local/data/posts/1.png'
    p1.thumbnail_url = 'http://szuru.local/data/generated-thumbnails/1.jpg'
    p1.md5 = 'abc123'

    p2 = Post()
    p2.id = '2'
    p2.content_url = 'http://szuru.local/data/posts/2.png'
    p2.thumbnail_url = None
    p2.md5 = 'def456'

    class StubSzuru:
        def get_posts(self, query, videos=False, max_results=None):
            yield '2'
            yield p1
            yield p2

    cfg = Config()
    cfg.globals['url'] = 'http://szuru.local'
    cfg.find_duplicates.update(use_thumbnails=True, workers=1, hide_progress=True, set_relations=False, limit=None)

    downloads = []

    def fake_download(url, md5=None):
        downloads.append((url, md5))
        return b''

    monkeypatch.setattr(find_duplicates, 'szuru', StubSzuru())
    monkeypatch.setattr(find_duplicates, 'config', cfg)
    monkeypatch.setattr(find_duplicates, 'download_media', fake_download)
    monkeypatch.setattr(find_duplicates, 'dhash', lambda data: 0)

    find_duplicates.main('*')

    assert downloads == [
        ('http://szuru.local/data/generated-thumbnails/1.jpg', None),
        ('http://szuru.local/data/posts/2.png', 'def456'),
    ]
