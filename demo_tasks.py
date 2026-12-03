"""Local fixture provider and durable city runs used only by the Mac preview."""
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
import uuid

from development.local_dashboard_v3_candidate import places

FIXTURE_PAGES = (
    ("独立玩具店样本", "桌游店样本"),
    ("拼图店样本", "礼品店样本"),
)


class DemoTasks:
    def __init__(self, directory):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "city-demo.sqlite3"
        self.stop = threading.Event()
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, place TEXT NOT NULL, city TEXT NOT NULL,
                    state TEXT NOT NULL, page INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'running');
                CREATE UNIQUE INDEX IF NOT EXISTS one_running ON tasks(status)
                    WHERE status='running';
                CREATE TABLE IF NOT EXISTS merchants (
                    task TEXT NOT NULL REFERENCES tasks(id), name TEXT NOT NULL,
                    PRIMARY KEY(task, name));
            """)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        return db

    def submit(self, request_id, place_id):
        if str(uuid.UUID(request_id)) != request_id:
            raise ValueError("请求编号无效")
        place = places.unambiguous(place_id)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT place FROM tasks WHERE id=?", (request_id,)).fetchone()
            if previous:
                if previous["place"] != place_id:
                    raise ValueError("请求编号已绑定另一城市")
                return
            if db.execute("SELECT 1 FROM tasks WHERE status='running'").fetchone():
                raise ValueError("当前测试任务仍在运行，请等待收尾")
            db.execute("INSERT INTO tasks(id,place,city,state) VALUES(?,?,?,?)",
                       (request_id, place_id, place["name"], place["state"]))

    def work(self):
        while not self.stop.wait(1):
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                run = db.execute("SELECT * FROM tasks WHERE status='running'").fetchone()
                if run is None:
                    continue
                page = run["page"]
                for sample in FIXTURE_PAGES[page]:
                    db.execute("INSERT INTO merchants VALUES(?,?)",
                               (run["id"], run["city"] + " · " + sample))
                finished = page + 1 == len(FIXTURE_PAGES)
                db.execute("UPDATE tasks SET page=?,status=? WHERE id=?",
                           (page + 1, "finished" if finished else "running", run["id"]))

    def snapshot(self):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            runs = []
            for row in db.execute("SELECT * FROM tasks ORDER BY rowid DESC"):
                run = dict(row)
                run["merchants"] = [r[0] for r in db.execute(
                    "SELECT name FROM merchants WHERE task=? ORDER BY rowid", (run["id"],))]
                runs.append(run)
            return {"mode": "fixture", "pages": len(FIXTURE_PAGES), "runs": runs}
