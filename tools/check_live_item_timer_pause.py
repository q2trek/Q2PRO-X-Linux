#!/usr/bin/env python3
"""Compile the production live-timer clock and check native timeout semantics."""
import argparse
from pathlib import Path
import re
import subprocess
import os

ROOT = Path(__file__).resolve().parents[1]

def function(source, name):
    m = re.search(r'(?:static )?(?:bool|unsigned|void) '+name+r'\([^)]*\)\s*\{', source)
    assert m, name
    depth = 1
    pos = m.end()
    while depth:
        depth += (source[pos] == '{') - (source[pos] == '}')
        pos += 1
    return source[m.start():pos]

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    source = (ROOT/'src/client/live_item_timers.c').read_text(encoding='utf-8')
    playback = function((ROOT/'src/client/main.c').read_text(encoding='utf-8'), 'CL_IsDemoPlaybackPaused')
    clock = function(source, 'lit_now')
    seek = function(source, 'LiveIT_OnSeek')
    quad = function(source, 'lit_track_quad')
    origin = function(source, 'lit_pickup_origin')
    resolver = source[source.index('static int lit_resolve_own_pickup_spawn('):source.index('/* ---- interval resolution')]
    assert 'lit_pickup_origin(' in resolver and 'cl.playerEntityOrigin' not in resolver
    predicate = function(source, 'lit_match_paused')
    assert source.count('cls.realtime') == 1, 'All timer timestamps must use one clock'
    frame = source[source.index('void LiveIT_Frame('):source.index('/* ---- HUD strip')]
    assert frame.index('lit_now()') < frame.index('if (!cl_it'), 'Track timeout even when timers disabled'
    assert frame.index('if (lit.clock_paused)') < frame.index('lit_observe_pickups(spectator)')
    reset = source[source.index('void LiveIT_Reset('):source.index('void LiveIT_RegisterMedia(')]
    assert 'lit.clock_initialized = false' in reset and 'lit.clock_paused = false' in reset
    prelude = r'''
#include <assert.h>
#define USE_LITTLE_ENDIAN 1
#include "shared/shared.h"
#undef Q_stricmp
#define Q_stricmp strcasecmp
#define ca_active 4
static struct { unsigned realtime; int state; struct { bool playback; } demo; } cls;
static struct { vec3_t playerEntityOrigin; int servertime; char gamedir[64]; struct { int general; } csr;
    struct { int number; struct { short stats[32]; struct { int origin[3]; } pmove; } ps; } frame; } cl;
static bool mvd_file, mvd_waiting;
static int mvd_frame;
static bool MVD_GetDemoStatus(float *progress, bool *paused, int *frame) {
    (void)progress; (void)paused;
    if (!mvd_file || !mvd_frame) return false;
    *frame=mvd_frame;
    return true;
}
static struct { int integer; } pause_value, *sv_paused = &pause_value;
static inline bool MVD_IsDemoPlaying(void) { return mvd_file; }
static inline bool MVD_IsDemoPaused(void) { return mvd_file && mvd_waiting; }
static struct { bool clock_initialized, clock_paused; unsigned clock_ms, clock_realtime;
    bool match_rebase_pending; int match_boundary_frame, view_frame;
    int quad_frame, quad_cur_s, quad_prev_s;
    unsigned quad_cur_ms, quad_prev_ms;
    bool quad_rebase, quad_cur_icon, quad_prev_icon;
    bool quad_ev_fresh, quad_ev_dropped, quad_ev_zero;
    float quad_ev_left; } lit;
#define LIT_QUAD_FULL_S 30
static bool lit_quad_icon(int *secs) {
    *secs=cl.frame.ps.stats[STAT_TIMER];
    return cl.frame.ps.stats[STAT_TIMER_ICON]!=0;
}
static struct { int integer; } timers_on = {1}, *cl_it = &timers_on;
static inline bool lit_is_spectator(void) { return false; }
static inline void lit_handle_view_transition(bool spectator) {
    assert(!spectator);
    if (!lit.view_frame) lit.view_frame=cl.frame.number;
}
static void LiveIT_Reset(void) { memset(&lit,0,sizeof(lit)); lit.quad_rebase=true; }
'''
    tests = r'''
static unsigned at(unsigned wall, bool paused) {
    cls.realtime=wall;
    cl.servertime=wall;
    cl.frame.ps.stats[25]=paused ? cl.csr.general+5 : 0;
    return lit_now();
}
static void setup(const char *mod, int general) {
    memset(&lit,0,sizeof(lit)); memset(&cl,0,sizeof(cl)); memset(&cls,0,sizeof(cls));
    mvd_frame=0; mvd_file=mvd_waiting=false; sv_paused->integer=0;
    strcpy(cl.gamedir,mod); cl.csr.general=general; cls.state=ca_active;
    cl.frame.ps.stats[26]=general+6;
}
int main(void) {
    const char *mods[] = { "opentdm", "OpenTDM-X" };
    for(int i=0;i<2;i++) {
        setup(mods[i],i ? 12300 : 1568);
        unsigned pickup=at(1000,false), due=pickup+30000;
        assert(at(11000,true)==11000);  /* ten seconds played, then timeout */
        assert(at(21000,true)==11000);
        assert(at(31000,true)==11000);  /* resume countdown is still timeout */
        assert(due-lit_now()==20000);    /* no premature ready/warning */
        unsigned manual_due=lit_now()+5000;
        assert(at(41000,true)==11000);
        assert(manual_due-lit_now()==5000); /* manual start inside timeout */
        assert(at(42000,false)==11000);
        assert(at(47000,false)==16000); /* no catch-up on resume */
        assert(lit_now()==manual_due);
        assert(at(52000,true)==21000);  /* repeated timeout */
        assert(at(90000,true)==21000);
        assert(at(91000,false)==21000);
        assert(at(101000,false)==due);  /* exactly thirty played seconds */
        assert(lit_now()-pickup==30000);/* interval learning excludes pauses */
        unsigned ready_until=lit_now()+5000;
        assert(at(102000,true)==due+1000);
        assert(at(150000,true)==due+1000);
        assert(at(151000,false)==due+1000);
        assert(ready_until-lit_now()==4000); /* GO retention also paused */
        memset(&lit,0,sizeof(lit));      /* map/disconnect clock reset */
        assert(at(200000,false)==200000);
    }
    setup("opentdm-x",1568); mvd_file=true;
    mvd_frame=101; assert(at(1000,false)==10000);
    mvd_frame+=5; assert(at(2000,false)==10500);  /* 0.5x */
    mvd_frame+=10; assert(at(3000,false)==11500); /* 1x */
    mvd_frame+=20; assert(at(4000,false)==13500); /* 2x */
    mvd_waiting=true;
    assert(at(14000,false)==13500);
    mvd_waiting=false;
    assert(at(15000,true)==13500);
    mvd_frame+=100; assert(at(25000,true)==13500); /* mod timeout */
    assert(at(26000,false)==13500);
    mvd_frame+=10; assert(at(27000,false)==14500);
    cl.frame.number=146;
    LiveIT_OnSeek(); /* MVD still needs its destination snapshot */
    assert(lit.match_rebase_pending && !lit.view_frame);
    mvd_frame=21; assert(at(28000,false)==2000);

    /* A channel without file frame metadata uses the normal pause clock. */
    setup("opentdm-x",1568); mvd_file=true;
    unsigned armor_due=at(1000,false)+20000;
    mvd_waiting=true;
    assert(at(4000,false)==4000 && at(44000,false)==4000);
    assert(armor_due-lit_now()==17000);
    sv_paused->integer=1; mvd_waiting=false;
    assert(at(47000,false)==4000);  /* menu pause overlaps transport pause */
    sv_paused->integer=0;
    assert(at(48000,false)==4000 && at(50000,false)==6000);
    setup("opentdm",1568); cls.demo.playback=true; at(1000,false);
    sv_paused->integer=1;
    assert(at(1500,false)==1500 && at(30000,false)==1500);
    sv_paused->integer=0;
    assert(at(32000,false)==1500 && at(33000,false)==2500);
    /* DM2 uses the accepted snapshot, including a held last frame. */
    setup("baseq2",1568); cls.demo.playback=true;
    cl.servertime=1000; cls.realtime=4000;
    assert(lit_now()==1000);
    cl.servertime+=500; cls.realtime+=1000;
    assert(lit_now()==1500);
    sv_paused->integer=1; cls.realtime+=10000;
    assert(lit_now()==1500);
    sv_paused->integer=0;
    assert(lit_now()==1500);
    cl.servertime+=2000; cls.realtime+=1000;
    assert(lit_now()==3500);
    cls.realtime+=3000;
    assert(lit_now()==3500); /* cl_demowait at EOF */
    sv_paused->integer=1;
    cl.servertime=500;
    LiveIT_OnSeek(); /* DM2 already has the destination. Detect the next pickup. */
    assert(!lit.match_rebase_pending && lit_now()==500);
    sv_paused->integer=0;
    assert(lit_now()==500);
    cl.servertime+=100;
    assert(lit_now()==600);
    /* Unpaused seek can read the pickup frame before the first timer tick. */
    cl.frame.number=34;
    LiveIT_OnSeek();
    cl.frame.number=35;
    lit_handle_view_transition(lit_is_spectator());
    assert(lit.view_frame==34);
    cl.frame.ps.stats[STAT_TIMER_ICON]=1;
    cl.frame.ps.stats[STAT_TIMER]=30;
    lit_track_quad();
    assert(lit.quad_ev_fresh); /* instant quad in the first snapshot after seek */
    LiveIT_OnSeek(); /* seek directly onto that active quad */
    assert(lit.quad_cur_icon && !lit.quad_ev_fresh && !lit.quad_ev_dropped);
    cl.frame.number++;
    lit_track_quad();
    assert(!lit.quad_ev_fresh && !lit.quad_ev_dropped);
    vec3_t pos;
    VectorSet(cl.playerEntityOrigin,96,-304,32);
    VectorSet(cl.frame.ps.pmove.origin,768,-1792,192);
    lit_pickup_origin(pos);
    assert(pos[0]==96 && pos[1]==-224 && pos[2]==24);
    cl_it->integer=0;
    LiveIT_OnSeek();
    assert(!lit.view_frame);
    cls.demo.playback=false;
    lit_pickup_origin(pos);
    assert(VectorCompare(pos,cl.playerEntityOrigin));
    setup("baseq2",1568); at(1000,true); assert(at(5000,true)==5000);
    setup("openffa",1568); at(1000,true); assert(at(5000,true)==5000);
    setup("opentdm-x",1568); cl.frame.ps.stats[26]=0;
    at(1000,true); assert(at(5000,true)==5000); /* unrelated stat25 */
    setup("opentdm",1568); at(1000,false); assert(at(5000,false)==5000); /* stale timeout string */
    setup("opentdm-x",1568); cls.demo.playback=true;
    at(1000,true); assert(at(5000,true)==5000);
    setup("opentdm",1568); cls.state=0;
    at(1000,true); assert(at(5000,true)==5000);
    setup("opentdm",1568); at(UINT32_MAX-1000,false);
    assert(at(UINT32_MAX-500,true)==UINT32_MAX-500);
    assert(at(1000,true)==UINT32_MAX-500);
    assert(at(2000,false)==UINT32_MAX-500);
    assert(at(3000,false)==499); /* wrap delta does not charge timeout */
    puts("PASS: timer clock pauses, resumes, resets; all timer consumers share it");
    return 0;
}
'''
    c = args.out/'pause_clock.c'; exe=args.out/('pause_clock.exe' if os.name=='nt' else 'pause_clock')
    c.write_text(prelude+playback+'\n'+predicate+'\n'+clock+'\n'+quad+'\n'+seek+'\n'+origin+'\n'+tests)
    cc = 'gcc' if os.name=='nt' else 'cc'
    subprocess.run([cc,'-std=gnu11','-Wall','-Wextra','-Werror','-I',str(ROOT/'inc'),str(c),'-o',str(exe)],check=True)
    subprocess.run([str(exe)],check=True)

if __name__=='__main__': main()
