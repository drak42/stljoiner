"""Tests for the join service (`stljoiner serve`)."""
import io
import time

import pytest
import trimesh

from stljoiner import service


@pytest.fixture
def client():
    service.TOKEN = "s3cret"
    service.jobs.clear()
    service.start_worker()
    yield service.app.test_client()
    service.TOKEN = None


AUTH = {"Authorization": "Bearer s3cret"}


def send(client, paths, **form):
    files = [(open(p, "rb"), p.name) for p in paths]
    try:
        return client.post("/v1/jobs", data={"parts": files, **form}, headers=AUTH, content_type="multipart/form-data")
    finally:
        for f, _ in files:
            f.close()


def wait(client, jid, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        info = client.get(f"/v1/jobs/{jid}", headers=AUTH).get_json()
        if info["status"] in ("done", "failed"):
            return info
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_health_needs_no_token(client):
    res = client.get("/v1/health").get_json()
    assert res["service"] == "stljoiner" and res["token_required"] is True


def test_token_required(client, scattered):
    assert client.post("/v1/jobs").status_code == 401
    assert client.get("/v1/jobs/x", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_join_scattered_parts(client, scattered):
    res = send(client, scattered)
    assert res.status_code == 202
    info = wait(client, res.get_json()["id"])
    assert info["status"] == "done", info
    report = info["report"]
    assert report["parts"] == 3 and len(report["joints"]) == 2 and report["unjoined"] == []
    assert report["watertight"] is True
    original = trimesh.load_mesh(scattered[0].parent / "original.stl")
    out = client.get(f"/v1/jobs/{info['id']}/result", headers=AUTH)
    assert out.status_code == 200
    joined = trimesh.load(io.BytesIO(out.data), file_type="stl")
    assert joined.volume == pytest.approx(original.volume, rel=0.01)
    assert client.delete(f"/v1/jobs/{info['id']}", headers=AUTH).status_code == 200
    assert client.get(f"/v1/jobs/{info['id']}", headers=AUTH).status_code == 404


def test_separate_parts_in_3mf(client, scattered):
    info = wait(client, send(client, scattered, format="3mf", union="false").get_json()["id"])
    assert info["status"] == "done" and info["report"]["watertight"] is None
    data = client.get(f"/v1/jobs/{info['id']}/result", headers=AUTH).data
    scene = trimesh.load(io.BytesIO(data), file_type="3mf")
    assert len(scene.geometry) == 3


def test_unrelated_part_is_reported(client, scattered, tmp_path):
    stray = tmp_path / "stray.stl"
    trimesh.creation.icosphere(radius=7).apply_translation([500, 0, 0]).export(stray)
    info = wait(client, send(client, [*scattered, stray]).get_json()["id"])
    assert info["status"] == "done"
    assert info["report"]["unjoined"] == ["stray.stl"]


def test_problems_are_explained(client, scattered, tmp_path):
    bad = tmp_path / "notes.txt"
    bad.write_text("hello")
    assert "unsupported file type" in send(client, [bad]).get_json()["error"]
    assert "Can't write" in send(client, scattered, format="exe").get_json()["error"]
    info = wait(client, send(client, scattered[:1]).get_json()["id"])
    assert info["status"] == "failed" and "at least two parts" in info["error"]
    broken = tmp_path / "broken.stl"
    broken.write_bytes(b"\x00" * 10)
    info = wait(client, send(client, [broken, scattered[0]]).get_json()["id"])
    assert info["status"] == "failed" and "broken.stl" in info["error"]
    pending = send(client, scattered).get_json()["id"]
    assert client.get(f"/v1/jobs/{pending}/result", headers=AUTH).status_code in (409, 200)


def test_refuses_open_address_without_token():
    with pytest.raises(SystemExit):
        service.main(["--host", "0.0.0.0", "--token", ""])
