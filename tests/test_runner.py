import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from runner import HOME, Session, catalog, default_folder
from runner.__main__ import create_app
from runner.console import Console, LIMIT, MAX_LINE


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.robot = self.root / "another robot"
        self.robot.mkdir()
        (self.robot / "robot.yaml").write_text(
            "tasks:\n  Run Task:\n    shell: python run.py\n"
            "devTasks:\n  Check:\n    shell: python test.py\n"
        )
        self.item = catalog(self.root)["robots"][1]

    def test_discovery_is_shallow_and_skips_invalid_manifests(self):
        (self.root / "robot.yaml").write_text("tasks: [broken")
        (self.root / "link").symlink_to(self.robot)
        (self.robot / "run.py").write_text("raise RuntimeError('must not import')")
        library = catalog(self.root)
        home, other = library["robots"]
        self.assertEqual(library["skipped"], [self.root.name])
        self.assertNotIn("Runner", home["tasks"])
        self.assertTrue(home["guided"])
        self.assertFalse(other["guided"])
        self.assertEqual(other["tasks"], ["Run Task"])
        self.assertEqual(other["devTasks"], ["Check"])
        self.assertEqual(catalog(self.robot)["robots"][1], other)

    def test_same_folder_name_does_not_grant_pipeline(self):
        self.robot.rename(self.root / HOME.name)
        other = catalog(self.root)["robots"][1]
        with self.assertRaises(ValueError):
            Session().start(other, "pipeline", org="fixture")

    def test_sibling_discovery_only_in_robots_folder(self):
        with patch.dict("os.environ", {"ROBOT_FOLDER": ""}):
            with patch("runner.HOME", self.robot):
                self.assertEqual(default_folder(), self.robot)
            with patch("runner.HOME", self.root / "robots" / "fetch-repos-bot"):
                self.assertEqual(default_folder(), self.root / "robots")
                with patch.dict("os.environ", {"ROBOT_FOLDER": str(self.robot)}):
                    self.assertEqual(default_folder(), str(self.robot))

    def test_producer_and_follow_up_share_run_without_leaking_to_other_robots(self):
        session = Session()
        home = catalog(HOME)["robots"][0]
        self.assertIn("Seed", home["devTasks"])
        self.assertNotIn("Seed", home["tasks"])
        with patch.dict("os.environ", {"FRB_INPUT_FILE": "old.json", "FRB_RUN_ID": ""}), \
                patch("runner.subprocess.Popen") as popen:
            popen.return_value.poll.return_value = 0
            popen.return_value.stdout = io.BytesIO()
            session.start(home, "tasks", "Producer", org="fixture")
            env = popen.call_args.kwargs["env"]
            self.assertEqual(env["FRB_ORG"], "fixture")
            self.assertNotIn("FRB_INPUT_FILE", env)
            self.assertTrue(env["FRB_RUN_ID"])
            for task in ("QueueStatus", "Consumer", "Reporter"):
                popen.return_value.stdout = io.BytesIO()
                session.start(home, "tasks", task)
                self.assertEqual(popen.call_args.kwargs["env"]["FRB_RUN_ID"], env["FRB_RUN_ID"])
            popen.return_value.stdout = io.BytesIO()
            session.start(self.item, "tasks", "Run Task")
            self.assertEqual(popen.call_args.kwargs["env"]["FRB_RUN_ID"], "")

    def test_run_in_target_directory_and_report_failure(self):
        session = Session()
        with patch("runner.subprocess.Popen") as popen:
            popen.return_value.stdout = io.BytesIO()
            popen.return_value.poll.return_value = None
            self.assertTrue(session.start(self.item, "devTasks", "Check")["active"])
            with self.assertRaises(ValueError):
                session.start(self.item, "tasks", "Run Task")
            popen.assert_called_once()
            self.assertEqual(popen.call_args.args[0][1:],
                             ["run", "-r", str(self.robot / "robot.yaml"), "--dev", "-t", "Check", "--silent"])
            self.assertEqual(popen.call_args.kwargs["cwd"], self.robot)
            popen.return_value.poll.return_value = 10
            self.assertEqual(session.status()["code"], 10)
            self.assertFalse(session.status()["active"])

    def test_stop_reaps_a_local_job(self):
        session = Session()
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                                stdout=subprocess.PIPE, start_new_session=True)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        with patch("runner.launch", return_value=proc):
            session.start(self.item, "tasks", "Run Task")
        session.stop()
        self.assertFalse(session.status()["active"])
        self.assertTrue(session.status()["stopped"])

    def test_only_selected_tasks_can_be_started(self):
        app = create_app("http://testserver", "test", self.root)
        with TestClient(app) as client, patch("runner.subprocess.Popen") as popen:
            self.assertEqual(client.get("/library").status_code, 403)
            client.headers["X-Runner-Key"] = "test"
            self.assertEqual(client.get("/library").status_code, 200)
            self.assertEqual(client.get("/library", headers={"Origin": "https://example.org"}).status_code, 403)
            self.assertEqual(client.get("/library", headers={"Host": "example.org"}).status_code, 403)
            for path, task in ((self.robot, "Check"), (self.root, "Run Task"), (HOME, "Runner")):
                response = client.post("/start", json={"path": str(path), "group": "tasks", "task": task})
                self.assertEqual(response.status_code, 400)
            popen.assert_not_called()

    def test_guided_run_has_worker_limits(self):
        home = catalog(HOME)["robots"][0]
        for count in (0, 17):
            with self.assertRaises(ValueError):
                Session().start(home, "pipeline", org="fixture", workers=count)

    def test_pipeline_status_keeps_verification_separate_from_zip_creation(self):
        session = Session()
        counts = {"expected": 4, "succeeded": 4}
        report = {"verdict": "success", "counts": counts, "final_archive": {"error": "write failed"}}
        session.pipeline = SimpleNamespace(snapshot=lambda: {
            "report": report, "finished": True, "stage": "done", "total": 4, "finished_items": 4,
            "workers": [], "error": None, "cancelled": False, "run_dir": str(self.root),
        })
        status = session.status()
        self.assertEqual(status["counts"], counts)
        self.assertTrue(status["archive_error"])
        report["final_archive"] = {"repositories": 4}
        self.assertFalse(session.status()["archive_error"])

    def test_console_limits_and_filters_before_retaining(self):
        with patch.dict("os.environ", {"GITHUB_TOKEN": "synthetic-value"}):
            console = Console()
        console.pipe(io.BytesIO(b"\x1b[34mtest synthetic-value\x1b[0m\npassword=hunter2\n"
                                + b"x" * (MAX_LINE + 20) + b"tail\nlast"))
        self.assertEqual([row[-1] for row in console.after(0)],
                         ["test [REDACTED]", "[REDACTED]", "[long line omitted]", "last"])
        for i in range(LIMIT + 1):
            console.write("rcc", str(i).encode())
        self.assertEqual(len(console.after(0)), LIMIT)
        self.assertEqual(console.after(LIMIT + 4)[0][-1], str(LIMIT))

    def test_stream_authorization_and_resume(self):
        app = create_app("http://testserver", "test", self.root)
        with TestClient(app) as client:
            self.assertEqual(client.get("/stream").status_code, 403)
            client.headers["X-Runner-Key"] = "test"
            self.assertEqual(client.get("/stream").status_code, 204)
            with patch("runner.launch") as launch:
                launch.return_value.stdout = io.BytesIO(b"first\nsecond\n")
                launch.return_value.poll.return_value = 0
                res = client.post("/start", json={"path": str(self.robot), "task": "Run Task", "group": "tasks"})
                self.assertEqual(res.status_code, 200)
                packets = [json.loads(p) for p in client.get("/stream").text.splitlines()]
                self.assertTrue(packets[-1]["final"])
                run = packets[-1]["run"]
                final = client.get("/stream", params={"run": run, "after": 1}).json()
                self.assertEqual([line[-1] for line in final["lines"]], ["second"])
                self.assertEqual(len(client.get("/stream?run=old&after=999").json()["lines"]), 2)

    def test_pipeline_reads_only_new_bytes_and_masks_split_values(self):
        run = SimpleNamespace(run_dir=self.root, finished=False)
        worker = self.root / "logs/console/worker-1.log"
        worker.parent.mkdir(parents=True)
        worker.write_text("processing\npassword=arti")
        console = Console()

        def finish(_):
            self.assertEqual([row[-1] for row in console.after(0)], ["processing"])
            with worker.open("a") as output:
                output.write("ficial\narchived")
            (self.root / "assistant-pipeline.log").write_text("done\n")
            run.finished = True

        with patch("runner.console.time.sleep", finish):
            console.pipeline(run)
        self.assertEqual([row[2:] for row in console.after(0)],
                         [("worker-1", "processing"), ("pipeline", "done"),
                          ("worker-1", "[REDACTED]"), ("worker-1", "archived")])
