"""Local-owner commands. No credentials, tokens or approval codes are printed."""
import argparse
import json
import sys

from bridge import Error, Store, owner


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--store', required=True, help='Explicit resolved private store directory')
    commands = parser.add_subparsers(dest='command', required=True)
    submit = commands.add_parser('submit')
    submit.add_argument('--title', required=True)
    submit.add_argument('--prompt', help='Prompt text; if omitted, read bounded UTF-8 from stdin')
    for name in ('approve', 'get', 'cancel'):
        commands.add_parser(name).add_argument('id')
    for name in ('list', 'pause', 'resume', 'status'):
        commands.add_parser(name)
    credit = commands.add_parser('credit').add_subparsers(dest='credit_command', required=True)
    credit.add_parser('invalidate')
    record = credit.add_parser('record', help='Record only a freshly read official Claude Usage page; never cached data')
    record.add_argument('--weekly-remaining-cents', type=int, required=True)
    record.add_argument('--daily-limit', choices=('metered', 'not_applicable'), required=True)
    record.add_argument('--daily-remaining-cents', type=int)
    record.add_argument('--daily-reset-at', type=float)
    record.add_argument('--observed-at', type=float, required=True, help='Server epoch seconds when page was read')
    record.add_argument('--weekly-reset-at', type=float, required=True)
    auth = commands.add_parser('auth').add_subparsers(dest='auth_command', required=True)
    auth.add_parser('pending')
    auth.add_parser('approve').add_argument('id')
    auth.add_parser('revoke-all')
    server = commands.add_parser('serve')
    server.add_argument('--public-base', required=True, help='Explicit canonical HTTPS origin, not a Host header')
    server.add_argument('--host', default='127.0.0.1')
    server.add_argument('--port', type=int, default=8765)
    args = parser.parse_args(argv)
    try:
        store = Store(args.store)
        if args.command == 'serve':
            from server import serve
            if not 0 <= args.port <= 65535:
                raise Error('Invalid port')
            serve(store, args.public_base, args.host, args.port)
            return 0
        if args.command == 'credit':
            if args.credit_command == 'invalidate':
                result = store.invalidate_credit()
            else:
                data = {key: getattr(args, key) for key in
                        ('weekly_remaining_cents', 'daily_limit', 'observed_at', 'weekly_reset_at')}
                for key in ('daily_remaining_cents', 'daily_reset_at'):
                    if getattr(args, key) is not None:
                        data[key] = getattr(args, key)
                result = store.record_credit(data)
        elif args.command == 'auth':
            if args.auth_command == 'pending':
                result = store.pending()
            elif args.auth_command == 'approve':
                result = store.approve_auth(args.id)
            else:
                result = store.revoke_all()
        elif args.command == 'resume':
            result = store.pause(False)
        else:
            data = {'operation': args.command}
            if args.command == 'submit':
                data.update(title=args.title, prompt=args.prompt if args.prompt is not None else sys.stdin.read(32769))
            elif args.command in ('approve', 'get', 'cancel'):
                data['id'] = args.id
            result = owner(store, data)
        print(json.dumps(result, ensure_ascii=True))
        return 0
    except Error as exc:
        print(json.dumps({'error': str(exc)}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except Exception:
        print(json.dumps({'error': 'Local bridge unavailable'}), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
