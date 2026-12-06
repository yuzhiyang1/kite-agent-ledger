"""用独立SQLite连接覆盖证据争用；只验证本地归属，不查询或确认真实付款。"""

import base64
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier, Event

from kite_agent_ledger.chain import Check
from kite_agent_ledger.model import NETWORK, Intent
from kite_agent_ledger.store import Conflict, Ledger


TX_A = "0x" + "a" * 64
TX_B = "0x" + "b" * 64
PAYER = "0x" + "1" * 40


def intent(call_id):
    return Intent(call_id, "concurrent-run", "fixture-api", PAYER, "0x" + "2" * 40, "100")


def payment_header():
    payload = {"success": True, "network": NETWORK, "transaction": TX_A, "payer": PAYER}
    return base64.b64encode(json.dumps(payload).encode()).decode()


class ConcurrentEvidenceTests(unittest.TestCase):
    def seed(self, path, *call_ids, observed=True):
        with closing(Ledger(path)) as ledger:
            for call_id in call_ids:
                ledger.open_call(intent(call_id))
                if observed:
                    ledger.capture(call_id, 504, None)

    def race(self, path, operations):
        ready = Barrier(len(operations), timeout=5)

        def worker(operation):
            # 每个参与者拥有自己的连接，不能靠共享连接或串行调用掩盖事务竞争。
            with closing(Ledger(path)) as ledger:
                ready.wait()
                try:
                    return True, operation(ledger)
                except Conflict:
                    return False, None

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            return list(pool.map(worker, operations))

    def winner(self, outcomes):
        accepted = [index for index, (ok, _) in enumerate(outcomes) if ok]
        self.assertEqual(len(accepted), 1, "conflicting evidence must have exactly one winner")
        return accepted[0]

    def test_competing_http_observations_keep_the_winning_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "ledger.sqlite3"))
            self.seed(path, "call-a", observed=False)
            observations = [(200, payment_header()), (504, None)]
            outcomes = self.race(path, [
                lambda ledger, value=value: ledger.capture("call-a", *value)
                for value in observations
            ])
            winner = self.winner(outcomes)
            with closing(Ledger(path)) as ledger:
                row = ledger.get_call("call-a")
                expected_tx = TX_A if winner == 0 else None
                self.assertEqual(row["http_status"], observations[winner][0])
                self.assertEqual(row["tx_hash"], expected_tx)
                self.assertEqual(row["response_tx_hash"], expected_tx)
                self.assertEqual(row["tx_source"], "payment_response" if winner == 0 else None)
                self.assertIsNotNone(row["observed_at"])
                self.assertEqual(ledger.capture("call-a", *observations[winner]), row)
                with self.assertRaises(Conflict):
                    ledger.capture("call-a", *observations[1-winner])
                self.assertEqual(ledger.get_call("call-a"), row)
                self.assertEqual(ledger.history("call-a"), [])
                report, = ledger.report("concurrent-run")
                self.assertIsNone(report["chain_status"])

    def test_competing_manual_hashes_cannot_replace_a_call_owner(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "ledger.sqlite3"))
            self.seed(path, "call-a", "call-b")
            hashes = [TX_A, TX_B]
            outcomes = self.race(path, [
                lambda ledger, tx=tx: ledger.attach("call-a", tx) for tx in hashes
            ])
            winner = self.winner(outcomes)
            with closing(Ledger(path)) as ledger:
                row = ledger.get_call("call-a")
                self.assertEqual(row["tx_hash"], hashes[winner])
                self.assertEqual(row["tx_source"], "manual")
                self.assertIsNone(row["response_tx_hash"])
                self.assertEqual(ledger.attach("call-a", hashes[winner]), row)
                with self.assertRaises(Conflict):
                    ledger.attach("call-a", hashes[1-winner])
                self.assertEqual(ledger.get_call("call-a"), row)
                # 被拒绝的另一个哈希未被半写入，仍可归属另一条实际调用记录。
                other = ledger.attach("call-b", hashes[1-winner])
                self.assertEqual(other["tx_hash"], hashes[1-winner])

    def test_competing_calls_cannot_claim_the_same_manual_hash(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder, "ledger.sqlite3"))
            calls = ["call-a", "call-b"]
            self.seed(path, *calls)
            outcomes = self.race(path, [
                lambda ledger, call=call: ledger.attach(call, TX_A) for call in calls
            ])
            winner = self.winner(outcomes)
            with closing(Ledger(path)) as ledger:
                rows = {row["call_id"]: row for row in ledger.report("concurrent-run")}
                owned, rejected = rows[calls[winner]], rows[calls[1-winner]]
                self.assertEqual((owned["tx_hash"], owned["tx_source"]), (TX_A, "manual"))
                self.assertEqual((rejected["tx_hash"], rejected["tx_source"]), (None, None))
                self.assertTrue(all(row["http_status"] == 504 for row in rows.values()))
                self.assertTrue(all(row["observed_at"] is not None for row in rows.values()))
                self.assertTrue(all(row["chain_status"] is None for row in rows.values()))
                self.assertEqual(ledger.attach(calls[1-winner], TX_B)["tx_hash"], TX_B)
                self.assertEqual(ledger.get_call(calls[winner])["tx_hash"], TX_A)

    def test_hash_attachment_keeps_stale_checks_out_of_current_reports(self):
        # 两种顺序均显式执行，不依赖sleep或要求线程调度器随机命中某一分支。
        for save_first in [True, False]:
            with self.subTest(save_before_attachment=save_first), tempfile.TemporaryDirectory() as folder:
                path = str(Path(folder, "ledger.sqlite3"))
                self.seed(path, "call-a")
                read_done, check_done, attach_done = Event(), Event(), Event()

                def checker():
                    with closing(Ledger(path)) as ledger:
                        tx = ledger.get_call("call-a")["tx_hash"]
                        self.assertIsNone(tx)
                        read_done.set()
                        old_check = Check("unknown", "no_transaction_hash")
                        if save_first:
                            ledger.save_check("call-a", tx, old_check)
                            check_done.set()
                            self.assertTrue(attach_done.wait(5))
                        else:
                            self.assertTrue(attach_done.wait(5))
                            with self.assertRaises(Conflict):
                                ledger.save_check("call-a", tx, old_check)

                def attacher():
                    with closing(Ledger(path)) as ledger:
                        self.assertTrue(read_done.wait(5))
                        if save_first:
                            self.assertTrue(check_done.wait(5))
                        ledger.attach("call-a", TX_A)
                        attach_done.set()

                with ThreadPoolExecutor(max_workers=2) as pool:
                    pending = [pool.submit(checker), pool.submit(attacher)]
                    for task in pending:
                        task.result(timeout=15)

                with closing(Ledger(path)) as ledger:
                    history = ledger.history("call-a")
                    self.assertEqual(len(history), 1 if save_first else 0)
                    self.assertTrue(all(row["tx_hash"] is None for row in history))
                    current, = ledger.report("concurrent-run")
                    self.assertEqual(current["tx_hash"], TX_A)
                    self.assertIsNone(current["chain_status"])
                    self.assertIsNone(current["chain_reason"])
                    # 只有当前哈希自己的新观测可进入当前报告；历史中的旧观测继续保留。
                    ledger.save_check("call-a", TX_A, Check("unknown", "rpc_unavailable"))
                    current, = ledger.report("concurrent-run")
                    self.assertEqual((current["chain_status"], current["chain_reason"]),
                                     ("unknown", "rpc_unavailable"))
                    self.assertEqual(len(ledger.history("call-a")), len(history)+1)
