"""Photo → reference alignment: the strict test and the second chance for
boards with many identical parts (nn_engine.estimate_homography)."""

import cv2
import numpy as np
import pytest

from tests.synth import make_board

pytestmark = pytest.mark.unit

nn = pytest.importorskip("nn_engine")


def repetitive_board(seed=3):
    """A board that is mostly the same 'connector' repeated in a grid, with a
    few one-off parts — like a real backplane."""
    rng = np.random.default_rng(seed)
    tile = (rng.random((110, 150, 3)) * 255).astype(np.uint8)
    tile = cv2.GaussianBlur(tile, (5, 5), 0)
    for _ in range(8):
        x, y = int(rng.integers(5, 120)), int(rng.integers(5, 80))
        cv2.rectangle(tile, (x, y), (x + int(rng.integers(8, 28)), y + int(rng.integers(8, 28))),
                      tuple(int(c) for c in rng.integers(0, 255, 3)), -1)
    board = np.tile(tile, (9, 8, 1))[:900, :1200].copy()
    for _ in range(14):                       # the one-off parts
        x, y = int(rng.integers(0, 1100)), int(rng.integers(0, 820))
        cv2.circle(board, (x + 40, y + 40), int(rng.integers(12, 38)),
                   tuple(int(c) for c in rng.integers(0, 255, 3)), -1)
        cv2.putText(board, str(int(rng.integers(100, 999))), (x, y + 30),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 255, 255), 2)
    return board


def shot(board, x1, y1, x2, y2, out_w=1080, tilt=0.03, brightness=8):
    """Photo of a part of the board with a little perspective. Returns the
    photo and the true homography photo → board."""
    w = out_w
    h = int(out_w * (y2 - y1) / (x2 - x1))
    src = np.float32([[x1, y1], [x2, y1], [x2, y2], [x1, y2]])
    dst = np.float32([[w * tilt, h * tilt / 2], [w * (1 - tilt / 3), 0],
                      [w, h * (1 - tilt)], [0, h]])
    M = cv2.getPerspectiveTransform(src, dst)
    photo = cv2.warpPerspective(board, M, (w, h), flags=cv2.INTER_CUBIC)
    photo = cv2.convertScaleAbs(photo, alpha=0.95, beta=brightness)
    photo = cv2.imdecode(cv2.imencode(".jpg", photo, [cv2.IMWRITE_JPEG_QUALITY, 85])[1], 1)
    return photo, np.linalg.inv(M)


def corner_error(H, H_true, photo):
    h, w = photo.shape[:2]
    q = np.float32([[0, 0], [w, 0], [w, h], [0, h]]).reshape(-1, 1, 2)
    return float(np.abs(cv2.perspectiveTransform(q, H)
                        - cv2.perspectiveTransform(q, H_true)).max())


def test_ordinary_photo_is_untouched_by_the_second_chance():
    board = make_board()
    photo, H_true = shot(board, 100, 80, 1100, 830)
    sift = nn.reference_sift(board)
    H_a, info_a = nn.estimate_homography(board, photo, ref_sift=sift, robust=False)
    H_b, info_b = nn.estimate_homography(board, photo, ref_sift=sift, robust=True)
    assert H_a is not None and "method" not in info_b
    assert np.allclose(H_a, H_b)
    assert corner_error(H_a, H_true, photo) < 6


def test_board_of_identical_parts_gets_a_second_chance():
    board = repetitive_board()
    sift = nn.reference_sift(board)
    rescued = 0
    for box in ((80, 60, 700, 480), (420, 300, 1100, 760), (200, 380, 820, 800)):
        photo, H_true = shot(board, *box)
        strict, _ = nn.estimate_homography(board, photo, ref_sift=sift, robust=False)
        H, info = nn.estimate_homography(board, photo, ref_sift=sift)
        assert H is not None, info
        assert corner_error(H, H_true, photo) < 12, info
        if strict is None:
            assert info["method"] == "robust"
            assert info["inliers"] >= nn.ROBUST_MIN_INLIERS
            rescued += 1
    assert rescued >= 1, "the test board no longer defeats the strict test"


def test_closer_shot_of_identical_parts():
    board = repetitive_board()
    photo, H_true = shot(board, 300, 250, 760, 560)       # a quarter of the board width
    H, info = nn.estimate_homography(board, photo, ref_sift=nn.reference_sift(board))
    assert H is not None, info
    assert corner_error(H, H_true, photo) < 12, info


def test_photo_of_something_else_is_not_aligned():
    board = repetitive_board()
    other, _ = shot(repetitive_board(seed=11), 100, 80, 1000, 700)
    assert nn.estimate_homography(board, other, ref_sift=nn.reference_sift(board))[0] is None
    noise = (np.random.default_rng(1).random((720, 1080, 3)) * 255).astype(np.uint8)
    assert nn.estimate_homography(board, noise, ref_sift=nn.reference_sift(board))[0] is None
