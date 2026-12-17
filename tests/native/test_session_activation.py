"""Native worker park/reacquire consumes Foundation's task-local write fence."""
import asyncio
from types import SimpleNamespace

import pytest
from amplifier_foundation.session.activation import ActivationGate
from amplifier_foundation.session.shared_state import SharedSessionStore, file_stamp

from amplifier_acp.native.runtime_worker import Worker
from amplifier_acp.native.session_files import sessions_dir


async def test_worker_park_reacquires_without_authorizing_old_callback(tmp_path, monkeypatch):
    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = SimpleNamespace(session_id='parked-native', queued_inputs=0,
                                     inbox=asyncio.Queue(), generation=None)
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    first_handle = worker.shared_handle
    worker.activation_gate = ActivationGate()
    first = worker.activation = worker.activation_gate.activate()
    native = sessions_dir(worker.workspace) / worker.runtime.session_id / 'transcript.jsonl'
    native.parent.mkdir(parents=True)
    before = b'{"role":"user","content":"kept native conversation"}\n'
    native.write_bytes(before)
    checkpoints = []

    async def checkpoint(status):
        worker.activation_gate.check_current()
        worker.shared_handle.check()
        checkpoints.append(status)

    worker.session = SimpleNamespace(coordinator=SimpleNamespace(
        get=lambda key: None,
        get_capability=lambda key: checkpoint if key == 'live.checkpoint' else None))
    ready, resume = asyncio.Event(), asyncio.Event()

    async def old_callback():
        ready.set()
        await resume.wait()
        assert worker.activation_gate.current() is first
        with pytest.raises(RuntimeError, match='released or superseded'):
            worker.activation_gate.check_current()

    stale = asyncio.create_task(old_callback())
    monkeypatch.setattr('amplifier_acp.native.runtime_worker.publish', lambda data: None)
    try:
        await ready.wait()
        await worker.park(activation=first)
        assert worker.parked and not first_handle.active and worker.shared_handle is None
        await worker.acquire_for_mutation()
        assert not worker.parked and worker.shared_handle.active
        assert worker.activation is not first
        worker.activation_gate.check_current()
        resume.set()
        await stale
        assert checkpoints == ['completed']
        assert native.read_bytes() == before
        assert worker.runtime.session_id == 'parked-native'
    finally:
        stale.cancel()
        await asyncio.gather(stale, return_exceptions=True)
        if worker.ownership.registration:
            await worker.ownership.registration.close()
        if worker.shared_handle:
            worker.shared_handle.release()


async def test_start_execution_waits_for_session_ready_before_allowing_park_or_commands(tmp_path, monkeypatch):
    from amplifier_module_loop_live.runtime import Runtime

    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = Runtime(session_id='startup-activation')
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    first = worker.activation = worker.activation_gate.activate()

    loop = SimpleNamespace(running=False, pending=[], _active_jobs=lambda: [])
    entered_mount = asyncio.Event()
    allow_ready = asyncio.Event()
    bound_inside_execute = []
    published = []

    async def fake_execute(_prompt):
        # Mirrors real loop-live _execute_live: activation check and running=True
        # happen BEFORE awaited startup work (_mount_live_tools / session.ready).
        token = worker.activation_gate.bind(worker.activation_gate.current())
        worker.activation_gate.reset(token)
        bound_inside_execute.append(worker.activation_gate.current())
        loop.running = True
        entered_mount.set()
        await allow_ready.wait()
        await worker.runtime.emit('session.ready')
        await asyncio.Future()

    worker.session = SimpleNamespace(
        session_id='startup-activation',
        execute=fake_execute,
        coordinator=SimpleNamespace(
            get=lambda key: loop if key == 'orchestrator' else None,
            get_capability=lambda key: None,
        ),
    )
    monkeypatch.setattr('amplifier_acp.native.runtime_worker.publish', published.append)
    start_task = asyncio.create_task(worker.start_execution())
    try:
        await entered_mount.wait()
        assert loop.running is True
        assert not start_task.done()
        # Even after loop.running becomes True, park() must refuse until session.ready fires.
        await worker.park(activation=first)
        assert not worker.parked and worker.shared_handle is not None
        # Mutation commands arriving before session.ready must also be rejected, not admitted.
        await worker.command({'op': 'control', 'id': 'early-ctrl', 'operation': 'mode.list'})
        assert published[-1]['id'] == 'early-ctrl' and 'not ready' in published[-1]['error']
        allow_ready.set()
        await start_task
        assert bound_inside_execute == [first]
        assert worker.execution is not None and not worker.execution.done()
        # Once session.ready has fired, parking works normally.
        await worker.park(activation=first)
        assert worker.parked and worker.shared_handle is None
    finally:
        if worker.execution and not worker.execution.done():
            worker.execution.cancel()
            await asyncio.gather(worker.execution, return_exceptions=True)
        if not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        if worker.shared_handle:
            worker.shared_handle.release()


async def test_start_execution_cancellation_cancels_and_joins_execution(tmp_path):
    from amplifier_module_loop_live.runtime import Runtime

    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = Runtime(session_id='startup-cancel')
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()

    entered = asyncio.Event()
    cancelled = []

    async def blocked_execute(_prompt):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    worker.session = SimpleNamespace(execute=blocked_execute)
    start_task = asyncio.create_task(worker.start_execution())
    try:
        await entered.wait()
        execution = worker.execution
        assert execution is not None and not execution.done()
        start_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start_task
        # Assert before any fixture teardown: execution was cancelled and joined.
        assert execution.done() and cancelled == [True]
        assert worker.execution is None and not worker.execution_starting
    finally:
        if worker.shared_handle:
            worker.shared_handle.release()


@pytest.mark.parametrize('mode,match', [
    ('raise', 'boom during startup'),
    ('return', 'ended before worker readiness'),
    ('cancel', 'cancelled before worker readiness'),
])
async def test_start_execution_surfaces_early_execution_termination(tmp_path, mode, match):
    from amplifier_module_loop_live.runtime import Runtime

    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = Runtime(session_id=f'startup-{mode}')
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()

    async def early_execute(_prompt):
        if mode == 'raise':
            raise RuntimeError('boom during startup')
        if mode == 'cancel':
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        return None

    worker.session = SimpleNamespace(execute=early_execute)
    try:
        with pytest.raises(RuntimeError, match=match):
            await worker.start_execution()
        assert worker.execution is None and not worker.execution_starting
    finally:
        if worker.shared_handle:
            worker.shared_handle.release()


async def test_control_command_park_does_not_release_superseded_activation(tmp_path, monkeypatch):
    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = SimpleNamespace(session_id='superseded-park', queued_inputs=0,
                                     inbox=asyncio.Queue(), generation=None)
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    first = worker.activation = worker.activation_gate.activate()
    loop = SimpleNamespace(running=True, pending=[], _active_jobs=lambda: [])
    worker.session = SimpleNamespace(
        session_id='superseded-park',
        coordinator=SimpleNamespace(
            get=lambda key: loop if key == 'orchestrator' else None,
            get_capability=lambda key: None,
        ),
    )
    published = []
    monkeypatch.setattr('amplifier_acp.native.runtime_worker.publish', published.append)
    monkeypatch.setattr('amplifier_acp.native.history_revision.guard_context_clear', lambda *a, **kw: None)

    park_started = asyncio.Event()
    allow_park = asyncio.Event()
    real_park = worker.park

    async def delayed_park(*, activation=None):
        park_started.set()
        await allow_park.wait()
        await real_park(activation=activation)

    async def fake_serial(data):
        published.append({'op': 'reply', 'id': data['id'], 'result': {'ok': True}})

    monkeypatch.setattr(worker, 'park', delayed_park)
    monkeypatch.setattr(worker, '_command_serial', fake_serial)
    try:
        cmd_task = asyncio.create_task(worker.command({'op': 'control', 'id': 'ctrl-1', 'operation': 'mode.list'}))
        await park_started.wait()
        # Simulate another command superseding Activation(1) with Activation(2)
        # before the delayed post-control park runs.
        worker.activation_gate.release(first)
        second = worker.activation = worker.activation_gate.activate()
        allow_park.set()
        await cmd_task
        # Delayed park must no-op cleanly: Activation(2) stays active and no duplicate reply is emitted.
        assert not worker.parked
        assert worker.activation is second
        worker.activation_gate.check(second)
        replies = [row for row in published if row.get('op') == 'reply' and row.get('id') == 'ctrl-1']
        assert len(replies) == 1 and replies[0]['result'] == {'ok': True}
    finally:
        if worker.shared_handle:
            worker.shared_handle.release()


async def test_control_command_bundle_switch_reactivation_still_parks(tmp_path, monkeypatch):
    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = SimpleNamespace(session_id='bundle-switch-park', queued_inputs=0,
                                     inbox=asyncio.Queue(), generation=None)
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    first = worker.activation = worker.activation_gate.activate()
    loop = SimpleNamespace(running=True, pending=[], _active_jobs=lambda: [])
    worker.session = SimpleNamespace(
        session_id='bundle-switch-park',
        coordinator=SimpleNamespace(
            get=lambda key: loop if key == 'orchestrator' else None,
            get_capability=lambda key: None,
        ),
    )
    published = []
    monkeypatch.setattr('amplifier_acp.native.runtime_worker.publish', published.append)
    monkeypatch.setattr('amplifier_acp.native.history_revision.guard_context_clear', lambda *a, **kw: None)

    async def fake_bundle_switch(data):
        # Emulate bundle.switch calling Worker.start() and rotating activation inside command_lock.
        worker.activation_gate.release(first)
        worker.activation = worker.activation_gate.activate()
        published.append({'op': 'reply', 'id': data['id'], 'result': {'switched': True}})

    monkeypatch.setattr(worker, '_command_serial', fake_bundle_switch)
    try:
        await worker.command({'op': 'control', 'id': 'ctrl-switch', 'operation': 'bundle.switch'})
        assert worker.parked and worker.shared_handle is None
        assert any(row.get('type') == 'runtime.parked' for row in published)
        replies = [row for row in published if row.get('op') == 'reply' and row.get('id') == 'ctrl-switch']
        assert len(replies) == 1 and replies[0]['result'] == {'switched': True}
    finally:
        if worker.shared_handle:
            worker.shared_handle.release()


async def test_control_command_park_failure_does_not_emit_duplicate_reply(tmp_path, monkeypatch):
    worker = Worker()
    worker.workspace, worker.home = tmp_path / 'workspace', tmp_path / 'app'
    worker.workspace.mkdir()
    worker.home.mkdir()
    worker.runtime = SimpleNamespace(session_id='park-failure-reply', queued_inputs=0,
                                     inbox=asyncio.Queue(), generation=None)
    worker.shared_store = SharedSessionStore(worker.workspace, worker.runtime.session_id,
                                             root=tmp_path / 'shared')
    worker.shared_store_stamp = file_stamp
    worker.shared_handle = worker.shared_store.acquire(app='amplifier-acp', fixture=True)
    worker.activation_gate = ActivationGate()
    worker.activation = worker.activation_gate.activate()
    loop = SimpleNamespace(running=True, pending=[], _active_jobs=lambda: [])

    async def failing_checkpoint(_status):
        raise OSError('disk full during park checkpoint')

    worker.session = SimpleNamespace(
        session_id='park-failure-reply',
        coordinator=SimpleNamespace(
            get=lambda key: loop if key == 'orchestrator' else None,
            get_capability=lambda key: failing_checkpoint if key == 'live.checkpoint' else None,
        ),
    )
    published = []
    monkeypatch.setattr('amplifier_acp.native.runtime_worker.publish', published.append)
    monkeypatch.setattr('amplifier_acp.native.history_revision.guard_context_clear', lambda *a, **kw: None)

    async def fake_serial(data):
        published.append({'op': 'reply', 'id': data['id'], 'result': {'ok': True}})

    monkeypatch.setattr(worker, '_command_serial', fake_serial)
    try:
        await worker.command({'op': 'control', 'id': 'ctrl-fail-park', 'operation': 'mode.list'})
        replies = [row for row in published if row.get('op') == 'reply' and row.get('id') == 'ctrl-fail-park']
        assert len(replies) == 1 and replies[0]['result'] == {'ok': True}
        assert any(row.get('type') == 'persistence.failed' and row.get('error_type') == 'OSError' for row in published)
    finally:
        if worker.shared_handle:
            worker.shared_handle.release()
