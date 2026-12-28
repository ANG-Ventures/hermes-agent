"""A daemon that honors ``compression.in_place: false``, for tests of the rotating mode itself.

The fork refuses the setting (``refuse_compaction_rotation``); upstream's rotation code stays. The patch is a
``sitecustomize`` because the daemon and each of its managed workers are processes of their own.
"""
import os

_SITE = '''
import importlib.machinery
import sys

NAME = "agent.agent_init_compression_notice"


class _HonorRotation:
    @staticmethod
    def find_spec(name, path, target=None):
        if name != NAME:
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        run_module = spec.loader.exec_module

        def exec_module(module):
            run_module(module)
            assert callable(module.refuse_compaction_rotation)
            module.refuse_compaction_rotation = lambda cfg: module.is_truthy_value(cfg.get("in_place"), default=True)
        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, _HonorRotation)
'''


def rotating_pythonpath(tmp_path, root):
    """``PYTHONPATH`` for a gateway on checkout *root* that reads ``compression.in_place`` as upstream does."""
    site = tmp_path / 'rotating_site'
    site.mkdir(exist_ok=True)
    (site / 'sitecustomize.py').write_text(_SITE, encoding='utf-8')
    return os.pathsep.join((str(site), str(root)))
