"""Hermes native entry point. Registration is side-effect free; storage is resolved per call."""
import importlib.util
import json
from pathlib import Path


def _core():
    # Load beside this file without mutating sys.path or colliding with host modules.
    spec = importlib.util.spec_from_file_location('_duet_bridge_core', Path(__file__).with_name('bridge.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def handle(arguments, **_kwargs):
    core = _core()
    try:
        from plugins.plugin_storage import plugin_data_dir
        store = core.Store(plugin_data_dir('duet-hermes-bridge'))
        result = core.owner(store, arguments)
        return json.dumps({'data': result, 'warning': core.WARNING}, ensure_ascii=True)
    except core.Error as exc:
        return json.dumps({'error': str(exc), 'warning': core.WARNING})
    except Exception:
        return json.dumps({'error': 'Local bridge unavailable', 'warning': core.WARNING})


def register(ctx):
    ctx.register_tool(
        name='duet_bridge', toolset='duet_bridge',
        schema={'name': 'duet_bridge', 'description': 'Private asynchronous Duet delegation. Submit drafts, explicitly approve individual jobs, inspect untrusted results or pause. Credit-gated preflight, not a hard cap. Status reports quota/blockers. No meter setter, automatic wake or verified promotional billing.',
                'parameters': {'type': 'object', 'properties': {
                    'operation': {'type': 'string', 'enum': ['submit', 'approve', 'list', 'get', 'cancel', 'pause', 'status']},
                    'id': {'type': 'string'}, 'title': {'type': 'string', 'minLength': 1, 'maxLength': 160},
                    'prompt': {'type': 'string', 'minLength': 1, 'maxLength': 32768}},
                    'required': ['operation'], 'additionalProperties': False}},
        handler=handle)
