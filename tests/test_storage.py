import asyncio
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from jobify import Cron, Job, Jobify, JobStatus, MisfirePolicy
from jobify._internal.message import (
    AtArguments,
    CronArguments,
    Message,
    PushArguments,
)
from jobify._internal.storage.base import ScheduledJob
from jobify._internal.storage.sqlite import SQLiteStorage
from jobify.crontab import create_crontab
from jobify.serializers import ExtendedJSONSerializer
from tests.conftest import create_cron_factory

UTC = ZoneInfo("UTC")


def test_invalid_table_name() -> None:
    invalid_table_name = "1"
    msg = (
        f"Invalid table name: {invalid_table_name!r}. "
        f"Must contain only letters, digits, and underscores."
    )
    with pytest.raises(ValueError, match=msg):
        SQLiteStorage(database=":memory:", table_name=invalid_table_name)


async def test_sqlite(now: datetime) -> None:
    db = Path("test.db")
    storage = SQLiteStorage(database=db, table_name="test_table")

    await storage.shutdown()

    scheduled = ScheduledJob(
        "1",
        "test_name",
        b"",
        JobStatus.SUCCESS,
        next_run_at=now,
    )
    await storage.startup()
    try:
        await storage.add_schedule(scheduled)
        schedules = await storage.get_schedules()
        assert schedules[0] == scheduled

        await storage.delete_schedule(scheduled.job_id)
        assert await storage.get_schedules() == []
        assert storage.database.exists()
    finally:
        await storage.shutdown()
        db.unlink()  # noqa: ASYNC240


async def test_delete_schedule_many(now: datetime) -> None:
    storage = SQLiteStorage(":memory:")
    await storage.startup()
    try:
        await storage.add_schedule(
            ScheduledJob(
                job_id="1",
                name="any_func",
                message=b"",
                status=JobStatus.SCHEDULED,
                next_run_at=now,
            ),
            ScheduledJob(
                job_id="2",
                name="any_func",
                message=b"",
                status=JobStatus.SCHEDULED,
                next_run_at=now,
            ),
        )
        expected_scheduled = 2
        assert len(await storage.get_schedules()) == expected_scheduled

        await storage.delete_schedule_many(["1", "2"])

        expected_scheduled = 0
        assert len(await storage.get_schedules()) == expected_scheduled
        await storage.delete_schedule_many([])
    finally:
        await storage.shutdown()


async def test_sqlite_with_jobify() -> None:
    app = Jobify(
        storage=SQLiteStorage(":memory:"),
        cron_factory=create_cron_factory(),
    )

    @app.task
    async def f1(name: str) -> str:
        return name

    @app.task(durable=False)
    async def f2() -> str:
        return "test"

    async with app:
        job1 = await f1.schedule("biba_delay").delay(0.05)
        job2 = await f2.schedule().delay(-1)
        start_date = datetime.now(tz=app.configs.tz) + timedelta(
            milliseconds=50,
        )
        cron = Cron("* * * * *", max_runs=1, start_date=start_date)
        job1_cron = await f1.schedule("biba_cron").cron(
            cron,
            job_id="test_cron",
        )
        raw_msg1 = app.configs.serializer.dumpb(
            app.configs.dumper.dump(
                Message(
                    job_id=job1.id,
                    name=f1.name,
                    arguments={"name": "biba_delay"},
                    trigger=AtArguments(job1.id, job1.exec_at),
                ),
                Message,
            )
        )
        raw_msg2 = app.configs.serializer.dumpb(
            app.configs.dumper.dump(
                Message(
                    job_id=job1_cron.id,
                    name=f1.name,
                    arguments={"name": "biba_cron"},
                    trigger=CronArguments(job1_cron.id, cron, start_date),
                ),
                Message,
            )
        )
        at_scheduled = ScheduledJob(
            job_id=job1.id,
            name=f1.name,
            message=raw_msg1,
            status=JobStatus.SCHEDULED,
            next_run_at=job1.exec_at,
        )
        cron_scheduled = ScheduledJob(
            job_id=job1_cron.id,
            name=f1.name,
            message=raw_msg2,
            status=JobStatus.SCHEDULED,
            next_run_at=job1_cron.exec_at,
        )
        assert await app.configs.storage.get_schedules() == [
            at_scheduled,
            cron_scheduled,
        ]
        await asyncio.wait_for(
            asyncio.gather(job1.wait(), job2.wait(), job1_cron.wait()),
            timeout=1.0,
        )

        assert job1.result() == "biba_delay"
        assert job1_cron.result() == "biba_cron"
        assert job2.result() == "test"
        assert await app.configs.storage.get_schedules() == []


async def test_restore_schedules(
    storage: SQLiteStorage,
    now: datetime,
) -> None:
    async def _f(name: str) -> str:
        return name

    cron_factory_mock = create_cron_factory(init=30, step=0.03)
    app = Jobify(storage=storage, cron_factory=cron_factory_mock)

    f = app.task(_f, name="test_name")
    async with app:
        cron = Cron("* * * * *", max_runs=1)
        job_cron = await f.schedule("biba_cron_restore").cron(
            cron,
            job_id="test_cron",
        )
        exec_at = now + timedelta(seconds=0.05)
        job_at = await f.schedule("biba_at_restore").at(exec_at)

    await storage.startup()
    try:
        expected_scheduled = 2
        assert len(await storage.get_schedules()) == expected_scheduled
    finally:
        await storage.shutdown()

    app2 = Jobify(storage=storage, cron_factory=cron_factory_mock)
    app2.task(_f, name="test_name")

    async with app2:
        job_at_restored: Job[str] | None = app2.find_job(job_at.id)
        job_cron_restored: Job[str] | None = app2.find_job(job_cron.id)
        expected_jobs = 2

        assert job_at_restored is not None
        assert job_cron_restored is not None
        assert len(app2.task._task_tracker.pending_jobs) == expected_jobs

        await asyncio.wait_for(
            asyncio.gather(job_at_restored.wait(), job_cron_restored.wait()),
            timeout=1.0,
        )
        assert job_at_restored.result() == "biba_at_restore"
        assert job_cron_restored.result() == "biba_cron_restore"


async def test_restore_schedules_invalid_jobs(storage: SQLiteStorage) -> None:
    now = datetime.now(tz=UTC)
    serializer = ExtendedJSONSerializer()

    missing_route_job = ScheduledJob(
        job_id="job_missing_route",
        name="removed_func",
        message=serializer.dumpb(
            Message(
                job_id="job_missing_route",
                name="removed_func",
                arguments={},
                trigger=AtArguments("job_missing_route", now),
            )
        ),
        status=JobStatus.SCHEDULED,
        next_run_at=now,
    )
    invalid_payload_job = ScheduledJob(
        job_id="corrupted_data_001",
        name="any_func",
        message=b"invalid { json: [data",
        status=JobStatus.SCHEDULED,
        next_run_at=now,
    )
    invalid_argument_job = ScheduledJob(
        job_id="job_unexpected_arguments",
        name="test",
        message=serializer.dumpb(
            Message(
                job_id="job_unexpected_arguments",
                name="job_unexpected_arguments",
                arguments={"name": "biba_cron"},
                trigger=CronArguments(
                    "job_unexpected_arguments",
                    Cron("* * * * *"),
                    now,
                ),
            )
        ),
        status=JobStatus.SCHEDULED,
        next_run_at=now,
    )

    schedules = [missing_route_job, invalid_payload_job, invalid_argument_job]

    mock_storage = AsyncMock()
    mock_storage.get_schedules.return_value = schedules
    mock_storage.delete_schedule_many = AsyncMock()

    app = Jobify(storage=mock_storage)

    @app.task(name="job_unexpected_arguments")
    def _() -> None:
        pass

    await app._restore_schedules()
    mock_storage.delete_schedule_many.assert_awaited_once_with(
        [s.job_id for s in schedules]
    )

    app1 = Jobify(storage=storage)
    app2 = Jobify(storage=storage)

    @app1.task(name="removed_param")
    def f1(_name: str) -> None: ...

    @app2.task(name="removed_param")
    def _() -> None: ...

    async with app1:
        await f1.schedule("biba").at(now + timedelta(7))

    async with app2:
        pass


async def test_restore_cron_stateful(storage: SQLiteStorage) -> None:
    cron_factory_mock = create_cron_factory(init=10, step=1000)
    app = Jobify(storage=storage, cron_factory=cron_factory_mock)

    @app.task(cron=Cron("*", max_runs=2))
    async def _f() -> str:
        return "test"

    async with app:
        scheduled_job1 = (await app.configs.storage.get_schedules())[0]
        job = app.task._task_tracker.pending_jobs.popitem()[1]
        await asyncio.wait_for(job.wait(), timeout=1.0)
        assert job.result() == "test"

    app2 = Jobify(storage=storage, cron_factory=cron_factory_mock)
    app2.task(_f, cron=Cron("* * * * *", max_runs=2))

    async with app2:
        scheduled_job2 = (await app2.configs.storage.get_schedules())[0]
        job2 = app2.task._task_tracker.pending_jobs.popitem()[1]
        assert job2.id == job.id

    assert scheduled_job1.next_run_at < scheduled_job2.next_run_at


async def test_declarative_cron_updated(storage: SQLiteStorage) -> None:
    now = datetime.now(tz=UTC)
    app1 = Jobify(storage=storage, cron_factory=create_crontab)
    app2 = Jobify(storage=storage, cron_factory=create_crontab)
    name = "test_declarative"

    @app1.task(
        cron=Cron(
            "1 1 1 1 1",
            max_runs=1,
            max_failures=1,
            misfire_policy=MisfirePolicy.ALL,
        ),
        name=name,
    )
    def _() -> None: ...

    cron = Cron(
        "2 2 2 2 2",
        max_runs=2,
        max_failures=2,
        misfire_policy=MisfirePolicy.GRACE(timedelta(days=7)),
    )

    @app2.task(cron=cron, name=name)
    def _() -> None: ...

    async with app1:
        pass

    async with app2:
        job_id = f"{name}__jobify_cron_definition"
        job: Job[None] | None = app2.find_job(job_id)

        routes = tuple(app2.routes)
        cron_options = routes[0].options.get("cron")

        real_cron_parser = create_crontab("2 2 2 2 2")
        next_run_at = real_cron_parser.next_run(now=now)

        scheduled_jobs = await app2.configs.storage.get_schedules()
        scheduled = scheduled_jobs[0]

        deserializer = app2.configs.serializer.loadb
        loader = app2.configs.loader.load
        trigger = cast(
            "CronArguments",
            loader(deserializer(scheduled.message), Message).trigger,
        )
        assert job
        assert job.cron_expression == "2 2 2 2 2"
        assert job.exec_at == next_run_at
        assert len(routes) == 1
        assert len(scheduled_jobs) == 1
        assert cron_options == cron
        assert scheduled == ScheduledJob(
            job_id=job_id,
            name="test_declarative",
            message=app2.configs.serializer.dumpb(
                Message(
                    job_id=job_id,
                    name="test_declarative",
                    arguments={},
                    trigger=CronArguments(job_id, cron, trigger.offset),
                )
            ),
            status=JobStatus.SCHEDULED,
            next_run_at=next_run_at,
        )


async def test_start_pending_crons_parse_error(storage: SQLiteStorage) -> None:
    name = "test_parse_error"
    job_id = f"{name}__jobify_cron_definition"
    app = Jobify(storage=storage)

    await storage.startup()
    await storage.add_schedule(
        ScheduledJob(
            job_id=job_id,
            name=name,
            message=b"invalid-json",
            status=JobStatus.SCHEDULED,
            next_run_at=datetime.now(tz=UTC),
        )
    )
    await storage.shutdown()

    @app.task(cron="* * * * *", name=name)
    def _() -> None:
        pass

    async with app:
        job: Job[None] | None = app.find_job(job_id)
        assert job is not None


async def test_start_pending_crons_non_cron_trigger(
    storage: SQLiteStorage,
) -> None:
    now = datetime.now(tz=UTC)
    name = "test_non_cron"
    job_id = f"{name}__jobify_cron_definition"
    app = Jobify(storage=storage)

    raw_msg = app.configs.serializer.dumpb(
        app.configs.dumper.dump(
            Message(
                job_id=job_id,
                name=name,
                arguments={},
                trigger=AtArguments(at=now, job_id=job_id),
            ),
            Message,
        )
    )
    await storage.startup()
    await storage.add_schedule(
        ScheduledJob(
            job_id=job_id,
            name=name,
            message=raw_msg,
            status=JobStatus.SCHEDULED,
            next_run_at=now,
        )
    )
    await storage.shutdown()

    @app.task(cron="1 1 1 1 1", name=name)
    def _() -> None:
        pass

    async with app:
        job: Job[None] | None = app.find_job(job_id)

        assert job is not None
        assert len(app.task._task_tracker.pending_jobs) == 1
        assert len(await app.configs.storage.get_schedules()) == 1


async def test_remove_cron_declarative(
    storage: SQLiteStorage,
    amock: AsyncMock,
) -> None:
    app = Jobify(storage=storage)
    app.task(amock, cron="* * * * *")
    async with app:
        assert (
            len(await app.configs.storage.get_schedules())
            == len(app.get_active_jobs())
            == 1
        )

    app2 = Jobify(storage=storage)
    async with app2:
        assert (
            len(await app.configs.storage.get_schedules())
            == len(app.get_active_jobs())
            == 0
        )


async def test_restore_push(storage: SQLiteStorage) -> None:
    app = Jobify(storage=storage)

    job_id = "test_push_id"
    name = "test_name_push"

    raw_msg = app.configs.serializer.dumpb(
        app.configs.dumper.dump(
            Message(
                job_id=job_id,
                name=name,
                arguments={"name": "biba"},
                trigger=PushArguments(job_id=job_id),
            ),
            Message,
        )
    )
    await storage.startup()
    await storage.add_schedule(
        ScheduledJob(
            job_id=job_id,
            name=name,
            message=raw_msg,
            status=JobStatus.SCHEDULED,
            next_run_at=datetime.now(tz=UTC),
        )
    )
    await storage.shutdown()

    mock = Mock()

    @app.task(name=name)
    def _(name: str) -> None:
        mock(name)

    async with app:
        await app.wait_all()

    mock.assert_called_once_with("biba")


async def test_restore_variadic_and_positional_only_jobs(
    storage: SQLiteStorage,
    now: datetime,
) -> None:
    results: list[tuple[Any, ...]] = []

    async def pos_only(
        first: int,
        /,
        second: str = "default",
        *,
        flag: bool = False,
    ) -> None:
        results.append((first, second, flag))

    async def variadic(
        head: int,
        *args: str,
        opt: str = "x",
        **kwargs: int,
    ) -> None:
        results.append((head, args, opt, kwargs))

    app1 = Jobify(storage=storage)
    pos_only1 = app1.task(pos_only, name="pos_only_task")
    variadic1 = app1.task(variadic, name="variadic_task")

    async with app1:
        await pos_only1.schedule(1, "val", flag=True).at(
            now + timedelta(milliseconds=250)
        )
        await variadic1.schedule(2, "a", "b", extra=9).at(
            now + timedelta(milliseconds=280)
        )

    assert results == []

    app2 = Jobify(storage=storage)
    app2.task(pos_only, name="pos_only_task")
    app2.task(variadic, name="variadic_task")

    async with app2:
        await asyncio.wait_for(app2.wait_all(), timeout=2.0)

    expected_results = [
        (1, "val", True),
        (2, ("a", "b"), "x", {"extra": 9}),
    ]
    assert results == expected_results


async def test_sqlite_execute_with_raise() -> None:
    storage = SQLiteStorage(":memory:")
    await storage.startup()
    with pytest.raises(TypeError):
        await storage._execute(Mock(side_effect=TypeError))
    await storage.shutdown()


async def test_shutdown_with_running_and_finishing_persisted_jobs() -> None:
    app = Jobify(storage=SQLiteStorage(":memory:"))
    started = asyncio.Event()

    @app.task
    async def slow_job() -> None:
        started.set()
        await asyncio.sleep(10)

    @app.task
    async def fast_job() -> None:
        await asyncio.sleep(0)

    async with app:
        await slow_job.push()
        await fast_job.push()
        await asyncio.wait_for(started.wait(), timeout=1.0)

    assert app.get_active_jobs() == []


async def test_sqlite_worker_handles_cancelled_futures() -> None:
    storage = SQLiteStorage(":memory:")
    await storage.startup()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    def blocking_ok() -> str:
        loop.call_soon_threadsafe(started.set)
        release.wait()
        return "ok"

    def blocking_fail() -> None:
        loop.call_soon_threadsafe(started.set)
        release.wait()
        msg = "boom"
        raise RuntimeError(msg)

    skipped_cb = Mock()
    try:
        t1 = asyncio.create_task(storage._execute(blocking_ok))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        t2 = asyncio.create_task(storage._execute(skipped_cb))
        await asyncio.sleep(0)
        assert not storage._queue.empty()
        t1.cancel()
        t2.cancel()
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t1, t2, return_exceptions=True)

        assert await storage.get_schedules() == []
        skipped_cb.assert_not_called()

        started.clear()
        release.clear()
        t3 = asyncio.create_task(storage._execute(blocking_fail))
        await asyncio.wait_for(started.wait(), timeout=1.0)
        t3.cancel()
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(t3, return_exceptions=True)

        assert await storage.get_schedules() == []
    finally:
        await storage.shutdown()
