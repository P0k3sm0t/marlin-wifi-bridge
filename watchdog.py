from argparse import ArgumentParser
from logging import getLogger, Formatter, INFO
from logging.handlers import RotatingFileHandler
from pathlib import Path
from subprocess import CalledProcessError, TimeoutExpired, run
from time import monotonic, sleep
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import json
import os


CHECK_INTERVAL = 10
FAILURES_BEFORE_START = 3
START_RETRY_INTERVAL = 60


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def watch(url, data, task, logger):
    client = build_opener(ProxyHandler({}), NoRedirect())
    scheduler = Path(os.environ['SystemRoot']) / 'System32' / 'schtasks.exe'
    failures = 0
    next_start = 0
    logger.info('Watching %s', url)

    while True:
        try:
            key = (data / 'access-key.txt').read_text(encoding='utf-8-sig').strip()
            request = Request(f'{url}/api/version', headers={'X-Api-Key': key})
            with client.open(request, timeout=3) as response:
                version = json.loads(response.read(512))
            if not isinstance(version, dict) or version.get('api') != '0.1' or 'server' not in version:
                raise ValueError('Unexpected Marlin WiFi Bridge API response')
        except (OSError, ValueError) as error:
            failures += 1
            if failures == 1:
                logger.warning('Health check failed: %s', error)
            if failures >= FAILURES_BEFORE_START and monotonic() >= next_start:
                try:
                    # Task Scheduler ignores a new launch while the print host is running.
                    run([str(scheduler), '/Run', '/TN', task], check=True, capture_output=True, timeout=10)
                    logger.warning('Requested a start of %s', task)
                except (OSError, CalledProcessError, TimeoutExpired) as start_error:
                    logger.error('Could not start %s: %s', task, start_error)
                next_start = monotonic() + START_RETRY_INTERVAL
        else:
            if failures:
                logger.info('Marlin WiFi Bridge is responding again')
            failures = 0
            next_start = 0
        sleep(CHECK_INTERVAL)


def main():
    parser = ArgumentParser(description='Watch the Windows Marlin WiFi Bridge startup task')
    parser.add_argument('--url', required=True)
    parser.add_argument('--data', type=Path, required=True)
    parser.add_argument('--task', default='Marlin WiFi Bridge')
    args = parser.parse_args()
    logfile = RotatingFileHandler(args.data / 'watchdog.log', maxBytes=262144, backupCount=2, encoding='utf-8')
    logfile.setFormatter(Formatter('%(asctime)s %(levelname)s %(message)s'))
    logger = getLogger('spawn-watchdog')
    logger.setLevel(INFO)
    logger.addHandler(logfile)
    watch(args.url.rstrip('/'), args.data, args.task, logger)


if __name__ == '__main__':
    main()
