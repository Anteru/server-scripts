#!/usr/bin/env python3

# SPDX-License-Identifier: BSD-2-Clause

import libvirt
import syslog
import sys
from xml.etree import ElementTree
import os
import time
import shutil
import argparse
import hashlib
import pathlib
import fnmatch
import signal

try:
    import tomllib as toml
except ImportError:
    import tomli as toml

__version__ = '1.6'


def _get_files_for_vm(domainXml) -> list[pathlib.Path]:
    """Get the disks file names from the domain XML description."""
    files = {}

    for disk in root.findall("./devices/disk"):
        if disk.get("device") in {"floppy", "cdrom"}:
            continue

        source = disk.find("source")
        if source is None:
            continue

        filename = source.get("file")
        if not filename:
            raise ValueError(
                f"Disk is not a file: {source.attrib}")

        if disk.find("backingStore/source") is not None:
            raise ValueError(f"File '{filename}' depends on a backing file")

        path = pathlib.Path(filename)
        if path.name in files:
            raise ValueError(f"Found duplicated disk name: '{path.name}'")
        files[path.name] = path

    return list(files.values())


def _get_nvram_file(root) -> pathlib.Path | None:
    """Get the UEFI variable store from the domain XML description, if any."""
    nvram = root.find('./os/nvram')
    if nvram is None or not nvram.text:
        return None

    return pathlib.Path(nvram.text.strip())


def _get_tpm_state_dir(root, sw_tpm_dir: pathlib.Path) -> pathlib.Path | None:
    """Get the state directory of the emulated TPM from the domain XML
    description if present."""
    if root.find("./devices/tpm/backend[@type='emulator']") is None:
        return None

    if uuid := root.findtext('./uuid'):
        return sw_tpm_dir / uuid.strip()

    return None


def _backup_firmware_state(vm_name: str,
                           root,
                           sw_tpm_dir: pathlib.Path,
                           destination_dir: pathlib.Path):
    """Backup the NVRAM file and the TPM state of a VM that is shut off."""
    if nvram := _get_nvram_file(root):
        syslog.syslog(
            syslog.LOG_INFO,
            'Backing up NVRAM "{0}" for VM "{1}"'.format(nvram, vm_name))

        _copy_file(nvram, destination_dir / nvram.name)

    if tpm_dir := _get_tpm_state_dir(root, sw_tpm_dir):
        syslog.syslog(
            syslog.LOG_INFO,
            'Backing up TPM state "{0}" for VM "{1}"'.format(tpm_dir, vm_name))

        destination = destination_dir / 'swtpm'
        destination.mkdir(mode=0o700, exist_ok=True)
        shutil.copytree(tpm_dir, destination, dirs_exist_ok=True,
                        copy_function=lambda src, dst: _copy_file(pathlib.Path(src), pathlib.Path(dst)))


def _compute_checksum(path: pathlib.Path) -> bytes:
    """Compute the SHA1 hashsum for the given file"""
    hasher = hashlib.sha1(usedforsecurity=False)

    with open(path, 'rb') as input_file:
        while buffer := input_file.read(64 << 20):
            hasher.update(buffer)
    return hasher.digest()


def _copy_file(source_file: pathlib.Path,
               destination_file: pathlib.Path):
    """Copy to temporary file, then atomic swap so partial writes
    never truncate the destination file."""
    temp_file = destination_file.with_name(
        destination_file.name + ".copy-tmp")

    try:
        shutil.copy(source_file, temp_file)
        os.replace(temp_file, destination_file)
    finally:
        temp_file.unlink(missing_ok=True)


def _backup_file(vm_name: str,
                 source_file: pathlib.Path,
                 destination_dir: pathlib.Path,
                 *, skip_copy_if_same=True):
    """Backup a the source file into the destination directory.
    If `skip_copy_if_same` is True, it will calculate the hash of the
    source and destination file first before copying. It will cache the
    destination file's hash in a `.hash` file for future use."""
    syslog.syslog(
        syslog.LOG_INFO,
        'Backing up "{0}" to "{1}" for VM "{2}"'.format(
            source_file, destination_dir, vm_name
        ),
    )

    destination_file = destination_dir / source_file.name

    if skip_copy_if_same:
        hash_file = destination_file.with_name(
            destination_file.name + ".hash")

        destination_hash = None
        # If the destination was deleted, the hash may be still lingering
        if hash_file.exists() and destination_file.exists():
            destination_hash = hash_file.read_bytes()

        source_hash = _compute_checksum(source_file)

        if destination_hash != source_hash:
            syslog.syslog(syslog.LOG_INFO, 'Files changed, executing copy')
            _copy_file(source_file, destination_file)
            hash_file.write_bytes(source_hash)
        else:
            syslog.syslog(syslog.LOG_INFO, 'No file changes, skipping copy')
    else:
        _copy_file(source_file, destination_file)


def _start_vm(domain: libvirt.virDomain) -> bool:
    """Start a VM unless it's already running. Return `True` if the machine
    started, `False` otherwise."""
    try:
        if not domain.isActive():
            syslog.syslog(syslog.LOG_INFO, f"Starting VM: '{domain.name()}'")
            domain.create()
    except libvirt.libvirtError as e:
        syslog.syslog(syslog.LOG_ERR,
                      f"Failed to start VM: '{domain.name()}': {e}")
        return False

    return True


def _shutdown_vm(name: str, timeout: int, domain: libvirt.virDomain) -> bool:
    """Shutdown a VM within the given timeout. Returns `True`
    if the VM did shut down, otherwise, `False`."""
    syslog.syslog(
        syslog.LOG_INFO, 'Shutting down active VM "{0}"'.format(name)
    )

    domain.shutdown()

    for _ in range(timeout):
        time.sleep(1)
        state, _ = domain.state()

        if state == libvirt.VIR_DOMAIN_SHUTOFF:
            break

    state, _ = domain.state()
    if state != libvirt.VIR_DOMAIN_SHUTOFF:
        syslog.syslog(
            syslog.LOG_ERR, 'Could not shutdown VM "{0}"'.format(name)
        )
        return False

    syslog.syslog(
        syslog.LOG_INFO, 'Shut down VM "{0}", backing up'.format(name)
    )
    return True


def _ignore_vm(name: str, ignore_list: set[str], ignore_patterns: list[str]):
    if name.lower() in ignore_list:
        return True
    for pattern in ignore_patterns:
        if fnmatch.fnmatch(name.lower(), pattern):
            return True

    return False


if __name__ == "__main__":
    # Force a clean shutdown instead of terminating instantly
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(1))

    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config', type=argparse.FileType('rb'))

    args = parser.parse_args()

    config = {
        'destination': '/tank/VM',
        'timeout': 120,
        'skip_storage': [],
        # This will calculate checksum files and skip copies if files
        # turn out to be the same
        'skip_copy_if_same': True,
        # Exclude the following VMs
        'exclude': [],
        # Path to libvirt's emulated TPM store. Contains one directory per
        # domain UUID
        'sw_tpm_dir': '/var/lib/libvirt/swtpm'
    }

    if args.config:
        config.update(toml.load(args.config))

    backup_root = pathlib.Path(config['destination'])
    backup_timeout = config['timeout']
    skip_storage = set(map(str.lower, config['skip_storage']))
    ignore_list = set(map(str.lower, 
                          [e for e in config['exclude'] if not '*' in e]))
    ignore_patterns = [e for e in config['exclude'] if '*' in e]
    sw_tpm_dir = pathlib.Path(config['sw_tpm_dir'])

    conn = libvirt.open("qemu:///system")

    if conn is None:
        syslog.syslog(syslog.LOG_ERR, "Could not open connection to KVM")
        sys.exit(1)
    else:
        syslog.syslog(syslog.LOG_INFO, "Connected to KVM")

    domains = conn.listAllDomains()
    if domains is None:
        syslog.syslog(syslog.LOG_ERR, "Could not list domains")
        sys.exit(1)

    # If _shutdown_vm fails, we put it here so we try to restart it eventually
    # (assuming it did shut down, just not within the timeout)
    timed_out_vms = []
    failed = False

    for dom in domains:
        name: str = dom.name()

        if _ignore_vm(name.lower(), ignore_list, ignore_patterns):
            syslog.syslog(syslog.LOG_INFO, f'Ignoring VM "{name}"')
            continue

        restart_vm = False

        try:
            backup_directory = backup_root / name.lower()
            backup_directory.mkdir(exist_ok=True)

            xml = dom.XMLDesc(0)

            root = ElementTree.fromstring(xml)

            # Check first if we can back it up, if not, this will fail
            files = []
            if name.lower() not in skip_storage:
                files = _get_files_for_vm(root)

            # If we skip storage, there's no point in shutting down the VM
            if dom.isActive() and name.lower() not in skip_storage:
                restart_vm = True
                if not _shutdown_vm(name, backup_timeout, dom):
                    timed_out_vms.append(dom)
                    # Skip the rest of the processing here so we don't backup a
                    # running disk
                    continue

            for f in files:
                _backup_file(name, f, backup_directory,
                             skip_copy_if_same=config['skip_copy_if_same'])

            if not files:
                syslog.syslog(syslog.LOG_INFO,
                              f'Skipping storage for VM "{name}"')
            else:
                _backup_firmware_state(name, root, sw_tpm_dir,
                                       backup_directory)

            syslog.syslog(
                syslog.LOG_INFO,
                'Backing up XML description for VM "{0}"'.format(name),
            )
            open(os.path.join(backup_directory, name + ".xml"), "w").write(xml)
        except Exception as e:
            syslog.syslog(syslog.LOG_ERR,
                          f"Error while backup up VM: '{dom.name()}': {e}")
            failed = True
        finally:
            if restart_vm and not _start_vm(dom):
                failed = True

    for dom in timed_out_vms:
        if not _start_vm(dom):
            failed = True

    # So an error appears in the logs
    if failed or timed_out_vms:
        sys.exit(1)
