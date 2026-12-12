#!/usr/bin/env python3
"""Exercise the RFC2217 startup sequence and print battery readings only.

Uses the same instance lock as the service; stop the service before using it.
"""
import argparse
import json
from config import DEFAULT_CONFIG, load
from control import instance_lock
from pylontech_com import US2000B


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default=DEFAULT_CONFIG)
    args = parser.parse_args()
    settings = load(args.config)
    with instance_lock(settings.state_dir):
        battery = US2000B(settings)
        try:
            print(json.dumps(battery.read(), indent=2))
        finally:
            battery.close()


if __name__ == '__main__':
    main()
