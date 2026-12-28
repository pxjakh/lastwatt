"""Runs the solver in child processes so that a hang or crash can never stall the hub."""
import multiprocessing as mp
import signal
import threading
import time

from .contracts import Plan, Problem

START_LIMIT = 30.0        # default seconds a new process may take to load the solver


def _poison(problem, plan):
    """Chaos drill: silently cut one promised half-hour out of the middle of a run."""
    victim = min((d for d in problem.loads if d.id in plan["admitted"] and d.need.kind == "block"
                  and any(plan["x"][d.id][problem.now:])), key=lambda d: d.tier)
    row = list(plan["x"][victim.id])
    on = [t for t in range(problem.now, len(row)) if row[t]]
    row[on[len(on) // 2]] = 0
    plan["x"][victim.id] = row


def _answer(job):
    from .planner import solve
    from .quote import quote
    problem = Problem.model_validate(job["problem"])
    if job["kind"] == "quote":
        return quote(problem, job["promised"])
    plan = solve(problem, job["promised"]).model_dump()
    if job["fault"] == "poison":
        _poison(problem, plan)
    return plan


def _worker(pipe):
    signal.signal(signal.SIGINT, signal.SIG_IGN)      # the parent decides when to stop
    from . import planner, quote                      # noqa: F401  load the solver before saying "ready"
    try:
        pipe.send("ready")
        while True:
            job = pipe.recv()
            while job["fault"] == "hang" and mp.parent_process().is_alive():
                time.sleep(1)                         # chaos drill: stop answering, for real
            try:
                answer = {"ok": _answer(job)}
            except Exception as err:                  # a solver bug must not kill the process silently
                answer = {"error": str(err) or type(err).__name__}
            pipe.send(answer)
    except (EOFError, OSError):
        return                                        # the parent is gone


class SolverDown(RuntimeError):
    pass


class _Lane:
    """One child process that answers one job at a time."""

    def __init__(self, start_limit=START_LIMIT):
        self.start_limit = start_limit
        self.lock, self.restarts, self.closed = threading.Lock(), 0, False
        self._start()

    def _start(self):
        ctx = mp.get_context("spawn")
        self.pipe, child = ctx.Pipe()
        self.proc = ctx.Process(target=_worker, args=(child,), daemon=True)
        self.proc.start()
        child.close()
        self.ready = False

    def _replace(self):
        self.proc.kill()
        self.proc.join()
        self.pipe.close()
        if not self.closed:
            self.restarts += 1
            self._start()

    def ask(self, job, deadline):
        with self.lock:
            if self.closed:
                raise SolverDown("the solver has been shut down")
            try:
                if not self.ready:                    # start-up is not charged to the job
                    if not self.pipe.poll(self.start_limit):
                        raise SolverDown("the solver process did not start")
                    self.pipe.recv()
                    self.ready = True
                self.pipe.send(job)
                if not self.pipe.poll(deadline):
                    raise SolverDown(f"no answer within {deadline:g} s, so the process was killed")
                answer = self.pipe.recv()
            except (EOFError, OSError) as err:
                self._replace()
                raise SolverDown("the solver process died") from err
            except SolverDown:
                self._replace()
                raise
        if "error" in answer:
            raise SolverDown(answer["error"])
        return answer["ok"]

    def close(self):
        self.closed = True
        self.proc.kill()
        self.proc.join()


class Supervisor:
    """Plans and quotes run in separate processes, so a slow quote never delays an urgent plan."""

    def __init__(self, deadline=3.0, quote_deadline=15.0, start_limit=START_LIMIT):
        self.deadline, self.quote_deadline, self.start_limit = deadline, quote_deadline, start_limit
        self.plans, self.quotes, self.lock = _Lane(start_limit), None, threading.Lock()

    @property
    def restarts(self):
        return self.plans.restarts + (self.quotes.restarts if self.quotes else 0)

    def plan(self, problem: Problem, promised=(), fault=None) -> Plan:
        job = {"kind": "plan", "problem": problem.model_dump(), "promised": tuple(promised), "fault": fault}
        return Plan.model_validate(self.plans.ask(job, self.deadline))

    def quote(self, problem: Problem, promised=()) -> dict:
        with self.lock:
            if self.quotes is None:                   # started when the first quote is asked for
                self.quotes = _Lane(self.start_limit)
        return self.quotes.ask({"kind": "quote", "problem": problem.model_dump(), "promised": tuple(promised), "fault": None},
                               self.quote_deadline)

    def close(self):
        self.plans.close()
        if self.quotes:
            self.quotes.close()
