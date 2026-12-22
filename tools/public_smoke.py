"""Offline, temporary metadata check of the public source tree."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def smoke():
    with tempfile.TemporaryDirectory(prefix="director-smoke-") as tmp:
        work = Path(tmp).resolve()
        if work.is_relative_to(ROOT):
            raise ValueError("Use a temporary directory outside the checkout.")
        jobs = work / "jobs"
        jobs.mkdir()
        # A developer's paths, credentials, selected profiles and history cannot supply missing data.
        env = {k:v for k,v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL"}}
        env.update(PYTHONUTF8="1", PYTHONNOUSERSITE="1",
                   HOME=str(work), USERPROFILE=str(work), CODEX_HOME=str(work / "codex"),
                   VIDEO_DIRECTOR_HOME=str(work / "home"), VIDEO_DIRECTOR_WORKSPACE=str(ROOT),
                   VIDEO_DIRECTOR_WORK_INDEX=str(work / "index.json"),
                   VIDEO_DIRECTOR_JOBS=str(jobs), VIDEO_DIRECTOR_HISTORY_ROOTS=str(jobs),
                   VIDEO_STUDIO_OUTPUT_ROOT=str(work))

        def run(*args):
            command = [sys.executable, "-B", "-S", *map(str, args)]
            reply = subprocess.run(command, cwd=ROOT, env=env, check=True, timeout=60,
                                   stdout=subprocess.PIPE, encoding="utf-8")
            return json.loads(reply.stdout)

        setup = run("tools/install_studio.py")
        if setup["status"] != "METADATA_READY" or setup["profile"] != "default":
            raise RuntimeError("Unexpected default installation state")
        knowledge = run("tools/studio_knowledge.py", "search", "--public-only",
                        "--query", "story", "--limit", "2")
        if not knowledge["records"]:
            raise RuntimeError("Bundled public references unavailable")
        selection = work / "selection.json"
        selection.write_text(json.dumps({"subject":"Demo", "topic":"Synthetic metadata"}), "utf-8")
        source = "local://sha256/" + "1"*64
        intake = run("modules/video-director-agent/director.py", "intake", source,
                     "--selection", selection, "--jobs", jobs)
        job = Path(intake["job"]).resolve()
        if job.parent != jobs:
            raise RuntimeError("Job left the temporary output root")
        manifest = json.loads((job / "job_manifest.json").read_text("utf-8-sig"))
        if (manifest["state"] != "NEW" or manifest["selection_guard"]["status"] != "CLEAR"
                or manifest["source_url"] != source or manifest["selection_guard"]["media_opened"]):
            raise RuntimeError("Metadata-only intake failed")
        return {"status":"METADATA_SMOKE_PASS", "profile":setup["profile"],
                "public_records":len(knowledge["records"]), "job_state":manifest["state"],
                "media":"NOT_RUN", "native_review":"NOT_RUN"}


if __name__ == "__main__":
    print(json.dumps(smoke(), ensure_ascii=False))
