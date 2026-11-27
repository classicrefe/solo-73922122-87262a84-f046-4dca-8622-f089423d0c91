#!/usr/bin/env python3
"""并发修复专项自测（不依赖 Docker）。

两部分：
A. 直接调用 service + 独立 SQLite 连接，用连接钩子制造确定性交错：
   - 新版恰在交答拿写锁前落库 -> 409 VERSION_SUPERSEDED 且 0 新增；
   - 旧答先拿写锁（未提交）-> 换版事务等待，答复印章优先、留档；
   - 全班查分途中换版/改原分 -> 整份结果仍是同一快照；
   - 全班/个人查分全程只取一次 utcnow；
   - 人为拉长逐人计算、让墙钟跨过截止 -> 整份结果仍按同一时刻判定；
   - 长读快照期间换版写入不被阻塞（WAL）。
B. 真实 uvicorn 子进程 + 临时 SQLite：
   - 多轮“换版 vs 旧版交答”HTTP 混战，核对响应与落库严格一致、无 5xx；
   - 全班查分连续打过截止点：每份结果内部状态完全一致、统计与行一致，
     且整个过程中确实观察到截止前整班待补与截止后整班计零；
   - 查分并发期间持续换版/交答/录入原分，所有响应不串版、不 500。

用法：python3 scripts/run_concurrency_checks.py
退出码 0 表示全部通过。
"""
from __future__ import annotations

import json  # noqa: F401
import os  # noqa: F401
import sqlite3
import sys
import tempfile
import threading
import time
import types
from datetime import timedelta
from pathlib import Path
from typing import Any

WORKSPACE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WORKSPACE))
sys.path.insert(0, str(WORKSPACE / "scripts"))

from app.db import init_db  # noqa: E402
from app import service  # noqa: E402

PASS = 0
FAILS: list[str] = []


def check(name: str, cond: bool, detail: Any = "") -> None:
    global PASS
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAILS.append(f"{name} :: {detail}")
        print(f"  FAIL  {name} :: {detail}")


def raw_conn(db_path: Path) -> sqlite3.Connection:
    # check_same_thread=False：仅测试钩子会把同一连接在构造线程与
    # submitter 线程之间串行传递使用。
    c = sqlite3.connect(str(db_path), timeout=20, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA busy_timeout=20000")
    return c


# --------------------------------------------------------------------------- #
# 库构造
# --------------------------------------------------------------------------- #
def build_db(n_students: int = 8) -> tuple[Path, int]:
    tmp = Path(tempfile.mkdtemp(prefix="conc_"))
    p = tmp / "c.db"
    init_db(p)
    w = raw_conn(p)
    now = service.iso(service.utcnow())
    dl = service.iso(service.utcnow() + timedelta(hours=2))
    w.execute(
        "INSERT INTO quiz_questions(question_no,title,full_score,updated_at) "
        "VALUES (3,'q',2,?)",
        (now,),
    )
    for i in range(n_students):
        sid = f"s{i:02d}"
        w.execute(
            "INSERT INTO students(student_id,name,created_at) VALUES (?,?,?)",
            (sid, sid, now),
        )
        w.execute(
            "INSERT INTO original_scores(student_id,question_no,score,updated_at) "
            "VALUES (?,3,1,?)",
            (sid, now),
        )
        w.execute(
            "INSERT INTO original_scores(student_id,question_no,score,updated_at) "
            "VALUES (?,?,2,?)",
            (sid, 1, now),
        )
    w.execute(
        """INSERT INTO makeup_versions
               (slot,version,stem,options_json,correct_option_id,score,deadline,created_at)
           VALUES (3,1,'q','[{"id":0,"text":"a"},{"id":1,"text":"b"}]',0,5,?,?)""",
        (dl, now),
    )
    vid = w.execute("SELECT id FROM makeup_versions").fetchone()["id"]
    for i in range(n_students):
        w.execute(
            "INSERT INTO claims(claim_no,slot,version_id,student_id,order_json,issued_at) "
            "VALUES (?,?,?,?,?,?)",
            (f"CLM-{i:02d}", 3, vid, f"s{i:02d}", "[0,1]", now),
        )
    w.commit()
    w.close()
    return p, vid


def insert_version(db_path: Path, version: int, score: float = 8.0) -> None:
    b = raw_conn(db_path)
    now = service.iso(service.utcnow())
    dl = service.iso(service.utcnow() + timedelta(hours=3))
    b.execute(
        """INSERT INTO makeup_versions
               (slot,version,stem,options_json,correct_option_id,score,deadline,created_at)
           VALUES (3,?,'q2','[]',0,?,?,?)""",
        (version, score, dl, now),
    )
    b.commit()
    b.close()


# --------------------------------------------------------------------------- #
# 连接钩子
# --------------------------------------------------------------------------- #
class ProxyConn:
    def __init__(self, real: sqlite3.Connection):
        self._real = real

    def execute(self, sql: str, params: Any = ()):
        return self._real.execute(sql, params)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._real, item)


class PreInsertVersionHook(ProxyConn):
    """在交答的 answers INSERT 真正执行前，用另一连接先把 v2 落库。

    这精确模拟“检查已通过、旧答尚未落库时，新版先落库”的交错；
    此时代码不应持有写锁，因此另一连接的发版必须能立即完成。
    """

    def __init__(self, real, db_path: Path):
        super().__init__(real)
        self.db_path = db_path
        self.fired = False

    def execute(self, sql: str, params: Any = ()):
        if not self.fired and sql.lstrip().startswith("INSERT INTO answers"):
            self.fired = True
            insert_version(self.db_path, 2)
        return self._real.execute(sql, params)


class CommitBarrierConn(ProxyConn):
    """交答 INSERT 后、commit 前卡住，持锁等待观察。"""

    def __init__(self, real: sqlite3.Connection):
        super().__init__(real)
        self.before_commit = threading.Event()
        self.release_commit = threading.Event()
        self.commits = 0

    def commit(self) -> None:
        self.commits += 1
        if self.commits == 1:
            self.before_commit.set()
            assert self.release_commit.wait(timeout=10)
            time.sleep(0.05)
        self._real.commit()


class MidScanConn(ProxyConn):
    """全班查分处理到第 at_student 个学生查询时，经另一连接制造写入。"""

    def __init__(self, real, db_path: Path, at_student: int = 4):
        super().__init__(real)
        self.db_path = db_path
        self.at_student = at_student
        self.n = 0
        self.done = False

    def execute(self, sql: str, params: Any = ()):
        if (
            not self.done
            and sql.strip().startswith("SELECT * FROM students WHERE student_id")
        ):
            self.n += 1
            if self.n == self.at_student:
                self.done = True
                insert_version(self.db_path, 9)
                b = raw_conn(self.db_path)
                b.execute(
                    "UPDATE original_scores SET score=999 "
                    "WHERE student_id=? AND question_no=3",
                    (f"s{self.at_student - 1:02d}",),
                )
                b.commit()
                b.close()
        return self._real.execute(sql, params)


# --------------------------------------------------------------------------- #
# A. 确定性 service 层
# --------------------------------------------------------------------------- #
def part_a() -> None:
    print("\n========== A. 确定性锁 / 快照检查 ==========")

    # ---- A1: 新版在旧答 INSERT 前抢先落库 -> 旧答 409，0 新增 -----------
    p, v1 = build_db()
    conn = PreInsertVersionHook(raw_conn(p), p)
    code = None
    try:
        service.submit_answer(conn, "CLM-00", "A")
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "detail", {}).get("code")
    n = raw_conn(p).execute(
        "SELECT COUNT(*) c FROM answers WHERE version_id=? AND student_id='s00'",
        (v1,),
    ).fetchone()["c"]
    check("A1 新版先落库：旧答返回 409 VERSION_SUPERSEDED",
          code == "VERSION_SUPERSEDED", code)
    check("A1 且不新增任何作答记录", n == 0, n)
    conn.close()

    # 顺序基线：没有竞争时正常交答 201
    p2, v1b = build_db()
    c2 = raw_conn(p2)
    res = service.submit_answer(c2, "CLM-00", "A")
    check("A1b 无竞争时交答 201 accepted", res.get("accepted") is True, res)
    c2.close()

    # ---- A2: 旧答先持写锁（未提交），换版必须等待；答复印章优先 ----------
    p3, v1c = build_db()
    ac = CommitBarrierConn(raw_conn(p3))
    box: dict[str, Any] = {}

    def submitter() -> None:
        try:
            box["res"] = service.submit_answer(ac, "CLM-01", "A")
        except Exception as e:  # noqa: BLE001
            box["err"] = getattr(e, "detail", {}).get("code", repr(e))

    t = threading.Thread(target=submitter)
    t.start()
    check("A2 交答事务进入首个 commit 屏障", ac.before_commit.wait(5))

    ns = types.SimpleNamespace(
        slot=3, stem="v2", options=["x", "y"], correct_index=0,
        score=8.0, deadline=service.utcnow() + timedelta(hours=1),
    )
    bc = raw_conn(p3)
    t0 = time.time()
    vt = threading.Thread(
        target=lambda: box.setdefault("ver", service.create_makeup_version(bc, ns))
    )
    vt.start()
    time.sleep(0.8)
    ver_during: Any = box.get("ver")
    check("A2 旧答持锁期间换版事务被阻塞（尚未返回）", ver_during is None)
    ac.release_commit.set()
    vt.join(10)
    t.join(10)
    waited = time.time() - t0
    check("A2 换版在旧答提交后完成（锁串行，等待约 0.8s）",
          not vt.is_alive() and waited >= 0.5, f"waited={waited:.2f}")
    check("A2 旧答 201 留档", box.get("res", {}).get("accepted") is True, box)
    row = raw_conn(p3).execute(
        "SELECT COUNT(*) c FROM answers WHERE version_id=? AND student_id='s01'",
        (v1c,),
    ).fetchone()["c"]
    cur = service.current_version(raw_conn(p3), 3)
    check("A2 旧答确已落库 1 行", row == 1, row)
    check("A2 新版本仍正常成为现版 v2", cur["version"] == 2, dict(cur) if cur else None)
    ac.close()
    bc.close()

    # ---- A3: 查分途中换版/改原分 -> 同一快照 -----------------------------
    p4, _ = build_db(10)
    mc = MidScanConn(raw_conn(p4), p4, at_student=4)
    klass = service.class_scores(mc, 3)
    vids = {r["makeup"]["version_id"] for r in klass["students"]}
    check("A3 全班结果只有一个现版 version_id（不串版）", len(vids) == 1, vids)
    s3 = next(r for r in klass["students"] if r["student_id"] == "s03")
    q3 = next(i for i in s3["items"] if i["question_no"] == 3)
    check("A3 途中提交的原分修改对本份结果不可见（仍为 1）",
          q3["original_score"] == 1.0, q3["original_score"])
    summ = klass["summary"]
    check("A3 summary 与逐行状态计数一致", summ == {
        "slot": 3, "student_count": 10,
        service.PENDING: 10, service.CORRECT: 0,
        service.WRONG: 0, service.ZERO: 0,
    }, summ)
    mc.close()

    # ---- A4: 整份结果只取一次时刻 ---------------------------------------
    p5, _ = build_db(6)
    cc = raw_conn(p5)
    calls = {"n": 0}
    real_now = service.utcnow

    def counting_now():
        calls["n"] += 1
        return real_now()

    service.utcnow = counting_now
    try:
        service.class_scores(cc, 3)
        check("A4 全班查分期间 utcnow 仅调用 1 次", calls["n"] == 1, calls["n"])
        calls["n"] = 0
        service.get_student_score(cc, "s00", 3)
        check("A4 个人查分期间 utcnow 仅调用 1 次", calls["n"] == 1, calls["n"])
    finally:
        service.utcnow = real_now
    cc.close()

    # ---- A5: 计算过程墙钟跨过截止，结果仍按同一时刻（请求开始）判定 -------
    p6, v6 = build_db(10)
    dc = raw_conn(p6)
    # 截止取“当前整秒的下一整秒”，保证：请求开始时刻 <= 截止（含截止），
    # 而逐人延迟后的墙钟必然跨过该截止。
    start = real_now()
    deadline_dt = start.replace(microsecond=0) + timedelta(seconds=1)
    dl = service.iso(deadline_dt)
    dc.execute("UPDATE makeup_versions SET deadline=? WHERE id=?", (dl, v6))
    dc.commit()

    a5_calls = {"n": 0}

    def a5_now():
        a5_calls["n"] += 1
        return real_now()

    orig_build = service._build_score

    def slow_build(conn, sid, slot, now):
        time.sleep(0.12)  # 10 人共 ~1.2s，墙钟跨过 1s 后的截止
        return orig_build(conn, sid, slot, now)

    service._build_score = slow_build
    service.utcnow = a5_now
    try:
        t0 = time.time()
        klass2 = service.class_scores(dc, 3)
        elapsed = time.time() - t0
    finally:
        service._build_score = orig_build
        service.utcnow = real_now
    statuses = [r["makeup"]["status"] for r in klass2["students"]]
    check("A5 人为逐人延迟确实让计算墙钟跨过截止（耗时>1s）",
          elapsed > 1.0, f"elapsed={elapsed:.2f}")
    check("A5 跨过截止后整份结果仍同一状态（全部 pending_makeup）",
          statuses == [service.PENDING] * 10, set(statuses))
    check("A5 跨截止全班查分仍只取一次时刻", a5_calls["n"] == 1, a5_calls["n"])
    dc.close()

    # ---- A6: 长读快照期间，另一连接换版写入不被阻塞 ----------------------
    p7, _ = build_db(4)
    slow = MidScanConn(raw_conn(p7), p7, at_student=2)

    def slow_scan():
        box["scan"] = service.class_scores(slow, 3)

    box.clear()
    th = threading.Thread(target=slow_scan)
    # 让第 2 个学生查询触发 MidScanConn 插入 v9（它自己会写），
    # 这里额外验证一个独立写连接在快照打开期间能快速提交。
    th.start()
    time.sleep(0.2)
    w = raw_conn(p7)
    ns2 = types.SimpleNamespace(
        slot=3, stem="vW", options=["a", "b"], correct_index=0,
        score=3.0, deadline=real_now() + timedelta(hours=1),
    )
    t0 = time.time()
    vd = service.create_makeup_version(w, ns2)
    dt = time.time() - t0
    check("A6 查分快照期间换版写入可立即落库（WAL 读写不互阻）",
          vd["version"] >= 2 and dt < 3.0, f"{dt:.2f}s v={vd.get('version')}")
    th.join(10)
    check("A6 慢查分线程正常结束", not th.is_alive())
    slow.close()
    w.close()


# --------------------------------------------------------------------------- #
# B. 真实 HTTP 服务
# --------------------------------------------------------------------------- #
def part_b() -> None:
    import run_e2e as e2e  # 复用其 Server / DB / http

    print("\n========== B. 真实 uvicorn HTTP 并发 / 跨截止检查 ==========")
    tmp = Path(tempfile.mkdtemp(prefix="conc_http_"))
    db_path = tmp / "c.db"
    log_path = tmp / "uvicorn.log"
    srv = e2e.Server(db_path, log_path, "conc")
    srv.start()
    db = e2e.DB(db_path)

    def post(path, body):
        return e2e.http("POST", srv.base, path, body)

    try:
        # 名册
        students = [f"race{i:02d}" for i in range(12)]
        st, _ = post("/api/teacher/students",
                     {"students": [{"student_id": s} for s in students]})
        assert st == 200

        # ---- B1: 多轮换版 vs 旧版交答混战 -------------------------------
        print("\n  -- B1 换版/交答锁竞争混战 --")
        total_201 = total_409_sup = 0
        bad: list[str] = []
        for rnd in range(5):
            dl = (service.utcnow() + timedelta(hours=2)).isoformat(timespec="seconds")
            st, ver = post("/api/teacher/makeup-versions", {
                "slot": 7, "stem": f"r{rnd}", "options": ["a", "b", "c", "d"],
                "correct_index": 0, "score": 5, "deadline": dl,
            })
            assert st == 201, ver
            vid = ver["id"]
            claims: dict[str, str] = {}
            for sid in students:
                st, cl = post("/api/makeup/claims", {"student_id": sid, "slot": 7})
                assert st == 201, cl
                claims[sid] = cl["claim_no"]

            barrier = threading.Barrier(len(students) + 1)
            outcomes: dict[str, tuple[int, Any]] = {}

            def do_submit(sid: str, cno: str) -> None:
                barrier.wait()
                outcomes[sid] = e2e.http(
                    "POST", srv.base, "/api/makeup/submissions",
                    {"claim_no": cno, "letter": "A"},
                )

            ths = [threading.Thread(target=do_submit, args=(s, claims[s]))
                   for s in students]
            for t in ths:
                t.start()
            barrier.wait()  # 老师与学生同时冲刺：发布下一版
            time.sleep(0.002 * rnd)
            dl2 = (service.utcnow() + timedelta(hours=2)).isoformat(timespec="seconds")
            st2, ver2 = post("/api/teacher/makeup-versions", {
                "slot": 7, "stem": f"r{rnd}-next", "options": ["a", "b"],
                "correct_index": 1, "score": 9, "deadline": dl2,
            })
            check(f"B1 第{rnd+1}轮 混战中换版仍 201", st2 == 201, (st2, ver2))
            for t in ths:
                t.join(15)

            n_201 = n_sup = 0
            for sid in students:
                stt, body = outcomes[sid]
                cnt = db.one(
                    "SELECT COUNT(*) c FROM answers WHERE version_id=? AND student_id=?",
                    (vid, sid),
                )["c"]
                if stt == 201:
                    n_201 += 1
                    if cnt != 1:
                        bad.append(f"r{rnd} {sid}: 201 但答案行数={cnt}")
                elif stt == 409 and isinstance(body, dict) \
                        and body.get("detail", {}).get("code") == "VERSION_SUPERSEDED":
                    n_sup += 1
                    if cnt != 0:
                        bad.append(f"r{rnd} {sid}: SUPERSEDED 却有 {cnt} 行答案")
                else:
                    bad.append(f"r{rnd} {sid}: 意外响应 {stt} {body}")
            rows_v = db.one("SELECT COUNT(*) c FROM answers WHERE version_id=?",
                            (vid,))["c"]
            if rows_v != n_201:
                bad.append(f"r{rnd}: 版本答案总数 {rows_v} != 201 数 {n_201}")
            total_201 += n_201
            total_409_sup += n_sup
            print(f"     轮{rnd+1}: 201={n_201} 409_SUPERSEDED={n_sup} (共12)")

        check("B1 五轮 60 次交答全部为 201 或 409/VERSION_SUPERSEDED",
              not bad, bad[:5])
        check("B1 每一份 201 恰有一行、每份 409 零新增（响应与落库严格一致）",
              not bad, bad[:5])
        print(f"     混战累计：201={total_201} 409_SUPERSEDED={total_409_sup} "
              "（混合比例由调度决定，两种交错的确定性验证见 A1/A2 与 B1b）")

        # ---- B1b: HTTP 层确定性验证两种先后顺序 --------------------------
        # 顺序一：无换版竞争时交答先落库 -> 201
        st, cl = post("/api/makeup/claims", {"student_id": "order1", "slot": 7})
        assert st == 201, cl
        no1 = cl["claim_no"]
        st, sub = post("/api/makeup/submissions", {"claim_no": no1, "letter": "A"})
        check("B1b 交答先落库：HTTP 201", st == 201 and sub.get("accepted"), (st, sub))
        # 随后换版，旧答仍留档且旧 claim 再交被退
        dlx = (service.utcnow() + timedelta(hours=2)).isoformat(timespec="seconds")
        st, vx = post("/api/teacher/makeup-versions", {
            "slot": 7, "stem": "after-answer", "options": ["a", "b"],
            "correct_index": 0, "score": 7, "deadline": dlx})
        assert st == 201, vx
        st, dup = post("/api/makeup/submissions", {"claim_no": no1, "letter": "B"})
        check("B1b 换版后旧 claim 再交 -> 409 SUPERSEDED 且带回已留档答案",
              st == 409 and dup["detail"]["code"] == "VERSION_SUPERSEDED"
              and dup["detail"]["archived_answer"] is not None, (st, dup))
        # 顺序二：新版先落库，尚未落库的旧答 -> 409 且 0 新增
        st, cl2 = post("/api/makeup/claims", {"student_id": "order2", "slot": 7})
        # 注意：上面的 claim 已属于最新版；再发一版让它变旧
        dly = (service.utcnow() + timedelta(hours=2)).isoformat(timespec="seconds")
        st, vy = post("/api/teacher/makeup-versions", {
            "slot": 7, "stem": "version-first", "options": ["a", "b"],
            "correct_index": 1, "score": 7, "deadline": dly})
        assert st == 201, vy
        no2 = cl2["claim_no"]
        st, sup2 = post("/api/makeup/submissions", {"claim_no": no2, "letter": "A"})
        cnt2 = db.one(
            "SELECT COUNT(*) c FROM answers WHERE claim_no=?", (no2,))["c"]
        check("B1b 新版先落库：旧答 HTTP 409 SUPERSEDED 且 0 新增",
              st == 409 and sup2["detail"]["code"] == "VERSION_SUPERSEDED"
              and cnt2 == 0, (st, sup2, cnt2))

        # ---- B2: 全班查分连续打过截止点 --------------------------------
        print("\n  -- B2 全班查分跨过截止 --")
        class_students = [f"zero{i:02d}" for i in range(30)]
        st, _ = post("/api/teacher/students",
                     {"students": [{"student_id": s} for s in class_students]})
        assert st == 200
        dl = (service.utcnow() + timedelta(seconds=4)).isoformat(timespec="seconds")
        st, ver = post("/api/teacher/makeup-versions", {
            "slot": 9, "stem": "deadline-cross", "options": ["a", "b"],
            "correct_index": 0, "score": 6, "deadline": dl,
        })
        assert st == 201, ver

        saw_pending = saw_zero = False
        inconsistent: list[str] = []
        end = time.time() + 8.0
        polls = 0
        while time.time() < end:
            stt, klass = e2e.http("GET", srv.base, "/api/teacher/scores?slot=9")
            polls += 1
            if stt != 200:
                inconsistent.append(f"HTTP {stt}: {klass}")
                break
            sts = [r["makeup"]["status"] for r in klass["students"]]
            uniq = set(sts)
            total = klass["summary"]["student_count"]
            if uniq not in ({service.PENDING}, {service.ZERO}):
                inconsistent.append(f"状态混合 {uniq}")
                break
            sm = klass["summary"]
            if uniq == {service.PENDING}:
                saw_pending = True
                if sm[service.PENDING] != total or sm[service.ZERO] != 0:
                    inconsistent.append(f"pending 时 summary 不一致 {sm}")
            else:
                saw_zero = True
                if sm[service.ZERO] != total or sm[service.PENDING] != 0:
                    inconsistent.append(f"zero 时 summary 不一致 {sm}")
            time.sleep(0.12)
        check("B2 截止前后共发起多轮全班查分", polls >= 20, polls)
        check("B2 观察到截止前整班全部 pending_makeup", saw_pending)
        check("B2 观察到截止后整班全部 zero_after_deadline", saw_zero)
        check("B2 每份全班结果内部状态统一且 summary 一致",
              not inconsistent, inconsistent[:3])

        # ---- B3: 查分期间持续换版/交答/录原分 ----------------------------
        print("\n  -- B3 查分与各类写入并发 --")
        stop = threading.Event()
        b3_bad: list[str] = []
        versions_created = {"n": 0}

        def writer_versions() -> None:
            k = 100
            while not stop.is_set():
                k += 1
                d = (service.utcnow() + timedelta(hours=1)).isoformat(timespec="seconds")
                stt, body = post("/api/teacher/makeup-versions", {
                    "slot": 11, "stem": f"mix{k}", "options": ["a", "b", "c"],
                    "correct_index": 2, "score": 4, "deadline": d,
                })
                if stt == 201:
                    versions_created["n"] += 1
                else:
                    b3_bad.append(f"version {stt} {body}")
                time.sleep(0.05)

        def writer_scores() -> None:
            payload = {
                "questions": [{"question_no": i, "title": f"q{i}", "full_score": 2}
                              for i in range(1, 6)],
                "records": [{
                    "student_id": f"w{i:02d}", "name": f"W{i}",
                    "scores": {str(q): 1 for q in range(1, 6)},
                } for i in range(20)],
            }
            post("/api/teacher/students",
                 {"students": [{"student_id": f"w{i:02d}"} for i in range(20)]})
            while not stop.is_set():
                stt, body = e2e.http("PUT", srv.base,
                                    "/api/teacher/original-scores", payload)
                if stt != 200:
                    b3_bad.append(f"scores {stt} {body}")
                time.sleep(0.05)

        def reader() -> None:
            while not stop.is_set():
              try:
                stt, klass = e2e.http("GET", srv.base,
                                      "/api/teacher/scores?slot=11")
                if stt != 200:
                    b3_bad.append(f"scores GET {stt} {klass}")
                    continue
                vids = {r["makeup"]["version_id"] for r in klass["students"]
                        if r.get("makeup")}
                curs = {r["makeup"]["current_version"] for r in klass["students"]
                        if r.get("makeup")}
                # 启动瞬间 slot11 可能尚无版本（makeup=None），此时不评串版
                if vids and (len(vids) > 1 or len(curs) > 1):
                    b3_bad.append(f"串版 vids={vids} curs={curs}")
                for r in klass["students"]:
                    mk = r["makeup"]
                    if mk is None:
                        continue
                    expect_total = service._r(
                        r["other_questions_score"] + (mk["earned_score"] or 0.0)
                    )
                    if r["total_score"] != expect_total:
                        b3_bad.append(
                            f"total 不一致 {r['student_id']} "
                            f"{r['total_score']} != {expect_total}")
                        break
              except Exception as e:  # noqa: BLE001
                b3_bad.append(f"reader 异常 {type(e).__name__}: {e}")

        wv = threading.Thread(target=writer_versions)
        ws = threading.Thread(target=writer_scores)
        readers = [threading.Thread(target=reader) for _ in range(6)]
        wv.start(); ws.start()
        for t in readers:
            t.start()
        time.sleep(5.0)
        stop.set()
        wv.join(10); ws.join(10)
        for t in readers:
            t.join(10)
        check("B3 5 秒并发期间成功发布多个新版本",
              versions_created["n"] >= 5, versions_created["n"])
        check("B3 所有查分/写入请求无错误、无串版、总分自洽",
              not b3_bad, b3_bad[:5])

        # 服务日志中不应有 database is locked / Traceback
        log_text = log_path.read_text(errors="replace") if log_path.exists() else ""
        check("B3 uvicorn 日志无 'database is locked'",
              "database is locked" not in log_text.lower())
        check("B3 uvicorn 日志无 Traceback",
              "Traceback (most recent call last)" not in log_text)

    finally:
        srv.stop()

    print("\n" + "=" * 64)
    if FAILS:
        print(f"并发自测结果：{PASS} PASS, {len(FAILS)} FAIL")
        for f in FAILS:
            print("  -", f)
        return 1
    print(f"并发自测结果：全部 {PASS} 项检查通过 ✅")
    print("=" * 64)
    return 0


def main() -> int:
    part_a()
    rc = part_b()
    if FAILS:
        return 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
