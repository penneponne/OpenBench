#!/usr/bin/env python3

# usi_runner.py: a small match runner for USI (shogi) engines.
#
# The worker drives it like fastchess: it takes the subset of fastchess flags
# the worker builds (-concurrency, -rounds, -games, -engine ..., -openings ...,
# -pgnout ..., -resign ..., -draw ...), prints the same "Finished game" lines
# the worker parses, and writes a PGN-like record the worker reads back.
#
# Colours follow the English shogi naming: sente = Black, gote = White. Sfen
# side tokens use the same letters ('b' = Black / sente to move), so the FEN
# header can hold the sfen as is. Results are given from White's side ("1-0"
# = White / gote wins), as in PGN. Within a pair, game 2k-1 has the first
# engine as White and game 2k has it as Black, like fastchess.
#
# Rules are checked by cshogi: an illegal or unparsable move loses, "win"
# wins only if the position meets the entering-king declaration rule, no legal
# move loses, the 4th occurrence of a position is a draw unless one side gave
# check with every move since its first occurrence (that side loses), and
# -maxmoves (plies) ends the game as a draw.
#
# Datagen (-psvout file=PATH): every searched position is appended to PATH as a
# 40-byte PSV row (packed sfen, the mover's score: cp, or +-(32000 - n) for a
# mate in n, bestmove, ply = move number, result for the mover), once the game
# ended with a result (no rows for an illegal move, a stall or a disconnect).
# -maxmoves then counts the moves from the game's first position (a book of
# 10-ply openings still ends at move 320), and -games 1 plays one game per
# opening, colours alternating.
#
# Also used by the worker as a USI bench: run_benchmark() searches a fixed set
# of positions to a fixed depth, returning (nps, nodes signature).

import argparse
import contextlib
import datetime
import os
import queue
import random
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import struct

import cshogi

import utils

STARTPOS = 'lnsgkgsnl/1r5b1/ppppppppp/9/9/9/PPPPPPPPP/1B5R1/LNSGKGSNL b - 1'

READY_FIRST_S = 600   # the first isready may load a large evaluation file
READY_S       = 120
FIXED_MOVE_S  = 300   # stall limit for nodes / depth / infinite searches
GRACE_MS      = 5000  # stall limit beyond the time a clock search may use

# Bench positions: openings and middlegames reached by legal move sequences
BENCH_POSITIONS = [
    'startpos',
    'startpos moves 7g7f 3c3d 2g2f 8c8d 2f2e 8d8e 6i7h 4a3b 2e2d 2c2d 2h2d',
    'startpos moves 7g7f 8c8d 7i6h 3c3d 6h7g 7a6b 2g2f 3a4b 3i4h 4a3b 6i7h 5a4a 5i6h 5c5d',
    'startpos moves 2g2f 3c3d 7g7f 4c4d 3i4h 8b4b 5i6h 5a6b 6h7h 6b7b 5g5f 7b8b 9g9f 3a3b',
    'startpos moves 7g7f 3c3d 6g6f 8b3b 2h6h 5a6b 5i4h 6b7b 4h3h 7b8b 3h2h 3a4b 3i3h 9c9d',
    'startpos moves 2g2f 8c8d 2f2e 8d8e 6i7h 4a3b 2e2d 2c2d 2h2d 8e8f 8g8f 8b8f',
]

BENCH_DEPTH = 12

PSV_MATE = 32000
PSV_ROW  = struct.Struct('<32shHHbB')   # sfen, score, move, ply, result, pad: 40 bytes
PSV_BAD  = ('illegal move', 'stalled', 'abandoned', 'time forfeit')


# A Linux engine parses its net into a copy of its own before it maps the shared one: 2.3 GB at the peak for a
# 1.06 GB net, 0.2 GB after (12-16). Hundreds of engines starting at once ran 192 / 384 thread machines out of memory,
# so the engines being loaded on a machine, by all runners together, may take half of the free memory, 74 GB at most:
# 384 games (768 engines of 0.19 GB) then stay under 256 GB while they start
LOAD_MB  = 4600   # two engines, as a game loads both of its engines at once
LOAD_MAX = 16

# Games per runner process. One Python process is too slow to serve 384 games
SHARD_GAMES = 32


class EngineError(Exception):
    pass


@contextlib.contextmanager
def load_slot():
    ## Held while engines load. The slots are file locks, which end with their process
    if not sys.platform.startswith('linux'):
        yield
        return
    import fcntl
    folder = os.path.join(tempfile.gettempdir(), 'openbench-load-%d' % os.getuid())
    os.makedirs(folder, exist_ok=True)
    held = None
    while held is None:
        for i in range(max(1, min(LOAD_MAX, utils.memory_mb()[1] // 2 // LOAD_MB))):
            fd = os.open(os.path.join(folder, str(i)), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = fd
                break
            except OSError:
                os.close(fd)
        else:
            time.sleep(random.uniform(0.1, 0.3))
    try:
        yield
    finally:
        os.close(held)


def shared_net_engine(path):
    ## The engines of a machine share one copy of their net in /dev/shm. Where that has no room (64 MB in a default
    ## Docker container) each of 768 engines would keep 1 GB of its own, so such a machine runs a copy of the binary
    ## with that path replaced by one of the same length on the disk. Nothing else in the copy differs
    if not sys.platform.startswith('linux') or utils.shared_net_dir() != '/tmp/shm':
        return path
    copy = path + '.tmpshm'
    try:
        if not os.path.exists(copy) or os.path.getmtime(copy) < os.path.getmtime(path):
            with open(path, 'rb') as fin:
                data = fin.read()
            if b'/dev/shm' not in data:
                return path
            part = '%s.%d.%d' % (copy, os.getpid(), threading.get_ident())
            with open(part, 'wb') as fout:
                fout.write(data.replace(b'/dev/shm', b'/tmp/shm'))
            os.chmod(part, 0o755)
            os.replace(part, copy)
        return copy
    except OSError as error:
        print('[Note] the net is not shared: %s' % error, file=sys.stderr, flush=True)
        return path


class Engine:

    ## One USI engine process. A reader thread feeds stdout lines into a queue

    def __init__(self, cmd, cwd, options, name):
        self.cmd, self.cwd, self.name = cmd, cwd, name
        self.options = dict(options)
        self.proc    = None
        self.loaded  = False

    def start(self):
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        env = None
        if sys.platform.startswith('linux'):
            # One copy of the net for all engines, bench copies too. Other engines ignore the variable
            env = os.environ.copy()
            env.setdefault('CYF_WEIGHTS_PRIVATE', '0')
        self.lines = queue.Queue()
        try:
            self.proc = subprocess.Popen(
                [shared_net_engine(self.cmd[0])] + self.cmd[1:], cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, bufsize=1, universal_newlines=True,
                encoding='utf-8', errors='replace', creationflags=flags, env=env)
            threading.Thread(target=self._read, daemon=True).start()
        except (OSError, RuntimeError, MemoryError) as error:
            # Out of files, processes, threads or memory: an engine that failed to start, not the end of this slot
            print('engine start failed: %s' % error, file=sys.stderr, flush=True)
            raise EngineError('disconnect')
        if sys.platform.startswith('linux'):
            # If memory does run out, the kernel ends an engine (one game) before the runner or the worker (all games)
            try:
                with open('/proc/%d/oom_score_adj' % self.proc.pid, 'w') as fout:
                    fout.write('500')
            except OSError:
                pass
        self.loaded = False
        self.send('usi')
        names = self.names = [l[12:].split(' type ', 1)[0] for l in self.until('usiok', READY_S) if l.startswith('option name ')]
        for key, value in self.options.items():
            # "Hash" is how OpenBench names the table size; USI calls it USI_Hash
            if key == 'Hash' and 'Hash' not in names and 'USI_Hash' in names:
                key = 'USI_Hash'
            self.send('setoption name %s value %s' % (key, value))
        if 'USI_Ponder' in names:
            self.send('setoption name USI_Ponder value false')

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line.rstrip('\r\n'))
        self.lines.put(None)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def send(self, text):
        try:
            self.proc.stdin.write(text + '\n')
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise EngineError('disconnect')

    def until(self, token, timeout_s):
        ## Lines up to the one starting with token. EngineError on exit or timeout
        out, end = [], time.time() + timeout_s
        while True:
            left = end - time.time()
            if left <= 0:
                raise EngineError('stall')
            try:
                line = self.lines.get(timeout=left)
            except queue.Empty:
                raise EngineError('stall')
            if line is None:
                raise EngineError('disconnect')
            out.append(line)
            if line.split(' ', 1)[0] == token:
                return out

    def load(self):
        ## Start, and load the net. An engine that died here played nothing: try again before the game is lost
        for wait in (5, 15, None):
            try:
                with load_slot():
                    self.start()
                    self.send('isready')
                    self.until('readyok', READY_FIRST_S)
                self.loaded = True
                return
            except EngineError as error:
                self.quit()
                if wait is None or str(error) != 'disconnect':
                    raise
            time.sleep(wait)

    def new_game(self):
        if not self.alive():
            self.load()
        self.send('usinewgame')
        self.send('isready')
        self.until('readyok', READY_S if self.loaded else READY_FIRST_S)
        self.loaded = True

    @staticmethod
    def warm(engines):
        ## Start the engines and load their evaluation files at the same time: the first isready loads the
        ## file (4.3 s for a 675 MB net on oldPC), and new_game would wait for each engine in turn. The worker
        ## starts a runner per game pair, so this is paid once per pair. On a failure every engine is stopped,
        ## and new_game restarts it and records the result as before.
        try:
            with load_slot():
                for e in engines:
                    e.start()
                    e.send('isready')
                for e in engines:
                    e.until('readyok', READY_FIRST_S)
                    e.loaded = True
        except EngineError:
            for e in engines:
                e.quit()

    def quit(self):
        if self.proc is None:
            return
        try:
            self.send('quit')
            self.proc.wait(timeout=5)
        except Exception:
            pass
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc = None


class Clock:

    ## Time control for one side: fixed nodes / depth, movetime, or a Fischer
    ## clock with an optional moves-per-period, all in milliseconds

    def __init__(self, spec):
        self.nodes = self.depth = self.movetime = None
        self.base = self.inc = 0.0
        self.moves = None
        self.margin = int(spec.get('timemargin', 0))
        if 'nodes' in spec:
            self.nodes = int(spec['nodes'])
        if 'depth' in spec:
            self.depth = int(spec['depth'])
        if 'st' in spec:
            self.movetime = int(float(spec['st']) * 1000)
        tc = spec.get('tc', 'inf')
        if tc != 'inf':
            m = re.match(r'^(?:(\d+)/)?([\d.]+)(?:\+([\d.]+))?$', tc)
            if not m:
                raise SystemExit('bad tc=%s' % tc)
            self.moves = int(m.group(1)) if m.group(1) else None
            self.base  = float(m.group(2)) * 1000
            self.inc   = float(m.group(3) or 0) * 1000
        self.timed = tc != 'inf' or self.movetime is not None
        self.bank, self.made = self.base, 0

    def reset(self):
        self.bank, self.made = self.base, 0

    def go_fields(self, prefix):
        ## (fields for "go" from this side's view, time this move may use, or None)
        if self.nodes is not None:
            return ['nodes', str(self.nodes)], None
        if self.depth is not None:
            return ['depth', str(self.depth)], None
        if self.movetime is not None:
            return ['movetime', str(self.movetime)], self.movetime
        if self.base or self.inc:
            return [prefix + 'time', str(int(max(self.bank, 0))), prefix + 'inc', str(int(self.inc))], self.bank
        return ['infinite'], None

    def spend(self, used_ms):
        ## False when the side lost on time
        if self.movetime is not None:
            return used_ms <= self.movetime + self.margin
        if not (self.base or self.inc):
            return True
        self.bank -= used_ms
        if self.bank < -self.margin:
            return False
        self.bank += self.inc
        self.made += 1
        if self.moves and self.made % self.moves == 0:
            self.bank += self.base
        return True


class Referee:

    ## Fourfold repetition with the perpetual-check rule

    def __init__(self):
        self.keys, self.checks = [], []

    @staticmethod
    def key(board):
        return board.sfen().rsplit(' ', 1)[0]   # board, side, hands; not the ply number

    def push(self, board, gave_check):
        ## None, 'draw', or the colour (cshogi.BLACK / WHITE) that loses by perpetual check
        k = self.key(board)
        self.keys.append(k)
        self.checks.append(gave_check)
        hits = [i for i, x in enumerate(self.keys) if x == k]
        if len(hits) < 4:
            return None
        first = hits[0]
        # moves made since the first occurrence: index i is the move that reached keys[i]
        span = list(range(first + 1, len(self.keys)))
        last_mover = cshogi.WHITE if board.turn == cshogi.BLACK else cshogi.BLACK
        for colour in (last_mover, 1 - last_mover):
            # moves by `colour` in the span: the last move is by last_mover, earlier ones alternate
            own = [i for i in span if (len(self.keys) - 1 - i) % 2 == (0 if colour == last_mover else 1)]
            if own and all(self.checks[i] for i in own):
                return colour
        return 'draw'


def parse_info(line, info):
    t = line.split()
    for i, w in enumerate(t[:-1]):
        if w in ('depth', 'seldepth', 'nodes'):
            try: info[w] = int(t[i + 1])
            except ValueError: pass
        elif w == 'score' and i + 2 < len(t):
            kind, val = t[i + 1], t[i + 2]
            try:
                if kind == 'cp':
                    info['score'] = ('cp', int(val))
                elif kind == 'mate':
                    info['score'] = ('mate', val)
            except ValueError: pass


def score_text(info):
    kind, val = info.get('score', ('cp', 0))
    if kind == 'mate':
        v = str(val).lstrip('+')
        neg = v.startswith('-')
        digits = v.lstrip('-') or '0'
        return ('-' if neg else '+') + 'M' + digits
    return '%+.2f' % (val / 100.0)


def score_cp(info):
    kind, val = info.get('score', ('cp', 0))
    if kind == 'mate':
        return -100000 if str(val).startswith('-') else 100000
    return val


class Adjudicator:

    ## fastchess-style resign / draw adjudication on the engines' own scores

    def __init__(self, resign, draw):
        self.resign, self.draw = resign, draw
        self.reset()

    def reset(self):
        self.low = {cshogi.BLACK: 0, cshogi.WHITE: 0}
        self.calm = 0

    def push(self, colour, cp, move_no):
        ## None, ('resign', colour that loses), or ('draw', None)
        if self.resign:
            self.low[colour] = self.low[colour] + 1 if cp <= -int(self.resign['score']) else 0
            if self.low[colour] >= int(self.resign['movecount']):
                return ('resign', colour)
        if self.draw:
            self.calm = self.calm + 1 if abs(cp) <= int(self.draw['score']) else 0
            if move_no >= int(self.draw.get('movenumber', 0)) and self.calm >= 2 * int(self.draw['movecount']):
                return ('draw', None)
        return None


def load_book(path):
    ## One opening per line: "sfen ...", "startpos [moves ...]", a bare sfen,
    ## or a json object with a "position" field holding one of those
    import json
    out = []
    with open(path, encoding='utf-8') as fin:
        for line in fin:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('{'):
                line = json.loads(line)['position']
            if not line.startswith(('sfen ', 'startpos')):
                line = 'sfen ' + line
            out.append(line)
    if not out:
        raise SystemExit('empty book %s' % path)
    return out


def split_position(position):
    ## -> (sfen of the start, list of book moves)
    w = position.split()
    if w[0] == 'startpos':
        return STARTPOS, w[2:] if len(w) > 1 and w[1] == 'moves' else []
    return ' '.join(w[1:5]), w[6:] if len(w) > 5 and w[5] == 'moves' else []


def usi_move(board, text):
    ## cshogi move for a USI string if legal here, else 0
    try:
        mv = board.move_from_usi(text)
    except Exception:
        return 0
    return mv if mv and board.is_legal(mv) else 0


def opening_sfen(position):
    ## the sfen reached by an opening line, book moves applied
    sfen, book = split_position(position)
    board = cshogi.Board()
    board.set_sfen(sfen)
    for m in book:
        mv = usi_move(board, m)
        if not mv:
            raise SystemExit('illegal book move %s in %s' % (m, position))
        board.push(mv)
    return board.sfen()


def psv_score(info):
    ## the mover's score for a PSV row: cp, or +-(32000 - n) for a mate in n ('mate +' / 'mate -' = n 1)
    kind, val = info.get('score', ('cp', 0))
    if kind == 'mate':
        v = str(val)
        n = abs(int(v)) if v.lstrip('+-').isdigit() else 1
        return -(PSV_MATE - n) if v.startswith('-') else PSV_MATE - n
    return max(-PSV_MATE, min(PSV_MATE, val))


def psv_bytes(rows, result, term):
    ## rows: (psfen, score, move16, ply, colour) per searched position -> PSV bytes, b'' for a broken game
    if not rows or term in PSV_BAD:
        return b''
    win = cshogi.WHITE if result == '1-0' else cshogi.BLACK if result == '0-1' else None
    return b''.join(PSV_ROW.pack(ps, sc, mv, min(ply, 65535), 0 if win is None else 1 if c == win else -1, 0)
                    for ps, sc, mv, ply, c in rows)


def play_game(engines, clocks, start_sfen, adjudicator, max_plies, psv=None):
    ## engines, clocks: {colour: ...}; start_sfen: position after the book moves.
    ## psv: a list that gets (psfen, score, move16, ply, colour) per searched position (datagen); max_plies then caps
    ## the move number rather than the plies played here.
    ## -> (result for White, reason, termination, record list, start sfen)
    board = cshogi.Board()
    board.set_sfen(start_sfen)
    referee = Referee()
    referee.push(board, False)
    record = []
    for c in clocks.values():
        c.reset()
    adjudicator.reset()
    names = {cshogi.BLACK: 'Black', cshogi.WHITE: 'White'}

    def lose(colour, reason, term):
        return ('0-1' if colour == cshogi.WHITE else '1-0'), reason, term

    def finish(res):
        return res + (record, start_sfen)

    moves = []
    if psv is not None:
        import numpy
        packed = numpy.zeros(32, numpy.uint8)
    for ply in range(max_plies if psv is None else 1 << 20):
        mover = board.turn
        name, eng, clock = names[mover], engines[mover], clocks[mover]
        if board.is_game_over():
            return finish(lose(mover, '%s is mated' % name, 'normal'))
        if psv is not None and board.move_number > max_plies:
            return finish(('1/2-1/2', 'Draw by max moves', 'normal'))
        pos = 'position sfen %s%s' % (start_sfen, (' moves ' + ' '.join(moves)) if moves else '')
        # times for both sides, from the mover's clock and the other's clock
        fields, allow = clock.go_fields('b' if mover == cshogi.BLACK else 'w')
        other = clocks[1 - mover]
        if (clock.base or clock.inc) and clock.movetime is None and clock.nodes is None and clock.depth is None:
            ofields, _ = other.go_fields('w' if mover == cshogi.BLACK else 'b')
            fields = fields + ofields
        limit_s = FIXED_MOVE_S if allow is None else (allow + clock.margin + GRACE_MS) / 1000.0
        info = {}
        try:
            eng.send(pos)
            t0 = time.time()
            eng.send('go ' + ' '.join(fields))
            lines = eng.until('bestmove', limit_s)
            used = (time.time() - t0) * 1000
        except EngineError as error:
            if str(error) == 'stall':
                return finish(lose(mover, "%s's connection stalls" % name, 'stalled'))
            return finish(lose(mover, '%s disconnects' % name, 'abandoned'))
        for l in lines:
            if l.startswith('info '):
                parse_info(l, info)
        usi = lines[-1].split()[1] if len(lines[-1].split()) > 1 else ''
        if not clock.spend(used):
            return finish(lose(mover, '%s loses on time' % name, 'time forfeit'))
        if usi == 'resign':
            return finish(lose(mover, '%s resigns' % name, 'normal'))
        if usi == 'win':
            if board.is_nyugyoku():
                return finish(lose(1 - mover, '%s wins by declaration' % name, 'normal'))
            return finish(lose(mover, '%s makes an illegal declaration' % name, 'illegal move'))
        mv = usi_move(board, usi) if usi else 0
        if not mv:
            return finish(lose(mover, '%s makes an illegal move %s' % (name, usi or '(none)'), 'illegal move'))
        if psv is not None:
            board.to_psfen(packed)
            psv.append((packed.tobytes(), psv_score(info), cshogi.move16_to_psv(cshogi.move16(mv)), board.move_number, mover))
        board.push(mv)
        moves.append(usi)
        record.append((usi, '%s/%d %.3fs, n=%d, sd=%d' % (
            score_text(info), info.get('depth', 0), used / 1000.0, info.get('nodes', 0), info.get('seldepth', 0))))
        rep = referee.push(board, board.is_check())
        if rep == 'draw':
            return finish(('1/2-1/2', 'Draw by repetition', 'normal'))
        if rep is not None:
            return finish(lose(rep, '%s loses by perpetual check' % names[rep], 'normal'))
        adj = adjudicator.push(mover, score_cp(info), (ply + 2) // 2)
        if adj and adj[0] == 'resign':
            return finish(lose(adj[1], '%s loses by adjudication' % names[adj[1]], 'adjudication'))
        if adj and adj[0] == 'draw':
            return finish(('1/2-1/2', 'Draw by adjudication', 'adjudication'))
    return finish(('1/2-1/2', 'Draw by max moves', 'normal'))


def parse_cli(argv):
    ## fastchess-style flags -> dict. Each "-flag" takes the key=value tokens after it
    groups, cur = [], None
    for tok in argv:
        if tok.startswith('-') and not re.match(r'^-\d', tok):
            cur = [tok[1:], []]
            groups.append(cur)
        elif cur is not None:
            cur[1].append(tok)
    cfg = {'engines': [], 'concurrency': 1, 'rounds': 1, 'games': 2, 'maxmoves': 320, 'shard': (0, 1)}
    for flag, vals in groups:
        kv = dict(v.split('=', 1) for v in vals if '=' in v)
        if flag == 'engine':
            opts = {k[7:]: v for k, v in kv.items() if k.startswith('option.')}
            cfg['engines'].append(dict(kv, options=opts))
        elif flag in ('concurrency', 'rounds', 'games', 'maxmoves', 'srand'):
            cfg[flag] = int(vals[0])
        elif flag == 'shard':
            cfg[flag] = (int(vals[0]), int(vals[1]))
        elif flag in ('openings', 'pgnout', 'resign', 'draw', 'psvout'):
            cfg[flag] = kv
    if len(cfg['engines']) != 2:
        raise SystemExit('need two -engine groups')
    return cfg


def engine_command(spec):
    cmd = spec['cmd']
    path = cmd if os.path.isabs(cmd) else os.path.normpath(os.path.join(spec.get('dir', '.'), cmd))
    return [os.path.abspath(path)], os.path.dirname(os.path.abspath(path))


def pgn_text(game_no, white, black, result, term, record, start_sfen, tcs):
    now = datetime.datetime.now()
    head = [
        ('Event', 'OpenBench'), ('Site', '?'), ('Date', now.strftime('%Y.%m.%d')), ('Round', str((game_no + 1) // 2)),
        ('White', white), ('Black', black), ('Result', result), ('FEN', start_sfen), ('SetUp', '1'),
        ('Variant', 'shogi'), ('TimeControl', tcs), ('Termination', term),
        ('GameEndTime', now.strftime('%Y-%m-%dT%H:%M:%S')),
    ]
    body = ' '.join('%s {%s}' % (m, c) for m, c in record) + ' ' + result
    return '\n'.join('[%s "%s"]' % kv for kv in head) + '\n\n' + body + '\n\n'


def run_shards(argv, cfg):
    ## Splits the games over processes (Linux, where an append to the shared PGN / PSV file is one write). Shard i of n
    ## plays every n-th pair from pair i, so openings and game numbers are those of a single process
    n = -(-cfg['concurrency'] // SHARD_GAMES)
    shards = [subprocess.Popen([sys.executable, os.path.abspath(__file__)] + argv + [
                  '-concurrency', str(cfg['concurrency'] // n + (i < cfg['concurrency'] % n)), '-shard', str(i), str(n)])
              for i in range(n)]
    sys.exit(max([abs(s.wait()) for s in shards]))


def run_match(cfg):
    specs  = cfg['engines']
    # without -openings every game starts from the initial position
    opens  = cfg.get('openings', {})
    book   = load_book(opens['file']) if 'file' in opens else ['startpos']
    order  = list(range(len(book)))
    if opens.get('order', 'random') == 'random':
        random.Random(cfg.get('srand', 0)).shuffle(order)
    start  = int(opens.get('start', 1)) - 1
    per    = 1 if cfg['games'] == 1 else 2   # games per opening
    pairs  = cfg['rounds'] if per == 2 else cfg['rounds']
    total  = cfg['rounds'] * cfg['games']
    pgn    = cfg.get('pgnout', {}).get('file')
    psv    = cfg.get('psvout', {}).get('file')
    if psv and os.path.dirname(psv):
        os.makedirs(os.path.dirname(psv), exist_ok=True)
    lock   = threading.Lock()
    first, step = cfg['shard']
    nextp  = [first]
    procs  = []
    tcs    = ' / '.join(s.get('tc', '') + (' st=' + s['st'] if 'st' in s else '') +
                        (' nodes=' + s['nodes'] if 'nodes' in s else '') for s in specs)
    adj    = (cfg.get('resign'), cfg.get('draw'))
    if pgn and os.path.dirname(pgn):
        os.makedirs(os.path.dirname(pgn), exist_ok=True)

    def play_pair(k, engines, adjudicator):
        start_sfen = opening_sfen(book[order[(start + k) % len(book)]])
        for g in range(per):
            game_no = per * k + g + 1
            if game_no > total:
                return
            # game 2k-1: first engine is White (gote); game 2k: first engine is Black (sente)
            first_white = g == 0 if per == 2 else k % 2 == 0
            white, black = (engines[0], engines[1]) if first_white else (engines[1], engines[0])
            ws, bs = (specs[0], specs[1]) if first_white else (specs[1], specs[0])
            with lock:
                print('Started game %d of %d (%s vs %s)' % (game_no, total, ws['name'], bs['name']), flush=True)
            res = None
            rows = [] if psv else None
            for e, colour in ((white, 'White'), (black, 'Black')):
                try:
                    e.new_game()
                except EngineError as error:
                    # an engine failed outside a move (start, isready): that side loses
                    dis = str(error) == 'disconnect'
                    res = ('0-1' if e is white else '1-0',
                           ('%s disconnects' if dis else "%s's connection stalls") % colour,
                           'abandoned' if dis else 'stalled', [], start_sfen)
                    break
            if res is None:
                res = play_game({cshogi.WHITE: white, cshogi.BLACK: black},
                                {cshogi.WHITE: Clock(ws), cshogi.BLACK: Clock(bs)},
                                start_sfen, adjudicator, cfg['maxmoves'], rows)
            result, reason, term, record, start_sfen = res
            data = psv_bytes(rows, result, term) if psv else b''
            with lock:
                if data:
                    with open(psv, 'ab') as fout:
                        fout.write(data)
                if pgn:
                    with open(pgn, 'a', encoding='utf-8') as fout:
                        fout.write(pgn_text(game_no, ws['name'], bs['name'], result, term, record, start_sfen, tcs))
                print('Finished game %d (%s vs %s): %s {%s}' % (game_no, ws['name'], bs['name'], result, reason), flush=True)
            # a stalled or dead engine is restarted for the next game (no stale output)
            if term in ('stalled', 'abandoned'):
                for e in (white, black):
                    e.quit()

    def worker():
        engines = []
        for s in specs:
            cmd, cwd = engine_command(s)
            engines.append(Engine(cmd, cwd, s['options'], s.get('name', 'engine')))
        with lock:
            procs.extend(engines)
        adjudicator = Adjudicator(*adj)
        try:
            warmed, failed = False, 0
            while True:
                with lock:
                    k = nextp[0]
                    nextp[0] += step
                if k >= pairs:
                    return
                if not warmed:
                    Engine.warm(engines)
                    warmed = True
                try:
                    play_pair(k, engines, adjudicator)
                    failed = 0
                except Exception:
                    # Costs this pair, not the slot for the rest of the workload
                    traceback.print_exc()
                    failed += 1
                    if failed == 5:
                        raise
                    for e in engines:
                        e.quit()
        finally:
            for e in engines:
                e.quit()

    threads = [threading.Thread(target=worker) for _ in range(max(1, cfg['concurrency']))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()


def bench_one(cmd, cwd, options, depth, out, loaded):
    e = Engine(cmd, cwd, options, 'bench')
    waited = False
    try:
        e.new_game()
        # Every copy loads before any searches, so the speed is that of a fully loaded machine
        waited = True
        loaded.wait()
        # The bench reads nodes from the last info line. A YaneuraOu-style engine holds a PV line that comes
        # sooner than PvInterval ms after the previous one and may send another line at the end of the search,
        # so which line comes last, and its node count, depends on speed (192 copies at once, an emulator).
        # PvInterval 0 sends every PV at once, as the engine's own bench does, so the count is the same everywhere
        if 'PvInterval' in e.names:
            e.send('setoption name PvInterval value 0')
        e.new_game()
        nodes, ms = 0, 0.0
        for p in BENCH_POSITIONS:
            e.send('usinewgame')
            e.send('isready')
            e.until('readyok', READY_S)
            e.send('position ' + p)
            t0 = time.time()
            e.send('go depth %d' % depth)
            info = {}
            for l in e.until('bestmove', FIXED_MOVE_S):
                if l.startswith('info '):
                    parse_info(l, info)
            ms += (time.time() - t0) * 1000
            nodes += info.get('nodes', 0)
        out.append((nodes, int(nodes * 1000 / max(ms, 1))))
    except Exception as error:
        # Any failure counts the copy as failed (an uncaught one would drop its line). The reason and the exit
        # code go to stderr, which the worker shows on a failed bench: "Failed to Execute Benchmark" alone did
        # not tell a crash from a stall
        rc = e.proc.poll() if e.proc else None
        print('bench copy failed: %s %s rc %s' % (type(error).__name__, error, rc), file=sys.stderr, flush=True)
        out.append((None, None))
    finally:
        if not waited:
            loaded.wait()
        e.quit()


def run_benchmark(cmd, cwd, options, threads, depth=BENCH_DEPTH):
    ## threads copies at once (NPS under load). -> list of (nodes, nps)
    out, ts = [], []
    loaded = threading.Barrier(threads)
    for _ in range(threads):
        t = threading.Thread(target=bench_one, args=(cmd, cwd, options, depth, out, loaded))
        t.start()
        ts.append(t)
    for t in ts:
        t.join()
    return out


def check_bench_positions():
    for p in BENCH_POSITIONS:
        opening_sfen(p)


if __name__ == '__main__':
    utils.raise_file_limit()
    sys.stdout.reconfigure(errors='replace')
    if len(sys.argv) > 1 and sys.argv[1] == 'bench':
        p = argparse.ArgumentParser()
        p.add_argument('bench'); p.add_argument('--cmd', required=True)
        p.add_argument('--options', default=''); p.add_argument('--threads', type=int, default=1)
        p.add_argument('--depth', type=int, default=BENCH_DEPTH)
        a = p.parse_args()
        opts = dict(o.split('=', 1) for o in shlex.split(a.options))
        cmd = os.path.abspath(a.cmd)
        for nodes, nps in run_benchmark([cmd], os.path.dirname(cmd), opts, a.threads, a.depth):
            print('%s nodes %s nps' % (nodes, nps))
    else:
        cfg = parse_cli(sys.argv[1:])
        if os.name == 'posix' and cfg['concurrency'] > SHARD_GAMES:
            run_shards(sys.argv[1:], cfg)
        run_match(cfg)
