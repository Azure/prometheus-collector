"""release_train.lease against an in-memory fake of GitHub's git data API and a fake monotonic clock."""
import base64
import hashlib
import json
import re
import unittest
from datetime import datetime, timedelta
from email.utils import format_datetime

from release_train import net
from release_train.lease import Lease, LeaseLost, read_heartbeat, write_heartbeat
from release_train.tz import UTC, iso

BASE = datetime(2027, 1, 5, 14, 0, 0, tzinfo=UTC)  # GitHub's time when the fake clock reads 0
RUN = "0123456789ab"
OTHER = "fedcba987654"
LISTING = "/git/matching-refs/release-train/lease/"
HEARTBEAT = "refs/release-train/heartbeat"
NOT_FOUND = {"message": "Not Found"}


def at(seconds):
    return iso(BASE + timedelta(seconds=seconds))


def lease_ref(epoch):
    return f"refs/release-train/lease/{epoch:08d}"


def record(expires, holder="skill-result", run=OTHER, acquired=-60):
    """Another run's lease record, expiring `expires` seconds after BASE."""
    return json.dumps({"acquiredAt": at(acquired), "expiresAt": at(expires), "holder": holder, "run": run},
                      sort_keys=True, separators=(",", ":"))


def beat(**changes):
    payload = {"schema": 1, "lastTick": {"at": at(3), "run": RUN, "command": "tick", "status": "failed",
                                         "errors": ["HttpError", "LeaseLost"]},
               "lastError": {"class": "HttpError", "at": at(2)}, "stopped": False}
    payload.update(changes)
    return payload


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class FakeRest:
    """The git data subset of GitHub's REST API for one repo, as Lease's `rest` callable: refs, commits, trees and
    blobs in memory, and a Date header from the fake clock. PATCH ignores `force`, as GitHub does on custom refs."""

    def __init__(self, clock):
        self.clock = clock
        self.skew = 0  # seconds GitHub's clock is ahead of BASE + clock.t
        self.date = True  # True: a Date header from the clock; None: no Date header; a string: that header
        self.refs = {}  # full ref name -> commit sha
        self.objects = {}  # sha -> commit, tree or blob
        self.calls = []  # (method, path, body)
        self.faults = []  # [method, path regex, status, matching requests to let through first]
        self.before = None  # hook(method, path, body), called before each request is served

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if self.before:
            self.before(method, path, body)
        headers = {}
        if self.date is True:
            headers["date"] = format_datetime(BASE + timedelta(seconds=self.clock.t + self.skew), usegmt=True)
        elif self.date:
            headers["date"] = self.date
        for fault in self.faults:
            if fault[0] == method and re.fullmatch(fault[1], path):
                if fault[3]:
                    fault[3] -= 1
                    continue
                self.faults.remove(fault)
                return fault[2], {"message": "injected"}, headers
        status, data = self._serve(method, path, body)
        return status, data, headers

    def fail(self, method, path, status, skip=0):
        """The first request matching `method` and `path` (a regex) after `skip` matching ones gets `status`."""
        self.faults.append([method, path, status, skip])

    def put(self, ref, name, content, message="seeded"):
        """Points `ref` at a new root commit whose tree holds the one file `name`."""
        self.refs[ref] = self._commit({name: content}, message, [])

    def seed(self, epoch, text):
        """Lease epoch `epoch` with `text` as its commit message (and lease.json)."""
        self.put(lease_ref(epoch), "lease.json", text + "\n", text)

    def record(self, epoch):
        return json.loads(self.objects[self.refs[lease_ref(epoch)]]["message"])

    def file(self, commit, name):
        tree = self.objects[self.objects[commit]["tree"]]
        return self.objects[next(e["sha"] for e in tree["tree"] if e["path"] == name)]["content"]

    def writes(self):
        return [(method, path) for method, path, _ in self.calls if method != "GET"]

    def _put(self, obj):
        sha = hashlib.sha1(json.dumps([len(self.objects), obj], sort_keys=True).encode("utf-8")).hexdigest()
        self.objects[sha] = obj
        return sha

    def _commit(self, files, message, parents):
        tree = [{"path": name, "mode": "100644", "type": "blob", "sha": self._put({"type": "blob", "content": text})}
                for name, text in sorted(files.items())]
        return self._put({"type": "commit", "message": message, "tree": self._put({"type": "tree", "tree": tree}),
                          "parents": list(parents)})

    def _ref(self, name):
        return {"ref": name, "object": {"type": "commit", "sha": self.refs[name]}}

    def _view(self, sha):
        obj = self.objects[sha]
        if obj["type"] == "commit":
            return {"sha": sha, "message": obj["message"], "tree": {"sha": obj["tree"]},
                    "parents": [{"sha": parent} for parent in obj["parents"]]}
        if obj["type"] == "tree":
            return {"sha": sha, "tree": [dict(entry) for entry in obj["tree"]], "truncated": False}
        return {"sha": sha, "encoding": "base64",
                "content": base64.encodebytes(obj["content"].encode("utf-8")).decode("ascii")}

    def _serve(self, method, path, body):
        m = re.fullmatch(r"/git/refs/(.+)", path)
        ref = "refs/" + m.group(1) if m else None
        if method == "GET":
            m = re.fullmatch(r"/git/matching-refs/(.*)", path)
            if m:
                return 200, [self._ref(name) for name in sorted(self.refs) if name.startswith("refs/" + m.group(1))]
            m = re.fullmatch(r"/git/ref/(.+)", path)
            if m:
                name = "refs/" + m.group(1)
                return (200, self._ref(name)) if name in self.refs else (404, NOT_FOUND)
            m = re.fullmatch(r"/git/(commit|tree|blob)s/([0-9a-f]{40})", path)
            if m:
                found = self.objects.get(m.group(2), {}).get("type") == m.group(1)
                return (200, self._view(m.group(2))) if found else (404, NOT_FOUND)
        elif method == "POST" and path == "/git/trees":
            tree = [{"path": e["path"], "mode": e["mode"], "type": "blob",
                     "sha": self._put({"type": "blob", "content": e["content"]})} for e in body["tree"]]
            return 201, self._view(self._put({"type": "tree", "tree": tree}))
        elif method == "POST" and path == "/git/commits":
            if any(sha not in self.objects for sha in [body["tree"]] + body["parents"]):
                return 422, {"message": "Object does not exist"}
            return 201, self._view(self._put({"type": "commit", "message": body["message"], "tree": body["tree"],
                                              "parents": list(body["parents"])}))
        elif method == "POST" and path == "/git/refs":
            if body["ref"] in self.refs:
                return 422, {"message": "Reference already exists"}
            self.refs[body["ref"]] = body["sha"]
            return 201, self._ref(body["ref"])
        elif method == "PATCH" and ref:
            if ref not in self.refs:
                return 422, {"message": "Reference does not exist"}
            self.refs[ref] = body["sha"]
            return 200, self._ref(ref)
        elif method == "DELETE" and ref:
            if ref not in self.refs:
                return 422, {"message": "Reference does not exist"}
            del self.refs[ref]
            return 204, None
        raise AssertionError(f"unexpected request: {method} {path}")


class Env:
    def __init__(self):
        self.clock = FakeClock()
        self.rest = FakeRest(self.clock)
        self.logs = []
        self.jitters = []

    def jitter(self, low, high):
        self.jitters.append((low, high))
        return 20.0

    def lease(self, holder="tick", run=RUN, **kw):
        kw.setdefault("clock", self.clock)
        kw.setdefault("sleep", self.clock.sleep)
        kw.setdefault("jitter", self.jitter)
        kw.setdefault("log", self.logs.append)
        return Lease(self.rest, holder=holder, run=run, **kw)


def acquired(**kw):
    """An Env and a Lease that took epoch 1 at time 0."""
    env = Env()
    lease = env.lease(**kw)
    if not lease.acquire():
        raise AssertionError(env.logs)
    return env, lease


class LeaseCase(unittest.TestCase):
    def assertLogged(self, env, prefix):
        self.assertTrue(any(line.startswith(prefix) for line in env.logs), env.logs)


class AcquireTests(LeaseCase):
    def test_acquire_on_an_empty_repo_takes_epoch_1(self):
        for listing in (200, 404):
            with self.subTest(listing=listing):
                env = Env()
                env.clock.t = 3
                if listing == 404:
                    env.rest.fail("GET", LISTING, 404)
                lease = env.lease()
                self.assertTrue(lease.acquire())
                self.assertEqual((lease.held, lease.epoch, lease.released), (True, 1, False))
                text = ('{"acquiredAt":"2027-01-05T14:00:03Z","expiresAt":"2027-01-05T14:20:03Z",'
                        '"holder":"tick","run":"0123456789ab"}')
                sha = env.rest.refs[lease_ref(1)]
                self.assertEqual(env.rest.objects[sha]["message"], text)
                self.assertEqual(env.rest.objects[sha]["parents"], [])
                self.assertEqual(env.rest.file(sha, "lease.json"), text + "\n")
                self.assertEqual(env.rest.writes(), [("POST", "/git/trees"), ("POST", "/git/commits"),
                                                     ("POST", "/git/refs")])
                self.assertIn("lease: acquired epoch 1 until 2027-01-05T14:20:03Z", env.logs)

    def test_a_live_lease_of_another_run_is_locked(self):
        env = Env()
        env.rest.seed(7, record(600))
        lease = env.lease()
        self.assertFalse(lease.acquire())
        self.assertEqual((lease.held, lease.epoch), (False, None))
        self.assertIn("lease: held by skill-result run fedcba987654 until 2027-01-05T14:10:00Z (epoch 7)", env.logs)
        with self.assertRaises(LeaseLost):
            lease.ensure()
        lease.release()
        self.assertEqual(env.rest.writes(), [])
        self.assertEqual(env.clock.sleeps, [])

    def test_an_expired_lease_is_taken_over_with_the_next_epoch(self):
        for expires in (-1, 0):
            with self.subTest(expires=expires):
                env = Env()
                env.rest.seed(7, record(expires))
                old = env.rest.refs[lease_ref(7)]
                lease = env.lease()
                self.assertTrue(lease.acquire())
                self.assertEqual(lease.epoch, 8)
                self.assertEqual(env.rest.record(8)["expiresAt"], at(1200))
                self.assertEqual(env.rest.refs[lease_ref(7)], old)

    def test_losing_the_race_for_the_next_epoch_is_locked(self):
        env = Env()
        env.rest.seed(7, record(-1))

        def racer(method, path, body):
            if method == "POST" and path == "/git/refs" and lease_ref(8) not in env.rest.refs:
                env.rest.seed(8, record(1200))
        env.rest.before = racer
        lease = env.lease()
        self.assertFalse(lease.acquire())
        self.assertEqual((lease.held, lease.epoch), (False, None))
        self.assertIn("lease: another run took epoch 8 first", env.logs)
        self.assertEqual(env.rest.record(8)["run"], OTHER)

    def test_wait_lock_takes_the_lease_once_the_holder_releases(self):
        env = Env()
        holder = env.lease(holder="skill-result", run=OTHER)
        self.assertTrue(holder.acquire())

        def sleep(seconds):
            env.clock.sleep(seconds)
            if len(env.clock.sleeps) == 2:
                holder.release()
        lease = env.lease(sleep=sleep)
        self.assertTrue(lease.acquire(wait_seconds=600))
        self.assertTrue(holder.released)
        self.assertEqual(lease.epoch, 2)
        self.assertEqual(env.rest.record(2)["acquiredAt"], at(40))
        self.assertEqual(env.clock.sleeps, [20.0, 20.0])
        self.assertEqual(env.jitters, [(15, 30), (15, 30)])

    def test_wait_lock_gives_up_when_its_budget_runs_out(self):
        env = Env()
        env.rest.seed(1, record(1200))
        lease = env.lease()
        self.assertFalse(lease.acquire(wait_seconds=50))
        self.assertEqual(env.clock.sleeps, [20.0, 20.0, 10.0])
        self.assertEqual([call[:2] for call in env.rest.calls].count(("GET", LISTING)), 4)
        self.assertEqual(env.rest.writes(), [])

    def test_an_unparsable_top_record_counts_as_expired(self):
        messages = ["not json", "", "null", "[]", '{"holder":"tick"}', '{"expiresAt":"soon"}', '{"expiresAt":5}',
                    '{"expiresAt":"2027-13-01T00:00:00Z"}', '{"expiresAt":"9999-12-31T23:00:00-05:00"}']
        for message in messages:
            with self.subTest(message=message):
                env = Env()
                env.rest.seed(4, message)
                lease = env.lease()
                self.assertTrue(lease.acquire())
                self.assertEqual(lease.epoch, 5)
                self.assertIn("WARN: lease: the record of epoch 4 is unparsable; it counts as expired", env.logs)

    def test_a_failed_read_of_the_top_record_raises_instead_of_taking_over(self):
        for status in (404, 500):
            with self.subTest(status=status):
                env = Env()
                env.rest.seed(4, record(1200))
                env.rest.fail("GET", "/git/commits/[0-9a-f]{40}", status)
                lease = env.lease()
                with self.assertRaises(net.HttpError):
                    lease.acquire()
                self.assertEqual(env.rest.writes(), [])
                self.assertFalse(lease.held)
                env.rest.fail("GET", "/git/commits/[0-9a-f]{40}", status)
                with self.assertRaises(net.HttpError):
                    lease.status()

    def test_dry_run_only_reads(self):
        for case in ("free", "held", "unreadable"):
            with self.subTest(case=case):
                env = Env()
                if case == "held":
                    env.rest.seed(1, record(600))
                elif case == "unreadable":
                    env.rest.fail("GET", LISTING, 500)
                lease = env.lease(dry_run=True)
                self.assertTrue(lease.acquire(wait_seconds=600))
                self.assertEqual((lease.held, lease.epoch, lease.released), (False, None, False))
                lease.ensure()
                lease.release()
                self.assertEqual(lease.prune(), 0)
                self.assertEqual(write_heartbeat(env.rest, beat(), dry_run=True), "skipped")
                self.assertEqual(env.rest.writes(), [])
                self.assertEqual(env.clock.sleeps, [])
                self.assertLogged(env, {
                    "free": "DRY-RUN: would take lease epoch 1",
                    "held": "DRY-RUN: the lease is held by skill-result run fedcba987654 until 2027-01-05T14:10:00Z "
                            "(epoch 1); a live run would wait or report locked",
                    "unreadable": "WARN: DRY-RUN: can't read the lease (HttpError",
                }[case])


class EnsureTests(LeaseCase):
    def test_ensure_renews_the_lease_below_renew_below(self):
        env, lease = acquired()
        first = env.rest.refs[lease_ref(1)]
        env.clock.t = 600
        lease.ensure()
        self.assertEqual(env.rest.refs[lease_ref(1)], first)
        env.clock.t = 601
        lease.ensure()
        sha = env.rest.refs[lease_ref(1)]
        self.assertEqual(env.rest.objects[sha]["parents"], [first])
        self.assertEqual(env.rest.record(1), {"acquiredAt": at(0), "expiresAt": at(1801), "holder": "tick", "run": RUN})
        self.assertIn("lease: renewed epoch 1 until 2027-01-05T14:30:01Z", env.logs)
        env.clock.t = 700
        lease.ensure()
        self.assertEqual([call for call in env.rest.calls if call[0] == "PATCH"],
                         [("PATCH", "/git/refs/release-train/lease/00000001", {"sha": sha, "force": False})])
        self.assertFalse(lease.lost)

    def test_a_stalled_run_loses_the_lease_instead_of_renewing_it(self):
        env, lease = acquired()
        n = len(env.rest.calls)
        env.clock.t = 901
        with self.assertRaises(LeaseLost):
            lease.ensure()
        self.assertTrue(lease.lost)
        self.assertLogged(env, "ERROR: lease epoch 1 lost: ")
        env.clock.t = 902
        with self.assertRaises(LeaseLost):
            lease.ensure()
        lease.release()
        self.assertEqual(env.rest.calls[n:], [])

    def test_a_newer_epoch_or_a_moved_ref_loses_the_lease_at_the_next_re_read(self):
        changes = {
            "newer epoch": lambda rest: rest.seed(2, record(1200)),
            "moved": lambda rest: rest.seed(1, record(1200)),
            "deleted": lambda rest: rest.refs.pop(lease_ref(1)),
        }
        for name, change in changes.items():
            with self.subTest(name):
                env, lease = acquired()
                change(env.rest)
                n = len(env.rest.calls)
                env.clock.t = 59
                lease.ensure()
                self.assertEqual(env.rest.calls[n:], [])
                env.clock.t = 60
                with self.assertRaises(LeaseLost):
                    lease.ensure()
                self.assertTrue(lease.lost)
                self.assertEqual([call[:2] for call in env.rest.calls[n:]], [("GET", LISTING)])

    def test_a_lease_expired_by_githubs_clock_is_lost_not_renewed(self):
        env, lease = acquired()
        env.rest.skew = 25 * 60  # e.g. the sandbox was suspended and the monotonic clock stood still
        env.clock.t = 30
        lease.ensure()
        env.clock.t = 60
        with self.assertRaises(LeaseLost):
            lease.ensure()
        self.assertNotIn("PATCH", [call[0] for call in env.rest.calls])

    def test_a_lease_that_cant_be_checked_or_renewed_is_lost(self):
        cases = {"re-read fails": (60, "GET", LISTING, 500),
                 "renewal rejected": (601, "PATCH", "/git/refs/release-train/lease/00000001", 422),
                 "commit fails": (601, "POST", "/git/commits", 500)}
        for name, (t, method, path, status) in cases.items():
            with self.subTest(name):
                env, lease = acquired()
                env.rest.fail(method, path, status)
                env.clock.t = t
                with self.assertRaises(LeaseLost):
                    lease.ensure()
                self.assertTrue(lease.lost)
                env.clock.t = t + 1
                with self.assertRaises(LeaseLost):
                    lease.ensure()


class ReleaseAndPruneTests(LeaseCase):
    def test_release_ends_the_lease_now(self):
        env, lease = acquired()
        first = env.rest.refs[lease_ref(1)]
        env.clock.t = 125
        lease.release()
        self.assertTrue(lease.released)
        sha = env.rest.refs[lease_ref(1)]
        self.assertEqual(env.rest.objects[sha]["parents"], [first])
        self.assertEqual(env.rest.record(1), {"acquiredAt": at(0), "expiresAt": at(125), "holder": "tick", "run": RUN})
        n = len(env.rest.calls)
        lease.release()
        self.assertEqual(env.rest.calls[n:], [])
        with self.assertRaises(LeaseLost):
            lease.ensure()
        with self.assertRaises(RuntimeError):
            lease.acquire()
        following = env.lease(holder="skill-result", run=OTHER)
        self.assertTrue(following.acquire())
        self.assertEqual(following.epoch, 2)

    def test_release_after_expiry_writes_nothing(self):
        env, lease = acquired()
        n = len(env.rest.calls)
        env.clock.t = 1200
        lease.release()
        self.assertEqual(env.rest.calls[n:], [])
        self.assertFalse(lease.released)
        self.assertIn("lease: epoch 1 already expired at 2027-01-05T14:20:00Z", env.logs)

    def test_release_logs_failures_instead_of_raising(self):
        def reset(method, path, body):
            raise OSError("connection reset")
        for case in ("HTTP 500", "OSError"):
            with self.subTest(case=case):
                env, lease = acquired()
                if case == "OSError":
                    env.rest.before = reset
                else:
                    env.rest.fail("PATCH", "/git/refs/release-train/lease/00000001", 500)
                lease.release()
                self.assertFalse(lease.released)
                self.assertLogged(env, f"WARN: lease: can't release epoch 1 ({case}")

    def test_prune_keeps_keep_epochs_below_the_top(self):
        env = Env()
        for epoch in range(1, 11):
            env.rest.seed(epoch, record(-60))
        strays = ["refs/release-train/lease/123", "refs/release-train/lease/00000002-old",
                  "refs/release-train/lease/notes/00000001"]
        for name in strays:
            env.rest.refs[name] = env.rest.refs[lease_ref(1)]
        env.rest.fail("GET", LISTING, 500, skip=1)  # acquire's own prune can't list the refs
        lease = env.lease()
        self.assertTrue(lease.acquire())
        self.assertEqual(lease.epoch, 11)
        self.assertLogged(env, "WARN: lease: can't prune old lease refs (HttpError")
        self.assertNotIn("DELETE", [call[0] for call in env.rest.calls])

        def concurrent_prune(method, path, body):
            if method == "DELETE" and path.endswith("/00000004"):
                env.rest.refs.pop(lease_ref(4), None)
        env.rest.before = concurrent_prune
        env.rest.fail("DELETE", "/git/refs/release-train/lease/00000003", 404)
        env.rest.fail("DELETE", "/git/refs/release-train/lease/00000005", 500)
        self.assertEqual(lease.prune(), 2)
        self.assertEqual([path for method, path, _ in env.rest.calls if method == "DELETE"],
                         [f"/git/refs/release-train/lease/{epoch:08d}" for epoch in range(1, 6)])
        self.assertEqual([line for line in env.logs if "can't delete" in line],
                         ["WARN: lease: can't delete /git/refs/release-train/lease/00000005 (HTTP 500)"])
        self.assertIn("lease: pruned 2 old lease ref(s)", env.logs)
        self.assertEqual(lease.prune(), 2)
        self.assertEqual(lease.prune(), 0)
        self.assertEqual(sorted(env.rest.refs), sorted([lease_ref(epoch) for epoch in range(6, 12)] + strays))


class StatusAndClockTests(LeaseCase):
    def test_status_reports_the_newest_record(self):
        env = Env()
        lease = env.lease()
        empty = {"top": None, "holder": None, "run": None, "acquiredAt": None, "expiresAt": None, "expired": True}
        self.assertEqual(lease.status(), empty)
        self.assertTrue(lease.acquire())
        self.assertEqual(lease.status(), {"top": 1, "holder": "tick", "run": RUN, "acquiredAt": at(0),
                                          "expiresAt": at(1200), "expired": False})
        env.clock.t = 1200
        self.assertTrue(lease.status()["expired"])
        env.rest.seed(2, json.dumps({"acquiredAt": at(0), "expiresAt": at(3600), "holder": "see https://example.com",
                                     "run": "x" * 65}))
        self.assertEqual(lease.status(), {"top": 2, "holder": None, "run": None, "acquiredAt": at(0),
                                          "expiresAt": at(3600), "expired": False})
        env.rest.seed(3, "garbage")
        self.assertEqual(lease.status(), dict(empty, top=3))
        self.assertEqual(env.rest.writes(), [("POST", "/git/trees"), ("POST", "/git/commits"), ("POST", "/git/refs")])

    def test_now_is_githubs_date_plus_monotonic_time(self):
        env = Env()
        lease = env.lease()
        before = datetime.now(UTC)
        local = lease.now()
        self.assertTrue(before <= local <= datetime.now(UTC))
        env.rest.skew = 3600
        env.clock.t = 10
        lease.status()
        self.assertEqual(lease.now(), BASE + timedelta(seconds=3610))
        env.clock.t = 17
        self.assertEqual(lease.now(), BASE + timedelta(seconds=3617))
        for date in (None, "not a date"):
            with self.subTest(date=date):
                env.rest.date = date
                lease.status()
                self.assertEqual(lease.now(), BASE + timedelta(seconds=3617))

    def test_from_config_maps_the_lease_settings(self):
        env = Env()
        cfg = {"ttlMinutes": 30, "renewBelowMinutes": 12, "minRemainingMinutes": 4, "keepEpochs": 2,
               "reReadSeconds": 15, "waitLockSeconds": 600}
        lease = Lease.from_config(env.rest, cfg, holder="tick", run=RUN, keep_epochs=3, clock=env.clock)
        self.assertEqual((lease.renew_below, lease.min_remaining, lease.keep_epochs, lease.reread_seconds),
                         (timedelta(minutes=12), timedelta(minutes=4), 3, 15))
        self.assertTrue(lease.acquire())
        self.assertEqual(env.rest.record(1)["expiresAt"], at(1800))

    def test_bad_identities_or_timings_are_rejected(self):
        env = Env()
        for kw in ({"holder": "tick tock"}, {"holder": ""}, {"run": "a/b"}, {"run": None},
                   {"min_remaining_minutes": 10}, {"renew_below_minutes": 20}, {"min_remaining_minutes": 0},
                   {"keep_epochs": 0}, {"reread_seconds": -1}):
            with self.subTest(**kw):
                with self.assertRaises(ValueError):
                    env.lease(**kw)


class HeartbeatTests(LeaseCase):
    def test_write_creates_the_ref_then_moves_it(self):
        for first_patch in (422, 404):
            with self.subTest(first_patch=first_patch):
                env = Env()
                if first_patch == 404:
                    env.rest.fail("PATCH", "/git/refs/release-train/heartbeat", 404)
                self.assertEqual(write_heartbeat(env.rest, beat()), "written")
                self.assertEqual(env.rest.writes(), [("POST", "/git/trees"), ("POST", "/git/commits"),
                                                     ("PATCH", "/git/refs/release-train/heartbeat"),
                                                     ("POST", "/git/refs")])
                first = env.rest.refs[HEARTBEAT]
                commit = env.rest.objects[first]
                self.assertEqual((commit["message"], commit["parents"]),
                                 ("release-train heartbeat 2027-01-05T14:00:03Z", []))
                self.assertEqual(env.rest.file(first, "heartbeat.json"),
                                 json.dumps(beat(), indent=2, sort_keys=True) + "\n")
                n = len(env.rest.calls)
                self.assertEqual(write_heartbeat(env.rest, beat(stopped=True)), "written")
                sha = env.rest.refs[HEARTBEAT]
                self.assertNotEqual(sha, first)
                self.assertEqual(env.rest.objects[sha]["parents"], [])
                self.assertEqual([call for call in env.rest.calls[n:] if call[1] != "/git/trees"
                                  and call[1] != "/git/commits"],
                                 [("PATCH", "/git/refs/release-train/heartbeat", {"sha": sha, "force": True})])
        env = Env()
        env.rest.fail("PATCH", "/git/refs/release-train/heartbeat", 500)
        with self.assertRaises(net.HttpError):
            write_heartbeat(env.rest, beat())

    def test_read_heartbeat_round_trip(self):
        env = Env()
        self.assertIsNone(read_heartbeat(env.rest))
        write_heartbeat(env.rest, beat())
        n = len(env.rest.calls)
        self.assertEqual(read_heartbeat(env.rest), beat())
        self.assertEqual([call[0] for call in env.rest.calls[n:]], ["GET"] * 4)

    def test_the_heartbeat_holds_no_free_text(self):
        dirty = beat(note="PR title: secret", schema=True, stopped="yes",
                     lastTick={"at": "yesterday", "run": RUN, "command": "tick; echo", "status": "exploded",
                               "errors": ["HttpError", "token abc123 leaked", 7], "message": "boom"},
                     lastError={"class": "HttpError", "at": at(2), "message": "token abc123"})
        clean = {"schema": None, "lastTick": {"at": None, "run": RUN, "command": None, "status": None,
                                              "errors": ["HttpError"]},
                 "lastError": {"class": "HttpError", "at": at(2)}, "stopped": None}
        env = Env()
        write_heartbeat(env.rest, dirty)
        self.assertEqual(json.loads(env.rest.file(env.rest.refs[HEARTBEAT], "heartbeat.json")), clean)
        env.rest.put(HEARTBEAT, "heartbeat.json", json.dumps(dirty))  # written by something other than lease.py
        self.assertEqual(read_heartbeat(env.rest), clean)
        for name, content in (("heartbeat.json", "not json"), ("heartbeat.json", "[]"), ("other.json", "{}")):
            with self.subTest(name=name, content=content):
                env.rest.put(HEARTBEAT, name, content)
                self.assertIsNone(read_heartbeat(env.rest))


if __name__ == "__main__":
    unittest.main()
