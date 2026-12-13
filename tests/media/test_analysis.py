from __future__ import annotations

import json
from pathlib import Path

from PIL import Image

from photo_manager.converter import image_dimensions
from photo_manager.exposure import analyze_exposure
from photo_manager.histogram import compute_histogram
from photo_manager.lightroom_bridge import LightroomBridge


def test_histogram_and_exposure_detection(tmp_path: Path) -> None:
    image_path = tmp_path / "histogram.png"
    image = Image.new("RGB", (4, 2))
    image.putdata(
        [
            (255, 0, 0),
            (0, 255, 0),
            (0, 0, 255),
            (255, 255, 255),
            (0, 0, 0),
            (128, 64, 32),
            (64, 128, 192),
            (10, 20, 30),
        ]
    )
    image.save(image_path)

    histogram = compute_histogram(image_path)
    assert len(histogram.red) == 256
    assert len(histogram.green) == 256
    assert len(histogram.blue) == 256
    assert sum(histogram.red) == 8
    assert sum(histogram.green) == 8
    assert sum(histogram.blue) == 8

    clipped = tmp_path / "clipped.png"
    gray = Image.new("L", (100, 100), 128)
    values = [0] * 8 + [1] * 3 + [254] * 2 + [255] * 6
    gray.putdata(values + [128] * (10000 - len(values)))
    gray.save(clipped)
    exposure = analyze_exposure(clipped)
    assert exposure.underexposed
    assert exposure.overexposed


def test_image_dimensions_reads_source_resolution(tmp_path: Path) -> None:
    image_path = tmp_path / "dimensions.jpg"
    Image.new("RGB", (40, 24), "white").save(image_path)
    assert image_dimensions(image_path) == (40, 24)


def test_lightroom_bridge_round_trip_and_operation_reuse(tmp_path: Path) -> None:
    bridge = LightroomBridge(tmp_path / "bridge")
    photo = tmp_path / "photo.cr3"

    operation_id = bridge.enqueue("import", photo)
    request = json.loads(
        (bridge.requests_dir / f"{operation_id}.json").read_text(encoding="utf-8")
    )
    assert request["action"] == "import"
    assert request["path"] == str(photo.resolve())

    ack_path = bridge.acks_dir / f"{operation_id}.json"
    ack_path.write_text(
        json.dumps({"operation_id": operation_id, "status": "success"}),
        encoding="utf-8",
    )
    acknowledgements = bridge.pending_acks()
    assert acknowledgements[0][1]["operation_id"] == operation_id
    bridge.acknowledge(acknowledgements[0][0])
    assert not ack_path.exists()

    # A stable operation id only enqueues one request file.
    first = bridge.enqueue("remove", photo, "stable-operation")
    second = bridge.enqueue("remove", photo, "stable-operation")
    assert first == second == "stable-operation"
    assert len(list(bridge.requests_dir.glob("stable-operation.json"))) == 1

    render_directory = bridge.root / "renders" / "render-operation"
    render_id = bridge.enqueue("render", photo, "render-operation", render_directory)
    render_request = json.loads(
        (bridge.requests_dir / f"{render_id}.json").read_text(encoding="utf-8")
    )
    assert render_request["action"] == "render"
    assert render_request["output_path"] == str(render_directory.resolve())
