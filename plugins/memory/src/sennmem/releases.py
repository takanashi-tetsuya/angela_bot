"""Validate a release before atomically replacing a local deployment pointer."""
from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

from .application import MemoryApplication


def activate_release(release, pointer):
    release = Path(release).resolve(strict=True)
    supplied_pointer = Path(pointer).expanduser()
    pointer = supplied_pointer.parent.resolve() / supplied_pointer.name
    if not release.is_dir() or not (release / 'manifest.json').is_file():
        raise ValueError('Activation requires a published release directory')
    if pointer == release or pointer.is_relative_to(release):
        raise ValueError('Deployment pointer cannot be inside the immutable release')
    if not pointer.parent.is_dir():
        raise ValueError('Deployment pointer parent must already exist')
    if pointer.exists() and not pointer.is_symlink():
        raise ValueError('Refusing to replace a database or directory')
    application = MemoryApplication(release)
    try:
        version = application.snapshot_version
    finally:
        application.close()
    temporary = pointer.with_name('.' + pointer.name + '.' + uuid4().hex)
    try:
        temporary.symlink_to(release, target_is_directory=True)
        os.replace(temporary, pointer)
        descriptor = os.open(pointer.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        temporary.unlink(missing_ok=True)
    return {'release': str(release), 'pointer': str(pointer), 'snapshot_version': version}
