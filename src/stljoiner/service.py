"""Join service for other programs: `stljoiner serve`.

Another program (such as a 3D-model library) sends the parts, gets a job number back, asks how
the job is going, and downloads the joined file. Jobs run one at a time in a background thread,
are kept in memory only, and are forgotten a while after they finish.

This is not the web interface: `stljoiner web` is one interactive session for a person at a
browser. The service has no web page and keeps nothing on disk.

Run:  stljoiner serve --host 0.0.0.0 --port 4300 --token SECRET
"""
from __future__ import annotations

import argparse
import hmac
import io
import os
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import trimesh
from flask import Flask, jsonify, request, send_file

from stljoiner import join as stljoin
from stljoiner.version import __version__

MAX_PART_FILES = 200
MAX_QUEUED = 4
JOB_TTL_SECONDS = 30 * 60

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = 512 * 1024 * 1024
TOKEN: str | None = None


class JobError(Exception):
    """A problem with the parts or options, with a message safe to show the person."""


@dataclass
class Job:
    id: str
    files: list[tuple[str, bytes]]
    fmt: str
    union: bool
    tolerance: float
    status: str = "queued"                  # queued, running, done, failed
    error: str | None = None
    report: dict | None = None
    result: bytes | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None

    def info(self) -> dict:
        return {"id": self.id, "status": self.status, "error": self.error, "report": self.report,
                "format": self.fmt, "union": self.union, "parts_sent": len(self.files),
                "created": self.created, "finished": self.finished}


jobs: dict[str, Job] = {}
jobs_lock = threading.Lock()
work: queue.Queue[Job] = queue.Queue()


def error(msg: str, code: int = 400):
    return jsonify({"error": msg}), code


def unjoined(n: int, chosen: list[stljoin.Match], root: int) -> list[int]:
    """Parts not connected to the root part by the chosen joints."""
    parent = list(range(n))

    def find(k: int) -> int:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for m in chosen:
        parent[find(m.a.part)] = find(m.b.part)
    return [k for k in range(n) if find(k) != find(root)]


def run_job(job: Job) -> None:
    """Load, assemble and export one job's parts; fills in job.result and job.report."""
    meshes: list[trimesh.Trimesh] = []
    names: list[str] = []
    for name, data in job.files:
        try:
            parts = stljoin.load_parts(io.BytesIO(data), name)
        except Exception as exc:  # trimesh raises many kinds of errors for bad files
            raise JobError(f"{name} could not be read as a mesh: {exc}") from exc
        for part_name, mesh in parts:
            meshes.append(mesh)
            names.append(part_name)
    if len(meshes) < 2:
        raise JobError("Joining needs at least two parts.")

    world, chosen = stljoin.assemble(meshes, names, max_faces=12, min_area_frac=0.005,
                                     tol=job.tolerance, verbose=False)
    if not chosen:
        raise JobError("No mating faces were found between these parts, so nothing was joined. "
                       "Check that they were cut from the same object.")
    root = max(range(len(meshes)), key=lambda k: meshes[k].volume if meshes[k].is_volume else meshes[k].area)
    left = unjoined(len(meshes), chosen, root)
    placed = [m.copy().apply_transform(t) for m, t in zip(meshes, world, strict=True)]
    job.result = stljoin.export_result(placed, names, job.fmt, union=job.union)

    whole = trimesh.util.concatenate(placed)
    out = stljoin.load_parts(io.BytesIO(job.result), f"joined.{job.fmt}")[0][1] if job.union else whole
    job.report = {
        "parts": len(meshes),
        "joints": [{"a": names[m.a.part], "b": names[m.b.part], "fit": round(m.iou * 100, 1),
                    "ambiguous": bool(m.ambiguous), "in_place": bool(m.in_place)} for m in chosen],
        "unjoined": [names[k] for k in left],
        "size_mm": [round(float(v), 1) for v in whole.extents],
        "watertight": bool(out.is_watertight) if job.union else None,
        "bytes": len(job.result),
    }


def worker() -> None:
    while True:
        job = work.get()
        job.status = "running"
        try:
            run_job(job)
            job.status = "done"
        except JobError as exc:
            job.status, job.error = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 - report any engine failure instead of dying
            job.status, job.error = "failed", f"Joining failed: {exc}"
        finally:
            job.files = []                  # free the uploads as soon as possible
            job.finished = time.time()
            work.task_done()


def forget_old_jobs() -> None:
    cutoff = time.time() - JOB_TTL_SECONDS
    with jobs_lock:
        for jid in [j.id for j in jobs.values() if j.finished and j.finished < cutoff]:
            del jobs[jid]


@app.before_request
def check_token():
    if request.path == "/v1/health" or TOKEN is None:
        return None
    sent = request.headers.get("Authorization", "")
    if not hmac.compare_digest(sent, f"Bearer {TOKEN}"):
        return error("A valid token is needed: send 'Authorization: Bearer <token>'.", 401)
    forget_old_jobs()
    return None


@app.errorhandler(413)
def too_large(_exc):
    return error(f"The parts are too large together (limit {app.config['MAX_CONTENT_LENGTH'] // 2**20} MB).", 413)


@app.get("/v1/health")
def health():
    return jsonify({"service": "stljoiner", "version": __version__, "queued": work.qsize(),
                    "token_required": TOKEN is not None})


@app.post("/v1/jobs")
def create_job():
    files = request.files.getlist("parts")
    if not files:
        return error("Send the parts as files in the 'parts' field.")
    if len(files) > MAX_PART_FILES:
        return error(f"Too many files: {len(files)} (at most {MAX_PART_FILES}).")
    fmt = str(request.form.get("format", "stl")).lower().lstrip(".")
    if fmt not in stljoin.OUTPUT_FORMATS:
        return error(f"Can't write '{fmt}' files (use {', '.join(stljoin.OUTPUT_FORMATS)}).")
    union = str(request.form.get("union", "true")).lower() not in ("false", "0", "no")
    try:
        tolerance = float(request.form.get("tolerance", 0.05))
    except ValueError:
        return error("The tolerance must be a number, such as 0.05.")
    if not 0 < tolerance <= 0.5:
        return error("The tolerance must be between 0 and 0.5.")
    parts = []
    for f in files:
        name = Path(f.filename or "part.stl").name
        ext = Path(name).suffix.lower().lstrip(".")
        if ext not in stljoin.INPUT_FORMATS:
            return error(f"{name}: unsupported file type (use {', '.join(stljoin.INPUT_FORMATS)}).")
        parts.append((name, f.read()))
    if work.qsize() >= MAX_QUEUED:
        return error("The joiner is busy with other jobs. Try again in a few minutes.", 429)
    job = Job(id=secrets.token_hex(8), files=parts, fmt=fmt, union=union, tolerance=tolerance)
    with jobs_lock:
        jobs[job.id] = job
    work.put(job)
    return jsonify(job.info()), 202


def find_job(jid: str) -> Job | None:
    with jobs_lock:
        return jobs.get(jid)


@app.get("/v1/jobs/<jid>")
def job_status(jid):
    job = find_job(jid)
    if not job:
        return error("No such job: it may have finished more than 30 minutes ago.", 404)
    return jsonify(job.info())


@app.get("/v1/jobs/<jid>/result")
def job_result(jid):
    job = find_job(jid)
    if not job:
        return error("No such job: it may have finished more than 30 minutes ago.", 404)
    if job.status != "done" or job.result is None:
        return error(f"The job is {job.status}, so there is no result.", 409)
    return send_file(io.BytesIO(job.result), mimetype="application/octet-stream", as_attachment=True,
                     download_name=f"joined.{job.fmt}")


@app.delete("/v1/jobs/<jid>")
def job_delete(jid):
    with jobs_lock:
        job = jobs.get(jid)
        if job and job.status in ("done", "failed"):
            del jobs[jid]
            return jsonify({"deleted": True})
    if not job:
        return error("No such job.", 404)
    return error("The job is still running; it is forgotten 30 minutes after it finishes.", 409)


_worker_started = threading.Event()


def start_worker() -> None:
    """Start the background thread that runs the jobs (once)."""
    if not _worker_started.is_set():
        _worker_started.set()
        threading.Thread(target=worker, name="stljoiner-jobs", daemon=True).start()


def main(argv: list[str] | None = None) -> int:
    global TOKEN
    ap = argparse.ArgumentParser(prog="stljoiner serve",
                                 description="Start the join service for other programs (no web page).")
    ap.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=4300, help="port to listen on (default 4300)")
    ap.add_argument("--token", default=os.environ.get("STLJOINER_TOKEN"),
                    help="token callers must send as 'Authorization: Bearer <token>' (or set STLJOINER_TOKEN)")
    ap.add_argument("--max-upload-mb", type=int, default=int(os.environ.get("STLJOINER_MAX_UPLOAD_MB", 512)),
                    help="largest upload of parts together, in MB (default 512)")
    ap.add_argument("--version", action="version", version=f"stljoiner {__version__}")
    args = ap.parse_args(argv)
    TOKEN = args.token or None
    if TOKEN is None and args.host not in ("127.0.0.1", "localhost"):
        ap.error("set a token (--token or STLJOINER_TOKEN) when listening on another address than this computer")
    app.config["MAX_CONTENT_LENGTH"] = args.max_upload_mb * 1024 * 1024
    start_worker()
    print(f"stljoiner join service {__version__}: http://{args.host}:{args.port}/v1  (Ctrl+C to stop)")
    from werkzeug.serving import run_simple

    run_simple(args.host, args.port, app, threaded=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
