"""1.3.1: tidying the audio devices - the plan for Giovanni's PC of 13/12, and its limits."""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import sonatina_tidy as t

E = t.Ep
A, D, N = t.ACTIVE, t.DISABLED, t.NOTPRESENT

# Windows sound settings, 13/12 (screenshot) + the copy of VB-CABLE that was absent that day
PC = [
    E('r1', 'Sonatina Microfono (VB-Audio Hi-Fi Cable)', 'render'),
    E('r2', 'CABLE In 16 Ch (2- VB-Audio Virtual Cable)', 'render'),
    E('r3', 'Altoparlanti (2- VB-Audio Virtual Cable)', 'render'),
    E('r4', 'Altoparlanti (Realtek(R) Audio)', 'render'),
    E('r5', 'ASUS VG32VQR (NVIDIA High Definition Audio)', 'render'),
    E('r6', 'Sonatina Audio (VB-Audio Virtual Cable)', 'render', N),
    E('r7', 'CABLE In 16 Ch (VB-Audio Virtual Cable)', 'render', N),
    E('c1', 'Hi-Fi Cable Output (VB-Audio Hi-Fi Cable)', 'capture'),
    E('c2', 'CABLE Output (2- VB-Audio Virtual Cable)', 'capture'),
    E('c3', 'Microfono (Realtek(R) Audio)', 'capture'),
    E('c4', 'CABLE Output (VB-Audio Virtual Cable)', 'capture', N),
]
NODES = [
    {'InstanceId': 'ROOT\\MEDIA\\0000', 'FriendlyName': 'VB-Audio Virtual Cable', 'Present': False},
    {'InstanceId': 'ROOT\\MEDIA\\0001', 'FriendlyName': 'VB-Audio Virtual Cable', 'Present': True},
    {'InstanceId': 'ROOT\\MEDIA\\0002', 'FriendlyName': 'VB-Audio Hi-Fi Cable', 'Present': True},
]


def by(plan):
    return {(a.kind, a.target, a.new_name) for a in plan.actions}


def main():
    plan = t.make_plan(PC, NODES, loopback=True)
    for a in plan.actions:
        print(' -', a.it)
    assert by(plan) == {
        ('hide', 'r2', ''),                          # CABLE In 16 Ch
        ('rename', 'r3', 'Sonatina Audio'),          # the one Windows plays to
        ('rename', 'r1', 'Sonatina interno'),        # the microphone's feed: cannot go
        ('rename', 'c1', 'Sonatina Microfono'),      # what apps use as microphone
        ('hide', 'c2', ''),                          # CABLE Output: loopback, not needed
        ('remove', 'ROOT\\MEDIA\\0000', ''),         # the ghost copy that came back on some boots
    }, by(plan)
    touched = {a.target for a in plan.actions}
    assert not touched & {'r4', 'r5', 'c3'}, 'monitor, Realtek speakers and mic untouched'
    # without loopback, CABLE Output stays (Sonatina records it)
    assert ('hide', 'c2', '') not in by(t.make_plan(PC, NODES, loopback=False))
    # never the last copy: no present node, nothing removed
    ghosts_only = [dict(n, Present=False) for n in NODES]
    assert not [a for a in t.make_plan(PC, ghosts_only, True).actions if a.kind == 'remove']
    # tidy already: nothing to do
    tidy = [E('r3', 'Sonatina Audio (2- VB-Audio Virtual Cable)', 'render'),
            E('r2', 'CABLE In 16 Ch (2- VB-Audio Virtual Cable)', 'render', D),
            E('r1', 'Sonatina interno (VB-Audio Hi-Fi Cable)', 'render'),
            E('c1', 'Sonatina Microfono (VB-Audio Hi-Fi Cable)', 'capture'),
            E('c2', 'CABLE Output (2- VB-Audio Virtual Cable)', 'capture', D)] + PC[3:5]
    assert t.make_plan(tidy, NODES[1:], True).actions == [], t.make_plan(tidy, NODES[1:], True).actions
    # two copies active at once: the second is hidden, input and output
    both = PC[:5] + [E('r6', 'CABLE Input (VB-Audio Virtual Cable)', 'render'),
                     E('c4', 'CABLE Output (VB-Audio Virtual Cable)', 'capture')] + PC[7:10]
    got = by(t.make_plan(both, [], loopback=False))
    assert ('hide', 'r6', '') in got and ('hide', 'c4', '') in got and ('hide', 'c2', '') not in got, got
    # 24/12: the driver installed twice, both copies present: one goes, a working one stays
    twice = [dict(NODES[0], Present=True, Status='OK'), dict(NODES[1], Status='Error'), dict(NODES[2], Status='OK')]
    assert [a.target for a in t.make_plan([], twice, True).actions] == ['ROOT\\MEDIA\\0001']
    twice[1]['Status'] = 'OK'
    assert [a.target for a in t.make_plan([], twice, True).actions] == ['ROOT\\MEDIA\\0001'], 'the first one stays'
    # and what we had hidden of the copy that stays comes back
    left = [E('r6', 'Sonatina Audio (VB-Audio Virtual Cable)', 'render', D), E('r7', PC[6].name, 'render', D),
            E('c4', PC[10].name, 'capture', D)]
    assert by(t.make_plan(left, [], True)) == {('show', 'r6', '')}
    line = t.inventory_line(PC, NODES)
    assert 'r:Altoparlanti (2- VB-Audio Virtual Cable)=on' in line and 'ROOT\\MEDIA\\0000=ghost' in line
    print('TIDY OK')


main()
