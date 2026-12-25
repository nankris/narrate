#!/usr/bin/env python3
"""Narrate quality loop: EVAL -> REVIEW -> BUILD(FIX) -> REGEN -> EVAL ... with files as the message bus.

Each agent reads files and writes files; the orchestrator (this script) only moves paths between them,
checks budgets and decides when to stop. See README.md.

Modes:
  --mode mock        every agent is a deterministic fake (no CLI, no network); tests the control flow
  --mode dry-run     real frames + deterministic checks, prompts written, no model/CLI calls
  --mode score-only  real EVAL (+ REVIEW unless --no-review) on existing caches, no BUILD/REGEN, no Nebius spend
  --mode full        the whole loop (BUILD with Codex, REGEN on Nebius within budget)
"""
import argparse, json, os, re, shutil, signal, subprocess, sys, time
from datetime import datetime
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
PROMPTS = HERE / 'prompts'
STOP_FILE_NAME = 'STOP'          # touch runs/<id>/STOP to stop after the current stage
VTT_TS = re.compile(r'(\d+):(\d+):(\d+\.\d+)\s+-->\s+(\d+):(\d+):(\d+\.\d+)')
STOPWORDS = set('a an the and or of in on at to with while his her their its is are into inside beside from by for as one two'.split())


# ----------------------------------------------------------------- utils
def now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S IST')

def log(run, msg):
    line = f'[{now()}] {msg}'
    print(line, flush=True)
    with open(run / 'loop.log', 'a') as f:
        f.write(line + '\n')

def wjson(p, obj):
    Path(p).parent.mkdir(parents=True, exist_ok=True)
    Path(p).write_text(json.dumps(obj, indent=2, ensure_ascii=False))

def rjson(p, default=None):
    p = Path(p)
    return json.loads(p.read_text()) if p.exists() else default

def sh(cmd, cwd=None, env=None, timeout=None, out=None):
    """Run a command; return (rc, combined output). Output optionally mirrored to a file."""
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True,
                           stdin=subprocess.DEVNULL)
        text, rc = (r.stdout or '') + (r.stderr or ''), r.returncode
    except subprocess.TimeoutExpired as e:
        text, rc = f'TIMEOUT after {timeout}s\n' + str(e.stdout or ''), 124
    if out:
        Path(out).write_text(text)
    return rc, text

def redact(text, secret):
    return text.replace(secret, '***') if secret else text

def parse_vtt(path):
    cues, lines = [], Path(path).read_text().splitlines() if Path(path).exists() else []
    i = 0
    while i < len(lines):
        m = VTT_TS.search(lines[i])
        if m:
            g = [float(x) for x in m.groups()]
            s, e = g[0]*3600+g[1]*60+g[2], g[3]*3600+g[4]*60+g[5]
            j, txt = i+1, []
            while j < len(lines) and lines[j].strip():
                txt.append(lines[j].strip()); j += 1
            cues.append({'start': round(s, 3), 'end': round(e, 3), 'text': ' '.join(txt)})
            i = j
        i += 1
    return cues

def content_words(t):
    return {w for w in re.findall(r"[a-z]+", t.lower()) if w not in STOPWORDS and len(w) > 2}

def jaccard(a, b):
    A, B = content_words(a), content_words(b)
    return len(A & B) / len(A | B) if A | B else 0.0

def extract_json(text):
    """Pull the last top-level JSON object out of a model reply."""
    text = re.sub(r'```(json)?', '', text)
    starts = [m.start() for m in re.finditer(r'\{', text)]
    for s in starts:
        depth = 0
        for k in range(s, len(text)):
            if text[k] == '{': depth += 1
            elif text[k] == '}':
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[s:k+1])
                        if isinstance(obj, dict) and 'cues' in obj:
                            return obj
                    except Exception:
                        pass
                    break
    return None


# ----------------------------------------------------------------- budget / usage
class Ledger:
    """Nebius spend ledger shared by all runs: quality-loop/state/nebius_ledger.json."""
    def __init__(self, cfg):
        self.path = HERE / 'state' / 'nebius_ledger.json'
        self.cfg = cfg['budget']
        self.data = rjson(self.path, {'entries': []})

    def total_loop_spend(self):
        return sum(e['usd'] for e in self.data['entries'])

    def run_spend(self, run_id):
        return sum(e['usd'] for e in self.data['entries'] if e['run'] == run_id)

    def can_spend(self, run_id, est):
        hack_total = self.cfg['prior_spend_usd'] + self.total_loop_spend()
        if self.run_spend(run_id) + est > self.cfg['loop_usd']:
            return False, f"loop budget: run spent ${self.run_spend(run_id):.3f} + est ${est:.2f} > ${self.cfg['loop_usd']:.2f}"
        if hack_total + est > self.cfg['hackathon_cap_usd']:
            return False, f"hackathon cap: ${hack_total:.2f} + est ${est:.2f} > ${self.cfg['hackathon_cap_usd']:.2f}"
        return True, 'ok'

    def add(self, run_id, rnd, clip, usd):
        self.data['entries'].append({'time': now(), 'run': run_id, 'round': rnd, 'clip': clip, 'usd': round(usd, 6)})
        wjson(self.path, self.data)


def codex_usage(cfg, acct):
    rc, out = sh(['bash', cfg['usage_sh'], str(acct)])
    m = re.search(r'5h=([0-9.]+)% week=([0-9.]+)%', out)
    return (float(m.group(1)), float(m.group(2))) if m else (0.0, 0.0)


# ----------------------------------------------------------------- EVAL
def clip_video(repo, cache_dir):
    meta = rjson(cache_dir / 'meta.json', {})
    p = repo / meta.get('input_path', f'samples/{cache_dir.name}.mp4')
    p = p if p.exists() else Path(meta.get('input_path', ''))
    return p if p.exists() else repo / 'samples' / f'{cache_dir.name}.mp4'

def frame(video, t, out, width=512):
    if not out.exists():
        sh(['ffmpeg', '-loglevel', 'error', '-y', '-ss', f'{max(t,0):.2f}', '-i', str(video),
            '-frames:v', '1', '-vf', f'scale={width}:-2', str(out)])
    return out

def contact_sheet(video, out):
    if not out.exists():
        vf = ("fps=1/4,scale=240:-2,drawtext=text='%{pts\\:gmtime\\:0\\:%M\\\\\\:%S}':x=4:y=4:"
              "fontsize=18:fontcolor=yellow:box=1:boxcolor=black,tile=6x5")
        sh(['ffmpeg', '-loglevel', 'error', '-y', '-i', str(video), '-vf', vf, '-frames:v', '1', str(out)])
    return out

def load_clip(cache_dir):
    rep = rjson(cache_dir / 'report.json', {})
    en, hi = parse_vtt(cache_dir / 'ad_en.vtt'), parse_vtt(cache_dir / 'ad_hi.vtt')
    cues = []
    for k, c in enumerate(en):
        cues.append({'i': k+1, 'start': c['start'], 'end': c['end'], 'en': c['text'],
                     'hi': hi[k]['text'] if k < len(hi) else ''})
    return {'clip': cache_dir.name, 'duration': rep.get('duration_s', 0) or 0, 'cues': cues,
            'n_hi': len(hi), 'cost_usd': rep.get('estimated_cost_usd'), 'turns': (rep.get('agent_stats') or {}).get('orchestrator_turns'),
            'fallback': rep.get('fallback_finalize'), 'provider': rep.get('provider')}

def deterministic(clip, cfg):
    """Rule checks that need no model: banned phrases, near-duplicate cues, EN/HI count, Latin in Hindi."""
    pats = [re.compile(p, re.I if not p.isupper() and 'TITLE' not in p else 0) for p in cfg['banned_regex']]
    prev = ''
    for c in clip['cues']:
        c['banned'] = [p.pattern for p in pats if p.search(c['en'])]
        c['jaccard_prev'] = round(jaccard(c['en'], prev), 2) if prev else 0.0
        c['repeat_rule'] = c['jaccard_prev'] >= cfg['repeat_jaccard']
        c['hi_latin'] = re.findall(r'[A-Za-z]{3,}', c['hi'])
        prev = c['en']
    clip['count_mismatch'] = clip['n_hi'] != len(clip['cues'])
    return clip

def cue_block(cues, fdir):
    rows = []
    for c in cues:
        d = c['end'] - c['start']
        fs = [fdir / f"cue{c['i']:02d}_pre.jpg"] + [fdir / f"cue{c['i']:02d}_{p}.jpg" for p in (20, 50, 80)]
        rows.append(f"Cue {c['i']} [{c['start']:.1f}-{c['end']:.1f} s, {d:.1f} s]\n  EN: {c['en']}\n  HI: {c['hi']}\n"
                    f"  frames: pre={fs[0]} 20%={fs[1]} 50%={fs[2]} 80%={fs[3]}")
    return '\n'.join(rows)

def chunk_prompts(clip, fdir, sheet, size):
    """Split a clip into chunks of <= size cues: smaller judge calls finish faster and hang less (a 10-cue call timed out)."""
    cues, out = clip['cues'], []
    for k in range(0, len(cues), size):
        part = cues[k:k + size]
        prev = cues[k - 1] if k else None
        ctx = (f"Previous cue (context only, do not score; use it for the repeat check): [{prev['start']:.1f}-{prev['end']:.1f} s] {prev['en']}\n"
               if prev else '')
        win_start = prev['end'] if prev else 0.0
        win_end = part[-1]['end'] if k + size < len(cues) else clip['duration']
        prompt = (PROMPTS / 'eval.md').read_text().format(clip=clip['clip'], duration=clip['duration'], sheet=sheet,
                                                          context_block=ctx, cues_block=cue_block(part, fdir),
                                                          win_start=win_start, win_end=win_end)
        out.append((k // size, part, prompt))
    return out

def make_frames(clip, video, fdir):
    fdir.mkdir(parents=True, exist_ok=True)
    for c in clip['cues']:
        d = c['end'] - c['start']
        frame(video, c['start'] - 1.5, fdir / f"cue{c['i']:02d}_pre.jpg")
        for p in (20, 50, 80):
            frame(video, c['start'] + d * p / 100, fdir / f"cue{c['i']:02d}_{p}.jpg")
    return contact_sheet(video, fdir / 'contact_sheet.jpg')

def call_agy(model, prompt, add_dirs, timeout):
    cmd = ['agy', '-p', prompt, '--model', model, '--dangerously-skip-permissions', '--output-format', 'text',
           '--print-timeout', f'{timeout}s']
    for d in add_dirs:
        cmd += ['--add-dir', str(d)]
    return sh(cmd, timeout=timeout + 60)

def mock_judge(clip, rnd):
    """Deterministic fake judge: quality improves each round so the control flow can be tested."""
    out = []
    for c in clip['cues']:
        h = (sum(map(ord, c['en'])) + 7 * rnd) % 10
        acc = 2 if h < 4 + 2 * rnd else (1 if h < 8 else 0)
        out.append({'i': c['i'], 'accuracy': acc, 'timing': 2 if acc else 1, 'interest': 1, 'fluency': 2 if acc else 1, 'hindi': 2,
                    'repeat': c['repeat_rule'] and rnd < 3, 'note': 'mock', 'better_en': '', 'hindi_fix': ''})
    return {'clip': clip['clip'], 'cues': out, 'missed_events': []}

def eval_stage(cfg, args, run, rnd, cache_root):
    """EVAL: frames per cue -> judge model -> round_N/eval/scores.json + scores.md."""
    edir = run / f'round_{rnd}' / 'eval'
    (edir / 'prompts').mkdir(parents=True, exist_ok=True)
    ev = cfg['evaluator']
    prepared = []
    for name in cfg['clips']:
        src = cache_root / name
        if not (src / 'ad_en.vtt').exists():
            log(run, f'EVAL skip {name}: no cache at {src}')
            continue
        # Snapshot first: another agent may rebuild the cache while we score it (this happened in the first run).
        cdir = edir / 'snapshot' / name
        cdir.mkdir(parents=True, exist_ok=True)
        for f in ('ad_en.vtt', 'ad_hi.vtt', 'report.json', 'meta.json', 'trace.md'):
            if (src / f).exists():
                shutil.copy2(src / f, cdir / f)
        clip = deterministic(load_clip(cdir), cfg)
        if not clip['cues']:
            log(run, f'EVAL skip {name}: 0 cues'); continue
        fdir = edir / 'frames' / name
        sheet = make_frames(clip, clip_video(Path(cfg['repo']), cdir), fdir)
        for ci, part, prompt in chunk_prompts(clip, fdir, sheet, ev.get('chunk_cues', 5)):
            (edir / 'prompts' / f'{name}.part{ci}.md').write_text(prompt)
            prepared.append((name, clip, fdir, prompt, ci, part))

    def judge(item):
        name, clip, fdir, prompt, ci, part = item
        t0 = time.time()
        if args.mode == 'mock':
            j = mock_judge(clip, rnd)
            ids = {c['i'] for c in part}
            return {'cues': [x for x in j['cues'] if x['i'] in ids], 'missed_events': []}, 0.0
        if args.mode == 'dry-run':
            return None, 0.0
        for attempt in range(2):
            rc, out = call_agy(ev['model'], prompt, [fdir], ev['timeout_s'])
            (edir / f'{name}.part{ci}.raw.txt').write_text(out)
            j = extract_json(out)
            if j and {int(x.get('i', 0)) for x in j.get('cues', [])} >= {c['i'] for c in part}:
                return j, round(time.time() - t0, 1)
            log(run, f'EVAL {name} part {ci}: unparseable/short judge reply (attempt {attempt+1}, rc={rc}, {time.time()-t0:.0f}s)')
        return None, round(time.time() - t0, 1)

    # judge all chunks in parallel (one agy process each)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=ev.get('parallel', 4)) as pool:
        results = list(pool.map(judge, prepared))
    clips, calls, merged = [], [], {}
    for (name, clip, fdir, prompt, ci, part), (j, secs) in zip(prepared, results):
        calls.append({'clip': name, 'part': ci, 'cues': len(part), 'model': ev['model'], 'secs': secs, 'ok': j is not None})
        m = merged.setdefault(name, {'clip': clip, 'cues': [], 'missed_events': [], 'ok': True})
        if j is None:
            m['ok'] = False
        else:
            ids = {c['i'] for c in part}
            m['cues'] += [x for x in j.get('cues', []) if int(x.get('i', 0)) in ids]
            m['missed_events'] += j.get('missed_events', []) or []
    for name, m in merged.items():
        # a clip with any unjudged chunk keeps those cues unjudged (they can never pass)
        merge_scores(m['clip'], {'cues': m['cues'], 'missed_events': [e for e in m['missed_events'] if e.get('what')]})
        clips.append(m['clip'])
    scores = summarize(clips, cfg, rnd, args.mode)
    rc, head = sh(['git', 'log', '-1', '--format=%h %s'], cwd=str(cache_root))
    scores['cache_root'], scores['cache_commit'] = str(cache_root), head.strip() if rc == 0 else None
    scores['judge'] = {'kind': ev['kind'] if args.mode not in ('mock', 'dry-run') else args.mode, 'model': ev['model'], 'calls': calls}
    wjson(edir / 'scores.json', scores)
    (edir / 'scores.md').write_text(scores_md(scores))
    shutil.copy(edir / 'scores.json', run / f'round_{rnd}' / 'scores.json')
    return scores

def merge_scores(clip, judged):
    by_i = {int(x.get('i', 0)): x for x in (judged or {}).get('cues', [])}
    clip['missed_events'] = (judged or {}).get('missed_events', [])
    clip['judged'] = bool(judged)
    for c in clip['cues']:
        j = by_i.get(c['i'], {})
        for k in ('accuracy', 'timing', 'interest', 'fluency', 'hindi'):
            c[k] = j.get(k)
        c['repeat_judge'] = bool(j.get('repeat', False))
        for k in ('note', 'better_en', 'hindi_fix'):
            c[k] = j.get(k, '')
        c['repeat'] = c['repeat_rule'] or c['repeat_judge']
        judged_ok = c['accuracy'] is not None
        c['pass'] = bool(judged_ok and c['accuracy'] == 2 and (c['timing'] or 0) >= 1 and not c['repeat']
                         and (c['fluency'] is None or c['fluency'] == 2)
                         and not c['banned'] and (c['hindi'] is None or c['hindi'] >= 1))

def summarize(clips, cfg, rnd, mode):
    cues = [c for k in clips for c in k['cues']]
    judged = [c for c in cues if c['accuracy'] is not None]
    n = len(cues) or 1
    t = cfg['target']
    m = {
        'cues': len(cues), 'judged': len(judged),
        'accurate': sum(c['accuracy'] == 2 for c in judged),
        'accuracy_pct': round(100 * sum(c['accuracy'] == 2 for c in judged) / n, 1),
        'accuracy_mean': round(sum(c['accuracy'] for c in judged) / max(len(judged), 1), 2),
        'interest_mean': round(sum((c['interest'] or 0) for c in judged) / max(len(judged), 1), 2),
        'fluent': sum(c['fluency'] == 2 for c in judged),
        'fluency_pct': round(100 * sum(c['fluency'] == 2 for c in judged) / n, 1),
        'banned': sum(bool(c['banned']) for c in cues),
        'repeats': sum(c['repeat'] for c in cues),
        'timing_fail': sum(c['timing'] == 0 for c in judged),
        'hindi_fail': sum(c['hindi'] == 0 for c in judged) + sum(k['count_mismatch'] for k in clips),
        'cue_pass_pct': round(100 * sum(c['pass'] for c in cues) / n, 1),
        'missed_events': sum(len(k.get('missed_events', [])) for k in clips),
    }
    # composite: what the plateau detector watches. 100 == every cue passes and nothing important is missed.
    # (1 point per missed event; the judge also lists beats inside dialogue that AD cannot cover, so keep it light)
    m['composite'] = round(m['cue_pass_pct'] - m['missed_events'], 1)
    passed = (len(judged) == len(cues) and len(cues) > 0 and m['accuracy_pct'] >= 100 * t['accuracy'] and
              m['fluency_pct'] >= 100 * t.get('fluency', 1.0) and
              m['banned'] <= t['max_banned'] and m['repeats'] <= t['max_repeats'] and
              m['timing_fail'] <= t['max_timing_fail'] and m['hindi_fail'] <= t['max_hindi_fail'])
    return {'round': rnd, 'mode': mode, 'time': now(), 'target': t, 'metrics': m, 'pass': passed,
            'clips': clips}

def scores_md(s):
    m = s['metrics']
    out = [f"# Scores, round {s['round']} ({s['mode']}, {s['time']})", '',
           f"**Pass: {s['pass']}** (target: {100*s['target']['accuracy']:.0f}% accurate, {100*s['target'].get('fluency', 1.0):.0f}% native-fluent English, 0 banned/repeats/timing/Hindi fails)", '',
           '| metric | value |', '|---|---|'] + [f'| {k} | {v} |' for k, v in m.items()] + ['']
    for k in s['clips']:
        out += [f"## {k['clip']} ({len(k['cues'])} cues, provider {k['provider']}, ${k['cost_usd']}, turns {k['turns']}, fallback {k['fallback']})", '',
                '| # | time | cue | acc | tim | int | flu | hi | rep | banned | pass | note / better line |', '|---|---|---|---|---|---|---|---|---|---|---|---|']
        for c in k['cues']:
            note = (c.get('note') or '') + (f" → *{c['better_en']}*" if c.get('better_en') else '')
            out.append(f"| {c['i']} | {c['start']:.1f}-{c['end']:.1f} | {c['en']} | {c['accuracy']} | {c['timing']} | {c['interest']} | {c.get('fluency')} | "
                       f"{c['hindi']} | {'Y' if c['repeat'] else ''} | {', '.join(c['banned'])} | {'✅' if c['pass'] else '❌'} | {note.replace('|', '/')} |")
        if k.get('missed_events'):
            out += ['', 'Missed events: ' + '; '.join(f"{e.get('t')} s {e.get('what')}" for e in k['missed_events'])]
        if k['count_mismatch']:
            out += ['', f"EN/HI cue count mismatch: {len(k['cues'])} vs {k['n_hi']}"]
        out.append('')
    return '\n'.join(out)


# ----------------------------------------------------------------- REVIEW
def minutes_until_reset(text):
    """Parse 'resets 4:20pm' (Claude CLI session limit) -> minutes from now, or None."""
    m = re.search(r'resets\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)', text[:500], re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)) % 12, int(m.group(2) or 0), m.group(3).lower()
    h += 12 if ap == 'pm' else 0
    nowt = datetime.now()
    t = nowt.replace(hour=h, minute=mi, second=0, microsecond=0)
    d = (t - nowt).total_seconds() / 60
    return d + 1440 if d < -5 else max(d, 0)

def review_stage(cfg, args, run, rnd, worktree, cache_root):
    rdir = run / f'round_{rnd}' / 'review'
    rdir.mkdir(parents=True, exist_ok=True)
    edir = run / f'round_{rnd}' / 'eval'
    snap = run / f'round_{rnd}' / 'eval' / 'snapshot'   # the exact files that were scored
    traces = ', '.join(str(snap / c / 'trace.md') for c in cfg['clips'] if (snap / c / 'trace.md').exists())
    prompt = (PROMPTS / 'review.md').read_text().format(
        round=rnd, max_rounds=args.max_rounds, scores_json=edir / 'scores.json', scores_md=edir / 'scores.md',
        frames_dir=edir / 'frames', worktree=worktree, traces=traces, history=run / 'history.md')
    (rdir / 'prompt.md').write_text(prompt)
    if args.mode == 'mock':
        text = f"# Fixes for round {rnd}\n\n1. (mock) Reject drafts with Jaccard >= 0.5 to the previous cue.\n\n## Acceptance\nrepeats -> 0\n"
        used = 'mock'
    elif args.mode == 'dry-run':
        text, used = f'# Fixes for round {rnd}\n\n(dry-run: reviewer not called)\n', 'dry-run'
    else:
        text, used = None, None
        for rv in [cfg['reviewer']] + cfg.get('reviewer_fallbacks', []):
            t0 = time.time()
            if rv['kind'] == 'claude':
                ccmd = ['claude', '-p', prompt, '--model', rv['model'], '--allowedTools', 'Read,Glob,Grep',
                        '--disallowedTools', 'Edit,Write,Bash,NotebookEdit,WebFetch,WebSearch',
                        '--add-dir', str(run), '--add-dir', str(worktree), '--add-dir', str(cache_root)]
                rc, out = sh(ccmd, cwd=str(worktree), timeout=rv['timeout_s'])
                wait = minutes_until_reset(out)
                if rc != 0 and wait is not None and wait <= rv.get('max_wait_min', 20):
                    log(run, f'REVIEW claude session limit; waiting {wait:.0f} min for reset')
                    time.sleep(wait * 60 + 60)
                    rc, out = sh(ccmd, cwd=str(worktree), timeout=rv['timeout_s'])
            else:
                rc, out = call_agy(rv['model'], prompt, [run, worktree, cache_root], rv['timeout_s'])
            tag = f"{rv['kind']}:{rv['model']}"
            (rdir / f"raw_{tag.replace(':', '_')}.txt").write_text(out)
            log(run, f'REVIEW {tag} rc={rc} {time.time()-t0:.0f}s')
            if rc == 0 and '# Fixes' in out and not re.search(r'usage limit|rate limit|limit reached', out[:300], re.I):
                text, used = out[out.index('# Fixes'):], tag
                break
        if text is None:
            return None
        sr = cfg.get('second_reviewer', {})
        if sr.get('enabled') or args.second_reviewer:
            rc, out = call_agy(sr['model'], prompt, [run, worktree, cache_root], sr['timeout_s'])
            (rdir / 'second_opinion.md').write_text(out)
            if rc == 0 and '# Fixes' in out:
                text += f"\n\n---\n## Second opinion ({sr['model']}; lower priority, apply only if consistent with the above)\n\n" + out[out.index('# Fixes'):]
    (rdir / 'fixes.md').write_text(text)
    shutil.copy(rdir / 'fixes.md', run / f'round_{rnd}' / 'fixes.md')
    return used


# ----------------------------------------------------------------- BUILD (FIX)
def ensure_worktree(cfg, run, base):
    wt = run / 'worktree'
    if not (wt / '.git').exists():
        sh(['git', 'clone', '-q', '--no-hardlinks', cfg['repo'], str(wt)])
        sh(['git', 'checkout', '-q', '-b', f'quality-loop/{run.name}', base], cwd=wt)
        sh(['git', 'config', 'user.email', 'quality-loop@localhost'], cwd=wt)
        sh(['git', 'config', 'user.name', 'quality-loop'], cwd=wt)
        sh(['git', 'remote', 'remove', 'origin'], cwd=wt)   # nothing in the clone can be pushed by accident
    return wt

def pick_builder(cfg, run):
    for b in cfg['builders']:
        p, w = codex_usage(cfg, b['acct'])
        if p < b['cap_pct'] and w < b['cap_pct']:
            return b, (p, w)
        log(run, f"BUILD skip {b['name']}: usage 5h={p}% week={w}% >= cap {b['cap_pct']}%")
    return None, None

def build_stage(cfg, args, run, rnd, wt, attempt=1):
    bdir = run / f'round_{rnd}' / ('build' if attempt == 1 else f'build_retry{attempt - 1}')
    bdir.mkdir(parents=True, exist_ok=True)
    before = sh(['git', 'rev-parse', 'HEAD'], cwd=wt)[1].strip()
    extra = ''
    if attempt > 1:
        prev = run / f'round_{rnd}' / ('build' if attempt == 2 else f'build_retry{attempt - 2}') / 'pytest.txt'
        extra = (f"Your previous attempt this round left the test suite RED; the output is in {prev}. "
                 "Make the suite green first (fix the code, not the tests' intent), then finish the fixes.\n")
    prompt = (PROMPTS / 'build.md').read_text().format(worktree=wt, fixes=run / f'round_{rnd}' / 'fixes.md',
                                                       scores_json=run / f'round_{rnd}' / 'scores.json',
                                                       history=run / 'history.md', round=rnd, extra=extra)
    (bdir / 'prompt.md').write_text(prompt)
    info = {'before': before}
    if args.mode == 'mock':
        (wt / 'QUALITY_LOOP_MOCK.txt').write_text(f'round {rnd}\n')
        sh(['git', 'add', '-A'], cwd=wt); sh(['git', 'commit', '-qm', f'mock round {rnd}'], cwd=wt)
        info.update(builder='mock')
    else:
        b, usage = pick_builder(cfg, run)
        if not b:
            return None
        env = dict(os.environ); env.pop('NEBIUS_API_KEY', None)
        if b.get('codex_home'):
            env['CODEX_HOME'] = os.path.expanduser(b['codex_home'])
        else:
            env.pop('CODEX_HOME', None)
        cmd = ['codex', 'exec', '-m', b['model'], '--dangerously-bypass-approvals-and-sandbox', '--skip-git-repo-check',
               '-C', str(wt), '-o', str(bdir / 'codex_result.txt'), prompt]
        t0 = time.time()
        with open(bdir / 'codex.log', 'w') as lf:
            p = subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 start_new_session=True)
            killed = None
            while p.poll() is None:
                time.sleep(45)
                u5, uw = codex_usage(cfg, b['acct'])
                if u5 >= b['cap_pct'] or uw >= b['cap_pct']:
                    killed = f'usage cap {u5}/{uw} >= {b["cap_pct"]}'
                elif time.time() - t0 > cfg['build_timeout_min'] * 60:
                    killed = 'build timeout'
                if killed:
                    os.killpg(p.pid, signal.SIGTERM); p.wait(); break
                if (run / STOP_FILE_NAME).exists():
                    killed = 'STOP file'; os.killpg(p.pid, signal.SIGTERM); p.wait(); break
        info.update(builder=b['name'], model=b['model'], usage_before=usage, usage_after=codex_usage(cfg, b['acct']),
                    rc=p.returncode, killed=killed, secs=round(time.time() - t0))
        log(run, f"BUILD {b['name']} rc={p.returncode} killed={killed} {info['secs']}s")
        # commit leftovers so the diff is complete
        sh(['git', 'add', '-A'], cwd=wt); sh(['git', 'commit', '-qm', f'quality-loop round {rnd}: uncommitted builder changes'], cwd=wt)
    after = sh(['git', 'rev-parse', 'HEAD'], cwd=wt)[1].strip()
    sh(['git', 'diff', before, after], cwd=wt, out=bdir / 'diff.patch')
    files = sh(['git', 'diff', '--name-only', before, after], cwd=wt)[1].split()
    forbidden = [f for f in files if f.startswith('samples/cached_runs/') or f.endswith('.vtt')]
    if forbidden:   # narration must come from Nemotron, never from the builder
        log(run, f'BUILD rejected: builder touched {forbidden}; resetting')
        sh(['git', 'reset', '-q', '--hard', before], cwd=wt)
        info['rejected'] = forbidden
        after = before
    info.update(after=after, files=files)
    if args.mode == 'mock':
        info['pytest_rc'], info['pytest'] = 0, 'mock: skipped'
    elif not Path(cfg['python']).exists():
        info['pytest_rc'], info['pytest'] = 127, f"python not found: {cfg['python']}"
    else:
        env = dict(os.environ); env.pop('NEBIUS_API_KEY', None)
        rc, out = sh([cfg['python'], '-m', 'pytest', '-q', '-x', '-p', 'no:cacheprovider'], cwd=wt, env=env,
                     timeout=1800, out=bdir / 'pytest.txt')
        info['pytest_rc'], info['pytest'] = rc, (out.strip().splitlines() or [''])[-1]
    wjson(bdir / 'build.json', info)
    return info


# ----------------------------------------------------------------- REGEN (Nemotron on Nebius)
def regen_stage(cfg, args, run, rnd, wt, ledger, last_scores):
    gdir = run / f'round_{rnd}' / 'regen'
    gdir.mkdir(parents=True, exist_ok=True)
    spent, done = 0.0, []
    if args.mode == 'mock':
        return {'mode': 'mock', 'usd': 0.0, 'clips': []}, None
    # preflight: never pay for Nemotron text if the run will crash afterwards (TTS/ffmpeg/python missing)
    missing = [t for t in ('espeak-ng', 'ffmpeg') if not shutil.which(t)] + \
              ([cfg['python']] if not Path(cfg['python']).exists() else [])
    if missing:
        return {'usd': 0.0, 'clips': []}, f'preflight: missing {missing} (no Nebius call made)'
    key = Path(cfg['key_file']).read_text().strip()
    env = dict(os.environ); env['NEBIUS_API_KEY'] = key
    for name in cfg['regen_clips']:
        prev = rjson(wt / 'samples/cached_runs' / name / 'report.json', {})
        est = max(prev.get('estimated_cost_usd') or 0, cfg['budget']['per_clip_est_usd'] * 0.5) * 1.25
        ok, why = ledger.can_spend(run.name, est)
        if not ok:
            return {'usd': spent, 'clips': done}, f'nebius {why}'
        if not (wt / 'samples' / f'{name}.mp4').exists():
            log(run, f'REGEN skip {name}: mp4 not in worktree'); continue
        t0 = time.time()
        rc, out = sh([cfg['python'], 'scripts/build_cached_runs.py', '--provider', 'nebius', '--samples', name],
                     cwd=wt, env=env, timeout=1800)
        (gdir / f'{name}.log').write_text(redact(out, key))
        rep = rjson(wt / 'samples/cached_runs' / name / 'report.json', {})
        usd = float(rep.get('estimated_cost_usd') or 0) if rc == 0 else est   # on failure book the estimate
        ledger.add(run.name, rnd, name, usd)
        spent += usd
        done.append({'clip': name, 'rc': rc, 'usd': round(usd, 4), 'secs': round(time.time() - t0),
                     'turns': (rep.get('agent_stats') or {}).get('orchestrator_turns'), 'fallback': rep.get('fallback_finalize')})
        log(run, f'REGEN {name} rc={rc} ${usd:.3f} {done[-1]["secs"]}s')
        if usd > cfg['budget']['per_clip_hard_usd']:
            return {'usd': spent, 'clips': done}, f'clip {name} cost ${usd:.3f} > hard cap'
    del key, env
    sh(['git', 'add', '-A'], cwd=wt); sh(['git', 'commit', '-qm', f'quality-loop round {rnd}: Nemotron regen'], cwd=wt)
    return {'usd': round(spent, 4), 'clips': done}, None


# ----------------------------------------------------------------- orchestrator
def history_md(run, state):
    out = ['# Loop history', '']
    for r in state['rounds']:
        m = r.get('metrics', {})
        out.append(f"- round {r['round']}: acc {m.get('accuracy_pct')}% pass-cues {m.get('cue_pass_pct')}% repeats {m.get('repeats')} "
                   f"banned {m.get('banned')} timing_fail {m.get('timing_fail')} hindi_fail {m.get('hindi_fail')} "
                   f"| reviewer {r.get('reviewer')} | builder {(r.get('build') or {}).get('builder')} tests {(r.get('build') or {}).get('pytest')} "
                   f"| nebius ${(r.get('regen') or {}).get('usd', 0)} | files round_{r['round']}/")
    (run / 'history.md').write_text('\n'.join(out) + '\n')

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--mode', choices=['mock', 'dry-run', 'score-only', 'full'], default='mock')
    ap.add_argument('--config', default=str(HERE / 'config.yaml'))
    ap.add_argument('--run-id', default=None)
    ap.add_argument('--max-rounds', type=int)
    ap.add_argument('--target', type=float, help='accuracy pass bar, 0-1 (default from config, 1.0)')
    ap.add_argument('--fluency-target', type=float, help='native-English fluency pass bar, 0-1 (default 1.0)')
    ap.add_argument('--loop-budget', type=float, help='Nebius $ for this run (default from config)')
    ap.add_argument('--cache-root', help='cached_runs dir to score in round 1 (default: <repo>/samples/cached_runs)')
    ap.add_argument('--base', default='HEAD', help='git ref the builder worktree starts from')
    ap.add_argument('--clips', nargs='+')
    ap.add_argument('--no-review', action='store_true')
    ap.add_argument('--second-reviewer', action='store_true')
    ap.add_argument('--no-regen', action='store_true', help='full mode: stop after BUILD (no Nebius spend)')
    ap.add_argument('--seed', help='earlier run dir whose round_1 eval+review are reused (skips the first EVAL/REVIEW)')
    args = ap.parse_args()

    cfg = yaml.safe_load(open(args.config))
    args.max_rounds = args.max_rounds or cfg['max_rounds']
    if args.target is not None: cfg['target']['accuracy'] = args.target
    if args.fluency_target is not None: cfg['target']['fluency'] = args.fluency_target
    if args.loop_budget is not None: cfg['budget']['loop_usd'] = args.loop_budget
    if args.clips: cfg['clips'] = args.clips
    run_id = args.run_id or f"{datetime.now():%m%d_%H%M}_{args.mode}"
    run = HERE / 'runs' / run_id
    run.mkdir(parents=True, exist_ok=True)
    state = rjson(run / 'state.json', {'run': run_id, 'mode': args.mode, 'started': now(), 'rounds': [], 'best': None})
    ledger = Ledger(cfg)
    log(run, f"START mode={args.mode} target={cfg['target']['accuracy']} max_rounds={args.max_rounds} "
             f"loop_budget=${cfg['budget']['loop_usd']} hackathon_spent~${cfg['budget']['prior_spend_usd'] + ledger.total_loop_spend():.2f}")
    repo = Path(cfg['repo'])
    cache_root = Path(args.cache_root) if args.cache_root else repo / 'samples/cached_runs'
    wt = ensure_worktree(cfg, run, args.base) if args.mode in ('full', 'mock') else repo
    if args.mode in ('full', 'mock') and not args.cache_root:
        cache_root = wt / 'samples/cached_runs'
    stop = None
    start = len(state['rounds']) + 1
    for rnd in range(start, start + args.max_rounds):
        rdir = run / f'round_{rnd}'; rdir.mkdir(exist_ok=True)
        t0 = time.time()
        rec = {'round': rnd, 'started': now(), 'cache_root': str(cache_root)}
        if args.mode in ('full', 'mock'):
            rec['commit'] = sh(['git', 'rev-parse', 'HEAD'], cwd=wt)[1].strip()
        # EVAL (or reuse a seed run's round 1 scores + fixes)
        seeded = rnd == 1 and args.seed
        if seeded:
            src = Path(args.seed) / 'round_1'
            if not (rdir / 'eval').exists():
                shutil.copytree(src / 'eval', rdir / 'eval')
            shutil.copy(src / 'scores.json', rdir / 'scores.json')
            seed_fixes = (src / 'fixes.md').exists()
            if seed_fixes:
                shutil.copy(src / 'fixes.md', rdir / 'fixes.md')
            scores = rjson(rdir / 'scores.json')
            log(run, f"SEED: reused scores{' + fixes' if seed_fixes else ' (fresh review)'} from {src}")
        else:
            scores = eval_stage(cfg, args, run, rnd, cache_root)
        # anti-gaming: a round may not "pass" by deleting most cues
        if state['rounds'] and scores['pass']:
            base = state['rounds'][0]['metrics']['cues']
            if scores['metrics']['cues'] < cfg['target'].get('min_cue_ratio', 0.6) * base:
                scores['pass'] = False
                log(run, f"PASS vetoed: {scores['metrics']['cues']} cues < {cfg['target'].get('min_cue_ratio', 0.6)} x round-1 {base}")
        rec['metrics'], rec['pass'] = scores['metrics'], scores['pass']
        m = scores['metrics']
        log(run, f"EVAL r{rnd}: acc {m['accuracy_pct']}% ({m['accurate']}/{m['cues']}) fluent {m.get('fluency_pct')}% cue-pass {m['cue_pass_pct']}% "
                 f"repeats {m['repeats']} banned {m['banned']} timing_fail {m['timing_fail']} hindi_fail {m['hindi_fail']} pass={scores['pass']}")
        best = state['best']
        if best is None or m['composite'] > best['composite']:
            state['best'] = {'round': rnd, 'composite': m['composite'], 'commit': rec.get('commit')}
        def finish(reason):
            rec['secs'] = round(time.time() - t0); state['rounds'].append(rec)
            wjson(rdir / 'cost.json', {k: rec.get(k) for k in ('round', 'secs', 'reviewer', 'build', 'regen')})
            return reason
        if scores['pass']:
            stop = finish('PASS: target met'); break
        evals = [r['metrics']['composite'] for r in state['rounds']] + [m['composite']]
        P = cfg['plateau_rounds']
        if len(evals) > P and max(evals[-P:]) <= max(evals[:-P]):
            stop = finish(f'PLATEAU: no gain in {P} rounds'); break
        if rnd == start + args.max_rounds - 1 and args.mode in ('full', 'mock'):
            stop = finish('MAX_ROUNDS (last round evaluated, no further build)'); break
        if (run / STOP_FILE_NAME).exists():
            stop = finish('STOP file'); break
        # REVIEW
        if args.no_review:
            stop = finish('score-only: review disabled'); break
        used = 'seed' if (seeded and seed_fixes) else review_stage(cfg, args, run, rnd, wt, cache_root)
        rec['reviewer'] = used
        if not used:
            stop = finish('REVIEWER unavailable (all reviewers failed / rate-limited)'); break
        if args.mode in ('score-only', 'dry-run'):
            stop = finish(f'{args.mode}: no build'); break
        # optional revert to best commit before building
        if cfg.get('revert_on_regression') and state['best'] and state['best']['round'] != rnd and state['best'].get('commit'):
            log(run, f"REVERT to best round {state['best']['round']} commit {state['best']['commit'][:8]}")
            sh(['git', 'reset', '-q', '--hard', state['best']['commit']], cwd=wt)
            rec['reverted_to'] = state['best']['commit']
        # BUILD (FIX)
        pre_build = sh(['git', 'rev-parse', 'HEAD'], cwd=wt)[1].strip()
        build = build_stage(cfg, args, run, rnd, wt)
        rec['build'] = build
        if build is None:
            stop = finish('USAGE CAPS: no Codex account under its cap'); break
        if build.get('pytest_rc') not in (0, None):
            # one in-round retry with the failing output; re-evaluating unchanged caches would waste a judge pass
            log(run, f"BUILD r{rnd}: tests red ({build.get('pytest')}); retrying build once with the pytest output")
            retry = build_stage(cfg, args, run, rnd, wt, attempt=2)
            rec['build_retry'] = retry
            if retry is None:
                stop = finish('USAGE CAPS: no Codex account under its cap'); break
            if retry.get('pytest_rc') not in (0, None):
                log(run, f'BUILD r{rnd}: still red; resetting clone to {pre_build[:8]}')
                sh(['git', 'reset', '-q', '--hard', pre_build], cwd=wt)
                stop = finish('BUILD: tests red after retry (changes discarded)'); break
        if args.no_regen:
            finish(None); stop = 'no-regen: stopped after BUILD'; break
        # REGEN
        regen, why = regen_stage(cfg, args, run, rnd, wt, ledger, scores)
        rec['regen'] = regen
        if why:
            stop = finish(f'REGEN blocked ({why})'); break
        finish(None)
        history_md(run, state); wjson(run / 'state.json', state)
    else:
        stop = stop or 'MAX_ROUNDS'
    state['stopped'], state['stop_reason'] = now(), stop
    state['nebius_spent_run'] = round(ledger.run_spend(run_id), 4)
    history_md(run, state); wjson(run / 'state.json', state)
    log(run, f'STOP: {stop}; best round {state["best"]}; nebius this run ${state["nebius_spent_run"]}')
    return 0

if __name__ == '__main__':
    sys.exit(main())
