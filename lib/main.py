#!/usr/bin/env python3
"""Foreground solar controller and read-only diagnostics."""

import argparse
import json
import logging
import signal
import sys
import threading
from pathlib import Path

from config import DEFAULT_CONFIG, DEFAULT_STATE, load


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=DEFAULT_CONFIG)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--check-config', action='store_true')
    modes.add_argument('--sample', action='store_true', help='Read all devices without inverter or database writes')
    modes.add_argument('--health', action='store_true', help='Read health status only; suitable for NRPE')
    parser.add_argument('--state-dir', type=Path, default=DEFAULT_STATE, help='Health status directory (--health only)')
    parser.add_argument('--max-age', type=int, default=120, help='Maximum health reading age in seconds')
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    try:
        from control import health, run, sample
        if args.health:
            code, message = health(args.state_dir / 'status.json', args.max_age)
            print(('OK: ' if code == 0 else 'CRITICAL: ') + message)
            return code
        settings = load(args.config)
        if args.check_config:
            print('Configuration valid')
        elif args.sample:
            print(json.dumps(sample(settings), indent=2))
        else:
            stop = threading.Event()
            for name in (signal.SIGTERM, signal.SIGINT):
                signal.signal(name, lambda signum, frame: stop.set())
            run(settings, stop)
        return 0
    except (ValueError, RuntimeError) as exc:
        logging.error('%s', exc)
        return 1
    except Exception as exc:
        # Do not log third-party exception contents which may contain secrets.
        logging.error('Solar controller failed (%s)', type(exc).__name__)
        return 1


if __name__ == '__main__':
    sys.exit(main())
