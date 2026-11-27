import json
from math import dist
from pathlib import Path
import shutil
import subprocess

import pytest

from services.desktop_bridge import KWinBridge
from services.desktop_bridge.motion import APPROACH_LENGTH, STEP, Rect, Walk

AREA = Rect(0,32,2048,1120)
FRAME = Rect(1774.5,0,350.5,500)


def overflow(frame, area):
    return tuple(max(0,value) for value in (area.x-frame.x, frame.x+frame.w-area.x-area.w,
                                            area.y-frame.y, frame.y+frame.h-area.y-area.h))


@pytest.mark.parametrize('frame', [FRAME, Rect(-76,-4,350,500), Rect(-20,970,350,500), Rect(1770,970,350,500)])
def test_reentry_before_approach_with_strict_monotonic_edges(frame):
    walk = Walk()
    assert not walk.begin(frame, AREA, 100)
    assert walk.begin(frame, AREA, 100, (1000,650))
    started_outside = 0
    for tick in range(400):
        step = walk.advance(frame, AREA, 100+tick*.15)
        if step is None:
            if walk.goal is None:
                break
            continue
        new = Rect(*step,frame.w,frame.h)
        assert 0 < dist(step,(frame.x,frame.y)) <= STEP + 1e-6
        before, after = overflow(frame,AREA), overflow(new,AREA)
        assert all(b <= a for a,b in zip(before,after))
        if any(before):
            started_outside += 1
            assert sum(after) < sum(before)
            if not any(before[:2]):
                assert new.x == frame.x
            if not any(before[2:]):
                assert new.y == frame.y
        frame = new
    assert started_outside >= 2 and walk.outcome == 'completed' and AREA.contains(frame)


def test_no_reentry_for_invisible_oversize_invalid_or_unreachable_requests():
    for frame in (Rect(2048,0,350,500), Rect(-350,0,350,500), Rect(10,20,2100,300), Rect(10,20,500,1400)):
        assert not Walk().begin(frame,AREA,0,(500,500))
    for target in (None, (True,120), (200,0), (float('nan'),100), (2222,300), (), '55'):
        assert not Walk().begin(FRAME,AREA,0,target)
    assert not Walk().begin(FRAME,AREA,0,(500,500),bounds=(10,10,40,40))
    wide = Rect(0,0,APPROACH_LENGTH*2,800)
    assert not Walk().begin(Rect(-20,0,200,200),wide,0,(7000,700))


def test_bridge_issues_special_reentry_only_for_valid_same_output_target(tmp_path):
    bridge = KWinBridge()
    bridge.directory, bridge._pid = tmp_path, 907
    args = dict(pid=907,frame=[1774.5,0,350.5,500],area=[0,32,2048,1120],
                output={'name':'DP-1','geometry':[0,0,2048,1200]})
    raw = json.dumps(args)
    target = {'ticket':11,'display':'DP-1','x':.7,'y':.6}
    def request(value, raw=raw):
        (tmp_path/'approach').write_text(json.dumps(value))
        return bridge._next(raw)
    assert request(dict(target,display='DP-2')) == ''
    assert request(dict(target,box=[0,0,.2,.2])) == ''
    assert request(dict(target,x=.5,y=0)) == ''
    assert request(target,json.dumps(dict(args,dragging=True))) == ''
    with pytest.raises(ValueError):
        request(target,json.dumps(dict(args,pid=110)))
    assert request(target,json.dumps(dict(args,area=[0,32,3000,1120]))) == ''
    (tmp_path/'walk').write_text('walk 8')
    assert bridge._next(raw) == ''
    reentry = json.loads(request(target))
    assert list(reentry) == ['reentry']
    assert dist(reentry['reentry'],args['frame'][:2]) <= 12
    assert bridge._next(json.dumps(dict(args,dragging=True))) == ''
    assert bridge._walk.goal is None


def test_kwin_replies_cannot_move_sideways_or_increase_an_overflow():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node is needed to exercise the KWin ECMAScript guard independently')
    script = Path('services/desktop_bridge/kwin/motion.js').read_text().replace('__GODOT_PID__','31').replace(
        '__BRIDGE_ADDRESS__','"test"')
    harness = '''
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(0,"utf8");
function run(fx, fy, reply) {
    let step;
    const output = {name:"test",geometry:{x:0,y:0,width:1024,height:768}};
    const area = {x:0,y:24,width:1024,height:744};
    const frame = {x:fx,y:fy,width:350,height:500};
    const pet = {resourceName:"org.angela.Desktop",resourceClass:"org.angela.Desktop",pid:31,
        normalWindow:true,managed:true,moveable:true,internalId:"one",output,frameGeometry:frame,
        toString:()=>"KWin::XdgToplevelWindow(1)"};
    vm.runInNewContext(source,{
        QTimer:class {constructor(){ this.timeout={connect:f=>{step=f}} } start(){}},
        workspace:{screens:[output],windowList:()=>[pet],windowRemoved:{connect(){}},clientArea:()=>area},
        KWin:{PlacementArea:1}, callDBus:(_a,_b,_c,_d,_e,done)=>done(JSON.stringify(reply))});
    step();
    return [pet.frameGeometry.x,pet.frameGeometry.y];
}
const off = [692,50];
for (const reply of [680,[680,50],{reentry:[693,50]},{reentry:[686,51]},{reentry:[677,50]}])
    assert.deepEqual(run(...off,reply),off);
assert.deepEqual(run(...off,{reentry:[680,50]}),[680,50]);
assert.deepEqual(run(675,50,[674,50]),[675,50]);
assert.deepEqual(run(673,50,{reentry:[672,50]}),[673,50]);
assert.deepEqual(run(692,50.333333333,{reentry:[680,50.333333]}),[680,50.333333333]);
'''
    subprocess.run([node,'-e',harness],input=script,text=True,check=True,timeout=5)
