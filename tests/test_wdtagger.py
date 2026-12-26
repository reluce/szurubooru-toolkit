from io import BytesIO
from pathlib import Path

import pytest

pytest.importorskip('onnxruntime')
onnx = pytest.importorskip('onnx')

import shutil  # noqa: E402
import subprocess  # noqa: E402

import numpy as np  # noqa: E402
from onnx import TensorProto  # noqa: E402
from onnx import helper  # noqa: E402
from onnx import numpy_helper  # noqa: E402
from PIL import Image  # noqa: E402

from szurubooru_toolkit.wdtagger import WDTagger  # noqa: E402
from szurubooru_toolkit.wdtagger import frame_timestamps  # noqa: E402

INPUT_SIZE = 448

# selected_tags.csv rows: general tags (category 0), a character tag (category 4)
# and the four rating tags (category 9)
TAGS_CSV = """tag_id,name,category,count
0,solo,0,100
1,long_hair,0,100
2,hatsune_miku,4,100
3,general,9,100
4,sensitive,9,100
5,questionable,9,100
6,explicit,9,100
"""

# The model averages the BGR pixel values (0-255) per channel and multiplies with
# this matrix (scaled by /255), so a solid-color image deterministically selects one
# row as the tag scores. The input is BGR: a red RGB image selects row 2, a green
# image row 1 and a blue image row 0.
#                      solo  hair  miku  gen  sens  ques  expl
WEIGHTS = np.array(
    [
        [0.1, 0.5, 0.6, 0.05, 0.1, 0.2, 0.9],  # blue: long_hair, miku below char threshold, explicit
        [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # green: nothing
        [0.9, 0.2, 0.95, 0.8, 0.1, 0.05, 0.02],  # red: solo + miku, rating general
    ],
    dtype=np.float32,
)


def build_model(path) -> None:
    nodes = [
        helper.make_node('ReduceMean', ['input'], ['pooled'], axes=[1, 2], keepdims=0),
        helper.make_node('MatMul', ['pooled', 'weights'], ['output']),
    ]
    graph = helper.make_graph(
        nodes,
        'fake_wd_tagger',
        [helper.make_tensor_value_info('input', TensorProto.FLOAT, [None, INPUT_SIZE, INPUT_SIZE, 3])],
        [helper.make_tensor_value_info('output', TensorProto.FLOAT, [None, WEIGHTS.shape[1]])],
        [numpy_helper.from_array(WEIGHTS / 255.0, name='weights')],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 13)])
    model.ir_version = 8
    onnx.save(model, str(path))


def make_image(color: tuple, size: tuple = (64, 64), mode: str = 'RGB') -> bytes:
    buffer = BytesIO()
    Image.new(mode, size, color=color).save(buffer, format='PNG')
    return buffer.getvalue()


@pytest.fixture(scope='module')
def model_dir(tmp_path_factory):
    path = tmp_path_factory.mktemp('wdtagger')
    build_model(path / 'model.onnx')
    (path / 'selected_tags.csv').write_text(TAGS_CSV)
    return path


@pytest.fixture(scope='module')
def wd_tagger(model_dir):
    return WDTagger(str(model_dir))


def test_general_and_character_tags_with_rating(wd_tagger):
    tags, rating = wd_tagger.tag_image(make_image((255, 0, 0)), 'safe', set_tag=False)

    # solo (0.9) clears the general threshold, long_hair (0.2) doesn't,
    # hatsune_miku (0.95) clears the character threshold
    assert sorted(tags) == ['hatsune_miku', 'solo']
    assert rating == 'safe'


def test_character_threshold_is_respected(wd_tagger):
    tags, rating = wd_tagger.tag_image(make_image((0, 0, 255)), 'safe', set_tag=False)

    # hatsune_miku (0.6) clears the general threshold but not the character threshold
    assert tags == ['long_hair']
    assert rating == 'unsafe'


def test_character_threshold_can_be_lowered(wd_tagger):
    tags, _ = wd_tagger.tag_image(make_image((0, 0, 255)), 'safe', character_threshold=0.5, set_tag=False)

    assert 'hatsune_miku' in tags


def test_set_tag_adds_wd_tagger(wd_tagger):
    tags, _ = wd_tagger.tag_image(make_image((255, 0, 0)), 'safe', set_tag=True)

    assert 'wd_tagger' in tags


def test_no_tags_above_threshold_keeps_rating(wd_tagger):
    tags, rating = wd_tagger.tag_image(make_image((0, 255, 0)), 'sketchy', set_tag=False)

    # All scores are zero: no tags, the rating argmax defaults to the first rating tag (general)
    assert tags == []
    assert rating == 'safe'


def test_invalid_image_falls_back_to_default(wd_tagger):
    tags, rating = wd_tagger.tag_image(b'not-an-image', 'sketchy')

    assert tags == []
    assert rating == 'sketchy'


def test_non_square_image_is_padded(wd_tagger):
    # A blue landscape image is padded with white; the blue channel mean stays at 255,
    # so the blue row still dominates the scores
    tags, rating = wd_tagger.tag_image(make_image((0, 0, 255), size=(448, 224)), 'safe', set_tag=False)

    assert 'long_hair' in tags
    assert rating == 'unsafe'


def test_rgba_image_is_composited(wd_tagger):
    tags, rating = wd_tagger.tag_image(make_image((255, 0, 0, 255), mode='RGBA'), 'safe', set_tag=False)

    assert sorted(tags) == ['hatsune_miku', 'solo']
    assert rating == 'safe'


def test_review_band_adds_needs_review(wd_tagger):
    # hatsune_miku scores 0.6 on a blue image: below the character threshold but inside the review band
    tags, _ = wd_tagger.tag_image(make_image((0, 0, 255)), 'safe', set_tag=False, review_threshold=0.5)

    assert 'needs_review' in tags
    assert 'hatsune_miku' not in tags


def test_confident_character_not_marked_for_review(wd_tagger):
    # hatsune_miku scores 0.95 on a red image: clears the character threshold, no review needed
    tags, _ = wd_tagger.tag_image(make_image((255, 0, 0)), 'safe', set_tag=False, review_threshold=0.5)

    assert 'hatsune_miku' in tags
    assert 'needs_review' not in tags


def test_frame_timestamps_scale_with_duration():
    # Short video: minimum of 3 frames
    assert len(frame_timestamps(10)) == 3
    # ~2 minutes: one frame per 15s
    assert len(frame_timestamps(120)) == 8
    # Long video: capped at 16 frames
    assert len(frame_timestamps(3600)) == 16


def test_frame_timestamps_stay_within_duration():
    for duration in (1, 30, 300, 7200):
        timestamps = frame_timestamps(duration)
        assert timestamps == sorted(timestamps)
        assert all(0 <= timestamp <= duration for timestamp in timestamps)


def test_frame_timestamps_zero_duration():
    assert frame_timestamps(0) == [0.0]


@pytest.mark.skipif(
    not (shutil.which('ffmpeg') and shutil.which('ffprobe')),
    reason='ffmpeg/ffprobe not installed',
)
def test_tag_video_averages_frames(wd_tagger, tmp_path):
    # A solid red test video must produce the same tags as a solid red image
    video_path = tmp_path / 'red.mp4'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=64x64:d=5:r=10'] + ['-pix_fmt', 'yuv420p', str(video_path)],
        check=True,
        capture_output=True,
    )

    tags, rating = wd_tagger.tag_video(video_path.read_bytes(), 'sketchy', set_tag=False)

    assert 'solo' in tags
    assert 'hatsune_miku' in tags
    assert rating == 'safe'


def test_tag_video_invalid_content_falls_back(wd_tagger):
    tags, rating = wd_tagger.tag_video(b'not-a-video', 'sketchy')

    assert tags == []
    assert rating == 'sketchy'


def test_resolve_providers_keeps_cpu_fallback():
    from szurubooru_toolkit.utils import resolve_onnx_providers

    assert resolve_onnx_providers(None) == ['CPUExecutionProvider']
    assert resolve_onnx_providers(['CPUExecutionProvider']) == ['CPUExecutionProvider']


def test_unavailable_provider_falls_back_to_cpu(model_dir):
    wd_tagger = WDTagger(str(model_dir), providers=['BogusExecutionProvider'])

    assert wd_tagger.session.get_providers() == ['CPUExecutionProvider']
    _, rating = wd_tagger.tag_image(make_image((0, 0, 255)), 'safe', set_tag=False)
    assert rating == 'unsafe'


def test_selected_tag_categories_exclude_ratings_and_markers():
    tagger = WDTagger.__new__(WDTagger)
    tagger.tags = np.array(['solo', 'miku', 'general'])
    tagger.categories = np.array([0, 4, 9])
    assert tagger.tag_categories(['miku', 'general', 'needs_review', 'wd_tagger']) == {'miku': 'character'}


def test_predict_video_hands_ffprobe_a_closed_complete_file(monkeypatch):
    # Windows can't open a NamedTemporaryFile that's still open, so the video must be fully written and closed
    from szurubooru_toolkit import wdtagger as wdtagger_module

    seen = {}

    def fake_run(command, **kwargs):
        path = Path(command[-1])
        seen['path'], seen['content'] = path, path.read_bytes()
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(wdtagger_module.shutil, 'which', lambda name: name)
    monkeypatch.setattr(wdtagger_module.subprocess, 'run', fake_run)

    assert WDTagger.predict_video(None, b'video-bytes') is None
    assert seen['content'] == b'video-bytes'
    assert not seen['path'].exists()


def test_session_options_apply_threads_and_low_memory(model_dir):
    tagger = WDTagger(str(model_dir), threads=2, low_memory=True)
    opts = tagger.session.get_session_options()

    assert opts.intra_op_num_threads == 2
    assert opts.inter_op_num_threads == 1
    assert opts.enable_cpu_mem_arena is False
    assert opts.enable_mem_pattern is False

    tags, rating = tagger.tag_image(make_image((255, 0, 0)), 'safe', set_tag=False)
    assert sorted(tags) == ['hatsune_miku', 'solo']
    assert rating == 'safe'


def test_predict_batch_runs_single_onnx_call_and_matches_predict(model_dir, monkeypatch):
    tagger = WDTagger(str(model_dir))
    images = [make_image((255, 0, 0)), make_image((0, 0, 255)), make_image((0, 255, 0))]
    expected = [tagger.predict(img) for img in images]

    calls = []
    real_run = tagger.session.run

    def spy_run(output_names, input_feed):
        calls.append(input_feed[tagger.input_name].shape)
        return real_run(output_names, input_feed)

    monkeypatch.setattr(tagger.session, 'run', spy_run)

    batched = tagger.predict_batch(images)

    assert calls == [(3, INPUT_SIZE, INPUT_SIZE, 3)]
    assert len(batched) == 3
    for got, exp in zip(batched, expected):
        # ReduceMean over 448*448 float32 pixels exceeds 2^24 exact precision;
        # batch=1 vs batch>1 use different SIMD reduction orders on x86_64 ORT.
        np.testing.assert_allclose(got, exp, atol=1e-2)


def test_rgba_transparent_pixels_composite_onto_white(wd_tagger):
    # Fully transparent pixels composited onto white (255, 255, 255) produce high scores
    # across all channels; opaque red matches row 2 only.
    transparent = make_image((0, 0, 0, 0), mode='RGBA')
    white = make_image((255, 255, 255), mode='RGB')
    np.testing.assert_allclose(wd_tagger.predict(transparent), wd_tagger.predict(white), atol=1e-5)
