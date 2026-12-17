"""Test-only bootstrap. Validate the boundary before any mutation or pane import."""
import os
from pathlib import Path
import sys
import types

def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'test'))
    from scratch_harness import configure, validate_target
    root, fake_home, port = sys.argv[1:]
    root, fake_home, port = validate_target(root, fake_home, int(port))
    configure(root, fake_home, port)
    ccupdate = types.ModuleType('ccupdate')
    ccupdate.start_background = lambda: None
    sys.modules['ccupdate'] = ccupdate
    # quota reloads provider bridges; apply all overrides after importing it.
    from panes import openai_bridge, gemini_bridge, quota
    fake = os.environ.get('WB_SCRATCH_FAKE_CLAUDE')
    fake_codex = os.environ.get('WB_SCRATCH_FAKE_CODEX')
    fake_agy = os.environ.get('WB_SCRATCH_FAKE_AGY')
    if fake:
        # The scripted CLI is a stream-json peer, not a TUI the headed shim could drive; headed has been the default
        # since 25-10 and wrapped it, so no turn ever reached it (as fixture_probe.py does).
        os.environ['WB_HEADED'] = '0'

    def fixtures():
        """Applied now, and again after every hot reload: re-executing a pane
        module (workbench/autoreload.py) puts its real functions back."""
        if not (fake_codex and os.environ.get('WB_SCRATCH_CODEX_MODELS') == '1'):
            # opt-in: the fake app-server answers model/list (probe_model_after_resume.py)
            openai_bridge.model_catalogue = lambda: []
        openai_bridge.usage = lambda *a, **kw: {}
        gemini_bridge.model_catalogue = lambda: []
        if fake:
            # A scripted stream-json peer stands in for `claude` (keeper restart
            # probe). The audit hook still requires it to be fixture Python.
            from panes import agent
            from panes._agent import registry as _reg
            from panes import providers
            want_prov = os.environ.get('WB_SCRATCH_DEFAULT_PROVIDER', '').strip()
            if not fake_agy and (not want_prov or providers.get_adapter(want_prov).caps.supports_direct_ensure):
                # Scratch servers wired only to a scripted fake Claude CLI expect brand-new panes to use it.
                agent._default_provider = lambda: 'anthropic'
                _reg._default_provider = lambda: 'anthropic'
            agent.find_cli = lambda: sys.executable
            # ...and is a CLI to the one-per-session-id guard (test_death_record.py)
            agent._CLI_NAMES = set(agent._CLI_NAMES) | {Path(sys.executable).name.lower()}
            real_argv = agent.Session.argv
            if not getattr(real_argv, 'scratch_fake', False):
                def argv(s, resume=False, fork=False):
                    flags = real_argv(s, resume=resume, fork=fork)[1:]
                    from panes import askwall
                    if askwall.walled(s.key):                     # the scripted CLI of an ask runs inside the real wall, as the real one does
                        return askwall.direct(s.key, [sys.executable, fake], flags)
                    return [sys.executable, fake, *flags]
                argv.scratch_fake = True
                agent.Session.argv = argv
        if fake_codex:
            # A scripted app-server stands in for `codex` (keeper restart probe).
            openai_bridge.find_cli = lambda: sys.executable
            openai_bridge.app_server_argv = lambda: [sys.executable, fake_codex]
        if fake_agy:
            # A scripted stream-json peer stands in for `agy`; its own flags ride along.
            from panes import gemini_session
            gemini_bridge.find_cli = lambda: sys.executable
            real_agy = gemini_session.Session.argv
            if not getattr(real_agy, 'scratch_fake', False):
                def agy_argv(s, resume=False, fork=False):
                    return [sys.executable, fake_agy, *real_agy(s, resume=resume, fork=fork)[1:]]
                agy_argv.scratch_fake = True
                gemini_session.Session.argv = agy_argv
        if os.environ.get('WB_SCRATCH_FAKE_ASK') == '1':
            # The radar's ask-a-line answers in 1.5 s with a canned reply, no model (probe_item_scroll.py, probe_radar.py).
            import threading
            from panes import radar_ask

            secs = float(os.environ.get('WB_SCRATCH_FAKE_ASK_SECS') or 1.5)          # probe_ask_queue.py holds an answer open longer

            def fake_ask(tid):
                def answer():
                    radar_ask._append({'op': 'a', 'tid': tid, 'sec': secs, 'usd': 0,
                        'text': 'They did it to **save memory**: see https://e.example/x\n- one\n- two\n**Gist:** a canned probe answer.'})
                    radar_ask.drain(tid)                                                # as run() does: the next queued message goes out
                threading.Timer(secs, answer).start()
            radar_ask.spawn = fake_ask
            # Try (panes/radar_adopt.py): a canned estimate, a fixed front pane, and a worker that "starts" in 1 s.
            sys.path.insert(0, str(root / 'tools' / 'radar'))
            import adopt
            from panes import radar_adopt
            adopt.front_pane = lambda client=None: 'wb-fakefront'
            radar_adopt._live = lambda: {'wb-fakefront': {'key': 'wb-fakefront', 'name': 'find something cool'},
                                          'wb-fakeworker': {'key': 'wb-fakeworker', 'name': 'try: probe', 'running': True}}
            radar_adopt._eta = lambda brief, kind: 'about 25 min, ~€0.05 (Opus 5.5, probe canned)'

            def fake_run_start(url, title, brief, name, kind, parent, sysid, parked_id):
                threading.Timer(1.0, lambda: adopt.record('trying', url, title=title, worker='wb-fakeworker',
                    wurl='/?child=wb-fakeworker', parent=parent, system=sysid, model='opus-5-5',
                    eta='est 25 min (p80 40 min), ~€0.05 (probe canned)')).start()
            radar_adopt._run_start = fake_run_start
            adopt.stop_worker = lambda url: (adopt.record('stopped', url) and False) or (True, 'stopped try: probe')
        if os.environ.get('WB_SCRATCH_OFFLINE_PROVIDERS') == '1':
            # Local-provider probes must not launch signed-in cloud CLIs for a picker.
            from panes import agent
            agent.find_cli = lambda: None
            openai_bridge.find_cli = lambda: None
            gemini_bridge.find_cli = lambda: None
            quota._claude_bin = lambda: None
        if os.environ.get('WB_SCRATCH_NO_MATE') == '1':
            # Opt-in for scratch tests of non-mate flows (prelimit, idle release) with scripted fake CLIs:
            # isolate direct delegation stop wakes from the scripted worker loop (as test_delegation.py patches mate).
            from panes import mate
            mate.take = lambda *a, **kw: False
            mate.reads_stop = lambda *a, **kw: False
    fixtures()
    if os.environ.get('WB_SCRATCH_HEADLESS_IS_HIM') == '1':
        # Test-only: a probe's headless browser stands in for the owner's Chrome. Its cgroup and flags would say agent; the executable and environment checks stay on.
        import re as _re
        from panes import human
        human.AGENT_CGROUPS, human.AUTOMATION = (), _re.compile(r"(?!)")
        human.DESKTOP_CGROUPS = _re.compile(r"")     # his Chrome runs in his desktop session; this one would be flagged as not (signoff "NOT FROM HIS DESKTOP SESSION")
        # And a probe's client stands in for a process under its pane: it cannot be a child of the fake CLI. test_unfinished proves the real ancestry on real sockets.
        human.pane_behind = lambda pid: human._process(pid).get('env', {}).get('WB_AGENT_KEY', '')
    if os.environ.get('WB_SCRATCH_FAR_DOOR') == '1':
        # Test-only: this machine's other address stands in for a phone's (far_door.py), which no probe can come from for real.
        from panes import human
        human._own_addresses = set
    if os.environ.get('WB_SCRATCH_OUTBOX') == '1':
        # Opt-in: only server.py runs the completion outbox loop (panes/agent.py),
        # and this file is __main__ here. Wake tests need it (test_shell_wake.py).
        from panes import completion_outbox
        completion_outbox.start()
    if os.environ.get('WB_SCRATCH_CHILDREN') == '1':
        # Opt-in, same reason: the child monitor that mails a delegated
        # worker's report to its parent.
        import threading
        from panes import agent
        threading.Thread(target=agent._watch_children, daemon=True).start()
    if os.environ.get('WB_SCRATCH_BOX_AFTER'):
        # Opt-in for probe_agentbox_pressure.py "moved": agents start in the server's box, as they did before scopes, and
        # scopes come on when this file appears, so the sweep has hosts to move.
        import threading
        import time

        def _box_after(flag=Path(os.environ['WB_SCRATCH_BOX_AFTER'])):
            while not flag.exists():
                time.sleep(.2)
            os.environ['WB_AGENTBOX'] = '1'
        threading.Thread(target=_box_after, daemon=True).start()
    if os.environ.get('WB_SCRATCH_PRELIMIT'):
        # Opt-in, same reason: the pre-limit loop (panes/_agent/prelimit.py), every second, with the meters the
        # test writes to this JSON file in place of the usage endpoint (test_prelimit_scratch.py).
        import json
        import threading
        import time
        meters = Path(os.environ['WB_SCRATCH_PRELIMIT'])

        def prelimit_loop():
            from panes._agent import prelimit
            while True:
                time.sleep(1)
                try:
                    prelimit._owner = lambda: True
                    prelimit.tick(None, json.loads(meters.read_text(encoding='utf-8')) if meters.exists() else [])
                except Exception as e:
                    print('prelimit tick failed:', repr(e), flush=True)
        threading.Thread(target=prelimit_loop, daemon=True).start()
    import server
    server.RELOAD_HOOKS.append(fixtures)
    if os.environ.get('WB_SCRATCH_FAKE_ASK') == '1':
        # Probe hook: put a line into the "parked: tap to start" state without the worth gate.
        def scratch_park(q, body):
            import adopt
            adopt.record('parked', body['url'], title='probe parked', pid='p-probe0', parent='wb-fakefront', auto=True, system='local-qwen')
            return {'ok': True}
        server.ROUTES['/api/scratch/adopt-park'] = scratch_park
    server.ROUTES['/api/scratch-identity'] = lambda q: {
        'token': os.environ.get('WB_SCRATCH_TOKEN', ''), 'pid': os.getpid()}
    if os.environ.get('WB_SCRATCH_SEED_ROUTES'):
        # Opt-in: a test copy's canned data on the server, so a real browser sees it with nothing mocked in the page (test/seed_agent_node.py). After every pane load, which puts the real routes back.
        import runpy
        install = runpy.run_path(os.environ['WB_SCRATCH_SEED_ROUTES'])['install']
        load_panes = server.load_panes

        def seeded():
            load_panes()
            install(server)
        server.load_panes = seeded
    global PORT
    PORT = int(port)   # panes read their own server's port from __main__ (annotate._port): without it a scratch wake's delegate.py would go to 8380
    sys.argv = [str(root / 'workbench/server.py'), '--port', str(port)]
    if os.environ.get('WB_SCRATCH_REMOTE') == '1':
        # The 8390 door on loopback: the shared secret (WORKBENCH_REMOTE_TOKEN) demanded on every request, as for the phone and laptop.
        sys.argv += ['--remote', '--host', '127.0.0.1']
        if os.environ.get('WB_SCRATCH_REMOTE_AGENT') == '1':
            sys.argv += ['--remote-agent']     # as the live door runs (SETUP.md): the agent pane on
    server.main()


if __name__ == '__main__':
    main()
