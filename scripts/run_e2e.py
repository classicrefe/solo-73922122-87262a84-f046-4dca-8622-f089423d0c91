#!/usr/bin/env python3
"""端到端核验：真实启动 uvicorn + 临时 SQLite 文件，覆盖规格中的每条行为。

用法（使用已装依赖的解释器）：
    /home/node/venv-makeup/bin/python scripts/run_e2e.py

脚本会：
  1. 在临时目录建一个全新 SQLite 库；
  2. 以子进程启动真实 uvicorn（tests.support_app:app，带 E2E 自退出钩子）；
  3. 跑“录原分 -> 发 v1 -> 领题打乱 -> 交答”全流程；
  4. 真实重启一次服务，用重启前的领题号交答，核对按当次顺序判分；
  5. 换 v2，验证旧版提交被退回、旧答留档、新版可答；
  6. 批量加学生后再换 v3，用全表行数增量证明换题只写一行、与学生人数无关；
  7. 验证截止前“待补”、截止后计零、迟交被拒；
  8. 再次重启，核对分数/留档/文档不丢；
  9. 打印 PASS/FAIL 汇总，有失败则以非 0 退出。
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

WORKSPACE = Path(__file__).resolve().parent.parent
PY = sys.executable

PASS_COUNT = 0
FAILURES: list[tuple[str, str]] = []
SECTION = ""


def section(title: str) -> None:
    global SECTION
    SECTION = title
    print(f"\n=== {title} ===")


def check(name: str, cond: bool, detail: Any = "") -> None:
    global PASS_COUNT
    if cond:
        PASS_COUNT += 1
        print(f"  PASS  {name}")
    else:
        FAILURES.append((f"[{SECTION}] {name}", str(detail)))
        print(f"  FAIL  {name}  ::  {detail}")


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso_future(seconds: float) -> str:
    return (now() + timedelta(seconds=seconds)).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# HTTP（绕过任何代理，直连本机）
# --------------------------------------------------------------------------- #
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http(method: str, base: str, path: str, body: Any = None) -> tuple[int, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, method=method, headers=headers)
    try:
        with _OPENER.open(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw) if raw else None
            return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, raw


def expect_ok(status: int, payload: Any, code: int, what: str) -> bool:
    if status == code:
        return True
    check(what, False, f"期望 HTTP {code}，实得 {status}: {payload}")
    return False


def expect_err_code(
    status: int, payload: Any, http_code: int, biz_code: str, what: str
) -> bool:
    ok = (
        status == http_code
        and isinstance(payload, dict)
        and isinstance(payload.get("detail"), dict)
        and payload["detail"].get("code") == biz_code
    )
    check(
        what,
        ok,
        f"期望 {http_code}/{biz_code}，实得 {status}/"
        f"{payload.get('detail', {}).get('code') if isinstance(payload, dict) else payload}",
    )
    return ok


# --------------------------------------------------------------------------- #
# 服务进程管理（沙箱禁止 kill，故用 E2E 自退出钩子实现真实重启）
# --------------------------------------------------------------------------- #
def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Server:
    def __init__(self, db_path: Path, log_path: Path, tag: str):
        self.db_path = db_path
        self.log_path = log_path
        self.tag = tag
        self.proc: Optional[subprocess.Popen] = None
        self.base = ""

    def start(self) -> None:
        port = free_port()
        self.base = f"http://127.0.0.1:{port}"
        env = os.environ.copy()
        env["MAKEUP_DB_PATH"] = str(self.db_path)
        env["MAKEUP_SEED_DEMO"] = "0"
        env["MAKEUP_E2E_SHUTDOWN"] = "1"
        env["PYTHONUNBUFFERED"] = "1"
        log = open(self.log_path, "ab")
        self.proc = subprocess.Popen(
            [
                PY,
                "-m",
                "uvicorn",
                "tests.support_app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            cwd=str(WORKSPACE),
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        deadline = time.time() + 30
        last_err = None
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError(
                    f"{self.tag}: uvicorn 提前退出，见日志 {self.log_path}"
                )
            try:
                status, payload = http("GET", self.base, "/health")
                if status == 200 and payload and payload.get("status") == "ok":
                    print(f"  [{self.tag}] server up on {self.base}")
                    return
            except Exception as e:  # 启动中，继续等
                last_err = e
            time.sleep(0.25)
        raise RuntimeError(f"{self.tag}: 等待 /health 超时: {last_err}")

    def stop(self) -> None:
        if not self.proc or self.proc.poll() is not None:
            return
        try:
            http("POST", self.base, "/__e2e__/shutdown")
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
            print(f"  [{self.tag}] exited cleanly (rc={self.proc.returncode})")
        except subprocess.TimeoutExpired:
            print(f"  [{self.tag}] WARNING: 自退出未在 10s 内完成，进程将被遗弃（沙箱禁止 kill）")


# --------------------------------------------------------------------------- #
# 直接读 SQLite，核对持久化 / 当次顺序 / 行数增量
# --------------------------------------------------------------------------- #
class DB:
    def __init__(self, path: Path):
        self.path = path

    def conn(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.path))
        c.row_factory = sqlite3.Row
        return c

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row:
        with self.conn() as c:
            row = c.execute(sql, args).fetchone()
            assert row is not None, f"SQL 无结果: {sql} {args}"
            return row

    def all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute(sql, args).fetchall()

    def correct_letter(self, claim_no: str) -> tuple[str, list[int], int]:
        claim = self.one(
            "SELECT order_json, version_id FROM claims WHERE claim_no=?", (claim_no,)
        )
        version = self.one(
            "SELECT correct_option_id FROM makeup_versions WHERE id=?",
            (claim["version_id"],),
        )
        order = json.loads(claim["order_json"])
        letter = chr(ord("A") + order.index(version["correct_option_id"]))
        return letter, order, claim["version_id"]

    def table_counts(self) -> dict[str, int]:
        tables = [
            "students",
            "quiz_questions",
            "original_scores",
            "makeup_versions",
            "claims",
            "answers",
        ]
        out = {}
        with self.conn() as c:
            for t in tables:
                out[t] = c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        return out


def claim_and_correct(
    srv: Server, db: DB, sid: str, slot: int = 3
) -> tuple[str, str, dict]:
    status, claim = http("POST", srv.base, "/api/makeup/claims",
                         {"student_id": sid, "slot": slot})
    assert status == 201, claim
    letter, _, _ = db.correct_letter(claim["claim_no"])
    return claim["claim_no"], letter, claim


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def main() -> int:
    tmpdir = Path(tempfile.mkdtemp(prefix="makeup_e2e_"))
    db_path = tmpdir / "makeup.db"
    log_path = tmpdir / "uvicorn.log"
    db = DB(db_path)
    print(f"临时数据库: {db_path}")
    print(f"服务日志:   {log_path}")

    srv = Server(db_path, log_path, "gen1")
    srv.start()

    try:
        # ----------------------------------------------------------------- #
        section("0. 系统入口 / 文档")
        # ----------------------------------------------------------------- #
        st, root = http("GET", srv.base, "/")
        check("GET / 返回服务信息", st == 200 and root.get("docs") == "/docs", root)
        st, docs = http("GET", srv.base, "/docs")
        check("GET /docs 返回 Swagger UI(200)", st == 200 and "swagger" in str(docs).lower(), st)
        st, spec = http("GET", srv.base, "/openapi.json")
        check(
            "openapi 含领题/交答/查分路径",
            st == 200
            and "/api/makeup/claims" in spec["paths"]
            and "/api/makeup/submissions" in spec["paths"]
            and "/api/students/{student_id}/score" in spec["paths"],
            st,
        )

        # ----------------------------------------------------------------- #
        section("1. 老师录入逐题原分")
        # ----------------------------------------------------------------- #
        payload_scores = {
            "questions": [
                {"question_no": i, "title": f"第{i}题", "full_score": 2.0}
                for i in range(1, 6)
            ],
            "records": [
                {"student_id": "alice", "name": "Alice",
                 "scores": {"1": 2, "2": 2, "3": 1, "4": 2, "5": 2}},
                {"student_id": "bob", "name": "Bob",
                 "scores": {"1": 2, "2": 1, "3": 0, "4": 2, "5": 1}},
                {"student_id": "carol", "name": "Carol",
                 "scores": {"1": 1, "2": 2, "3": 2, "4": 2, "5": 0}},
                {"student_id": "dave", "name": "Dave",
                 "scores": {"1": 2, "2": 2, "3": 2, "4": 2, "5": 2}},
            ],
        }
        st, res = http("PUT", srv.base, "/api/teacher/original-scores", payload_scores)
        check("批量录入原分 200 且写入 20 个分数格",
              st == 200 and res.get("saved_score_cells") == 20, res)
        st, got = http("GET", srv.base, "/api/teacher/original-scores")
        alice_orig = next(r for r in got["records"] if r["student_id"] == "alice")
        check("原分可查且 alice 第3题原分=1",
              st == 200 and alice_orig["scores"]["3"] == 1, alice_orig)

        # ----------------------------------------------------------------- #
        section("2. 发布补题 v1（题分5 / 1小时截止），领题打乱")
        # ----------------------------------------------------------------- #
        v1_body = {
            "slot": 3,
            "stem": "immutable type?",
            "options": ["list", "dict", "set", "tuple"],
            "correct_index": 3,
            "score": 5.0,
            "deadline": iso_future(3600),
        }
        st, v1 = http("POST", srv.base, "/api/teacher/makeup-versions", v1_body)
        expect_ok(st, v1, 201, "发布 v1")
        check("v1 版本号=1 且为现版、题分5",
              v1.get("version") == 1 and v1.get("is_current") is True
              and v1.get("score") == 5.0, v1)
        v1_id = v1["id"]

        # alice 领题：核对响应选项文本与落库 order_json 完全一致
        claim_a, correct_a, claim_a_body = claim_and_correct(srv, db, "alice")
        check("领题号格式 CLM-... 且返回4个选项",
              claim_a.startswith("CLM-") and len(claim_a_body["options"]) == 4,
              claim_a_body)
        v1_row = db.one("SELECT options_json FROM makeup_versions WHERE id=?", (v1_id,))
        text_by_id = {o["id"]: o["text"] for o in json.loads(v1_row["options_json"])}
        _, order_a, _ = db.correct_letter(claim_a)
        mapping_ok = all(
            opt["letter"] == chr(65 + i)
            and opt["text"] == text_by_id[order_a[i]]
            for i, opt in enumerate(claim_a_body["options"])
        )
        check("发出的字母/选项顺序与 SQLite 持久化的 order_json 一致", mapping_ok)

        # 多次领题顺序应出现不同排列
        orders = set()
        correct_letters = set()
        for _ in range(10):
            st, cl = http("POST", srv.base, "/api/makeup/claims",
                          {"student_id": "shufflebot", "slot": 3})
            assert st == 201, cl
            letter, order, _ = db.correct_letter(cl["claim_no"])
            orders.add(tuple(order))
            correct_letters.add(letter)
        check("同一题多次领题确实产生多种打乱顺序", len(orders) >= 2,
              f"distinct orders={len(orders)}")
        check("打乱后正确项落在不同字母上（证明按当次顺序判分的必要）",
              len(correct_letters) >= 2, f"correct letters={correct_letters}")

        # ----------------------------------------------------------------- #
        section("3. 交答判分、首份唯一、无效字母不占资格")
        # ----------------------------------------------------------------- #
        st, sub_a = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_a, "letter": correct_a})
        check("alice 按当次正确字母交答 -> 201/得分5/判对",
              st == 201 and sub_a["accepted"] is True
              and sub_a["answer"]["is_correct"] is True
              and sub_a["answer"]["score"] == 5.0
              and sub_a["answer"]["correct_letter_for_that_claim"] == correct_a,
              (st, sub_a))

        # alice 重复提交（同一领题号 & 新领题号各一次）都必须 409 且不覆盖
        st, dup1 = http("POST", srv.base, "/api/makeup/submissions",
                        {"claim_no": claim_a, "letter": "A"})
        expect_err_code(st, dup1, 409, "ALREADY_SUBMITTED", "同一领题号重复交答被拒")
        st, claim_a2 = http("POST", srv.base, "/api/makeup/claims",
                            {"student_id": "alice", "slot": 3})
        check("已答后再领题，响应提示 already_answered=true",
              claim_a2.get("already_answered_current_version") is True, claim_a2)
        st, dup2 = http("POST", srv.base, "/api/makeup/submissions",
                        {"claim_no": claim_a2["claim_no"], "letter": "B"})
        expect_err_code(st, dup2, 409, "ALREADY_SUBMITTED",
                        "换一个领题号再交仍被拒（每人每版唯一）")
        n_alice = db.one(
            "SELECT COUNT(*) c FROM answers WHERE version_id=? AND student_id='alice'",
            (v1_id,))["c"]
        check("alice 在 v1 始终只有 1 行答案", n_alice == 1, n_alice)

        # carol 故意答错：首份“有效”答案即使错也记录为 0 分
        claim_c, correct_c, _ = claim_and_correct(srv, db, "carol")
        wrong_c = next(L for L in "ABCD" if L != correct_c)
        st, sub_c = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_c, "letter": wrong_c})
        check("carol 答错 -> 201/is_correct=false/0分（首份有效即生效）",
              st == 201 and sub_c["answer"]["is_correct"] is False
              and sub_c["answer"]["score"] == 0.0, (st, sub_c))

        # erin：越界字母 E 先被拒且不落库，随后交正确答案成功
        claim_e, correct_e, _ = claim_and_correct(srv, db, "erin")
        st, bad_e = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_e, "letter": "E"})
        expect_err_code(st, bad_e, 400, "INVALID_LETTER", "越界字母 E 返回 400")
        n_erin_before = db.one(
            "SELECT COUNT(*) c FROM answers WHERE student_id='erin'")["c"]
        check("无效字母没有产生任何答案行", n_erin_before == 0, n_erin_before)
        st, sub_e = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_e, "letter": correct_e})
        check("无效字母不占用首份资格，随后正确答案可交",
              st == 201 and sub_e["answer"]["is_correct"] is True, (st, sub_e))

        # bob 与 dave 只领题不交答（bob 用于重启后交答，dave 用于换版后退回）
        claim_b, correct_b, _ = claim_and_correct(srv, db, "bob")
        claim_d, _, _ = claim_and_correct(srv, db, "dave")
        order_b_snapshot = json.dumps(db.correct_letter(claim_b)[1])

        # ----------------------------------------------------------------- #
        section("4. 第一次真实重启：重启前领的题，重启后按当次顺序判分")
        # ----------------------------------------------------------------- #
        srv.stop()
        srv.start()
        order_b_after = json.dumps(db.correct_letter(claim_b)[1])
        check("重启前后 claim_b 的 order_json 完全不变",
              order_b_after == order_b_snapshot)
        st, sub_b = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_b, "letter": correct_b})
        check("重启后用旧领题号交答成功且判对（SQLite 持久化当次顺序）",
              st == 201 and sub_b["answer"]["is_correct"] is True
              and sub_b["answer"]["score"] == 5.0
              and sub_b["answer"]["correct_letter_for_that_claim"] == correct_b,
              (st, sub_b))
        st, detail_b = http("GET", srv.base, f"/api/teacher/claims/{claim_b}")
        check("老师核查接口显示的正确字母与判分一致",
              st == 200 and detail_b["correct_letter"] == correct_b, detail_b)

        # ----------------------------------------------------------------- #
        section("5. 换 v2：旧版提交退回，旧答留档，新版可答")
        # ----------------------------------------------------------------- #
        v2_body = {
            "slot": 3,
            "stem": "which is in-memory db?",
            "options": ["Redis", "MySQL", "SQLite", "MongoDB"],
            "correct_index": 2,
            "score": 8.0,
            "deadline": iso_future(3600),
        }
        st, v2 = http("POST", srv.base, "/api/teacher/makeup-versions", v2_body)
        check("发布 v2 成功，版本号=2", st == 201 and v2.get("version") == 2, (st, v2))
        v2_id = v2["id"]
        st, vers = http("GET", srv.base, "/api/teacher/makeup-versions?slot=3")
        cur_flags = {v["version"]: v["is_current"] for v in vers}
        check("版本列表中仅 v2 为现版（v1 不再 current）",
              cur_flags == {2: True, 1: False}, cur_flags)

        # dave 用换版前的旧领题号交答 -> 退回 VERSION_SUPERSEDED
        st, sup_d = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_d, "letter": "A"})
        expect_err_code(st, sup_d, 409, "VERSION_SUPERSEDED",
                        "未答者向旧版提交被退回")
        check("退回响应指出现版为 v2",
              isinstance(sup_d, dict)
              and sup_d["detail"].get("current_version") == 2, sup_d)

        # carol 旧版已有答案，再向旧版提交：优先按“已换版”退回，并带回留档旧答
        st, sup_c = http("POST", srv.base, "/api/makeup/submissions",
                         {"claim_no": claim_c, "letter": "A"})
        expect_err_code(st, sup_c, 409, "VERSION_SUPERSEDED",
                        "已答者向旧版提交同样按换版退回")
        check("退回响应附带已留档的 carol 旧答(0分)",
              isinstance(sup_c, dict)
              and sup_c["detail"].get("archived_answer", {}).get("student_id") == "carol"
              and sup_c["detail"]["archived_answer"]["score"] == 0.0, sup_c)

        # v1 旧答仍完整：alice/carol/erin/bob 共 4 份
        st, ans_v1 = http("GET", srv.base,
                          f"/api/teacher/answers?version_id={v1_id}")
        owners = sorted(a["student_id"] for a in ans_v1)
        check("v1 已收 4 份旧答全部留档",
              st == 200 and owners == ["alice", "bob", "carol", "erin"], owners)

        # 新版正常领题、交答（bob 在 v2 是独立的一份，每人每版）
        claim_b2, correct_b2, claim_b2_body = claim_and_correct(srv, db, "bob")
        check("v2 领题返回 version=2 / 题分8",
              claim_b2_body["version"] == 2 and claim_b2_body["score"] == 8.0,
              claim_b2_body)
        st, sub_b2 = http("POST", srv.base, "/api/makeup/submissions",
                          {"claim_no": claim_b2, "letter": correct_b2})
        check("bob 在 v2 交答成功并按 v2 题分得 8",
              st == 201 and sub_b2["answer"]["score"] == 8.0
              and sub_b2["answer"]["is_correct"] is True, (st, sub_b2))
        n_bob = db.one(
            "SELECT COUNT(*) c FROM answers WHERE student_id='bob'")["c"]
        check("bob 跨 v1/v2 各有 1 份答案（按版分别记录）", n_bob == 2, n_bob)

        # ----------------------------------------------------------------- #
        section("6. 换题写入量与学生人数无关（加40人后换 v3，全表行数增量）")
        # ----------------------------------------------------------------- #
        amp = [{"student_id": f"amp{i:03d}", "name": f"Amp {i}"} for i in range(1, 41)]
        st, added = http("POST", srv.base, "/api/teacher/students", {"students": amp})
        check("批量增加 40 名学生", st == 200 and added["upserted_students"] == 40, added)
        n_students = db.table_counts()["students"]
        check("库中学生数已明显大于个位数（证明 N 足够大）", n_students >= 46, n_students)

        before = db.table_counts()
        v3_body = {
            "slot": 3,
            "stem": "v3 deadline zero test",
            "options": ["alpha", "beta", "gamma", "delta"],
            "correct_index": 0,
            "score": 6.0,
            "deadline": iso_future(5),
        }
        t_create = time.time()
        st, v3 = http("POST", srv.base, "/api/teacher/makeup-versions", v3_body)
        check("发布 v3 成功", st == 201 and v3.get("version") == 3, (st, v3))
        after = db.table_counts()
        deltas = {t: after[t] - before[t] for t in before}
        check("换 v3 仅 makeup_versions +1，其余表 0 增量（与学生人数无关）",
              deltas == {
                  "students": 0, "quiz_questions": 0, "original_scores": 0,
                  "makeup_versions": 1, "claims": 0, "answers": 0,
              },
              deltas)

        # alice 在截止前答 v3（正确项为 A，因为 correct_index=0，但仍以落库顺序为准）
        claim_a3, correct_a3, _ = claim_and_correct(srv, db, "alice")
        st, sub_a3 = http("POST", srv.base, "/api/makeup/submissions",
                          {"claim_no": claim_a3, "letter": correct_a3})
        check("alice 在 v3 截止前交答，按 v3 题分得 6",
              st == 201 and sub_a3["answer"]["score"] == 6.0, (st, sub_a3))

        # dave 领 v3 但不交，用于待补/计零/迟交
        claim_d3, _, _ = claim_and_correct(srv, db, "dave")

        # ----------------------------------------------------------------- #
        section("7. 查分：保留其余题原分 + 补题按现版 + 待补")
        # ----------------------------------------------------------------- #
        st, score_d = http("GET", srv.base, "/api/students/dave/score?slot=3")
        mk = score_d["makeup"]
        check("截止前 dave 状态=pending_makeup / 显示“待补” / 补分null / 总分为暂态",
              st == 200 and mk["status"] == "pending_makeup"
              and mk["status_label"] == "待补" and mk["earned_score"] is None
              and score_d["score_final"] is False,
              (st, mk, score_d.get("score_final")))
        check("dave 其余题原分保留，other_questions_score=8（q3剔除）",
              score_d["other_questions_score"] == 8.0,
              score_d["other_questions_score"])
        q3_item = next(i for i in score_d["items"] if i["question_no"] == 3)
        check("第3题原分2仍可见但 counted_in_total=false",
              q3_item["original_score"] == 2 and q3_item["counted_in_total"] is False,
              q3_item)

        st, score_a = http("GET", srv.base, "/api/students/alice/score?slot=3")
        check("alice 查分：其余原分合计8 + v3补题6 => total=14/final",
              st == 200 and score_a["other_questions_score"] == 8.0
              and score_a["makeup"]["earned_score"] == 6.0
              and score_a["makeup"]["status"] == "answered_correct"
              and score_a["total_score"] == 14.0
              and score_a["final_score"] == 14.0
              and score_a["score_final"] is True,
              {k: score_a.get(k) for k in
               ("other_questions_score", "total_score", "final_score", "score_final")})
        q3_a = next(i for i in score_a["items"] if i["question_no"] == 3)
        check("alice 第3题原始得分1仍保留留痕",
              q3_a["original_score"] == 1, q3_a)
        arch_versions = sorted(a["version"] for a in score_a["archived_makeup_answers"])
        check("alice 档案含被换掉的 v1 作答(5分)且不计入现版",
              arch_versions == [1]
              and score_a["archived_makeup_answers"][0]["score"] == 5.0,
              score_a["archived_makeup_answers"])

        # bob 的档案应同时有 v1/v2 两份旧答
        st, arch_b = http("GET", srv.base, "/api/students/bob/makeup-archive?slot=3")
        answered_versions = sorted(
            v["version"] for v in arch_b["versions"] if v["answer"]
        )
        check("bob 补答档案保留 v1、v2 两份作答",
              st == 200 and answered_versions == [1, 2], answered_versions)

        # ----------------------------------------------------------------- #
        section("8. 到点计零、迟交被拒、全班统计")
        # ----------------------------------------------------------------- #
        elapsed = time.time() - t_create
        wait_s = max(0.0, 6.5 - elapsed)
        print(f"  ...等待 v3 截止时间过去（sleep {wait_s:.1f}s）")
        time.sleep(wait_s)

        st, late = http("POST", srv.base, "/api/makeup/submissions",
                        {"claim_no": claim_d3, "letter": "A"})
        expect_err_code(st, late, 409, "DEADLINE_PASSED", "截止后迟交被拒")
        st, claim_late = http("POST", srv.base, "/api/makeup/claims",
                              {"student_id": "dave", "slot": 3})
        expect_err_code(st, claim_late, 409, "DEADLINE_PASSED", "截止后不能再领题")

        st, score_d2 = http("GET", srv.base, "/api/students/dave/score?slot=3")
        mk2 = score_d2["makeup"]
        check("到点未答：dave 状态=zero_after_deadline / earned=0 / final=8",
              mk2["status"] == "zero_after_deadline"
              and "零" in mk2["status_label"]
              and mk2["earned_score"] == 0.0
              and score_d2["score_final"] is True
              and score_d2["final_score"] == 8.0
              and score_d2["total_score"] == 8.0,
              (mk2, score_d2.get("final_score")))

        st, klass = http("GET", srv.base, "/api/teacher/scores?slot=3")
        summ = klass["summary"]
        # 4 初始 + erin + shufflebot + 40 amp = 46；仅 alice 答对 v3
        check("全班查分统计：46人 / 待补0 / 现版答对1 / 答错0 / 计零45",
              st == 200 and summ == {
                  "slot": 3, "student_count": 46,
                  "pending_makeup": 0, "answered_correct": 1,
                  "answered_wrong": 0, "zero_after_deadline": 45,
              }, summ)

        # ----------------------------------------------------------------- #
        section("9. 第二次重启：分数、留档、行数全部不丢")
        # ----------------------------------------------------------------- #
        counts_before_restart = db.table_counts()
        srv.stop()
        srv.start()
        st, score_a2 = http("GET", srv.base, "/api/students/alice/score?slot=3")
        check("重启后 alice 分数仍为 14（v3=6 + 其余8）",
              st == 200 and score_a2["total_score"] == 14.0
              and score_a2["makeup"]["earned_score"] == 6.0,
              score_a2.get("total_score"))
        st, ans_all = http("GET", srv.base, "/api/teacher/answers?slot=3")
        by_ver: dict[int, int] = {}
        for a in ans_all:
            by_ver[a["version"]] = by_ver.get(a["version"], 0) + 1
        check("重启后 v1=4 / v2=1 / v3=1 作答留档不变",
              by_ver == {1: 4, 2: 1, 3: 1}, by_ver)
        counts_after_restart = db.table_counts()
        check("重启前后各表行数一致",
              counts_after_restart == counts_before_restart,
              (counts_before_restart, counts_after_restart))
        st, health = http("GET", srv.base, "/health")
        check("重启后 /health 正常且指向同一 SQLite 文件",
              st == 200 and health["status"] == "ok"
              and Path(health["db_path"]) == db_path, health)

    finally:
        section("清理")
        srv.stop()

    print("\n" + "=" * 64)
    if FAILURES:
        print(f"E2E 结果：{PASS_COUNT} PASS, {len(FAILURES)} FAIL")
        for name, detail in FAILURES:
            print(f"  - {name}\n      {detail}")
        print("=" * 64)
        return 1
    print(f"E2E 结果：全部 {PASS_COUNT} 项检查通过 ✅")
    print(f"（临时库与日志保留在 {tmpdir}）")
    print("=" * 64)
    return 0


if __name__ == "__main__":
    sys.exit(main())
