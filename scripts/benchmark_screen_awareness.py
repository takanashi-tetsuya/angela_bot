"""Replay a screen-aware desktop on accelerated asyncio time with synthetic, local inputs.

Run with `.venv/bin/python -m scripts.benchmark_screen_awareness`. Counts cover the
production capture loop, runtime and stores. CPU/RSS include Python and the harness;
there is no real compositor, neural inference, GPU rendering or audio hardware.
"""
import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import random
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import numpy as np

from services.autonomy.behavior import BEHAVIORS
from services.autonomy.runtime import DesktopAutonomy, OWNER
from services.core.desktop_voice import DesktopVoice
from services.core.event_bus import EventBus
from services.perception.attention import SKILLS
from services.perception.vision import SensitiveScene
from services.perception.world import Detection
from services.voice import desktop_audio

CANARY = 'SYNTHETIC-PRIVATE-CONTENT-15c406a'
START = datetime(2026, 11, 23, 0, tzinfo=timezone.utc).timestamp()
SCOPE = {'source': 'monitor', 'region': [0., 0., 1., 1.], 'excluded_apps': []}


class ReplayLoop(asyncio.SelectorEventLoop):
    """Only this isolated process advances asyncio deadlines in simulated seconds."""
    elapsed = 0

    def time(self):
        return self.elapsed


class SceneSource:
    """A repeatable hourly shift. Unchanged frames reuse one RGB array."""
    def __init__(self, loop, counts):
        self.loop, self.counts = loop, counts
        self.images = {}

    def phase(self):
        sec = self.loop.elapsed % 3600
        for end, phase in ((240,'chart'), (900,'chart_moved'), (1000,'sensitive'),
                           (1015,'failure'), (1440,'editor'), (1530,'edit_one'),
                           (2997,'edit_two'), (3600,'image')):
            if sec < end:
                return phase

    def image(self):
        phase = self.phase()
        if phase not in self.images:
            base = {'chart':38, 'chart_moved':56, 'sensitive':92, 'failure':112,
                    'editor':140, 'edit_one':140, 'edit_two':140, 'image':175}[phase]
            image = np.full((90,160,3), base, dtype=np.uint8)
            left = 45 if phase == 'chart_moved' else 42
            image[38:79,left:120,1] = 231  # model double can measure the box in any crop
            if phase.startswith('chart'):
                image[9:35,9:34,1] = 203  # a competing, less salient document
            if phase.startswith('edit') and phase != 'editor':
                image[55:68,65:85,2] = 225 if phase == 'edit_one' else 35
            image.view(np.uint8).reshape(-1)[:len(CANARY)] = np.frombuffer(CANARY.encode(),np.uint8)
            self.images[phase] = image
        return self.images[phase]

    def portal(self, *, on_revoke):
        source = self

        class Portal:
            display = 'BENCH-1'

            async def open(self, *, source, region, excluded_apps):
                self.region, self.state = region, 'active'

            async def frame(self):
                source.counts['frames'] += 1
                return source.image()

            async def close(self):
                self.state = 'off'
                source.counts['portal_closes'] += 1

        return Portal()

    def model(self):
        source = self

        class Vision:
            installed = True

            async def detect(self, pixels, *, privacy_context):
                counts, mode = source.counts, source.phase()
                counts['visual_calls'] += 1
                if 1800 <= source.loop.elapsed % 3600 < 2900:
                    counts['static_reinferences'] += 1
                if mode == 'failure':
                    counts['visual_failures'] += 1
                    raise RuntimeError(CANARY)
                if mode == 'sensitive':
                    counts['sensitive_detections'] += 1
                    raise SensitiveScene(CANARY)
                height, width = pixels.shape[:2]
                kind = 'chart' if mode.startswith('chart') else 'image' if mode == 'image' else 'code_editor'
                results = []
                for channel, category, confidence in [(231,kind,.94), (203,'document',.77)]:
                    y, x = np.nonzero(pixels[:,:,1] == channel)
                    if len(x):
                        bounds = (float(x.min())/width,float(y.min())/height,
                                  (float(x.max())+1)/width,(float(y.max())+1)/height)
                        results.append(Detection(category,bounds,confidence))
                return results

            async def close(self):
                source.counts['model_closes'] += 1

        return Vision()


class OutputProbe(logging.Handler):
    def __init__(self, counts):
        super().__init__()
        self.counts = counts
        self.pending = {}
        self.actions = Counter()
        self.statuses = Counter()
        self.current_chain = None
        self.prior_action = None
        self.grant_started = None
        self.first_attention_delay = []

    def emit(self, record):
        if CANARY in self.format(record):
            self.counts['private_log_hits'] += 1

    async def receive(self, event):
        kind, data = event['type'], event['payload']
        if CANARY in json.dumps(data):
            self.counts['private_event_hits'] += 1
        if kind == 'autonomy.perception.status':
            self.statuses[data['state']] += 1
            if data['state'] == 'requesting':
                self.grant_started = self.loop.elapsed
        elif kind == 'autonomy.cancel':
            self.pending.pop(data['id'], None)
            self.counts['cancelled_actions'] += 1
        elif kind in {'autonomy.perform','autonomy.skill'}:
            name = data.get('action') or data['skill']
            if kind == 'autonomy.perform':
                self.actions[name] += 1
                self.counts['adjacent_repeat'] += int(self.prior_action == name)
                self.prior_action = name
            else:
                target = self.runtime.exploration.target
                if name == 'observe':
                    self.current_chain = target
                    world = self.runtime.exploration.world
                    if self.grant_started is not None:
                        self.first_attention_delay.append(self.loop.elapsed - self.grant_started)
                        self.counts['first_attention_chart'] += int(world.objects[target].kind == 'chart')
                        self.grant_started = None
                elif self.current_chain != target:
                    self.counts['mixed_targets'] += 1
                self.counts['skills_issued'] += 1
            self.pending[data['id']] = (self.loop.elapsed + data['duration'], kind, name)
            await self.runtime.control('autonomy.result', {'id':data['id'], 'status':'started'})
        elif kind == 'voice.error':
            self.counts['voice_errors'] += 1

    async def finish(self):
        for ident, (due, kind, name) in list(self.pending.items()):
            if self.loop.elapsed < due:
                continue
            del self.pending[ident]
            await self.runtime.control('autonomy.result', {'id':ident,'status':'completed'})
            if kind == 'autonomy.skill':
                self.counts['skill_receipts'] += 1
                if name == 'return_to_idle':
                    self.counts['finished_inspections'] += 1


def rss_mib(field='VmRSS'):
    with Path('/proc/self/status').open() as handle:
        return next(int(line.split()[1])/1024 for line in handle if line.startswith(field + ':'))


async def replay(directory, hours):
    loop = asyncio.get_running_loop()
    counts = Counter(dict.fromkeys(('static_reinferences','mixed_targets','sensitive_world_retained',
                                    'revoked_state_retained','private_log_hits','private_event_hits',
                                    'private_sql_writes'),0))
    source, probe = SceneSource(loop,counts), OutputProbe(counts)
    bus = EventBus()

    async def no_chat(*args):
        raise AssertionError('Autonomy unexpectedly initiated chat')

    async def cognition(_request):
        counts['cognition_failures'] += 1
        raise OSError(CANARY)

    async def synth(*args, **kwargs):
        counts['tts_failures'] += 1
        raise OSError(CANARY)

    async def dnd():
        return False

    connect = sqlite3.connect

    def audit_sql(statement):
        if CANARY in statement:
            counts['private_sql_writes'] += 1

    def audited_connect(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(audit_sql)
        return connection

    voice = DesktopVoice(bus,no_chat,no_chat)
    dbpath = directory / 'state.sqlite'
    runtime = DesktopAutonomy(dbpath, bus, voice, clock=lambda:START+loop.elapsed,
                              rng=random.Random(109), provider=cognition, dnd=dnd)
    runtime.screen.provider_factory, runtime.screen.vision_factory = source.portal, source.model
    probe.runtime, probe.loop = runtime, loop
    bus.subscribe(probe.receive)
    bus.subscribe(runtime.observe)
    snapshots = []
    rootlog = logging.getLogger()
    services_log = logging.getLogger('services')
    old_level = services_log.level
    services_log.setLevel(logging.DEBUG)
    rootlog.addHandler(probe)
    baseline = rss_mib()
    wall, cpu = time.perf_counter(), time.process_time()
    try:
        with (patch.object(desktop_audio, 'synthesis_backend', return_value="system"),
              patch.object(desktop_audio, 'synthesize_segment', synth),
              patch.object(sqlite3, 'connect', audited_connect)):
            await voice.handle('voice.configure', {'epoch':1,'enabled':True})
            await runtime.start(BEHAVIORS, background=False)
            await runtime.visual_capabilities(SKILLS)
            await runtime.control('autonomy.configure', dict(runtime.settings, quiet_enabled=False,
                                  speech_interval_minutes=5, daily_llm_budget=4))
            await runtime.control('autonomy.presence', {'busy':False,'audio_allowed':True})
            next_tick = 0
            for sec in range(hours * 3600):
                loop.elapsed = sec
                offset = sec % 3600
                if offset in (0,3000):
                    if offset == 3000 and runtime.exploration.active:
                        counts['revoke_during_skill'] += 1
                    await runtime.control('autonomy.perception.configure',
                                          {**SCOPE, 'operation':'start' if offset == 0 else 'revoke'})
                if offset == 20:
                    await bus.publish('avatar.behavior', activity='idle', attention='user',
                                      emotion='curious' if sec < 3600 else 'relaxed',
                                      intensity=.6, gesture_intensity=0.)
                if offset == 1065:
                    await runtime.user_interaction()
                # Issue real capture/retry timers and finish work scheduled by the previous turn.
                for _ in range(3):
                    await asyncio.sleep(0)
                await probe.finish()
                if runtime.changed.is_set() or sec >= next_tick:
                    runtime.changed.clear()
                    await runtime.tick()
                    if runtime.maintenance is not None:
                        await runtime.maintenance
                    next_tick = sec + runtime.delay()
                world = runtime.exploration.world
                counts['peak_objects'] = max(counts['peak_objects'], len(world.objects))
                if offset == 230:
                    chart = next((o.id for o in world.objects.values() if o.kind == 'chart'), None)
                if offset == 250 and chart and chart in world.objects:
                    counts['retained_chart_id'] += 1
                if 905 <= offset < 1000 and world.objects:
                    counts['sensitive_world_retained'] += 1
                if offset == 1030 and any(o.kind == 'code_editor' for o in world.objects.values()):
                    counts['recoveries_after_vision_error'] += 1
                if offset >= 3000:
                    counts['revoked_seconds'] += 1
                    if world.objects or runtime.screen.portal or runtime.screen.vision or runtime.exploration.active:
                        counts['revoked_state_retained'] += 1
                if offset == 3599:
                    snapshots.append(round(rss_mib(),2))
        await runtime.close()
        await voice.close()
    finally:
        if not runtime.closed:
            await runtime.close()
        rootlog.removeHandler(probe)
        services_log.setLevel(old_level)
    with sqlite3.connect(dbpath) as con:
        oldest, newest, retained = con.execute('SELECT min(at),max(at),count(*) FROM events').fetchone()
        statuses = dict(con.execute('SELECT status,count(*) FROM actions GROUP BY status'))
        charged = con.execute('SELECT coalesce(sum(count),0) FROM calls').fetchone()[0]
        unique_skills = con.execute("SELECT count(*) FROM experience WHERE behavior LIKE 'skill:%'").fetchone()[0]
    files = [p for p in directory.rglob('*') if p.is_file()]
    counts['private_file_hits'] = sum(CANARY.encode() in p.read_bytes() for p in files)
    counts['unexpected_files'] = sum(not p.name.endswith(('.sqlite','.sqlite-wal','.sqlite-shm','.sqlite-journal'))
                                     for p in files)
    counts['files_scanned'] = len(files)
    return {'simulated_hours':hours, 'sample_size_rgb':[160,90], 'counts':dict(counts),
            'behavior_issued':dict(probe.actions), 'behavior_terminal':statuses,
            'screen_statuses':dict(probe.statuses), 'decision_calls_charged':charged,
            'first_attention_delay_s':probe.first_attention_delay,
            'verified_skill_types':unique_skills, 'retained_event_rows':retained,
            'retained_event_span_s':round(newest-oldest), 'wall_s':round(time.perf_counter()-wall,3),
            'state_directory_bytes':sum(p.stat().st_size for p in files),
            'process_cpu_s':round(time.process_time()-cpu,3), 'baseline_rss_mib':round(baseline,2),
            'rss_at_hour_end_mib':snapshots,
            'peak_rss_mib':round(rss_mib('VmHWM'),2)}


def benchmark(hours=8):
    if not 1 <= hours <= 48:
        raise ValueError('Expected 1..48 virtual hours')
    with TemporaryDirectory(prefix='angela-screen-benchmark-') as tmp, asyncio.Runner(loop_factory=ReplayLoop) as runner:
        # Every speech attempt in this failure scenario must reach the injected
        # synthesizer. A prepared desktop clip would instead wait for a real player ACK.
        with patch.dict("os.environ", {"ANGELA_TTS_BACKEND": "system"}):
            return runner.run(replay(Path(tmp), hours))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hours',type=int,default=8, choices=range(1,49), metavar='1..48')
    print(json.dumps(benchmark(parser.parse_args().hours),indent=2))
