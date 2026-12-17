# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #
#                                                                           #
#   OpenBench is a chess engine testing framework by Andrew Grant.          #
#   <https://github.com/AndyGrant/OpenBench>  <andrew@grantnet.us>          #
#                                                                           #
#   OpenBench is free software: you can redistribute it and/or modify       #
#   it under the terms of the GNU General Public License as published by    #
#   the Free Software Foundation, either version 3 of the License, or       #
#   (at your option) any later version.                                     #
#                                                                           #
#   OpenBench is distributed in the hope that it will be useful,            #
#   but WITHOUT ANY WARRANTY; without even the implied warranty of          #
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the           #
#   GNU General Public License for more details.                            #
#                                                                           #
#   You should have received a copy of the GNU General Public License       #
#   along with this program.  If not, see <http://www.gnu.org/licenses/>.   #
#                                                                           #
# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #

import argparse
import copy
import cpuinfo
import hashlib
import importlib
import json
import lzma
import math
import multiprocessing
import os
import platform
import psutil
import queue
import re
import requests
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib3
import uuid
import zipfile

from subprocess import PIPE, Popen, call, STDOUT
from itertools import combinations_with_replacement
from concurrent.futures import ThreadPoolExecutor

## Local imports must only use "import x", never "from x import ..."
## Local imports must also be done in reload_local_imports()

import bench
import genfens
import isa_detector
import pgn_util
import uarch_detector
import utils

## Local imports from client are an exception

from client import BadVersionException
from client import url_join
from client import try_forever

## Basic configuration of the Client. These timeouts can be changed at will

CLIENT_VERSION   = 62 # Client version to send to the Server
TIMEOUT_HTTP     = 30 # Timeout in seconds for HTTP requests
TIMEOUT_ERROR    = 60 # Timeout in seconds when any errors are thrown
TIMEOUT_WORKLOAD = 60 # Timeout in seconds between workload requests
REPORT_INTERVAL  = 30 # Seconds between reports to the Server
FINAL_REPORT_WAITS = [0, 15, 30, 60, 120, 240, 480, 900] # Seconds before each try of a workload's last report
NOISY_LIMIT = 0.15 # A pooled pair whose nps is off the workload's median pair by more than this (natural log) is dropped
NOISY_MIN   = 3    # Pairs with an nps needed before any pair is dropped

# A bundle's main binaries are built for this AVX-512 set (Zen 4 / Ice Lake on). A CPU lacking any of it plays
# the bundle's <name>-avx2 build instead, when the bundle lists one, and otherwise skips the engine
BUNDLE_AVX512 = ['AVX512BW', 'AVX512VL', 'AVX512VNNI', 'AVX512VBMI', 'AVX512VBMI2', 'AVX512IFMA']
IS_ARM64      = platform.machine().lower() in ('aarch64', 'arm64')

IS_WINDOWS = platform.system() == 'Windows' # Don't touch this
IS_LINUX   = platform.system() != 'Windows' # Don't touch this

# Match runner processes of the current workload. Their process trees are killed when it ends,
# so engines are never killed by executable name (local binaries may be in use elsewhere)
RUNNERS = []
RUNNERS_LOCK = threading.Lock()

# Overlapped workloads (Linux; OB_OVERLAP=0 turns it off): the next workload is asked for once the current one launched its
# last pooled pair, and its pairs take the slots that the current one's tail frees. why: 12-06 192-core boxes lost about
# 20-25 % to workload ends: the last pairs of a workload left most slots idle, and the next workload's two benches ran on
# an idle box (two low 10-minute bins per 70-minute workload; runs/arch/ob-aws-20261205/README.md in the cyfamate repo).
# All workloads take slots from one pool; a test is benched once, on an idle machine, and its speeds reused (SCALE_CACHE)
OVERLAP      = IS_LINUX and os.environ.get('OB_OVERLAP', '1') != '0'
MAX_INFLIGHT = 3                       # workloads in flight: the newest launching, the one before in its tail, and one more
                                       # still sending its last report (FINAL_REPORT_WAITS retries take up to 31 minutes)
BENCH_FAILS  = {}                      # Test id : (failed benches, time of the last), see bench_failed()
SLOT_POOL    = None                    # threading.BoundedSemaphore over the pooled slots, shared by the workloads in flight
SLOT_COUNT   = 0
ACTIVE       = 0                       # workloads benching or playing
ACTIVE_CV    = threading.Condition()
SCALE_CACHE  = {}                      # (test id, dev, base) : (dev nps, base nps)

# Names of local binaries: no path separators, no leading dot
LOCAL_NAME = re.compile(r'^[A-Za-z0-9_+-][A-Za-z0-9_.+-]{0,63}$')


class Configuration:

    ## Handles configuring the worker with the server. This means collecting
    ## information about the system, as well as holding any of the command line
    ## arguments provided. Lastly, a Configuration() object holds the Workload

    def __init__(self, args):

        # Basic init of every piece of System specific information
        self.compilers      = {}
        self.git_tokens     = {}
        self.cpu_flags      = []
        self.cpu_flags_all  = []
        self.cpu_name       = ''
        self.isa_name       = ''
        self.uarch_name     = ''
        self.os_name        = platform.system()
        self.os_ver         = platform.release()
        self.python_ver     = platform.python_version()
        self.mac_address    = hex(uuid.getnode()).upper()[2:]
        self.logical_cores  = psutil.cpu_count(logical=True)
        self.physical_cores = psutil.cpu_count(logical=False)
        self.ram_total_mb   = psutil.virtual_memory().total // (1024 ** 2)
        self.huge_pages     = 'UNKNOWN'
        self.machine_name   = 'None'
        self.machine_id     = 'None'
        self.secret_token   = 'None'
        self.syzygy_max     = 2
        self.blacklist      = []
        self.local_engines  = []
        self.bundles        = {} # Engine -> base URL of its served bundle (see bundle_base)
        self.bundle_sums    = {} # Base URL -> { file : sha256 } from its SHA256SUMS
        self.fastchess_ver  = None

        self.process_args(args)   # Rest of the command line settings
        self.check_requirements() # Checks for Make, and g++ or clang++
        self.init_client()        # Create folder structure and verify Syzygy
        self.validate_setup()     # Check the threads and sockets values provided

    def process_args(self, args):

        # Extract all of the options
        self.username    = args.username
        self.password    = args.password
        self.server      = args.server
        self.threads     = int(args.threads) if args.threads != 'auto' else self.physical_cores
        self.sockets     = int(args.nsockets)
        self.identity    = args.identity if args.identity else 'None'
        self.syzygy_path = args.syzygy   if args.syzygy   else None
        self.fleet       = args.fleet    if args.fleet    else False
        self.noisy       = args.noisy    if args.noisy    else False
        self.focus       = args.focus    if args.focus    else []
        self.only        = args.only     if args.only     else []
        self.cli_options = args.cli_options

        # Prebuilt engines kept on this machine: --local-engine NAME=DIR, and books: --local-books DIR
        self.local_dirs  = dict(x.split('=', 1) for x in (args.local_engine or []))
        self.local_books = args.local_books
        for name, path in self.local_dirs.items():
            if not os.path.isdir(path):
                print('[Error] --local-engine %s: %s is not a directory' % (name, path))
                sys.exit()

    def check_requirements(self):

        # USI engines from --local-engine or a served bundle need no build tools (usi_runner.py plays them).
        # Which engines the server offers is known only later: server_configure_worker() exits if none is playable
        need_tools = False

        # Verify that we have make installed
        print('\nLooking for Make... [v%s]' % locate_utility('make', force_exit=need_tools, report_error=need_tools))

        # Look for either g++ or clang++
        gcc_ver       = locate_utility('g++', force_exit=False, report_error=False)
        clang_ver     = locate_utility('clang++', force_exit=False, report_error=False)
        self.cxx_comp = 'g++' if gcc_ver else 'clang++' if clang_ver else None
        if self.cxx_comp:
            print('Looking for C++ Compiler... [%s v%s]' % (self.cxx_comp, locate_utility(self.cxx_comp)))

        # Cannot build fastchess nor observe CPU flags
        if not self.cxx_comp and need_tools:
            print ('[Error] Unable to locate C++ Compiler (g++ or clang++)')
            sys.exit()

        if not self.cxx_comp:
            print ('[Note] No C++ Compiler: only local USI engines can be played')

    def init_client(self):

        # Use Client.py's path as the base pathway
        os.chdir(os.path.dirname(os.path.abspath(__file__)))

        # Ensure the folder structure for ease of coding
        for folder in ['PGNs', 'Engines', 'Networks', 'Books']:
            if not os.path.isdir(folder):
                os.mkdir(folder)

        # Check until we stop finding valid N-man tables
        if self.syzygy_path:
            while validate_syzygy_exists(self, self.syzygy_max+1):
                self.syzygy_max = self.syzygy_max + 1

        # 1-man and 2-man tables are not a thing
        if self.syzygy_max < 3:
            self.syzygy_max = 0

        # Report highest complete depth that we found
        print('Looking for Syzygy... [%d-Man]' % (self.syzygy_max))

    def validate_setup(self):

        assert self.threads >= self.sockets
        assert self.threads % self.sockets == 0
        assert min(self.threads, self.sockets) >= 1

    def scan_for_compilers(self, data):

        print ('\nScanning for Compilers...')

        # For each engine, attempt to find a valid compiler
        for engine, build_info in data.items():

            # Local engines are never built
            if build_info.get('local'): continue

            # Try to find at least one working compiler
            for compiler in build_info['compilers']:

                # Compilers may require a specific version
                if '>=' in compiler:
                    compiler, version = compiler.split('>=')
                    version = tuple(map(int, version.split('.')))
                else: version = (0, 0, 0)

                # Try to confirm this compiler is present, and new enough
                try:
                    match = get_version(compiler)
                    if tuple(map(int, match.split('.'))) >= version:
                        print('%-16s | %-8s (%s)' % (engine, compiler, match))
                        self.compilers[engine] = (compiler, match)
                        break
                except: continue # Unable to execute compiler

            # Report missing engines in case the User is not expecting it
            if engine not in self.compilers:
                print('%-16s | Missing %s' % (engine, data[engine]['compilers']))

    def scan_for_private_tokens(self, data):

        print ('\nScanning for Private Tokens...')

        # For each engine, attempt to find a valid compiler
        for engine, build_info in data.items():

            # Public engines don't need access tokens
            if not build_info['private']: continue

            # Private engines expect a credentials.engine file for the main repo
            has_token = os.path.exists('credentials.%s' % (engine.replace(' ', '').lower()))
            print('%-16s | %s' % (engine, ['Missing', 'Found'][has_token]))
            if has_token: self.git_tokens[engine] = True

    def scan_for_local_engines(self, data):

        print ('\nScanning for Local Engines...')

        # Local engines we were given a directory for, and can play: USI via usi_runner.py, UCI via fastchess
        self.local_engines = []
        usi_ok = None
        for engine, build_info in data.items():
            if not build_info.get('local'): continue
            if build_info.get('protocol') == 'usi':
                usi_ok = usi_runner_ready() if usi_ok is None else usi_ok
                playable = usi_ok
            else:
                playable = self.fastchess_ver

            # No --local-engine directory: the engine's build path may name a bundle to download from
            base = bundle_base(build_info.get('path', ''))
            if engine not in self.local_dirs and base and LOCAL_NAME.match(engine):
                self.local_dirs[engine] = os.path.join('Engines', 'bundle-' + engine)
                self.bundles[engine]    = base
                os.makedirs(self.local_dirs[engine], exist_ok=True)

            if engine in self.local_dirs and playable:
                self.local_engines.append(engine)
            print('%-16s | %s' % (engine, self.local_dirs.get(engine, 'Missing') if playable else 'No match runner'))

    def scan_for_cpu_flags(self, data):

        print('\nScanning for CPU Flags...')

        # Get all flags, and for sanity uppercase them
        info   = cpuinfo.get_cpu_info()
        actual = [x.replace("_", "").replace(".", "").upper() for x in info.get('flags', [])]

        # Set the CPU name which has to be done via global
        self.cpu_name = info.get('brand_raw', info.get('brand', 'Unknown'))

        # This should cover virtually all compiler flags that we would care about
        desired  = ['POPCNT', 'BMI2']
        desired += ['SSSE3', 'SSE41', 'SSE42', 'SSE4A', 'AVX', 'AVX2', 'FMA']
        desired += ['AVX512VNNI', 'AVX512BW', 'AVX512DQ', 'AVX512F']

        # Add any custom flags from the OpenBench configs, just in case we missed one
        requested = set(sum([info['cpuflags'] for engine, info in data.items()], []))
        for flag in [x for x in requested if x not in desired]: desired.append(flag)
        self.cpu_flags = [x for x in desired if x in actual]
        self.cpu_flags_all = actual

        # Report the results of our search, including any "missing flags
        print ('Found   |', ' '.join(self.cpu_flags))
        print ('Missing |', ' '.join([x for x in desired if x not in actual]))

    def determine_isa(self):

        print('\nDetermining ISA...')

        # Match the machine to a Stockfish-style ISA using our C++ compiler
        self.isa_name = isa_detector.detect_isa(self.cxx_comp) if self.cxx_comp else 'Unknown'
        print('Found   | %s' % (self.isa_name))

    def determine_uarch(self):

        print('\nDetermining micro-architecture...')

        # Match the machine to a micro-architecture using the CPU's family and model
        self.uarch_name = uarch_detector.detect_uarch()
        print('Found   | %s' % (self.uarch_name))

    def determine_huge_pages(self):

        # Linux reports e.g. "always [madvise] never", with the active mode bracketed
        try:
            with open('/sys/kernel/mm/transparent_hugepage/enabled') as fin:
                match = re.search(r'\[(\w+)\]', fin.read())
                self.huge_pages = match.group(1) if match else 'UNKNOWN'
        except OSError:
            self.huge_pages = 'UNKNOWN'

def request_never_sent(error):

    # True only when a requests error shows the request never reached the server: no DNS
    # answer, no TCP connection, or a TLS handshake that failed on the certificate. Anything
    # later (read timeout, reset, a non-JSON reply) may follow a request the server counted.

    if isinstance(error, requests.exceptions.ConnectTimeout):
        return True

    if isinstance(error, requests.exceptions.SSLError):
        return 'CERTIFICATE_VERIFY_FAILED' in str(error)

    if isinstance(error, requests.exceptions.ConnectionError) and error.args:
        reason = getattr(error.args[0], 'reason', None)
        return isinstance(reason, urllib3.exceptions.NewConnectionError)

    return False

class ServerReporter:

    ## Handles reporting things to the server, which are not intended to send a great
    ## deal of information back. Reports to the server can hit various endpoints, with
    ## differing payloads. Payloads must always include the machine id, and secret token

    @staticmethod
    def report(config, endpoint, payload, files=None):

        payload['machine_id'] = config.machine_id
        payload['secret']     = config.secret_token

        target   = utils.url_join(config.server, endpoint)
        response = requests.post(target, data=payload, files=files, timeout=TIMEOUT_HTTP * (4 if files else 1))

        # Check for a json repsone, to look for Client Version Errors
        try: as_json = response.json()
        except: return response

        # Throw all the way back to the client.py
        if 'Bad Client Version' in as_json.get('error', ''):
            raise BadVersionException()

        # Some fatal error, forcing us out of the Workload
        if 'error' in as_json:
            raise utils.OpenBenchFatalWorkerException(as_json['error'])

        return response

    @staticmethod
    def report_nps(config, dev_nps, base_nps):

        payload = {
            'nps'      : (dev_nps + base_nps) // 2,
            'dev_nps'  : int(dev_nps),
            'base_nps' : int(base_nps),
        }

        return ServerReporter.report(config, 'clientSubmitNPS', payload)

    @staticmethod
    def report_build_fail(config, branch, output):

        branch_name = config.workload['test'][branch]['name']
        engine_name = config.workload['test'][branch]['engine']
        final_name  = '[%s] %s' % (engine_name, branch_name)

        payload = {
            'test_id'    : config.workload['test']['id'],
            'error'      : '%s build failed' % (final_name),
            'logs'       : output,
        }

        return ServerReporter.report(config, 'clientSubmitError', payload)

    @staticmethod
    def report_engine_error(config, error, pgn=None):

        payload = {
            'test_id'    : config.workload['test']['id'],
            'error'      : error,
            'logs'       : pgn,
        }

        return ServerReporter.report(config, 'clientSubmitError', payload)

    @staticmethod
    def report_bad_bench(config, error):

        payload = {
            'test_id'    : config.workload['test']['id'],
            'error'      : error,
        }

        return ServerReporter.report(config, 'clientBenchError', payload)

    @staticmethod
    def report_results(config, batches):

        payload = {

            'test_id'      : config.workload['test']['id'],
            'result_id'    : config.workload['result']['id'],

            'trinomial'    : [0, 0, 0],       # LDW
            'pentanomial'  : [0, 0, 0, 0, 0], # LL DL DD DW WW

            'crashes'      : 0, # " disconnect" or "connection stalls"
            'timelosses'   : 0, # " loses on time "
            'illegals'     : 0, # " illegal move "

            'spsa_delta'   : '', # JSON dump of the delta vector for SPSA, otherwise empty
        }

        for batch in batches:
            payload['trinomial'  ]  = [x+y for x,y in zip(payload['trinomial'  ], batch['trinomial'  ])]
            payload['pentanomial']  = [x+y for x,y in zip(payload['pentanomial'], batch['pentanomial'])]
            payload['crashes'    ] += batch['crashes'   ]
            payload['timelosses' ] += batch['timelosses']
            payload['illegals'   ] += batch['illegals'  ]

        # Collapse into a JSON friendly format for Django
        payload['trinomial'  ] = ' '.join(map(str, payload['trinomial'  ]))
        payload['pentanomial'] = ' '.join(map(str, payload['pentanomial']))

        if config.workload['test']['type'] == 'SPSA':

            # Server expects a delta vector, already ordered by Parameter index
            ordered_parameters = sorted(config.workload['spsa'].items(), key=lambda kv: kv[1]['index'])
            ordered_delta = [0] * len(ordered_parameters)
            ordered_grad  = [0] * len(ordered_parameters)
            unit_sums     = {}

            for batch in batches:

                # Pairs can be added one at a time, or in bulk
                result = batch['trinomial'][2] - batch['trinomial'][0]
                unit_sums[batch['runner_idx']] = unit_sums.get(batch['runner_idx'], 0) + result

                for index, (name, param) in enumerate(ordered_parameters):
                    delta = param['r'] * param['c'] * result * param['flip'][batch['runner_idx']]
                    ordered_delta[index] = ordered_delta[index] + delta
                    ordered_grad[index]  = ordered_grad[index] + result * param['flip'][batch['runner_idx']]

            payload['spsa_delta'] = json.dumps(ordered_delta)

            # For per-parameter z-scores on the server: z = sum(result x flip) / sqrt(sum(result^2)).
            # Every game a runner plays in a workload uses that runner's one flip vector, so the
            # independent unit is the runner: square each runner's summed result, not each batch's.
            payload['spsa_grad']  = json.dumps(ordered_grad)
            payload['spsa_r2']    = str(sum(x * x for x in unit_sums.values()))

        return ServerReporter.report(config, 'clientSubmitResults', payload)

    @staticmethod
    def report_heartbeat(config):

        payload = {
            'test_id' : config.workload['test']['id']
        }

        return ServerReporter.report(config, 'clientHeartbeat', payload)

    @staticmethod
    def report_nps_stats(config, stats):

        payload = {
            'test_id'          : config.workload['test']['id'],
            'result_id'        : config.workload['result']['id'],
            'dev_nodes'        : int(stats['dev' ]['nodes'      ]),
            'dev_time'         : int(stats['dev' ]['time'       ]),
            'dev_time_scaled'  : int(stats['dev' ]['time_scaled']),
            'base_nodes'       : int(stats['base']['nodes'      ]),
            'base_time'        : int(stats['base']['time'       ]),
            'base_time_scaled' : int(stats['base']['time_scaled']),
        }

        return ServerReporter.report(config, 'clientSubmitNPSStats', payload)

    @staticmethod
    def report_pgn(config, compressed_pgn_text):

        payload = {
            'test_id'      : config.workload['test']['id'],
            'result_id'    : config.workload['result']['id'],
            'book_index'   : config.workload['test']['book_index'],
            'Content-Type' : 'application/octet-stream',
        }

        files = {
            'file' : ('games.pgn', compressed_pgn_text)
        }

        return ServerReporter.report(config, 'clientSubmitPGN', payload, files)

class MatchRunner:

    ## Handles building the very long string of arguments that need to be passed
    ## to match runner in order to launch a set of games. Operates on the Configuration,
    ## and a small number of secondary arguments that are not housed in the Configuration

    @staticmethod
    def is_usi(config):
        return config.workload['test']['dev'].get('protocol', 'uci') == 'usi'

    @staticmethod
    def executable(config):

        # USI (shogi) games are played by usi_runner.py, which takes fastchess-style flags
        if MatchRunner.is_usi(config):
            return '%s usi_runner.py' % (shlex.quote(sys.executable.replace('\\', '/')))

        return ['fastchess-ob.exe', './fastchess-ob'][IS_LINUX]

    @staticmethod
    def basic_settings(config):

        if MatchRunner.is_usi(config):
            return '-variant shogi'

        # Assume Fischer if FRC, 960, or FISCHER appears in the Opening Book
        book_name = config.workload['test']['book']['name'].upper()
        is_frc    = 'FRC' in book_name or '960' in book_name or 'FISCHER' in book_name
        variant   = ['standard', 'fischerandom'][is_frc]

        # Always include -recover, -variant, and -testEnv
        return '-recover -variant %s -testEnv' % variant

    @staticmethod
    def concurrency_settings(config, pair=None):

        is_datagen      = config.workload['test']['type'] == 'DATAGEN'
        no_reverse      = is_datagen and not config.workload['test']['play_reverses']
        games_per_round = 1 if no_reverse else 2

        # A pooled task plays one game pair (see complete_workload)
        if pair is not None:
            return '-concurrency 1 -rounds 1 -games %d' % (games_per_round)

        return '-concurrency %d -rounds %d -games %d' % (
            config.workload['distribution']['concurrency-per'],
            config.workload['distribution']['rounds-per-runner'],
            games_per_round,
        )

    @staticmethod
    def adjudication_settings(config):

        # All three possible adjudication settings
        win_adj    = config.workload['test']['win_adj'   ]
        draw_adj   = config.workload['test']['draw_adj'  ]
        syzygy_adj = config.workload['test']['syzygy_adj']

        # Empty, unless specified in the settings
        win_flags    = ['', '-resign ' + win_adj ][win_adj  != 'None']
        draw_flags   = ['', '-draw '   + draw_adj][draw_adj != 'None']
        syzygy_flags = ''

        # Set the tb path if we have them, and are allowed to use them
        if syzygy_adj != 'DISABLED' and config.syzygy_max:
            syzygy_flags = '-tb %s' % (config.syzygy_path.replace('\\', '\\\\'))

        # We would only get a test we can do; specify a limit if needed
        if syzygy_adj != 'DISABLED' and syzygy_adj != 'OPTIONAL':
            syzygy_flags += ' -tbpieces %s' % (syzygy_adj.split('-')[0])

        return '%s %s %s' % (win_flags, draw_flags, syzygy_flags)

    @staticmethod
    def book_settings(config, runner_idx, pair=None):

        # DATAGEN creates their own book
        if config.workload['test']['type'] == 'DATAGEN':

            # -repeat might not be applied, so handle the book offsets
            no_reverse = not config.workload['test']['play_reverses']
            pairs      = config.workload['distribution']['rounds-per-runner'] // 2
            start      = 1 + (runner_idx * pairs * (1 + no_reverse))
            return '-openings file=Books/openbench.genfens.epd format=epd order=sequential start=%d' % (start)

        # Can handle EPD and PGN Books, which must be specified
        book_name   = config.workload['test']['book']['name']

        # No book (USI tests may have none): the runner starts every game from the initial position
        if book_name.upper() == 'NONE':
            return ''
        book_suffix = book_name.split('.')[-1]

        # Start position is determined partially by runner index. A runner plays rounds-per-runner rounds of 2 games, one opening
        # each, while the server moves book_index by rounds-per-runner // 2 per runner: the offset from 1 is doubled so that
        # back-to-back workloads do not replay half of each other's openings
        rounds = config.workload['distribution']['rounds-per-runner']
        start  = 1 + 2 * (config.workload['test']['book_index'] - 1) + runner_idx * rounds

        # A pooled task plays pair k of its runner copy: the opening that copy would have used for its k-th pair
        start += pair or 0

        return '-openings file=Books/%s format=%s order=random start=%d -srand %d' % (
            book_name, book_suffix, start, config.workload['test']['book_seed'])

    @staticmethod
    def engine_settings(config, command, branch, scale_factor, runner_idx):

        # Extract configuration from the Workload
        options = bundle_options(config, branch)
        engine  = config.workload['test'][branch]['engine']
        syzygy  = config.workload['test']['syzygy_wdl']

        # Human-readable name, and scale the time control
        name    = command.replace('.exe', '')
        control = scale_time_control(config.workload, scale_factor, branch)

        # Set the SyzygyPath if we have them, and are allowed to use them
        if syzygy != 'DISABLED' and config.syzygy_max:
            options += ' SyzygyPath=%s' % (config.syzygy_path.replace('\\', '\\\\'))

        # Set a SyzygyProbeLimit if we may only use up-to N-Man
        if syzygy != 'DISABLED' and syzygy != 'OPTIONAL':
            options += ' SyzygyProbeLimit=%s' % (syzygy.split('-')[0])

        # Add any of the custom SPSA settings
        if config.workload['test']['type'] == 'SPSA':
            for param, data in config.workload['spsa'].items():
                options += ' %s=%s' % (param, str(data[branch][runner_idx]))

        # Join options together in format expected by match runner
        options = ' option.'.join([''] + re.findall(r'"[^"]*"|\S+', options))
        proto   = config.workload['test'][branch].get('protocol', 'uci')

        # Local engines run in place, from their own directory
        if config.workload['test'][branch].get('local'):
            folder, binary = os.path.split(command.replace('\\', '/'))
            return '-engine dir=%s cmd=%s proto=%s %s%s name=%s-%s' % (
                shlex.quote(folder), shlex.quote(binary), proto, control, options, engine, branch)

        return '-engine dir=Engines/ cmd=./%s proto=%s %s%s name=%s-%s' % (command, proto, control, options, engine, branch)

    @staticmethod
    def pgnout_settings(config, timestamp, runner_idx, pair=None):
        match_line = '^info string pgncomment .*'
        return '-pgnout file=%s seldepth=true nodes=true match_line=%s' % (
            MatchRunner.pgn_name(config, timestamp, runner_idx, pair), shlex.quote(match_line))

    @staticmethod
    def update_results(results, line):

        # Given any game #, find the other in the pair
        def game_to_pair(g):
            return (g, g+1) if g % 2 else (g-1, g)

        # Find the Pentanomial index given a game pair
        def pair_to_penta(r1, r2):
            lookup = { '0-1' : 0, '1/2-1/2' : 1, '1-0' : 2 }
            return lookup[r1] + 2 - lookup[r2]

        # Find the Trinomial indices, from our POV, for a give game pair
        def pair_to_trinomial(r1, r2):
            lookup = { '0-1' : 0, '1/2-1/2' : 1, '1-0' : 2 }
            return lookup[r1], 2 - lookup[r2]

        # Extract the game # and result str from a match runner output line
        def parse_finished_game(line):
            tokens = line.split()
            return int(tokens[2]), tokens[6]

        # Parse for errors resulting in adjudication
        reason = line.split(':')[1]
        results['crashes'   ] += 'disconnect' in reason or 'stalls' in reason
        results['timelosses'] += 'on time' in reason
        results['illegals'  ] += 'illegal' in reason

        # Parse Game # and result, and save
        game, result = parse_finished_game(line)
        results['games'][game] = result

        # Check to see if the Pair has finished
        first, second = game_to_pair(game)
        if first not in results['games'] or second not in results['games']:
            return

        # Get the indices for the Pentanomial, and the two for Trinomial
        p = pair_to_penta(results['games'][first], results['games'][second])
        t1, t2 = pair_to_trinomial(results['games'][first], results['games'][second])

        # Update everything
        results['trinomial'  ][t1] += 1
        results['trinomial'  ][t2] += 1
        results['pentanomial'][p ] += 1

        # Clean up results['games']
        del results['games'][first]
        del results['games'][second]

    @staticmethod
    def kill_everything(config, dev_process, base_process, runners=None):

        # The runners' process trees hold every engine this workload started (runners: the workload's own list, so
        # one workload never ends another's games). Under the lock, so a pooled task cannot launch a runner after
        # this sweep (abort_flag is set before every call that aborts)
        runners = RUNNERS if runners is None else runners
        with RUNNERS_LOCK:
            while runners:
                kill_process_tree(runners.pop())

        # Never kill local binaries by name: the same executable may be running elsewhere on this machine
        if config.workload['test']['dev'].get('local') or config.workload['test']['base'].get('local'):
            return

        # Nor while another workload plays (OVERLAP): it runs the same binaries
        with ACTIVE_CV:
            if ACTIVE > 1:
                return

        if IS_LINUX:
            utils.kill_process_by_name('fastchess-ob')

        if IS_WINDOWS:
            utils.kill_process_by_name('fastchess-ob.exe')

        utils.kill_process_by_name(dev_process)
        utils.kill_process_by_name(base_process)

    @staticmethod
    def pgn_name(config, timestamp, runner_idx, pair=None):

        test_id   = int(config.workload['test']['id'])
        result_id = int(config.workload['result']['id'])

        # Format: <Test>-<Result>-<Time>-<Index>.pgn, or <Test>-<Result>-<Time>-<Index>-<Pair>.pgn for a pooled task
        if pair is not None:
            return 'PGNs/%d.%d.%d.%d.%d.pgn' % (test_id, result_id, timestamp, runner_idx, pair)
        return 'PGNs/%d.%d.%d.%d.pgn' % (test_id, result_id, timestamp, runner_idx)


class PGNHelper:

    @staticmethod
    def slice_pgn_file(file):

        if not os.path.isfile(file):
            reason = 'Unable to find %s. Match runner exited with no finished games.' % (file)
            raise utils.OpenBenchMisssingPGNException(reason)

        with open(file) as pgn:

            while True:

                headers = list(iter(lambda: pgn.readline().rstrip(), ''))
                moves   = list(iter(lambda: pgn.readline().rstrip(), ''))

                if not headers or not moves:
                    break

                yield (headers, moves)

    @staticmethod
    def get_pgn_header(sliced_headers, header):
        for line in sliced_headers:
            if line.startswith('[%s ' % header):
                return line.split('"')[1]

    @staticmethod
    def get_error_reason(sliced_headers):

        reason = PGNHelper.get_pgn_header(sliced_headers, 'Termination')

        if reason and 'abandoned' in reason:
            return 'Disconnect'

        if reason and 'stalled' in reason:
            return 'Stalled'

        if reason and 'illegal' in reason:
            return 'Illegal Move'

    @staticmethod
    def pretty_format(headers, moves):
        return '\n'.join(headers + [''] + moves)

class ResultsReporter(object):

    ## Handles idle looping while reading from the results Queue that the match runner
    ## workers place results into. Once finished, this class can be used to collect
    ## all of the errors in the PGN, and send htem back to the server.

    def __init__(self, config, tasks, results_queue, abort_flag):
        self.config        = config
        self.tasks         = tasks
        self.results_queue = results_queue
        self.abort_flag    = abort_flag

    def process_until_finished(self):

        self.last_report = 0
        self.pending     = []
        self.unsent      = False
        self.nps         = [] # nps of every pooled pair this workload, for drop_noisy()
        self.noisy       = 0

        # Don't report until finished, for BULK SPSA tests
        self.bulk = self.config.workload['test']['type'] == 'SPSA'
        self.bulk = self.bulk and self.config.workload['reporting_type'] == 'BULK'

        # Block up-to 5 seconds to get a new result
        def get_next_result():
            try: return self.results_queue.get(timeout=5)
            except queue.Empty: return False

        # Collect results until all Tasks are done
        while any(not task.done() for task in self.tasks):

            result = get_next_result()
            if result:
                self.take(result)

            # Send results, or a heartbeat, every REPORT_INTERVAL seconds until done
            if self.send_results(report_interval=REPORT_INTERVAL):
                return

            # Kill everything if openbench.exit is created. A bulk workload holds every game until
            # its last report, so it plays out instead; the main loop exits at the workload boundary.
            if os.path.isfile('openbench.exit') and not self.bulk:
                return self.abort_flag.set()

        # Exhaust the Results Queue completely since Tasks are done
        while True:
            result = get_next_result()
            if result:
                self.take(result)
            else:
                break

        # Send any remaining results immediately. A bulk (SPSA) workload sends all of its games in
        # this one report, so a failed try loses the whole workload. Try again while the failure
        # shows the request never reached the server (DNS, TCP connect, TLS handshake); never after
        # a failure that may follow a counted request (read timeout, dropped reply), to avoid counting twice.
        for wait in FINAL_REPORT_WAITS:
            time.sleep(wait)
            self.unsent = False
            if self.send_results(report_interval=0, final_report=True) is not None:
                break
            if not self.pending or not self.unsent:
                break
            print ('[Note] Final report never reached the server, trying again...')

    def take(self, result):
        self.pending.append(result)
        if result.get('nps'):
            self.nps.append(result['nps'])

    def drop_noisy(self):

        # A pair whose nps is off the workload's median pair by more than NOISY_LIMIT played at another
        # effective time control: the last pairs of a workload run faster once the other slots are idle
        # (house PC: last game +30..74% nps), and other load on the machine slows or speeds a pair.
        # The median is over the pairs seen so far: all of them for a bulk workload, which sends once.
        if len(self.nps) < NOISY_MIN:
            return

        ref  = statistics.median(self.nps)
        keep = [r for r in self.pending if not r.get('nps') or abs(math.log(r['nps'] / ref)) <= NOISY_LIMIT]

        if len(keep) < len(self.pending):
            off = ['%+.0f%%' % (100 * (r['nps'] / ref - 1)) for r in self.pending if r not in keep]
            print ('[Note] Dropped %d noisy pairs of %d (nps %s off the median pair %d)' % (
                len(off), len(self.pending), ' '.join(off), ref))

        self.noisy  += len(self.pending) - len(keep)
        self.pending = keep

    def send_results(self, report_interval, final_report=False):

        # Do not send more often than report_interval dictates
        if self.last_report + report_interval > time.time():
            return False

        try:

            # Drop noisy pairs right before they would be counted
            if self.pending and (final_report or not self.bulk):
                self.drop_noisy()

            # Heartbeat when no results, or still awaiting bulk results
            if not self.pending or (self.bulk and not final_report):
                response = ServerReporter.report_heartbeat(self.config).json()
                self.last_report = time.time()

            else: # Send all of the queued Results at once
                response = ServerReporter.report_results(self.config, self.pending).json()
                self.last_report = time.time()
                self.pending = []

            # If the test ended, kill all tasks
            if 'stop' in response:
                self.abort_flag.set()

            # Signal an exit if the test ended
            return 'stop' in response

        except (BadVersionException, utils.OpenBenchFatalWorkerException):
            raise

        except Exception as error:
            traceback.print_exc()
            print ('[Note] Failed to upload results to server...')
            self.last_report = time.time()
            self.unsent = request_never_sent(error)

    def send_errors(self, pgn_files):

        # The PGN names given to the match runners (MatchRunner.pgn_name)
        for fname in pgn_files:

            # For any game with weird Termination, report it
            for header, moves in PGNHelper.slice_pgn_file(fname):
                error = PGNHelper.get_error_reason(header)
                if error:
                    as_str = PGNHelper.pretty_format(header, moves)
                    ServerReporter.report_engine_error(self.config, error, as_str)


def get_version(program):

    for opt in [ '--version', 'version', '-v', '-version' ]:
        try:
            process = Popen([program, opt], stdout=PIPE, stderr=PIPE)
            stdout  = process.communicate()[0].decode('utf-8')
            return re.search(r'\d+\.\d+(\.\d+)?', stdout).group()
        except: pass

    raise Exception('All attempts to get the version of %s failed' % (program))

def compare_versions(program_path, min_version_str):

    if not program_path:
        return None

    version_str = get_version(program_path)

    if not version_str:
        return None

    program_ver = tuple(map(int, version_str.split('.')))
    minimum_ver = tuple(map(int, min_version_str.split('.')))
    return version_str if program_ver >= minimum_ver else None

def kill_process_tree(process):

    # Children first, so none of them is orphaned and missed
    try:
        procs = psutil.Process(process.pid).children(recursive=True) + [psutil.Process(process.pid)]
    except psutil.Error:
        return

    for proc in procs:
        try: proc.kill()
        except psutil.Error: pass

def locate_local_engine(config, engine, name):

    # <dir>/<name>.exe, <dir>/<name>, or <dir>/<name>/ holding exactly one executable
    if engine not in config.local_dirs or not LOCAL_NAME.match(name):
        return None

    # Bundle engines on an ARM CPU play the bundle's <name>-arm64 build; on an x86 CPU without the AVX-512 set,
    # the <name>-avx2 build. Either is fetched like the main build, and a bundle without it skips the engine
    if engine in config.bundles and IS_ARM64:
        print ('ARM64 CPU: playing the bundle build %s-arm64' % name)
        name += '-arm64'

    elif engine in config.bundles and not all(flag in config.cpu_flags_all for flag in BUNDLE_AVX512):
        print ('No AVX-512 set (%s): playing the bundle build %s-avx2' % (' '.join(BUNDLE_AVX512), name))
        name += '-avx2'

    path = os.path.join(config.local_dirs[engine], name)
    for candidate in (path + '.exe', path):
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)

    if os.path.isdir(path):
        suffix = '.exe' if IS_WINDOWS else ''
        found  = [f for f in os.listdir(path) if os.path.isfile(os.path.join(path, f)) and f.endswith(suffix)
                  and (IS_WINDOWS or os.access(os.path.join(path, f), os.X_OK))]
        if len(found) == 1:
            return os.path.abspath(os.path.join(path, found[0]))

    # Bundle engines: download the binary from the served bundle
    if engine in config.bundles:
        if fetched := bundle_fetch(config, engine, name + ('.exe' if IS_WINDOWS else '')):
            if not IS_WINDOWS: os.chmod(fetched, 0o755)
            return os.path.abspath(fetched)

    return None

def usi_runner_ready():

    # usi_runner.py checks the shogi rules with cshogi, so without it every USI bench fails and the
    # worker skips each test it is given. Checked in a child, as usi_runner.py runs, and installed once if missing
    check = lambda: subprocess.run([sys.executable, '-c', 'import cshogi'], capture_output=True).returncode == 0
    if check():
        return True

    print('[Note] usi_runner.py needs the cshogi package; running: %s -m pip install cshogi' % (sys.executable))
    try: subprocess.run([sys.executable, '-m', 'pip', 'install', 'cshogi'], timeout=900)
    except Exception as error: print('[Note] pip failed: %s' % (error))

    if check():
        return True

    print('[Error] cshogi is not installed, so no USI (shogi) engine is offered. Install it into the Python that runs')
    print('        this worker (%s -m pip install cshogi), then restart the worker' % (sys.executable))
    return False

def bundle_base(path):

    # An engine bundle is a directory of prebuilt files behind one URL, with a SHA256SUMS list:
    # "gh:OWNER/REPO/TAG" (a GitHub release; short enough for the 64-character build path) or "https://..."
    if re.fullmatch(r'gh:[\w.-]+/[\w.-]+/[\w.+-]+', path):
        return 'https://github.com/%s/%s/releases/download/%s' % tuple(path[3:].split('/'))
    if path.startswith('https://'):
        return path.rstrip('/')
    return None

def bundle_net_name(path):

    # Last component of an EvalDir path, Windows or POSIX
    return re.split(r'[\\/]', path.rstrip('\\/'))[-1]

def bundle_options(config, branch):

    # Bundle engines: EvalDir names a net directory on its owner's disk. Here that directory sits beside
    # the binary (prepare_bundle_nets), and the engine resolves a relative EvalDir from its own directory
    options = config.workload['test'][branch]['options']
    if config.workload['test'][branch]['engine'] in config.bundles:
        options = re.sub(r'\bEvalDir=(\S+)', lambda m: 'EvalDir=' + bundle_net_name(m.group(1)), options)
    return options

def bundle_fetch(config, engine, fname):

    # Download <base>/<fname> into the bundle directory. Only files listed in <base>/SHA256SUMS are taken,
    # and only when the download's sha256 matches the list. Returns the path, or None if not listed
    base = config.bundles[engine]
    if not LOCAL_NAME.match(fname):
        return None

    sums = config.bundle_sums.get(base, {})
    if fname not in sums: # Fetch the list once per session, and again whenever it lacks a file
        text = requests.get(base + '/SHA256SUMS', timeout=TIMEOUT_HTTP)
        text.raise_for_status()
        rows = [line.split(None, 1) for line in text.text.splitlines() if line.strip()]
        sums = config.bundle_sums[base] = { name.strip().lstrip('*') : sha.lower() for sha, name in rows }

    if fname not in sums:
        return None

    print ('Fetching %s/%s' % (base, fname))
    dest, digest = os.path.join(config.local_dirs[engine], fname), hashlib.sha256()
    part, stalls = dest + '.part', 0

    # Large files over slow links: a dropped stream resumes from the .part file (HTTP Range),
    # and only five failures in a row without new bytes give up
    while True:
        have = os.path.getsize(part) if os.path.exists(part) else 0
        try:
            headers = { 'Range' : 'bytes=%d-' % (have) } if have else {}
            with requests.get(base + '/' + fname, stream=True, timeout=TIMEOUT_HTTP, headers=headers) as response:
                if have and response.status_code == 416: break # .part already holds the whole file
                response.raise_for_status()
                with open(part, 'ab' if response.status_code == 206 else 'wb') as fout:
                    for chunk in response.iter_content(1 << 20):
                        fout.write(chunk)
            break

        except requests.exceptions.RequestException as error:
            grew   = os.path.exists(part) and os.path.getsize(part) > have
            stalls = 0 if grew else stalls + 1
            if stalls >= 5: raise
            print ('[Note] %s interrupted at %d MB (%s), resuming' % (fname, os.path.getsize(part) >> 20 if os.path.exists(part) else 0, type(error).__name__))
            time.sleep(5 * (stalls + 1))

    with open(part, 'rb') as fin:
        while chunk := fin.read(1 << 20):
            digest.update(chunk)

    if digest.hexdigest() != sums[fname]:
        os.remove(dest + '.part')
        raise Exception('Bundle file %s does not match its sha256' % (fname))

    os.replace(dest + '.part', dest)
    return dest

def apply_bundle_defaults(config):

    # A test may leave options (e.g. the net) to an engine_options.txt beside its owner's binary. A bundle
    # carries them as <name>.options, one line of USI options, listed in SHA256SUMS like any file.
    # Options the test sets itself win
    for branch in ['dev', 'base']:

        test   = config.workload['test'][branch]
        engine = test['engine']
        if engine not in config.bundles or not LOCAL_NAME.match(test['name'] + '.options'):
            continue

        # A list that names the binary was uploaded with its .options, if it has one: no request then
        fname = test['name'] + '.options'
        path  = os.path.join(config.local_dirs[engine], fname)
        sums  = config.bundle_sums.get(config.bundles[engine], {})
        known = any(name.startswith(test['name']) for name in sums) and fname not in sums
        if not os.path.isfile(path) and (known or not bundle_fetch(config, engine, fname)):
            continue

        with open(path) as fin:
            defaults = fin.read().split()
        keys = { option.split('=', 1)[0] for option in test['options'].split() }
        test['options'] = ' '.join([d for d in defaults if d.split('=', 1)[0] not in keys] + test['options'].split())

def prepare_bundle_nets(config):

    # Bundle engines get the net directory their EvalDir names, from <base>/<name>.zip, unpacked beside the binary
    for branch in ['dev', 'base']:

        engine = config.workload['test'][branch]['engine']
        if engine not in config.bundles: continue

        for path in re.findall(r'\bEvalDir=(\S+)', config.workload['test'][branch]['options']):

            name = bundle_net_name(path)
            dest = os.path.join(config.local_dirs[engine], name)
            if os.path.isdir(dest): continue

            if not (zip_path := bundle_fetch(config, engine, name + '.zip')):
                config.blacklist.append(config.workload['test']['id'])
                raise Exception('Net %s for %s is not in its bundle' % (name, engine))

            with zipfile.ZipFile(zip_path) as zip_file:
                if any(os.path.isabs(f) or '..' in re.split(r'[\\/]', f) for f in zip_file.namelist()):
                    raise Exception('Bundle file %s.zip has unsafe paths' % (name))
                shutil.rmtree(dest + '.part', ignore_errors=True)
                zip_file.extractall(dest + '.part')

            os.replace(dest + '.part', dest)
            os.remove(zip_path)

def prepare_local_book(config):

    # "local:<file>" books are copied from --local-books, and then sha-checked like any download
    book   = config.workload['test']['book']
    source = book['source'] or ''
    if not source.startswith('local:') or os.path.exists(os.path.join('Books', book['name'])):
        return

    fname = source[len('local:'):]
    path  = os.path.join(config.local_books or '', fname)
    if not config.local_books or not LOCAL_NAME.match(fname) or not os.path.isfile(path):
        # Without a --local-books copy, take the book from a served engine bundle
        path = next((p for engine in config.bundles if (p := bundle_fetch(config, engine, fname))), None)

    if not path:
        raise utils.OpenBenchCorruptedBookException('Local book %s not found in --local-books or a bundle' % (fname))

    shutil.copyfile(path, os.path.join('Books', book['name']))

def locate_utility(util, force_exit=True, report_error=True):

    try: return get_version(util)

    except Exception:
        if report_error: print('[Error] Unable to locate %s' % (util))
        if force_exit: sys.exit()

def set_runner_permissions():

    # No fastchess-ob when only USI engines are played (server_configure_fastchess)
    if not os.path.isfile('fastchess-ob'):
        return

    status = os.system('sudo -n chmod 777 fastchess-ob > /dev/null 2>&1')

    if status != 0:
        status = os.system('chmod 777 fastchess-ob > /dev/null 2>&1')

    if status != 0:
        print ('[ERROR] Unable to set execute permissions on fastchess-ob')


def cleanup_client():

    SECONDS_PER_DAY   = 60 * 60 * 24
    SECONDS_PER_WEEK  = SECONDS_PER_DAY * 7

    file_age = lambda x: time.time() - os.path.getmtime(x)

    for file in os.listdir('PGNs'):
        if file_age(os.path.join('PGNs', file)) > SECONDS_PER_DAY:
            os.remove(os.path.join('PGNs', file))

    # Engine bundles are directories (Engines/bundle-<engine>), kept and sha256-checked by bundle_fetch().
    # os.remove() on a directory raises, which would fail every workload request once the bundle is a day old.
    for file in os.listdir('Engines'):
        path = os.path.join('Engines', file)
        if os.path.isfile(path) and file_age(path) > SECONDS_PER_DAY:
            os.remove(path)

    for file in os.listdir('Networks'):
        if file_age(os.path.join('Networks', file)) > SECONDS_PER_WEEK:
            os.remove(os.path.join('Networks', file))

def validate_syzygy_exists(config, K):

    letters = ['', 'Q', 'R', 'B', 'N', 'P']

    # Generate many potential K[] v K[], including all valid ones
    candidates = ['K%svK%s' % (''.join(lhs), ''.join(rhs))
        for N in range(1, K - 1)
            for lhs in combinations_with_replacement(letters, N)
                for rhs in combinations_with_replacement(letters, K - N - 2)]

    # Syzygy does LHS having more pieces first, stronger pieces second
    def valid_filename(name):
        for i, letter in enumerate(letters[1:]):
            name = name.replace(letter, str(9 - i))
        lhs, rhs = name.replace('K', '9').split('v')
        return int(lhs) >= int(rhs) and name != 'KvK'

    # See if file exists in (any of) the paths
    def has_filename(paths, name):
        for path in paths:
            if os.path.isfile(os.path.join(path, name + '.rtbw')):
                return True
        return False

    # Split paths, using ":" on Unix, and ";" on Windows
    paths = config.syzygy_path.split(':' if IS_LINUX else ';')

    # Check to see if each Syzygy File exists as desired
    for filename in list(filter(valid_filename, set(candidates))):
        if not has_filename(paths, filename):
            return False

    return True


def scale_time_control(workload, scale_factor, branch):

    # Extract everything from the workload dictionary
    time_control  = workload['test'][branch]['time_control']

    # Searching for Nodes or Depth time controls ("N=", "D=")
    pattern = r'(?P<mode>((N))|(D))=(?P<value>(\d+))'
    results = re.search(pattern, time_control.upper())

    # No scaling is needed for fixed nodes or fixed depth games
    if results:
        mode, value = results.group('mode', 'value')
        return 'tc=inf %s=%s' % ({'N' : 'nodes', 'D' : 'depth'}[mode], value)

    # Searching for MoveTime or Fixed Time Controls ("MT=")
    pattern = r'(?P<mode>(MT))=(?P<value>(\d+))'
    results = re.search(pattern, time_control.upper())

    # Scale the time based on this machine's NPS. Add a time Margin to avoid time losses.
    if results:
        mode, value = results.group('mode', 'value')
        return 'st=%.2f timemargin=250' % ((float(value) * scale_factor / 1000))

    # Searching for "X/Y+Z" time controls
    pattern = r'(?P<moves>(\d+/)?)(?P<base>\d*(\.\d+)?)(?P<inc>\+(\d+\.)?\d+)?'
    results = re.search(pattern, time_control)
    moves, base, inc = results.group('moves', 'base', 'inc')

    # Strip the trailing and leading symbols
    moves = None if moves == '' else moves.rstrip('/')
    inc   = 0.0  if inc   is None else inc.lstrip('+')

    # Scale the time based on this machine's NPS
    base = float(base) * scale_factor
    inc  = float(inc ) * scale_factor

    # Format the time control for match runner
    if moves is None:
        return 'tc=%.2f+%.2f timemargin=250' % (base, inc)
    return 'tc=%d/%.2f+%.2f timemargin=250' % (int(moves), base, inc)

def find_pgn_error(reason, command):

    pgn_file = command.split('-pgnout file=')[1].split()[0]
    with open(pgn_file, 'r') as fin:
        data = fin.readlines()

    reason = reason.split('{')[1]
    for ii in range(len(data) - 1, -1, -1):
        if reason in data[ii]:
            break

    pgn = ""
    while "[Event " not in data[ii]:
        pgn = data[ii] + pgn
        ii = ii - 1
    return data[ii] + pgn


def determine_scale_factor(config, dev_name, base_name, key=None):

    # Run the benchmarks and compute the scaling NPS value. An overlapped workload (key) reuses the speeds its test was
    # benched at on this machine this session: a bench beside running games would read them low
    if key is not None and key in SCALE_CACHE:
        dev_nps, base_nps = SCALE_CACHE[key]
        print ('\nBenchmarks of this test reused: dev %d nps, base %d nps' % (dev_nps, base_nps))
    else:
        dev_nps  = safe_run_benchmarks(config, 'dev' , dev_name )
        base_nps = safe_run_benchmarks(config, 'base', base_name)
        if key is not None:
            SCALE_CACHE[key] = (dev_nps, base_nps)
    ServerReporter.report_nps(config, dev_nps, base_nps)

    dev_factor = base_factor = None

    # No scaling: the time control is played as written (benchmarks still run and are reported)
    if config.workload['test']['scale_method'] == 'NONE':
        factor = 1.0
        print ('\nScale Factor (None): %.4f' % (factor))

    # Scaling is only done relative to the Dev Engine
    elif config.workload['test']['scale_method'] == 'DEV':
        factor = config.workload['test']['scale_nps'] / dev_nps
        print ('\nScale Factor (Using Dev): %.4f' % (factor))

    # Scaling is only done relative to the Base Engine. When Dev and Base are one binary run with one option set, both
    # benchmarks measure that one speed, and their geometric mean halves the variance a single noisy benchmark adds to the clock
    elif config.workload['test']['scale_method'] == 'BASE':
        same   = dev_name == base_name and bundle_options(config, 'dev') == bundle_options(config, 'base')
        factor = config.workload['test']['scale_nps'] / ((dev_nps * base_nps) ** 0.5 if same else base_nps)
        print ('\nScale Factor (Using Base): %.4f%s' % (factor, ' (Dev = Base binary: mean of both benchmarks)' if same else ''))

    # Scaling is done using an average of both Engines
    else:
        dev_factor  = config.workload['test']['scale_nps'] / dev_nps
        base_factor = config.workload['test']['scale_nps'] / base_nps
        factor      = (dev_factor + base_factor) / 2
        print ('\nScale Factor (Using Dev ): %.4f' % (dev_factor))
        print ('Scale Factor (Using Base): %.4f' % (base_factor))
        print ('Scale Factor (Using Both): %.4f' % (factor))

    return factor

## Functions interacting with the OpenBench server that establish the initial
## connection and then make simple requests to retrieve Workloads as json objects

def server_configure_fastchess(config):

    # Without a C++ compiler only USI engines can be played, and they do not use fastchess
    if not config.cxx_comp:
        config.fastchess_ver = None
        return

    # USI engines do not need it either: a failed fetch or build leaves the worker playing them,
    # rather than retrying forever before the first workload
    try:
        server_configure_match_runner(config, 'fastchess', build_fastchess_in_dir)
    except BadVersionException:
        raise
    except Exception as error:
        print ('[Note] fastchess unavailable (%r): only USI engines can be played' % error)
        config.fastchess_ver = None

def server_configure_match_runner(config, name, build_func):

    # OpenBench Server holds the runner repo and git-ref
    print ('\nConfiguring %s...' % name)
    print ('> Requesting %s configuration from openbench' % name)
    target  = url_join(config.server, 'clientMatchRunnerVersionRef')
    payload = { 'username' : config.username, 'password' : config.password }
    data    = requests.post(target, data=payload, timeout=TIMEOUT_HTTP).json()

    # Might already have a sufficiently new Fastchess binary
    print ('> Checking for existing %s-ob binary' % name)
    runner_path = os.path.join(os.getcwd(), '%s-ob' % name)
    runner_path = utils.check_for_engine_binary(runner_path)
    acceptable_ver = compare_versions(runner_path, data['%s_min_version' % name])

    if acceptable_ver:
        print ('> Found %s-ob v%s' % (name, acceptable_ver))
        setattr(config, '%s_ver' % name, acceptable_ver)
        return

    # Download a .zip archive of the git-ref from the specified repo
    repo_url, repo_ref = data['%s_repo_url' % name], data['%s_repo_ref' % name]
    print ('> Downloading %s from %s' % (repo_ref, repo_url))
    response = requests.get(url_join(repo_url, 'archive', '%s.zip' % repo_ref), timeout=TIMEOUT_HTTP)
    response.raise_for_status()

    with tempfile.TemporaryDirectory() as temp_dir:

        # Move the .zip contents into a temporary .zip file
        with tempfile.NamedTemporaryFile(delete=False) as tmp_file:
            tmp_file.write(response.content)
            temp_zip_path = tmp_file.name

        # Extract the .zip file into our local directory
        with zipfile.ZipFile(temp_zip_path, 'r') as zip_ref:
            zip_ref.extractall(temp_dir)

        # Prepare to build, using the root folder of the extracted files as the cwd
        print ('> Extracting and building %s %s' % (name, repo_ref))
        runner_dir = os.path.join(temp_dir, os.listdir(temp_dir)[0])
        bin_path   = os.path.join(runner_dir, name)

        build_func(config, runner_dir)

        # Somehow we built runner but failed to find the binary
        if not utils.check_for_engine_binary(bin_path):
            raise OpenBenchMatchRunnerBuildFailedException()

        # Append .exe if needed, and then report the match runner version that was built
        binary  = utils.check_for_engine_binary(bin_path)
        version = get_version(binary)
        setattr(config, '%s_ver' % name, version)
        print ('> Finished building v%s' % version)

        # Move the finished match runner binary to the Client's Root directory
        out_path = os.path.join(os.getcwd(), os.path.basename(binary).replace(name, '%s-ob' % name))
        shutil.move(binary, out_path)

def build_fastchess_in_dir(config, runner_dir):
    print ('> Using C++ compiler %s...' % config.cxx_comp)

    # Execute the build, using our C++ compiler, and record any output
    make_cmd    = ['make', '-j%d' % config.threads, 'CXX=%s' % config.cxx_comp] # -j bounded by the threads given to the client
    process     = subprocess.Popen(make_cmd, cwd=runner_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    comp_output = process.communicate()[0].decode('utf-8')

    # Make threw an error, and thus failed to build
    if process.returncode:
        print ('\nFailed to build fastchess\n\nCompiler Output:')
        for line in comp_output.split('\n'):
            print ('> %s' % (line))
        raise OpenBenchMatchRunnerBuildFailedException()

def server_configure_worker(config):

    # Server tells us how to build or obtain binaries
    target = utils.url_join(config.server, 'clientGetBuildInfo')
    data   = requests.get(target, timeout=TIMEOUT_HTTP).json()

    config.scan_for_compilers(data)      # Public engine build tools
    config.scan_for_private_tokens(data) # Private engine access tokens
    config.scan_for_local_engines(data)  # Prebuilt engines found on this machine, or served as bundles
    config.scan_for_cpu_flags(data)      # For executing binaries

    # Nothing to play: no compiler for public engines, and no local or bundled USI engine
    if not config.cxx_comp and not config.local_engines:
        print ('[Error] No C++ Compiler (g++ or clang++), and no local or bundled engine to play')
        sys.exit()
    config.determine_isa()               # Stockfish-style ISA of this machine
    config.determine_uarch()             # Micro-architecture of this machine, e.g. zen4
    config.determine_huge_pages()        # Transparent Huge Pages mode of this machine
    config.machine_id = None             # None, until registration occurs for a session

    system_info = {
        'compilers'      : config.compilers,      # Key: Engine, Value: (Compiler, Version)
        'tokens'         : config.git_tokens,     # Key: Engine, Value: True, for tokens we have
        'cpu_flags'      : config.cpu_flags,      # List of CPU flags found in the Client or Server
        'cpu_name'       : config.cpu_name,       # Raw CPU name as per py-cpuinfo
        'isa_name'       : config.isa_name,       # Stockfish-style ISA, e.g. x86-64-avx2
        'uarch_name'     : config.uarch_name,     # Micro-architecture, e.g. zen4, or Unknown
        'os_name'        : config.os_name,        # Should be Windows, Linux, or Darwin
        'os_ver'         : config.os_ver,         # Release version of the OS
        'python_ver'     : config.python_ver,     # Python version running the Client
        'mac_address'    : config.mac_address,    # Used to softly verify the Machine IDs
        'logical_cores'  : config.logical_cores,  # Logical cores, to differentiate hyperthreads
        'physical_cores' : config.physical_cores, # Physical cores, to differentiate hyperthreads
        'ram_total_mb'   : config.ram_total_mb,   # Total RAM on the system, to avoid over assigning
        'huge_pages'     : config.huge_pages,     # Transparent Huge Pages: always, madvise, never, or UNKNOWN
        'machine_id'     : config.machine_id,     # Assigned value, or None. Will be replaced if wrong
        'machine_name'   : config.identity,       # Optional pseudonym for the machine, otherwise None
        'concurrency'    : config.threads,        # Threads to use to play games
        'sockets'        : config.sockets,        # Match runner copies, usually equal to Socket count
        'syzygy_max'     : config.syzygy_max,     # Whether or not the machine has Syzygy support
        'noisy'          : config.noisy,          # Whether our results are unstable for time-based workloads
        'focus'          : config.focus,          # List of engines we have a preference to help
        'only'           : config.only,           # List of engines we are willing to help, exclusively
        'cli_options'    : config.cli_options,    # Command line options except for credentials and server
        'cxx_comp'       : config.cxx_comp,       # C++ Compiler used to build Fastchess binaries
        'fastchess_ver'  : config.fastchess_ver,  # Fastchess Version, set during server_configure_fastchess()
        'local_engines'  : config.local_engines,  # Engines this machine holds prebuilt binaries for
        'client_ver'     : CLIENT_VERSION,        # Version of the Client, which the server may reject
    }

    payload = {
        'username'    : config.username,
        'password'    : config.password,
        'system_info' : json.dumps(system_info),
    }

    # Send all of this to the server, and get a Machine Id + Secret Token
    target   = utils.url_join(config.server, 'clientWorkerInfo')
    response = requests.post(target, data=payload, timeout=TIMEOUT_HTTP).json()

    # Throw all the way back to the client.py
    if 'Bad Client Version' in response.get('error', ''):
        raise BadVersionException();

    # The 'error' header is included if there was an issue
    if 'error' in response:
        raise utils.OpenBenchFatalWorkerException(response['error'])

    # Store machine_id, and the secret for this session
    config.machine_id   = response['machine_id']
    config.secret_token = response['secret']

def server_request_workload(config):

    print('\nRequesting Workload from Server...')

    bench_retries(config)
    payload  = { 'machine_id' : config.machine_id, 'secret' : config.secret_token, 'blacklist' : config.blacklist }
    target   = utils.url_join(config.server, 'clientGetWorkload')
    response = requests.post(target, data=payload, timeout=TIMEOUT_HTTP)

    # Server errors produce garbage back, which we should not alarm a user with
    try: response = response.json()
    except json.decoder.JSONDecodeError:
        raise utils.OpenBenchBadServerResponseException() from None

    # Throw all the way back to the client.py
    if 'Bad Client Version' in response.get('error', ''):
        raise BadVersionException();

    # Something very bad happened. Re-initialize the Client
    if 'error' in response:
        raise utils.OpenBenchFatalWorkerException(response['error'])

    # Log the start of a new Workload
    if 'workload' in response:
        dev_engine  = response['workload']['test']['dev' ]['engine']
        dev_name    = response['workload']['test']['dev' ]['name'  ]
        base_engine = response['workload']['test']['base']['engine']
        base_name   = response['workload']['test']['base']['name'  ]
        print('Workload [%s] %s vs [%s] %s\n' % (dev_engine, dev_name, base_engine, base_name))

    config.workload = response.get('workload', None)


def complete_workload(config, inflight=None):

    # Download the opening book, throws an exception on corruption
    prepare_local_book(config)
    apply_bundle_defaults(config)
    prepare_bundle_nets(config)
    utils.download_opening_book(
        config.workload['test']['book']['sha'   ],
        config.workload['test']['book']['source'],
        config.workload['test']['book']['name'  ],
    )

    # Download each NNUE file, throws an exception on corruption
    dev_network  = safe_download_network_weights(config, 'dev' )
    base_network = safe_download_network_weights(config, 'base')

    # Build or download each engine, or exit if an error occured
    dev_name  = safe_download_engine(config, 'dev' , dev_network )
    base_name = safe_download_engine(config, 'base', base_network)

    # Datagen creates a book on-the-fly
    if config.workload['test']['type'] == 'DATAGEN':
        safe_create_genfens_opening_book(config, dev_name)

    # Server knows how many copies of the match runner we should run
    runner_cnt      = config.workload['distribution']['runner-count']
    concurrency_per = config.workload['distribution']['concurrency-per']
    rounds_per      = config.workload['distribution']['rounds-per-runner']

    # USI games are pooled: one task per game pair, run on runner_cnt * concurrency_per slots, pair-major so every
    # runner copy advances evenly. A slot that ends early takes the next pair of any copy, so the workload's tail is
    # at most one pair long. A copy that holds all of its rounds left its slots idle until its slowest slot ended
    # (x24 12-05: 19-25 of 96 cores busy at workload ends, 75 / 96 on average). Results, options (SPSA) and openings
    # stay per copy (runner_idx). Engines start once per pair, about 1 s against a pair of a few minutes.
    pooled = MatchRunner.is_usi(config) and config.workload['test']['type'] != 'DATAGEN'
    if pooled:
        jobs  = [(x, k) for k in range(rounds_per) for x in range(runner_cnt)]
        slots = memory_slots(config, runner_cnt * concurrency_per, 2)
    else:
        jobs  = [(x, None) for x in range(runner_cnt)]
        slots = runner_cnt
        if MatchRunner.is_usi(config):
            games = memory_slots(config, runner_cnt * concurrency_per, 2)
            concurrency_per = config.workload['distribution']['concurrency-per'] = max(1, games // runner_cnt)

    # A pooled workload (in a thread of the main loop, OVERLAP) of a test this machine benched joins the workloads in
    # flight: its pairs take slots of the one shared pool as they free. Any other workload waits for an idle machine,
    # so its benches and games never share the cores with another workload's games
    global SLOT_POOL, SLOT_COUNT, ACTIVE
    overlap = OVERLAP and pooled and inflight is not None
    key     = (config.workload['test']['id'], dev_name, base_name) if overlap else None
    with ACTIVE_CV:
        while ACTIVE and not (key in SCALE_CACHE and SLOT_COUNT == slots):
            if inflight is not None and inflight.abort.is_set():
                return
            ACTIVE_CV.wait(timeout=5)
        ACTIVE += 1
        if overlap and SLOT_COUNT != slots:
            SLOT_POOL, SLOT_COUNT = threading.BoundedSemaphore(slots), slots

    try:
        # Scale time control based on the Engine's local NPS
        scale_factor = determine_scale_factor(config, dev_name, base_name, key)

        print () # Record this information
        print ('%d match runner copies' % (runner_cnt))
        print ('%d concurrent games per copy' % (concurrency_per))
        print ('%d total rounds per match runner copy\n' % (rounds_per))
        if pooled:
            print ('Pooled: %d game pairs on %d slots%s\n' % (len(jobs), slots, ' (overlapped)' if overlap else ''))

        # The workload's abort flag also holds its own runners, and when overlapped: the slot pool and the count of
        # pairs still to launch (the main loop asks for the next workload when it reaches 0)
        abort_flag = inflight.abort if inflight is not None else threading.Event()
        abort_flag.runners = []
        if overlap:
            abort_flag.pool, abort_flag.todo, abort_flag.launched = SLOT_POOL, len(jobs), inflight.launched

        # Launch and manage all of the match runner workers
        with ThreadPoolExecutor(max_workers=slots) as executor:

            timestamp  = time.time()
            results    = multiprocessing.Queue()

            tasks = [] # Create each of the match runner workers
            for x, k in jobs:
                cmd = build_runner_command(config, dev_name, base_name, scale_factor, timestamp, x, k)
                pgn = MatchRunner.pgn_name(config, timestamp, x, k) if pooled else None
                tasks.append(executor.submit(run_and_parse_runner, config, cmd, x, results, abort_flag, k, pgn))

            pgn_files = [MatchRunner.pgn_name(config, timestamp, x, k) for x, k in jobs]

            # Datagen rows leave during the workload too: one of a 384 thread machine runs for over an hour
            psv_stop, psv_pump = threading.Event(), None
            if MatchRunner.is_usi(config) and config.workload['test']['type'] == 'DATAGEN' and psv_upload_on(config):
                psv_pump = threading.Thread(target=psv_pump_run, args=(config, psv_stop), daemon=True)
                psv_pump.start()

            # Process the Queue until we exit, finish, or are told to stop by the server
            try:
                rr = ResultsReporter(config, tasks, results, abort_flag)
                rr.process_until_finished()

                # An exception in a runner's thread stays in its task: show it, or its games vanish without a word
                failed = [t.exception() for t in tasks if t.done() and not t.cancelled() and t.exception()]
                if failed:
                    print ('[Note] %d of %d match runners failed: %r' % (len(failed), len(tasks), failed[0]))

                # After an abort, pooled tasks that never launched have no PGN
                if abort_flag.is_set():
                    pgn_files = [f for f in pgn_files if os.path.isfile(f)]

                rr.send_errors(pgn_files)
                MatchRunner.kill_everything(config, dev_name, base_name, abort_flag.runners)

            # Kill everything during an Exception, but print it
            except (Exception, KeyboardInterrupt):
                abort_flag.set()
                MatchRunner.kill_everything(config, dev_name, base_name, abort_flag.runners)
                raise

            finally:
                psv_stop.set()
                if psv_pump: psv_pump.join()

    finally:
        with ACTIVE_CV:
            ACTIVE -= 1
            ACTIVE_CV.notify_all()

    # Datagen rows go to the server's buffer, then the owner's storage (see psv_spool)
    if MatchRunner.is_usi(config) and config.workload['test']['type'] == 'DATAGEN':
        psv_spool(config)

    # Submit NPS stats
    if config.workload['test']['type'] in ('SPRT', 'GAMES'):
        ServerReporter.report_nps_stats(config, pgn_util.collect_nps_stats(pgn_files, scale_factor))

    # Upload the PGN if requested
    if config.workload['test']['upload_pgns'] != 'FALSE':
        compact = config.workload['test']['upload_pgns'] == 'COMPACT'
        ServerReporter.report_pgn(config, pgn_util.compress_pgn_files(pgn_files, scale_factor, compact))

class Inflight(object):

    ## A workload played in a thread of its own (OVERLAP). launched is set once its last pooled pair launched, or the
    ## workload ended; an exception is kept for the main loop, which raises it there (run_openbench_worker)

    def __init__(self, config):
        self.config   = config
        self.abort    = threading.Event()
        self.launched = threading.Event()
        self.error    = None
        self.thread   = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try: complete_workload(self.config, self)
        except BaseException as error: self.error = error
        finally: self.launched.set()

def end_inflight(inflight):

    # Abort the workloads in flight and wait for their threads; each kills its own runners
    for work in inflight: work.abort.set()
    for work in inflight: work.thread.join()
    inflight.clear()

def safe_download_network_weights(config, branch):

    # Wraps utils.py:download_network()
    # May raise utils.OpenBenchCorruptedNetworkException

    engine   = config.workload['test'][branch]['engine' ]
    net_name = config.workload['test'][branch]['netname']
    net_sha  = config.workload['test'][branch]['network']
    net_path = os.path.join('Networks', net_sha)

    # Not all engines use Network files
    if not net_sha or net_sha == 'None':
        return None

    credentials = (config.server, config.username, config.password)
    utils.download_network(*credentials, engine, net_name, net_sha, net_path)

    return net_path

def safe_download_engine(config, branch, net_path):

    # Wraps utils.py:prepare_engine()

    engine      = config.workload['test'][branch]['engine']
    branch_name = config.workload['test'][branch]['name']
    commit_sha  = config.workload['test'][branch]['sha']
    source      = config.workload['test'][branch]['source']
    private     = config.workload['test'][branch]['private']

    # Local engines are found on this machine, never built
    if config.workload['test'][branch].get('local'):
        if not (path := locate_local_engine(config, engine, branch_name)):
            config.blacklist.append(config.workload['test']['id'])
            raise utils.OpenBenchSkipWorkloadException('Local binary %s for %s not found' % (branch_name, engine))
        return path

    bin_name = utils.engine_binary_name(engine, commit_sha, net_path)
    out_path = os.path.join('Engines', bin_name)

    make_path = config.workload['test'][branch]['build']['path']
    compiler  = config.compilers[engine][0]

    try:
        return utils.prepare_engine(engine, net_path, branch_name, source, make_path, out_path, private, compiler)

    except utils.OpenBenchBuildFailedException as error:

        print ('Failed to build %s-%s...\n\nCompiler Output:' % (engine, branch_name))
        for line in error.logs.split('\n'):
            print ('> %s' % (line))
        print ()

        config.blacklist.append(config.workload['test']['id'])
        ServerReporter.report_build_fail(config, branch, error.logs)
        raise

def safe_create_genfens_opening_book(config, dev_name):

    with open(os.path.join('Books', 'openbench.genfens.epd'), 'w') as fout:

        args = {
            'N'       : genfens.genfens_required_openings_each(config),
            'book'    : genfens.genfens_book_input_name(config),
            'seeds'   : config.workload['test']['genfens_seeds'],
            'extra'   : config.workload['test']['genfens_args'],
            'engine'  : os.path.join('Engines', dev_name),
            'threads' : config.threads,
            'output'  : fout,
        }

        try:
            if MatchRunner.is_usi(config): genfens.create_usi_random_book(args)
            else: genfens.create_genfens_opening_book(args)

        except utils.OpenBenchFailedGenfensException as error:
            ServerReporter.report_engine_error(config, error.message)
            raise

def bench_failed(config):

    # The cause may pass (memory, other load), and a test skipped for the session left a whole machine idle: try it
    # again after 30 minutes, then 1 hour, 2 hours, ... (see bench_retries)
    test = config.workload['test']['id']
    BENCH_FAILS[test] = (BENCH_FAILS.get(test, (0, 0))[0] + 1, time.time())
    config.blacklist.append(test)

def bench_retries(config):

    for test, (count, when) in BENCH_FAILS.items():
        if test in config.blacklist and time.time() - when > 1800 * 2 ** (count - 1):
            config.blacklist[:] = [x for x in config.blacklist if x != test]

def safe_run_benchmarks(config, branch, engine):

    name     = config.workload['test'][branch]['name']
    expected = int(config.workload['test'][branch]['bench'])
    binary   = os.path.join('Engines', engine)

    try:
        print('\nRunning %dx Benchmarks for %s' % (config.threads, name))
        if config.workload['test'][branch].get('protocol', 'uci') == 'usi':
            speed, nodes = run_usi_benchmark(config, branch, engine, expected)
        else:
            speed, nodes = bench.run_benchmark(binary, config.threads, 1, expected)

    except utils.OpenBenchBadBenchException as error:
        # Local / bundle engines are fixed binaries (a bundle exe is pinned by SHA256SUMS), so a failed bench
        # here points at this machine (CPU, OS, memory), not the test: skip the test on this machine and log
        # it, rather than clientBenchError, which ends the test for every worker
        if config.workload['test'][branch].get('local'):
            bench_failed(config)
            ServerReporter.report_engine_error(config, 'Bench failed, test skipped on this machine: ' + error.message)
        else:
            ServerReporter.report_bad_bench(config, error.message)
        raise

    print('Bench for %s is %d' % (name, nodes))
    print('Speed for %s is %d' % (name, speed))
    return speed


def memory_slots(config, want, engines):

    # The USI games (2 engines) or bench copies (1) that fit in this machine's memory, at most want
    if not IS_LINUX:
        return want

    net_mb = each_mb = 0
    for branch in ('dev', 'base'):
        options = bundle_options(config, branch)
        engine  = config.workload['test'][branch]['engine']
        hashes  = re.search(r'\b(?:USI_)?Hash=(\d+)', options)
        folder  = re.search(r'\bEvalDir=(\S+)', options)
        net     = os.path.join(getattr(config, 'local_dirs', {}).get(engine, ''), folder.group(1), 'nn.bin') if folder else ''
        net_mb  = max(net_mb, 1.6 * os.path.getsize(net) / 2**20 if os.path.isfile(net) else 1100)
        each_mb = max(each_mb, 200 + int(hashes.group(1) if hashes else 64))

    # With one shared net per machine 384 games need about 170 GB, so this only bites on machines with less, or where
    # neither /dev/shm nor the disk can hold the shared net
    shared = utils.shared_net_dir() is not None

    total = utils.memory_mb()[0]
    room  = 0.9 * total - (2 * net_mb if shared else 0)
    fits  = max(1, int(room / (engines * (each_mb + (0 if shared else net_mb)) + 80)))

    if fits < want:
        print ('[Note] Memory for %d of %d at once: %d MB, %d MB per engine%s' % (fits, want, total, each_mb, '' if shared else
               ' + %d MB of net, as neither /dev/shm nor /tmp has 3 GB to share it' % net_mb))
    return min(want, fits)

def run_usi_benchmark(config, branch, binary, expected):

    # USI has no "bench" command: usi_runner.py searches fixed positions to a fixed depth, on all threads at once
    copies = memory_slots(config, config.threads, 1)
    cmd  = [sys.executable, 'usi_runner.py', 'bench', '--cmd', binary, '--threads', str(copies),
            '--options', bundle_options(config, branch)]
    engine = os.path.basename(binary)

    # A failed bench skips the test on this machine (safe_run_benchmarks). 12-05: a 192-core box passed the dev
    # bench and failed the base bench of the same binary one workload after a clean one, so one failure is
    # tried once more; the reasons of the failed copies are printed either way
    for attempt in (1, 2):
        out  = subprocess.run(cmd, stdout=PIPE, stderr=STDOUT, timeout=1800).stdout.decode('utf-8', 'replace')
        runs = re.findall(r'^(\S+) nodes (\S+) nps', out, re.MULTILINE)
        if len(runs) == copies and all(n.isdigit() and s.isdigit() for n, s in runs):
            break
        why = re.findall(r'^bench copy failed: .*$', out, re.MULTILINE)
        print('[Note] %s bench: %d of %d copies done%s' % (engine, sum(n.isdigit() for n, s in runs), copies,
              '; ' + '; '.join(sorted(set(why))[:5]) if why else '; ' + out.strip()[-300:]))
        if attempt == 2:
            raise utils.OpenBenchBadBenchException('[%s] Failed to Execute Benchmark' % (engine))

    benches, speeds = [int(n) for n, s in runs], [int(s) for n, s in runs]
    if len(set(benches)) != 1:
        raise utils.OpenBenchBadBenchException('[%s] Non-Deterministic Benches' % (engine))

    if expected and expected != benches[0]:
        raise utils.OpenBenchBadBenchException('[%s] Wrong Bench: %d' % (engine, benches[0]))

    return sum(speeds) // len(speeds), benches[0]

def build_runner_command(config, dev_cmd, base_cmd, scale_factor, timestamp, runner_idx, pair=None):

    flags  = ' ' + MatchRunner.basic_settings(config)
    flags += ' ' + MatchRunner.concurrency_settings(config, pair)
    flags += ' ' + MatchRunner.adjudication_settings(config)
    flags += ' ' + MatchRunner.engine_settings(config, dev_cmd, 'dev', scale_factor, runner_idx)
    flags += ' ' + MatchRunner.engine_settings(config, base_cmd, 'base', scale_factor, runner_idx)
    flags += ' ' + MatchRunner.book_settings(config, runner_idx, pair)
    flags += ' ' + MatchRunner.pgnout_settings(config, timestamp, runner_idx, pair)

    # USI datagen writes its rows as PSV (40-byte rows), under OB_PSV_DIR (default PSV/), one file per runner copy
    if MatchRunner.is_usi(config) and config.workload['test']['type'] == 'DATAGEN':
        flags += ' -psvout file=%s' % (psv_name(config, timestamp, runner_idx))

    return MatchRunner.executable(config) + flags

def psv_root():
    return (os.environ.get('OB_PSV_DIR') or 'PSV').replace('\\', '/')

def psv_name(config, timestamp, runner_idx):
    return '%s/%d/%d.%d.%d.psv' % (psv_root(), int(config.workload['test']['id']), int(config.workload['result']['id']), timestamp, runner_idx)

# Datagen rows leave the worker for the server's buffer (clientSubmitPSV), from where the owner's relay keeps them
# (Scripts/psv_relay.py). OB_PSV_UPLOAD=1 sends them, 0 keeps them here as before; unset sends the rows of engines that
# came from a bundle (a guest machine) and keeps those of a --local-engine (the owner's machine, where training reads
# them). Every minute the files move to <OB_PSV_DIR>/upload/<test>/, in pieces of at most 8 MB, and leave from there as one
# xz file (about 1/3 of the size) once 8 MB of rows waited, or 15 min after the oldest. A file the server could not take
# stays for a later try. Files left by a workload that was cut short, or by an older client, are picked up as well
PSV_CHUNK = (8 << 20) // 40 * 40
PSV_SETTLE = 5 # Seconds without a write before a moved file is read: a runner may still hold it open
PSV_WAIT  = 900
PSV_HOLD  = [0] # No upload before this time: the server was full or did not answer

def psv_upload_on(config):
    flag = os.environ.get('OB_PSV_UPLOAD', '')
    return flag == '1' if flag in ('0', '1') else config.workload['test']['dev']['engine'] in config.bundles

def psv_pump_run(config, stop):
    while not stop.wait(60):
        psv_spool(config)

def psv_spool(config):

    if not psv_upload_on(config):
        return

    try:
        root = os.path.join(psv_root(), 'upload')
        os.makedirs(os.path.join(root, str(int(config.workload['test']['id']))), exist_ok=True)
        for test in filter(str.isdigit, os.listdir(root)):
            spool = os.path.join(root, test)
            psv_collect(os.path.join(psv_root(), test), spool)
            psv_collect(os.path.join(spool, 'rejected'), spool, PSV_CHUNK) # Rejected for its size by clients before 62
        psv_flush(config)
    except Exception: traceback.print_exc() # Rows stay where they are; the workload's results are not affected

def psv_collect(src_dir, spool, above=0):

    # Match runners append to their file once per game, and make it anew after it moved: the moved name is unique
    for name in (os.listdir(src_dir) if os.path.isdir(src_dir) else []):
        src = os.path.join(src_dir, name)
        if name.endswith('.psv') and os.path.getsize(src) > above:
            os.replace(src, os.path.join(spool, '%s.%d.big' % (name[:-4], time.time_ns())))

    # Cut into pieces the server takes, whole rows only: a runner killed mid-write leaves a partial last row
    for name in sorted(f for f in os.listdir(spool) if f.endswith('.big')):
        src = os.path.join(spool, name)
        if time.time() - os.path.getmtime(src) < PSV_SETTLE:
            continue
        pieces = []
        with open(src, 'rb') as fin:
            while len(raw := fin.read(PSV_CHUNK)) >= 40:
                pieces.append(os.path.join(spool, '%s.%d' % (name[:-4], len(pieces))))
                with open(pieces[-1] + '.part', 'wb') as fout:
                    fout.write(raw[:len(raw) // 40 * 40])
        for piece in pieces:
            os.utime(piece + '.part', (os.path.getatime(src), os.path.getmtime(src)))
            os.replace(piece + '.part', piece + '.psv')
        os.remove(src)

def psv_flush(config, budget=120):

    start = time.time()
    root  = os.path.join(psv_root(), 'upload')
    tests = sorted(int(d) for d in os.listdir(root) if d.isdigit()) if os.path.isdir(root) else []

    for test in tests:
        spool = os.path.join(root, str(test))
        while time.time() >= PSV_HOLD[0] and time.time() - start < budget:

            # Whole rows only: a runner killed mid-write leaves a partial last row
            files = sorted((os.path.getmtime(p), p, os.path.getsize(p) // 40 * 40) for f in os.listdir(spool)
                           if f.endswith('.psv') and os.path.isfile(p := os.path.join(spool, f)))
            if not files or (sum(f[2] for f in files) < PSV_CHUNK and time.time() - files[0][0] < PSV_WAIT):
                break

            take, size = [], 0
            for _, path, nbytes in files:
                if take and size + nbytes > PSV_CHUNK: break
                take.append((path, nbytes)); size += nbytes

            raw = b''.join(open(path, 'rb').read(nbytes) for path, nbytes in take)
            if raw:
                payload = { 'test_id' : test, 'rows' : len(raw) // 40, 'sha256' : hashlib.sha256(raw).hexdigest() }
                upload  = { 'file' : ('rows.psv.xz', lzma.compress(raw, preset=1)) }
                try: reply = ServerReporter.report(config, 'clientSubmitPSV', payload, upload).json()
                except Exception as error: reply = { 'reason' : str(error)[:200] }
            else:
                reply = { 'stored' : True }

            if reply.get('stored'):
                print('PSV: %d rows of test %d sent (%s)' % (len(raw) // 40, test, reply.get('name', 'empty')))
                for path, _ in take: os.remove(path)

            elif reply.get('reason') == 'rejected': # Kept apart, not sent again
                os.makedirs(os.path.join(spool, 'rejected'), exist_ok=True)
                for path, _ in take: os.replace(path, os.path.join(spool, 'rejected', os.path.basename(path)))
                print('PSV: server rejected %d rows of test %d, kept in %s' % (len(raw) // 40, test, os.path.join(spool, 'rejected')))

            else:
                PSV_HOLD[0] = time.time() + 120
                print('PSV: not sent (%s), %d files of test %d kept; next try in 2 min' % (reply.get('reason'), len(take), test))

def pair_nps(config, pgn):

    # Nodes per second over every timed move of a pooled pair's PGN. None under a node or depth
    # limit (no clock, so machine speed does not change those games) or without a timed move
    if re.search(r'(N|D)=\d+', config.workload['test']['dev']['time_control'].upper()):
        return None

    try:
        with open(pgn, encoding='utf-8', errors='replace') as fin:
            moves = re.findall(r'([\d.]+)s,\s*n=(\d+)', fin.read())
    except (OSError, TypeError):
        return None

    secs = sum(float(t) for t, n in moves)
    return sum(int(n) for t, n in moves) / secs if secs > 0 else None

def run_and_parse_runner(config, command, runner_idx, results_queue, abort_flag, pair=None, pgn=None):

    # Overlapped workloads share one pool of slots: a pooled pair waits for a free slot, and frees it once its runner ended
    pool = getattr(abort_flag, 'pool', None)
    if pool is None:
        return play_runner(config, command, runner_idx, results_queue, abort_flag, pair, pgn)

    while not pool.acquire(timeout=5):
        if abort_flag.is_set():
            return
    try:
        return play_runner(config, command, runner_idx, results_queue, abort_flag, pair, pgn)
    finally:
        pool.release()

def play_runner(config, command, runner_idx, results_queue, abort_flag, pair=None, pgn=None):

    # A pooled task (pair = k) prints its command for its copy's first pair only
    if not pair:
        print('\n[#%d] Launching match runner...\n%s\n' % (runner_idx, command))

    # A queued pooled task launches nothing once the workload aborted (see kill_everything)
    with RUNNERS_LOCK:
        if abort_flag.is_set():
            return
        runner = Popen(shlex.split(command), stdout=PIPE)
        getattr(abort_flag, 'runners', RUNNERS).append(runner)

        # The main loop asks for the next workload once this one launched its last pair (OVERLAP)
        if hasattr(abort_flag, 'todo'):
            abort_flag.todo -= 1
            if abort_flag.todo == 0:
                abort_flag.launched.set()

    results = {

        'trinomial'   : [0, 0, 0],       # LDW
        'pentanomial' : [0, 0, 0, 0, 0], # LL DL DD DW WW
        'games'       : {},              # game_id : result_str

        'crashes'     : 0,               # " disconnect" or "connection stalls"
        'timelosses'  : 0,               # " loses on time "
        'illegals'    : 0,               # " illegal move "
    }

    while True:

        # Read each line of output until the pipe closes and we get "" back
        line = runner.stdout.readline().strip().decode('utf-8', 'replace')
        if not line:
            break

        if abort_flag.is_set():
            break

        if 'Started game' not in line and 'Score of' not in line:
            print('[#%d] %s' % (runner_idx, line))

        if 'Finished game' in line:
            MatchRunner.update_results(results, line)

        # Add to the results queue every time we have a game-pair finished (a pooled task: at its end)
        if any(results['pentanomial']) and pair is None:

            # Place the results into the Queue, and be sure to copy the lists
            results_queue.put({
                'trinomial'     : list(results['trinomial']),
                'pentanomial'   : list(results['pentanomial']),
                'crashes'       : results['crashes'],
                'timelosses'    : results['timelosses'],
                'illegals'      : results['illegals'],
                'runner_idx'    : runner_idx,
            })

            # Clear out all the results, so we can start collecting a new set
            results['trinomial'  ] = [0, 0, 0]
            results['pentanomial'] = [0, 0, 0, 0, 0]
            results['crashes'    ] = 0
            results['timelosses' ] = 0
            results['illegals'   ] = 0

    # A pooled task plays one pair: queue it once the runner exited and its PGN is complete,
    # with the pair's nps for ResultsReporter.drop_noisy()
    if pair is not None and any(results['pentanomial']) and not abort_flag.is_set():
        runner.wait()
        results_queue.put({
            'trinomial'     : list(results['trinomial']),
            'pentanomial'   : list(results['pentanomial']),
            'crashes'       : results['crashes'],
            'timelosses'    : results['timelosses'],
            'illegals'      : results['illegals'],
            'runner_idx'    : runner_idx,
            'nps'           : pair_nps(config, pgn),
        })

# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #
#                                                                           #
#                                                                           #
#                                                                           #
# # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # # #

def reload_local_imports():

    import bench
    import genfens
    import isa_detector
    import pgn_util
    import uarch_detector
    import utils

    importlib.reload(bench)
    importlib.reload(genfens)
    importlib.reload(isa_detector)
    importlib.reload(pgn_util)
    importlib.reload(uarch_detector)
    importlib.reload(utils)

def parse_arguments(client_args):

    # Pretty formatting
    p = argparse.ArgumentParser(
        formatter_class=lambda prog:
            argparse.ArgumentDefaultsHelpFormatter(prog, max_help_position=10)
    )

    # Arguments specific to worker.py
    p.add_argument('-T', '--threads' , help='Total Threads (auto = physical cores)', default='auto')
    p.add_argument('-N', '--nsockets', help='Number of Sockets'           , default='1'        )
    p.add_argument('-I', '--identity', help='Machine pseudonym'           , required=False     )
    p.add_argument(      '--syzygy'  , help='Syzygy WDL'                  , required=False     )
    p.add_argument(      '--fleet'   , help='Fleet Mode'                  , action='store_true')
    p.add_argument(      '--noisy'   , help='Reject time-based workloads' , action='store_true')
    p.add_argument(      '--focus'   , help='Prefer certain engine(s)'    , nargs='+'          )
    p.add_argument(      '--only'    , help='Only help certain engine(s)' , nargs='+'          )
    p.add_argument(      '--local-engine', help='NAME=DIR of prebuilt binaries for engine NAME', action='append')
    p.add_argument(      '--local-books' , help='Directory holding local:<file> opening books' , required=False)

    # Ignore unknown arguments ( from client )
    worker_args, unknown    = p.parse_known_args()
    worker_args.cli_options = format_cli_options(worker_args)

    # Add the client args (Username, Password, and Server) to the worker args
    return argparse.Namespace(**{ **vars(client_args), **vars(worker_args) })

def format_cli_options(worker_args):

    options = []

    for name, value in vars(worker_args).items():
        if isinstance(value, list):
            options.append('--%s %s' % (name, ' '.join(map(str, value))))
        elif value is True:
            options.append('--%s' % name)
        elif value:
            options.append('--%s %s' % (name, value))

    return ' '.join(options)

def run_openbench_worker(client_args):

    # If the client was updated, we must reload everything
    reload_local_imports()

    fastchess_error  = '[Note] Unable to locate and/or build desired Fastchess version!'
    setup_error      = '[Note] Unable to establish initial connection with the Server!'
    connection_error = '[Note] Unable to reach the server to request a workload!'

    utils.raise_file_limit()

    args   = parse_arguments(client_args) # Merge client.py and worker.py args
    config = Configuration(args)          # Holds System info, args, and Workload info

    try_forever(server_configure_fastchess, [config], fastchess_error)
    try_forever(server_configure_worker, [config], setup_error)

    if IS_LINUX:
        set_runner_permissions()

    # Cleanup in case openbench.exit still exists
    if os.path.isfile('openbench.exit'):
        os.remove('openbench.exit')

    inflight = [] # Workloads in flight (OVERLAP), oldest first

    try:
        while True:

            # Check for exit signal via openbench.exit, once the workloads in flight ended
            if os.path.isfile('openbench.exit') and not inflight:
                print('Exited via openbench.exit')
                sys.exit()

            try:
                # A workload that ended with an exception raises it here, to be handled as in the serial loop
                for work in [w for w in inflight if not w.thread.is_alive()]:
                    inflight.remove(work)
                    if work.error is not None:
                        raise work.error

                # Ask for the next workload once the newest in flight launched its last pair
                if os.path.isfile('openbench.exit') or len(inflight) >= MAX_INFLIGHT \
                   or (inflight and not inflight[-1].launched.is_set()):
                    time.sleep(2)
                    continue

                # Cleanup on each workload request
                cleanup_client()

                # Keep asking for a workload until we get a response
                try_forever(server_request_workload, [config], connection_error)

                # Complete the workload if there was work to be done: in a thread of its own when overlapped
                if config.workload and OVERLAP: inflight.append(Inflight(copy.copy(config)))

                elif config.workload: complete_workload(config)

                # Otherwise --fleet workers will exit when there is no work
                elif config.fleet and not inflight: time.sleep(TIMEOUT_ERROR); sys.exit()

                # In either case, wait before requesting again
                else: time.sleep(TIMEOUT_WORKLOAD)

            # Caught by client.py, prompting a Client Update
            except BadVersionException:
                end_inflight(inflight)
                raise BadVersionException()

            # Fatal error, fully restart the Worker
            except utils.OpenBenchFatalWorkerException:
                traceback.print_exc()
                end_inflight(inflight)
                time.sleep(TIMEOUT_ERROR)
                config = try_forever(Configuration, [args], setup_error)

                try_forever(server_configure_fastchess, [config], fastchess_error)
                try_forever(server_configure_worker, [config], setup_error)

            # Blacklisted for this session already: ask for other work at once
            except utils.OpenBenchSkipWorkloadException as error:
                print('[Note] %s; test skipped on this machine' % (error.message))
                time.sleep(2)

            except Exception:
                traceback.print_exc()
                time.sleep(TIMEOUT_ERROR)

    # Any other way out (KeyboardInterrupt, sys.exit in a workload): no workload's engines outlive the worker
    finally:
        end_inflight(inflight)
