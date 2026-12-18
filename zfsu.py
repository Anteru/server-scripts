#!/usr/bin/env python3

# SPDX-License-Identifier: BSD-2-Clause


import zfs
import zfs.snapshot

import syslog
import argparse
from datetime import datetime, timezone
from contextlib import ContextDecorator
import subprocess
import sys

try:
    import tomllib as toml
except ImportError:
    import tomli as toml

__version__ = '1.0'


def __safe_process_call(function, *args, **kwargs) -> bool:
    """Calls `function` with arguments which calls subprocess somewhere.
    On subprocess failures, prints the error before returning."""
    try:
        function(*args, **kwargs)
        return True
    except subprocess.CalledProcessError as e:
        syslog.syslog(syslog.LOG_ERR, f"Command failed: {e}")

    return False


class syslog_context(ContextDecorator):
    def __init__(self, name):
        self.__name = name

    def __enter__(self):
        syslog.openlog(self.__name)

    def __exit__(self, exc_type, exc, exc_tb):
        syslog.closelog()


@syslog_context('zfs-snapshot')
def _snapshot(args):
    if args.config is not None:
        config = zfs.snapshot.ParseConfiguration(args.config)
    else:
        config = zfs.snapshot.GetDefaultConfiguration()

    failed = False
    recursive_paths = set()

    for pool in zfs.GetPools():
        syslog.syslog(
            syslog.LOG_INFO,
            'Processing pool "{0}"'.format(pool))

        if pool in config:
            recursive = config[pool]['recursive']
            ignore = config[pool]['ignore']
        else:
            recursive = config['_default']['recursive']
            ignore = config['_default']['ignore']

        if ignore:
            syslog.syslog(syslog.LOG_INFO, f'Skipping pool "{pool}"')
            continue

        dt = datetime.now(timezone.utc)
        snapshot_name = dt.strftime('shadow_copy-%Y.%m.%d-%H.%M.%S')
        if not __safe_process_call(zfs.CreateSnapshot, pool, snapshot_name,
                                   dryRun=args.dry_run, recursive=recursive):
            failed = True
        else:
            if recursive:
                recursive_paths.add(pool)

    # Child datasets that opted in with `snapshot = true` (their pool is
    # snapshotted non-recursively, e.g. tank/foo under tank).
    filesystems = zfs.GetFilesystems()
    for path, section in config.items():
        if path == '_default' or not section['snapshot'] or section['ignore']:
            continue
        if path not in filesystems:
            syslog.syslog(
                syslog.LOG_WARNING,
                f'"{path}" has snapshot = true but is not a filesystem')
            continue

        # This path starts with the same path as a path that is recursively
        # adding all it's children, so it must be a child of it
        if any(path.startswith(f'{p}/') for p in recursive_paths):
            syslog.syslog(syslog.LOG_INFO,
                          f"'{path}' is within a recursive snapshot, skipped")
            continue

        syslog.syslog(syslog.LOG_INFO, f'Processing dataset "{path}"')
        dt = datetime.now(timezone.utc)
        snapshot_name = dt.strftime('shadow_copy-%Y.%m.%d-%H.%M.%S')
        if not __safe_process_call(zfs.CreateSnapshot, path, snapshot_name,
                                   dryRun=args.dry_run,
                                   recursive=section['recursive']):
            failed = True

    def filter_snapshots(path):
        nonlocal failed
        snapshots = zfs.GetSnapshots(path, prefix='shadow_copy')

        if path in config:
            if config[path]['ignore']:
                syslog.syslog(
                    syslog.LOG_INFO,
                    f'Skipping "{path}"')
                return
            _, obsoleteSnapshots = zfs.snapshot.FilterSnapshots(
                snapshots, filters=config[path]['filters'],
                discardOlder=config[path]['discard_older'])
        else:
            _, obsoleteSnapshots = zfs.snapshot.FilterSnapshots(
                snapshots, filters=config['_default']['filters'],
                discardOlder=config['_default']['discard_older'])

        for snapshot in obsoleteSnapshots:
            if not __safe_process_call(zfs.DestroySnapshot, snapshot.Path,
                                       snapshot.Name,
                                       recursive=False, dryRun=args.dry_run):
                failed = True

    for path in zfs.GetFilesystems():
        filter_snapshots(path)

    for path in zfs.GetVolumes():
        filter_snapshots(path)

    if failed:
        sys.exit(1)



@syslog_context('zfs-backup')
def _backup(args):
    config = {
        'filesystems': ['tank/Default'],
        'backup-prefix': 'backup_'
    }

    if args.config:
        config = toml.load(args.config)

    prefix = config['backup-prefix']

    for fs in config['filesystems']:
        # Create a new snapshot for the backup
        dt = datetime.now(timezone.utc)
        snapshot_name = dt.strftime(f'{prefix}%Y-%m-%d')

        if snapshot := zfs.GetSnapshot(fs, snapshot_name):
            print(f'Reusing snapshot {snapshot.Path}@{snapshot.Name}')
        else:
            print(f'Creating snapshot {fs}@{snapshot_name}')
            # We didn't find a matching snapshot
            zfs.CreateSnapshot(fs, snapshot_name, recursive=False,
                               dryRun=args.dry_run)

        target_path = args.TARGET_POOL + '/' + fs.replace('/', '_')

        target_snapshots = zfs.GetSnapshots(target_path, prefix)

        if target_snapshots:
            # There is already a backup snapshot, so we want to create an
            # incremental snapshot
            last_target_snapshot = sorted(target_snapshots,
                                          key=lambda x: x.Timestamp)[-1]

            print(f"Creating backup of '{fs}@{snapshot_name}' to "
                  f"'{target_path}'")

            call = ['zfs', 'send',
                    '-i', f"{fs}@{last_target_snapshot.Name}",
                    f"{fs}@{snapshot_name}",
                    '|',
                    'zfs', 'recv', '-Fuv', target_path]
        else:
            print(f"Creating backup of '{fs}@{snapshot_name}' to "
                  f"'{target_path}'")

            call = ['zfs', 'send',
                    f"{fs}@{snapshot_name}",
                    '|',
                    'zfs', 'recv', '-Fuv', target_path]

        if args.dry_run:
            print(' '.join(call))
        else:
            subprocess.call(' '.join(call), shell=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')

    subparsers = parser.add_subparsers(required=True)

    snapshot = subparsers.add_parser('snapshot')
    snapshot.add_argument('-c', '--config', type=argparse.FileType('rb'))
    snapshot.set_defaults(func=_snapshot)

    backup = subparsers.add_parser('backup')
    backup.add_argument('-c', '--config', type=argparse.FileType('rb'))
    backup.add_argument('TARGET_POOL')
    backup.set_defaults(func=_backup)

    args = parser.parse_args()

    args.func(args)
