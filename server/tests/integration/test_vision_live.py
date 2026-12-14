import time

import numpy as np
import pytest

from desk_buddy.vision import FaceDetector, find_model, rgb565_to_bgr

pytestmark = pytest.mark.integration


def test_the_real_model_finds_no_face_in_a_blank_frame(tmp_path):
    path = find_model(tmp_path)  # downloads about 230 KB
    detector = FaceDetector(path)
    session = detector._session
    for i in session.get_inputs():
        print(f"input  {i.name} {i.shape}")
    for o in session.get_outputs():
        print(f"output {o.name} {o.shape}")

    blank = rgb565_to_bgr(bytes(38400))  # a black colour frame, as the camera sends it
    assert detector.detect(blank) == []
    assert detector.detect(np.full((120, 160, 3), 128, np.uint8)) == []

    runs = 20
    start = time.perf_counter()
    for _ in range(runs):
        detector.detect(blank)
    print(f"detect: {(time.perf_counter() - start) / runs * 1000:.1f} ms a frame")
