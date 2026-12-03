"""Offline command-line service."""
import argparse
import json
import sqlite3
import sys

from .demo import demo
from .service import COMMANDS, QUERIES, command, query
from .store import Store, encode


def parse(raw):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'duplicate JSON key: {key}')
            result[key] = value
        return result
    return json.loads(raw, object_pairs_hook=unique)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', default='depot.sqlite3')
    routes = parser.add_subparsers(dest='route', required=True)
    write = routes.add_parser('do')
    write.add_argument('action', choices=sorted(COMMANDS))
    write.add_argument('request')
    write.add_argument('arguments', nargs='?', default='{}')
    read = routes.add_parser('show')
    read.add_argument('action', choices=sorted(QUERIES))
    read.add_argument('arguments', nargs='?', default='{}')
    read.add_argument('--known')
    read.add_argument('--fast-only', action='store_true',
                     help='available only: return the reusable derived-list envelope')
    read.add_argument('--capacity', type=int, default=None,
                      help='available only: retained complete lists per station (default 1)')
    routes.add_parser('demo')
    try:
        args = parser.parse_args(argv)
        with Store(args.db) as store:
            if args.route == 'do':
                result = command(store, args.action, args.request, parse(args.arguments))
            elif args.route == 'show':
                known = int(args.known) if args.known and args.known.isdecimal() else args.known
                arguments = parse(args.arguments)
                if args.fast_only:
                    arguments['fast_only'] = True
                if args.capacity is not None:
                    arguments['capacity'] = args.capacity
                result = query(store, args.action, arguments, known)
            else:
                result = demo(store)
        print(encode(result))
        return 0
    except (ValueError, TypeError, sqlite3.Error) as error:
        print(encode({'error': str(error)}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
