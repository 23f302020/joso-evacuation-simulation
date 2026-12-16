"""Read-only figure tool for a v2 run folder (check 3 of the v2 simulation check policy).

Makes, for one run folder:
  1. junction close-ups (vehicles and pedestrians around one junction, stopped actors outlined)
  2. whole-area maps of all stopped vehicles
at a few times. Only reads ``manifest.json``, ``actor_observations.csv.gz`` and the SUMO net the
run used. Writes PNG files only into ``--out`` (never into runs/, smoke/, technical/, inputs/).

Usage (from 04_プログラム):
  python -m scripts.check_v2_figures --run-dir <run folder> [--junction 546648486]
      [--radius 150] [--times 5400 10800 ...] [--out DIR] [--clock-start HH:MM] [--net FILE]

Position columns used: x, y (SUMO net coordinates), speed_mps, kind, actor_id, observation_kind.
Rows whose x/y carry the SUMO "no value" sentinel (about -1.07e9) are skipped.
Stdout lists only the file names written.
"""
import argparse
import csv
import gzip
import json
import math
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

import matplotlib
matplotlib.use('Agg')
from matplotlib.collections import LineCollection  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_BASE = Path('06_研究結果/jdrt/joso_jdrt_corrected_dynamic_v2/checks/figures')
FORBIDDEN_PARTS = ('runs', 'smoke', 'technical', 'inputs')
NO_VALUE = -1.0e8  # SUMO writes -1073741824 when an actor has no position

COLORS = {'private': '#1f77b4', 'background': '#ff7f0e', 'drt': '#2ca02c',
          'drt_parked': '#98df8a', 'walk': '#9467bd'}
LABELS = {'private': 'private car', 'background': 'background vehicle', 'drt': 'DRT',
          'drt_parked': 'DRT (parked)', 'walk': 'pedestrian'}
MARKERS = {'private': 'o', 'background': 's', 'drt': 'D', 'drt_parked': 'D', 'walk': '^'}
VEHICLE_CATEGORIES = ('private', 'background', 'drt', 'drt_parked')


# ----------------------------------------------------------------------------- safety

def check_out_dir(out_dir, run_dir=None):
    """Return the resolved output dir, or raise ValueError if it is a protected location."""
    out = Path(out_dir).resolve()
    for part in out.parts:
        if part.lower() in FORBIDDEN_PARTS:
            raise ValueError(f'refusing to write inside a protected folder ({part}): {out}')
    if run_dir is not None:
        run = Path(run_dir).resolve()
        if out == run or run in out.parents:
            raise ValueError(f'refusing to write inside the run folder: {out}')
    return out


# ----------------------------------------------------------------------------- net

def load_net(net_path):
    """Parse lane shapes and junction centres from a SUMO net file (streaming)."""
    lanes, junctions = {}, {}
    for _, el in ET.iterparse(str(net_path), events=('start',)):
        if el.tag == 'lane':
            shape = el.get('shape')
            if shape:
                pts = [tuple(map(float, p.split(',')[:2])) for p in shape.split()]
                if len(pts) >= 2:
                    lanes[el.get('id')] = pts
        elif el.tag == 'junction':
            if el.get('x') is not None and el.get('y') is not None:
                junctions[el.get('id')] = (float(el.get('x')), float(el.get('y')))
    return lanes, junctions


def junction_center(junction_id, lanes, junctions):
    jid = junction_id.lstrip(':')
    if jid in junctions:
        return junctions[jid]
    pts = [p for lid, shape in lanes.items() if lid.startswith(f':{jid}_') for p in shape]
    if not pts:
        raise ValueError(f'junction not found in net: {junction_id}')
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))


def find_net(manifest, override=None):
    if override:
        return Path(override)
    rel = manifest.get('input_directory')
    if rel:
        for base in (PROJECT_ROOT / rel, Path(rel), PROJECT_ROOT / '04_プログラム' / rel):
            if base.is_dir():
                nets = sorted(base.glob('*.net.xml'))
                for n in nets:
                    if n.name == 'bounded.net.xml':
                        return n
                if nets:
                    return nets[0]
    raise FileNotFoundError('net file not found; pass --net')


# ----------------------------------------------------------------------------- data selection

def classify(actor_id, kind, observation_kind=''):
    if kind == 'walk':
        return 'walk'
    if kind == 'drt':
        return 'drt_parked' if observation_kind == 'parked' else 'drt'
    if kind == 'background' or actor_id.startswith('background_'):
        return 'background'
    return 'private'


def has_position(x, y):
    return math.isfinite(x) and math.isfinite(y) and x > NO_VALUE and y > NO_VALUE


def is_stopped(speed, observation_kind):
    """Stopped = on the road with a valid speed of exactly 0 (parked DRT is not 'stopped')."""
    return observation_kind == 'onroad' and math.isfinite(speed) and speed == 0


def select_for_junction(rows, center, radius):
    """rows: dicts with actor_id, kind, observation_kind, x, y, speed. Actors within radius."""
    cx, cy = center
    out = []
    for r in rows:
        if not has_position(r['x'], r['y']):
            continue
        if math.hypot(r['x'] - cx, r['y'] - cy) > radius:
            continue
        out.append(dict(r, category=classify(r['actor_id'], r['kind'], r['observation_kind']),
                        stopped=is_stopped(r['speed'], r['observation_kind'])))
    return out


def select_stopped_vehicles(rows):
    out = []
    for r in rows:
        if r['kind'] == 'walk' or not has_position(r['x'], r['y']):
            continue
        if is_stopped(r['speed'], r['observation_kind']):
            out.append(dict(r, category=classify(r['actor_id'], r['kind'], r['observation_kind']),
                            stopped=True))
    return out


def snap_times(times, end_sec, step_sec):
    out = []
    for t in times:
        snapped = min(max(round(t / step_sec) * step_sec, step_sec), end_sec)
        if snapped not in out:
            out.append(snapped)
    return sorted(out)


def default_times(end_sec, step_sec):
    """Four evenly spaced times plus the final time, snapped to the step grid."""
    return snap_times([end_sec * k / 5 for k in range(1, 5)] + [end_sec], end_sec, step_sec)


def collect_frames(obs_path, times):
    """One streaming pass: {time: [row dicts]} for the requested times (stops after the last)."""
    wanted = {round(t * 1000): t for t in times}
    last = max(wanted)
    frames = {t: [] for t in times}
    with gzip.open(obs_path, 'rt', encoding='utf-8', newline='') as handle:
        reader = csv.reader(handle)
        header = next(reader)
        ix = {name: header.index(name) for name in
              ('time_sec', 'actor_id', 'kind', 'observation_kind', 'x', 'y', 'speed_mps')}
        for row in reader:
            key = round(float(row[ix['time_sec']]) * 1000)
            if key in wanted:
                frames[wanted[key]].append(dict(
                    actor_id=row[ix['actor_id']], kind=row[ix['kind']],
                    observation_kind=row[ix['observation_kind']],
                    x=_num(row[ix['x']]), y=_num(row[ix['y']]), speed=_num(row[ix['speed_mps']])))
            elif key > last:
                break
    return frames


def _num(text):
    try:
        return float(text)
    except ValueError:
        return math.nan


# ----------------------------------------------------------------------------- drawing

def clock_label(t, clock_start):
    if not clock_start:
        return ''
    hh, mm = (int(v) for v in clock_start.split(':')[:2])
    total = hh * 3600 + mm * 60 + int(t)
    return f' ({total // 3600 % 24:02d}:{total % 3600 // 60:02d}:{total % 60:02d})'


def time_tag(t):
    return f't{t:09.1f}s'


def _lane_collection(lanes, bbox=None):
    segs = []
    for shape in lanes.values():
        if bbox:
            x0, y0, x1, y1 = bbox
            if not any(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in shape):
                continue
        segs.append(shape)
    return LineCollection(segs, colors='#cccccc', linewidths=0.6, zorder=1)


def _legend(ax, categories, with_stopped):
    handles = [Line2D([], [], marker=MARKERS[c], linestyle='', color=COLORS[c], label=LABELS[c],
                      markersize=6) for c in categories]
    if with_stopped:
        handles.append(Line2D([], [], marker='o', linestyle='', markerfacecolor='none',
                              markeredgecolor='red', markeredgewidth=1.5, markersize=9,
                              label='speed 0 (stopped)'))
    if handles:
        ax.legend(handles=handles, loc='upper right', fontsize=8, framealpha=0.9)


def draw_junction(actors, lanes, center, radius, title, path):
    fig, ax = plt.subplots(figsize=(8, 8), dpi=120)
    cx, cy = center
    margin = radius * 1.2
    ax.add_collection(_lane_collection(lanes, (cx - margin, cy - margin, cx + margin, cy + margin)))
    present = []
    for cat in COLORS:
        group = [a for a in actors if a['category'] == cat]
        if not group:
            continue
        present.append(cat)
        ax.scatter([a['x'] for a in group], [a['y'] for a in group], s=22, c=COLORS[cat],
                   marker=MARKERS[cat], zorder=3)
    stopped = [a for a in actors if a['stopped']]
    if stopped:
        ax.scatter([a['x'] for a in stopped], [a['y'] for a in stopped], s=110, facecolors='none',
                   edgecolors='red', linewidths=1.5, zorder=4)
    ax.plot([cx], [cy], marker='+', color='black', markersize=12, zorder=5)
    ax.set_xlim(cx - radius, cx + radius)
    ax.set_ylim(cy - radius, cy + radius)
    ax.set_aspect('equal')
    ax.set_title(title, fontsize=10)
    ax.set_xlabel('x (m)')
    ax.set_ylabel('y (m)')
    _legend(ax, present, bool(stopped))
    fig.savefig(path)
    plt.close(fig)


def draw_area(stopped, lanes, title, path):
    fig, ax = plt.subplots(figsize=(9, 12), dpi=130)
    ax.add_collection(_lane_collection(lanes))
    xs = [p[0] for s in lanes.values() for p in s]
    ys = [p[1] for s in lanes.values() for p in s]
    present = []
    for cat in VEHICLE_CATEGORIES:
        group = [a for a in stopped if a['category'] == cat]
        if group:
            present.append(cat)
            ax.scatter([a['x'] for a in group], [a['y'] for a in group], s=9, c=COLORS[cat],
                       marker=MARKERS[cat], zorder=3)
    ax.set_xlim(min(xs), max(xs))
    ax.set_ylim(min(ys), max(ys))
    ax.set_aspect('equal')
    ax.set_title(title, fontsize=10)
    ax.set_xlabel('x (m)')
    ax.set_ylabel('y (m)')
    _legend(ax, present, False)
    fig.savefig(path)
    plt.close(fig)


# ----------------------------------------------------------------------------- driver

def run(run_dir, out_dir, junction=None, radius=150.0, times=None, clock_start=None, net=None):
    run_dir = Path(run_dir)
    out = check_out_dir(out_dir, run_dir)
    manifest = json.loads((run_dir / 'manifest.json').read_text(encoding='utf-8'))
    run_id = manifest.get('run_id', run_dir.name)
    step = float(manifest.get('step_sec', 0.5))
    end = float(manifest['end_sec'])
    times = snap_times(times, end, step) if times else default_times(end, step)
    lanes, junctions = load_net(find_net(manifest, net))
    center = junction_center(junction, lanes, junctions) if junction else None
    frames = collect_frames(run_dir / 'actor_observations.csv.gz', times)
    out.mkdir(parents=True, exist_ok=True)
    written = []
    jtag = junction.lstrip(':').replace('/', '_') if junction else ''
    for t in times:
        stamp = f'{t:.1f} s{clock_label(t, clock_start)}'
        if center:
            actors = select_for_junction(frames[t], center, radius)
            name = f'junction_{jtag}_{time_tag(t)}.png'
            draw_junction(actors, lanes, center, radius,
                          f'{run_id}  junction {junction}  r={radius:g} m  t={stamp}', out / name)
            written.append(name)
        name = f'stopped_vehicles_{time_tag(t)}.png'
        draw_area(select_stopped_vehicles(frames[t]), lanes,
                  f'{run_id}  stopped vehicles (speed 0)  t={stamp}', out / name)
        written.append(name)
    return written


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--run-dir', required=True)
    p.add_argument('--junction', help='junction id, e.g. 546648486 (a leading ":" is accepted)')
    p.add_argument('--radius', type=float, default=150.0)
    p.add_argument('--times', type=float, nargs='+', help='seconds; default 4 even steps + final')
    p.add_argument('--out', help='output dir (default: 06_研究結果/.../checks/figures/<run_id>/)')
    p.add_argument('--clock-start', help='HH:MM clock time of sim second 0 (optional, for titles)')
    p.add_argument('--net', help='net file (default: the one named by the run manifest)')
    args = p.parse_args(argv)
    run_dir = Path(args.run_dir)
    try:
        if args.out:
            out = Path(args.out)
        else:
            manifest = json.loads((run_dir / 'manifest.json').read_text(encoding='utf-8'))
            out = PROJECT_ROOT / DEFAULT_OUT_BASE / manifest.get('run_id', run_dir.name)
        names = run(run_dir, out, args.junction, args.radius, args.times, args.clock_start, args.net)
    except (ValueError, FileNotFoundError) as exc:
        print(f'error: {exc}', file=sys.stderr)
        return 2
    for name in names:
        print(name)
    return 0


if __name__ == '__main__':
    sys.exit(main())
