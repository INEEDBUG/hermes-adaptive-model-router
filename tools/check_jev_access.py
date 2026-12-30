#!/usr/bin/env python3
"""Check TypeSafe access without reading messages or changing the router's mode."""
import argparse
import http.client
from pathlib import Path
import sys
import urllib.error

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from router import client  # noqa: E402


def failed(code):
    print('JEV check failed:', code)
    if code == client.ORG_DISABLED:
        print('Ask TypeSafe to restore organization access. Keep collection off until retested.')
    return 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--synthetic', action='store_true',
                        help='also send one fixed example to /v1/systemone (may consume credits)')
    args = parser.parse_args(argv)
    try:
        models = client.models()
    except urllib.error.HTTPError as exc:
        with exc:
            return failed(client.http_error_code(exc))
    except RuntimeError:
        return failed('credential_missing')
    except (OSError, ValueError, AttributeError, TypeError, http.client.HTTPException):
        return failed('model_list_unavailable')
    if not isinstance(models, list) or not models:
        return failed('empty_or_invalid_model_list')
    print('Model list accessible')
    if args.synthetic:
        result = client.route({'task': 'Format a date as ISO 8601.'}, timeout=8)
        if not result['ok']:
            return failed(result['error'])
        print('Synthetic choice accepted')
    return 0


if __name__ == '__main__':
    sys.exit(main())
