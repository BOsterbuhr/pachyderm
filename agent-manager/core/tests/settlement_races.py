"""B26 rollback-only evidence checks for the isolated manager-db sidecar."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from time import monotonic, sleep
from uuid import UUID, uuid4

import psycopg

from pach_harness.postgres_store import StoreError
from suspension_races import _check, _query


_AUDITOR = "shop_auditor"
_TENANT = "tenant_shop"
_OBSERVE = """SELECT pam.scale_observe(
    %s::uuid,%s::uuid,%s::text,%s::pam.sha256,%s::pam.sha256,%s::pam.sha256,%s::pam.sha256,
    %s::uuid,%s::integer,%s::timestamptz,%s::timestamptz,%s::timestamptz,
    %s::uuid,%s::uuid,%s::uuid,%s::bigint,%s::bigint)"""
_OUTCOME = """SELECT outcome,response,ticket_pin,audit_pin,event_id
              FROM pam.scale_outcome(%s::uuid)"""
_HISTORY = """SELECT seq,state,fence,recorded_at FROM pam.events
              WHERE delivery_id=%s::uuid ORDER BY seq"""
_UNKNOWN = [("unknown", None, None, None, None)]
_RESULTS = {200: "applied", 409: "rejected", 429: "rejected"}


@contextmanager
def _rollback(connect, login):
    # A connection context manager would commit a successful observation.
    # Even an unexpected acceptance in a denial test must roll back.
    try:
        with closing(connect(login)) as db:
            _check(not db.autocommit and db.info.transaction_status == 0, "unsafe evidence session")
            try:
                with db.cursor() as cur:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                    cur.execute("SET LOCAL search_path=pg_catalog,pg_temp")
                    cur.execute("SET LOCAL statement_timeout='10s'")
                    cur.execute("SET LOCAL synchronous_commit=on")
                    _check(_query(cur, "SELECT session_user,current_user") == [(login, login)],
                           "unexpected evidence login")
                    yield cur
            finally:
                db.rollback()
    except psycopg.Error:
        raise StoreError("evidence session failed") from None


def _read(connect, login, sql, *args):
    with _rollback(connect, login) as cur:
        return _query(cur, sql, *args)


def _deny(connect, login, code, sql, *args):
    try:
        _read(connect, login, sql, *args)
    except StoreError as error:
        if str(error) != code:
            raise
    else:
        raise StoreError("unexpected evidence access")


def _permissions(connect, observation):
    delivery = observation[0]
    _deny(connect, _TENANT, "42501", _OBSERVE, *observation)
    _deny(connect, "tenant_a", "P0002", _OUTCOME, delivery)
    _deny(connect, _AUDITOR, "42501", _OUTCOME, delivery)
    _deny(connect, _AUDITOR, "42501", "SELECT pam.lease(%s::uuid,%s::uuid,60)", delivery, uuid4())
    _deny(connect, _AUDITOR, "42501", "SELECT 1 FROM pam.outbox LIMIT 1")
    for login in (_TENANT, _AUDITOR):
        _deny(connect, login, "42501", "SELECT 1 FROM pam.scale_observations LIMIT 1")
        _deny(connect, login, "42501", "SELECT 1 FROM pam.scale_reviewer LIMIT 1")
    with _rollback(connect, _AUDITOR) as cur:
        roles = _query(cur, """SELECT rolsuper,rolbypassrls,pg_has_role('pam_runtime','MEMBER'),
                                      pg_has_role('pam_migrator','MEMBER')
                               FROM pg_roles WHERE rolname=session_user""")
        _check(roles == [(False, False, False, False)], "privileged evidence login")
        grants = _query(cur, """SELECT proname FROM pg_proc WHERE pronamespace='pam'::regnamespace
                                AND has_function_privilege(oid,'EXECUTE')""")
        _check(grants == [("scale_observe",)], "unexpected evidence functions")
        tables = _query(cur, """SELECT 1 FROM pg_class WHERE relnamespace='pam'::regnamespace
                                AND relkind='r' AND has_table_privilege(
                                    oid,'SELECT,INSERT,UPDATE,DELETE,TRUNCATE')""")
        _check(not tables, "direct auditor table access")


def _other(pin):
    return ("f" if pin[0] != "f" else "e") + pin[1:]


def _invalid_inputs(connect, observation, begun):
    def reject(index, value, code="P0002"):
        args = (*observation[:index], value, *observation[index + 1:])
        _deny(connect, _AUDITOR, code, _OBSERVE, *args)

    for index in range(len(observation)):
        reject(index, None)
    for index in (3, 4, 5, 6):
        reject(index, "malformed", "23514")
    for index, value in enumerate((uuid4(), uuid4(), "foreign-project",
                                   _other(observation[3]), _other(observation[4]))):
        reject(index, value)
    reject(7, UUID(int=0))
    reject(8, 201)
    # The database event is the anchor, independent of the supplied window.
    tick = timedelta(microseconds=1)
    reject(9, begun + tick)
    reject(10, begun - tick)
    reject(11, observation[10])
    reject(11, observation[11] + timedelta(days=1))
    reject(9, "-infinity")
    reject(11, "infinity")
    # The signed call, approval and epoch must match the historical binding.
    for index in (12, 13, 14):
        reject(index, uuid4())
    start_second = int(begun.timestamp())
    expires = observation[16]
    reject(15, start_second + 1)
    reject(15, expires - 301)
    reject(15, expires)
    reject(15, -1)
    reject(16, start_second)
    reject(16, expires - 1)
    reject(16, expires + 1)


def _race(connect, observation):
    delivery = observation[0]
    other_code = 409 if observation[8] == 200 else 200
    window, approval = observation[9:12], observation[12:]
    alternate = (*observation[:6], _other(observation[6]), uuid4(), other_code, *window, *approval)
    ready = Future()

    def observe(cur, args):
        result = _query(cur, _OBSERVE, *args)
        _check(result == [(_RESULTS[args[8]],)], "wrong tentative outcome")
        _check(_read(connect, _TENANT, _OUTCOME, delivery) == _UNKNOWN, "dirty outcome read")

    def contend():
        with _rollback(connect, _AUDITOR) as cur:
            ready.set_result(cur.connection.info.backend_pid)
            observe(cur, alternate)

    # Release the first transaction before joining its blocked competitor,
    # including on timeout. The second must then see no committed predecessor.
    with ThreadPoolExecutor(max_workers=1) as pool:
        with _rollback(connect, _AUDITOR) as cur:
            observe(cur, observation)
            owner = cur.connection.info.backend_pid
            contender = pool.submit(contend)
            other = ready.result(timeout=6)
            _check(owner != other, "shared evidence connection")
            deadline = monotonic() + 5
            while owner not in _query(cur, "SELECT pg_blocking_pids(%s::integer)", other)[0][0]:
                _check(not contender.done() and monotonic() < deadline, "missing evidence barrier")
                sleep(0.01)
        contender.result(timeout=15)


def exercise(connect, observation):
    """Run before the host persists the first independently verified observation."""
    _check(type(observation) is tuple and len(observation) == 17
           and all(type(observation[i]) is UUID for i in (0, 1, 7, 12, 13, 14))
           and all(type(t) is datetime and t.utcoffset() is not None for t in observation[9:12])
           and all(type(value) is int for value in observation[15:])
           and type(observation[8]) is int and observation[8] in _RESULTS, "invalid observation fixture")
    delivery = observation[0]
    before = _read(connect, _TENANT, _HISTORY, delivery)
    _check([row[1] for row in before] == ["queued", "leased", "in_flight", "unknown"],
           "expected one unresolved attempt")
    _check(_read(connect, _TENANT, _OUTCOME, delivery) == _UNKNOWN, "preexisting observation")
    _permissions(connect, observation)
    begun = before[2][3]
    _invalid_inputs(connect, observation, begun)
    # Equality at the start and response boundaries is valid. This synthetic
    # rate limit, like the alternate racing observation, is a SQL-only fixture.
    boundary = (*observation[:6], _other(observation[6]), uuid4(), 429,
                begun, begun, observation[11], *observation[12:])
    _check(_read(connect, _AUDITOR, _OBSERVE, *boundary) == [("rejected",)], "invalid boundary result")
    _race(connect, observation)
    _check(_read(connect, _TENANT, _OUTCOME, delivery) == _UNKNOWN, "tentative outcome persisted")
    _check(_read(connect, _TENANT, _HISTORY, delivery) == before, "delivery history changed")
    print("manager settlement permissions and rollback race verified")
