"""Create real test links without assuming the Windows symlink privilege."""
import os
import unittest


def fixture_symlink(path, target, *, target_is_directory=False):
    try:
        path.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as error:
        if os.name == 'nt' and getattr(error, 'winerror', None) == 1314:
            raise unittest.SkipTest('Windows denied symbolic link creation (1314)') from error
        raise
